"""Проверка обоснования: подтверждают ли процитированные факты причину модели (повторное ревью 2f2140a).

Четыре обязательных отладочных случая: нормальный диск при высокой памяти, нормальные ресурсы
при тайм-аутах банка, одна старая отменённая сборка при свежих OOM, только 5xx без прямых признаков.
Плюс общие категории неисправностей: единицы измерения, рост между окнами, доступность зависимости,
проверки готовности, уместность события GitLab для алерта.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import net
from app.config import STATUS_ERROR, STATUS_READY
from app.facts import FactDraft, moment_phrase, minutes_word, window_phrase
from app.llm import grounding as g
from app.llm.causes import CAUSES
from app.llm.grounding import event_relevant
from app.llm.prompt import CAUSE_TEXT, SYSTEM_PROMPT, build_candidates, candidate_classes
from app.llm.validate import evaluate
from conftest import alert_payload, send_and_wait, wait_terminal, webhook

T = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
METRIC_CAUSES = [code for code, cause in CAUSES.items() if cause.event is None]
EVENT_CAUSES = [code for code, cause in CAUSES.items() if cause.event is not None]


def metric(key: str, value: float, window: str = "15m", estimate: bool = False, unit: str = "%") -> FactDraft:
    return FactDraft(source="prometheus", time_label=f"[T−{window[:-1]}м, T]", text="", metric=key, value=value,
                     unit=unit, window=window, estimate=estimate, key=f"{key}@{window}")


def event(kind: str, status: str, detail: str, minutes_ago: float, finished: bool = True) -> FactDraft:
    moment = T - timedelta(minutes=minutes_ago)
    return FactDraft(source="gitlab", time_label=f"T−{minutes_ago}м", text="", kind=kind, status=status, detail=detail,
                     observed_at=moment, created_at=moment, finished_at=moment if finished else None,
                     key=f"{kind}#{minutes_ago}")


def siblings(drafts: list[FactDraft]) -> dict:
    return {(d.metric, d.window): d for d in drafts if d.source == "prometheus"}


def check(cause: str, drafts: list[FactDraft], alertname: str | None = None):
    return g.check(cause, [d.key for d in drafts], {d.key: d for d in drafts}, T, alertname)


def signs(drafts: list[FactDraft], alertname: str | None = None) -> dict[str, list[str]]:
    return {d.key: g.signs(d, T, siblings(drafts), alertname) for d in drafts}


def test_high_memory_with_normal_disk_is_supported_and_disk_is_not_named():
    memory, oom, disk, five_xx = (metric("memory_limit_used_pct", 99), metric("oom_kills", 2.36, estimate=True, unit=""),
                                  metric("disk_limit_used_pct", 45), metric("http_5xx_pct", 13))
    result = check("memory_pressure", [memory, disk, oom, five_xx])
    assert result.status == g.SUPPORTED
    assert result.supports == [memory.key, oom.key], "сопутствующие OOM подтверждают давление памяти"
    assert result.unrelated == [disk.key, five_xx.key], "диск 45% и 5xx к давлению памяти не относятся"
    text = result.text
    assert text.startswith("Память payment почти достигает лимита: пик 99 % за последние 15 минут перед срабатыванием")
    assert "оценка прироста ≈2,36" in text and "2,36" in text, "дробная оценка не выдаётся за точное число"
    assert "диск" not in text.lower() and "утеч" not in text.lower()
    assert " T" not in text and "[T" not in text, "в тексте для дежурного нет обозначения T"


def test_disk_45_cannot_support_disk_pressure():
    disk = metric("disk_limit_used_pct", 45)
    result = check("disk_pressure", [disk])
    assert result.status == g.CONTRADICTED
    assert result.contradictions == [{"id": disk.key, "reason": "Пик использования лимита диска за последние 15 минут"
                                                                 " перед срабатыванием — 45 %, ниже порога 85"}]
    assert "Давление на диск" in result.summary() and result.text is None


def test_normal_resources_with_bank_timeouts():
    bank = metric("bank_api_timeout_pct", 38)
    long_bank = metric("bank_api_timeout_pct", 9, "60m")
    normal = [metric("memory_limit_used_pct", 60), metric("disk_limit_used_pct", 45), metric("cpu_pct", 28)]
    supported = check("dependency_timeout", [bank, long_bank, *normal])
    assert supported.status == g.SUPPORTED
    assert supported.text == ("Доля таймаутов вызовов bank_api достигает 38 % за последние 15 минут перед срабатыванием"
                              " против 9 % за 60 минут до срабатывания.")
    assert supported.unrelated == [d.key for d in normal]
    # Та же совокупность фактов не подтверждает давление ресурсов.
    assert check("memory_pressure", [metric("memory_limit_used_pct", 60)]).status == g.CONTRADICTED


def test_old_canceled_build_with_fresh_oom():
    old_build = event("pipeline", "canceled", "Сборка отменена пользователем", 50)
    fresh_oom = metric("oom_kills", 3, unit="")
    assert check("memory_oom", [fresh_oom, old_build]).status == g.SUPPORTED
    rejected = check("runner_failure", [old_build])
    assert rejected.status == g.CONTRADICTED and "раньше 15 минут" in rejected.contradictions[0]["reason"]
    rejected_generic = check("pipeline_failure", [old_build])
    assert rejected_generic.status == g.CONTRADICTED, "старая отменённая сборка не подтверждает сбой pipeline"


def test_only_5xx_does_not_support_any_cause():
    facts = [metric("http_5xx_pct", 9), metric("p95_ms", 700, unit="мс")]
    for cause in METRIC_CAUSES:
        assert check(cause, facts).status == g.UNSUPPORTED, cause
    assert "не относится к причине" in check("memory_pressure", facts).summary()
    assert all(g.signs(d, T, siblings(facts), "HighHttp5xx") == [] for d in facts), "5xx и задержка — не кандидаты"


def test_event_freshness_and_keywords():
    deploy = event("deploy", "failed", "Значение PAYMENT_PORT=abc не преобразуется в целое число", 7)
    supported = check("deploy_config_error", [deploy])
    assert supported.status == g.SUPPORTED
    assert supported.text == ("Deploy упал из-за настройки (за 7 минут до срабатывания): "
                              "Значение PAYMENT_PORT=abc не преобразуется в целое число.")
    assert check("runner_failure", [deploy]).status == g.CONTRADICTED, "в описании нет runner"
    runner = event("pipeline", "failed", "Задание не запущено, у runner отсутствует связь с координатором", 8)
    assert check("runner_failure", [runner]).status == g.SUPPORTED
    assert check("ci_config_error", [runner]).status == g.CONTRADICTED
    unfinished = event("pipeline", "failed", "runner failed", 3, finished=False)
    assert check("runner_failure", [unfinished]).status == g.CONTRADICTED
    successful = event("deploy", "success", "ok", 5)
    assert check("pipeline_failure", [successful]).status == g.CONTRADICTED
    # Упавшее событие относится к сбою в пределах часа; отменённое — только пока отмена свежая.
    assert check("runner_failure", [event("pipeline", "failed", "runner failed", 40)]).status == g.SUPPORTED
    assert check("runner_failure", [event("pipeline", "failed", "runner failed", 61)]).status == g.CONTRADICTED
    assert check("pipeline_failure", [event("pipeline", "canceled", "отменена", 10)]).status == g.SUPPORTED
    assert check("pipeline_failure", [event("pipeline", "canceled", "отменена", 16)]).status == g.CONTRADICTED
    long_build = event("pipeline", "failed", "runner failed", 2)
    long_build.created_at = T - timedelta(minutes=40)
    assert check("runner_failure", [long_build]).status == g.SUPPORTED, "свежесть по завершению, не по созданию"
    moment = g.phrase(CAUSES["runner_failure"], [event("pipeline", "failed", "упал runner", 0)], T)
    assert "в момент срабатывания" in moment


@pytest.mark.parametrize(("value", "word"), [(105, "превышает лимит"), (100, "достигает лимита"),
                                             (99, "почти достигает лимита"), (87, "близка к лимиту")])
def test_limit_word_distinguishes_close_reached_exceeded(value, word):
    assert g.limit_word(value) == word


def test_declared_class_must_match_cause():
    raw = json.dumps({"status": "ready", "class": "pipeline", "cause": "memory_pressure", "text": "x", "fact_ids": ["F1"]})
    outcome = evaluate(raw, {"F1"})
    assert outcome.status == STATUS_ERROR and "не соответствует причине" in outcome.explanation
    assert all(cause.hypothesis_class in {"pipeline", "зависимость", "ресурсы", "конфиг"} for cause in CAUSES.values())


def test_metric_rules_match_by_meaning_not_exact_key():
    memory = metric("memory_limit_used_pct", 90)
    memory.metric = "heap_used_pct"
    assert check("memory_pressure", [memory]).status == g.UNSUPPORTED, "нет ключевого слова — не та метрика"
    memory.metric = "pod_memory_usage_pct"
    assert check("memory_pressure", [memory]).status == g.SUPPORTED
    timeouts = metric("db_connection_timeouts_pct", 12)
    assert check("dependency_timeout", [timeouts]).status == g.SUPPORTED


def test_units_and_meaning_are_respected():
    """Порог в процентах не применяется к байтам, секундам и долям 0..1; задержка — только в миллисекундах."""
    cases = [
        (metric("memory_used_bytes", 512 * 1024 * 1024, unit="B"), "memory_pressure"),
        (metric("cpu_throttling_seconds_total", 1234, unit=""), "cpu_pressure"),
        (metric("memory_usage_ratio", 0.9, unit=""), "memory_pressure"),
        (metric("db_response_time_seconds", 2.0, unit=""), "dependency_latency"),
        (metric("db_response_time_ms", 2.0, unit="s"), "dependency_latency"),
    ]
    for draft, cause in cases:
        assert check(cause, [draft]).status == g.UNSUPPORTED, (draft.metric, cause)
        assert g.signs(draft, T) == [], draft.metric
    # Доля по имени (без единицы в источнике) сравнивается с процентным порогом.
    assert check("memory_pressure", [metric("pod_memory_usage_pct", 90, unit="")]).status == g.SUPPORTED
    assert check("memory_pressure", [metric("pod_memory_usage_pct", 60, unit="")]).status == g.CONTRADICTED


def test_dependency_variants():
    down, up = metric("bank_api_up", 0, unit=""), metric("bank_api_up", 1, unit="")
    assert check("dependency_unavailable", [down]).status == g.SUPPORTED
    assert check("dependency_unavailable", [down]).text == ("Доступность bank_api: за последние 15 минут перед срабатыванием"
                                                            " — 0. Был хотя бы один неуспешный замер: зависимый компонент не отвечал.")
    refused = check("dependency_unavailable", [up])
    assert refused.status == g.CONTRADICTED and "компонент был доступен" in refused.contradictions[0]["reason"]
    assert check("dependency_unavailable", [metric("payment_up", 0, unit="")]).status == g.UNSUPPORTED, \
        "собственная доступность сервиса — не зависимость"
    assert check("dependency_unavailable", [metric("db_available", 0, unit="")]).status == g.SUPPORTED

    errors = metric("bank_api_error_pct", 31)
    assert check("dependency_errors", [errors]).status == g.SUPPORTED
    assert check("dependency_errors", [metric("http_5xx_pct", 13)]).status == g.UNSUPPORTED, "рост 5xx — не доказательство"
    assert check("dependency_errors", [metric("payment_api_error_pct", 31)]).status == g.UNSUPPORTED, \
        "ошибки собственного API — не внешняя зависимость"

    fast, slow = metric("bank_api_latency_ms", 1850, unit="мс"), metric("bank_api_latency_ms", 85, "60m", unit="мс")
    grown = check("dependency_latency", [slow, fast])
    assert grown.status == g.SUPPORTED and grown.supports == [fast.key] and grown.unrelated == [slow.key]
    assert grown.text == ("Задержка bank_api выросла: 1850 мс за последние 15 минут перед срабатыванием"
                          " против 85 мс за 60 минут до срабатывания.")
    # Без базы за час, при малом росте и ниже абсолютного порога рост не подтверждён.
    assert "нет значения Задержка Bank API за час" in check("dependency_latency", [fast]).contradictions[0]["reason"]
    flat = [metric("bank_api_latency_ms", 1850, unit="мс"), metric("bank_api_latency_ms", 1500, "60m", unit="мс")]
    low = [metric("bank_api_latency_ms", 300, unit="мс"), metric("bank_api_latency_ms", 100, "60m", unit="мс")]
    assert check("dependency_latency", flat).status == g.CONTRADICTED
    assert check("dependency_latency", low).status == g.CONTRADICTED
    # Рост задержки самого сервиса — следствие, а не внешняя зависимость.
    own = [metric("p95_ms", 2400, unit="мс"), metric("p95_ms", 130, "60m", unit="мс")]
    assert check("dependency_latency", own).status == g.UNSUPPORTED and signs(own)[own[0].key] == []


def test_config_and_resource_variants():
    failures = metric("readiness_probe_failures", 14, estimate=True, unit="")
    calm = metric("readiness_probe_failures", 0, unit="")
    failing = check("readiness_check_failing", [failures])
    assert failing.status == g.SUPPORTED
    assert failing.text == ("За последние 15 минут перед срабатыванием зафиксированы неудачные проверки готовности"
                            " payment — оценка прироста ≈14.")
    assert check("readiness_check_failing", [calm]).status == g.CONTRADICTED
    assert check("readiness_check_failing", [metric("readiness_up", 0, unit="")]).status == g.SUPPORTED, "флаг готовности опущен"
    assert check("readiness_check_failing", [metric("readiness_up", 1, unit="")]).status == g.CONTRADICTED
    assert check("readiness_check_failing", [metric("pod_not_ready", 3, unit="")]).status == g.SUPPORTED, "число неготовых подов"
    assert check("readiness_check_failing", [metric("pod_not_ready", 0, unit="")]).status == g.CONTRADICTED, "неготовых подов нет"

    assert check("file_descriptor_exhaustion", [metric("file_descriptors_used_pct", 100)]).status == g.SUPPORTED
    assert check("file_descriptor_exhaustion", [metric("file_descriptors_used_pct", 38)]).status == g.CONTRADICTED
    assert CAUSES["readiness_check_failing"].hypothesis_class == "конфиг"
    assert CAUSES["file_descriptor_exhaustion"].hypothesis_class == "ресурсы"
    assert CAUSES["artifact_fetch_error"].hypothesis_class == "pipeline"
    assert {c.hypothesis_class for c in CAUSES.values()} == {"pipeline", "зависимость", "ресурсы", "конфиг"}


def test_event_relevance_depends_on_alert():
    """Упавшая сборка не меняет работающий сервис: для сбоя сервиса она не кандидат, для сбоя доставки — предмет алерта."""
    build = event("pipeline", "failed", "задание test: failed, script_failure; лог: 2 of 42 tests failed", 10)
    assert signs([build], "HighHttp5xx")[build.key] == []
    assert signs([build], "DeployFailed")[build.key] == ["pipeline_failure"]
    assert signs([build])[build.key] == ["pipeline_failure"], "без типа алерта ограничение не действует"
    rejected = check("pipeline_failure", [build], "HighHttp5xx")
    assert rejected.status == g.CONTRADICTED and "упавшая сборка не меняет работающий сервис" in rejected.contradictions[0]["reason"]
    assert check("pipeline_failure", [build], "DeployFailed").status == g.SUPPORTED

    deploy_job = event("pipeline", "failed", "pipeline #7 (main): failed; задание deploy-prod: failed, script_failure;"
                                              " лог: Error: UPGRADE FAILED: PAYMENT_PORT=abc", 6)
    assert event_relevant(deploy_job, "HighHttp5xx")
    assert signs([deploy_job], "HighHttp5xx")[deploy_job.key] == ["deploy_config_error"]
    # Событие с конкретной причиной не обосновывает общий сбой: такой кандидат для него не предлагался.
    generic = check("pipeline_failure", [deploy_job], "HighHttp5xx")
    assert generic.status == g.CONTRADICTED
    assert "точнее описывается причиной «Ошибка настройки deploy»" in generic.contradictions[0]["reason"]


def test_specific_event_cause_replaces_generic_candidate():
    cases = [
        (event("pipeline", "failed", "Задание не запущено, у runner отсутствует связь с координатором", 8), "runner_failure"),
        (event("deploy", "failed", "Значение PAYMENT_PORT=abc не преобразуется в целое число", 7), "deploy_config_error"),
        (event("deploy", "failed", "deploy в окружение production-prod: failed; лог: Error: UPGRADE FAILED: template:"
                                   " payment/templates/deployment.yaml:12:7", 9), "deploy_config_error"),
        (event("pipeline", "failed", "ошибка .gitlab-ci.yml: did not find expected key while parsing a block mapping", 12),
         "ci_config_error"),
        (event("pipeline", "failed", "задание build: failed; лог: failed to fetch artifact: 503 Service Unavailable", 6),
         "artifact_fetch_error"),
        (event("pipeline", "failed", "задание test: failed, script_failure; лог: 3 of 42 tests failed", 20), "pipeline_failure"),
        (event("pipeline", "canceled", "отменена", 10), "pipeline_failure"),
    ]
    for draft, expected in cases:
        assert signs([draft], "DeployFailed")[draft.key] == [expected], draft.detail
        assert build_candidates([draft], T, "DeployFailed") == [{"cause": expected, "fact_ids": [draft.key]}]
    assert CAUSE_TEXT.keys() == CAUSES.keys(), "у каждой причины есть строка в промпте"
    assert all(code in SYSTEM_PROMPT for code in CAUSES)


def test_candidates_and_grounding_use_the_same_rules():
    """Что сервер предложил модели как кандидата, то и признает подтверждением; остальное — нет."""
    drafts = [metric("memory_limit_used_pct", 99), metric("memory_limit_used_pct", 97, "60m"),
              metric("oom_kills", 3, estimate=True, unit=""), metric("bank_api_error_pct", 27),
              metric("bank_api_error_pct", 0.3, "60m"), metric("http_5xx_pct", 19), metric("cpu_pct", 40),
              metric("disk_limit_used_pct", 45), metric("bank_api_up", 1, unit=""),
              event("pipeline", "failed", "задание test: failed", 10)]
    found = signs(drafts, "HighHttp5xx")
    for draft in drafts:
        for code in METRIC_CAUSES + EVENT_CAUSES:
            verdict = g._verdict(CAUSES[code], draft, T, siblings(drafts), "HighHttp5xx")[0]
            if code in found[draft.key]:
                assert verdict == g.SUPPORTED, (code, draft.key)
            else:
                assert verdict != g.SUPPORTED, (code, draft.key)
    candidates = build_candidates(drafts, T, "HighHttp5xx")
    assert [c["cause"] for c in candidates] == ["memory_pressure", "memory_oom", "dependency_errors"]
    assert candidate_classes([c["cause"] for c in candidates]) == ["ресурсы", "зависимость"]
    # Кандидаты перечислены от более прямых доказательств: ресурс у лимита раньше превышения порога доли.
    cpu_vs_timeouts = [metric("cpu_pct", 92), metric("bank_api_timeout_pct", 9),
                       event("deploy", "failed", "задание deploy-prod: failed; лог: Error: UPGRADE FAILED: payment.port - Invalid type", 40)]
    ordered = [c["cause"] for c in build_candidates(cpu_vs_timeouts, T, "HighHttp5xx")]
    assert ordered == ["cpu_pressure", "deploy_config_error", "dependency_timeout"]
    # При равной силе конкретная причина раньше общего сбоя.
    both = [event("pipeline", "failed", "pipeline #7 (main): failed; задание deploy-prod: failed; лог: Error: invalid values", 9),
            event("deploy", "failed", "deploy в окружение production-prod: failed (задание deploy-prod: failed, script_failure)", 8)]
    assert [c["cause"] for c in build_candidates(both, T, "DeployFailed")] == ["deploy_config_error", "pipeline_failure"]
    by_key = {d.key: d for d in drafts}
    for candidate in candidates:
        assert g.check(candidate["cause"], candidate["fact_ids"], by_key, T, "HighHttp5xx").status == g.SUPPORTED


def test_human_wording_has_no_t_notation():
    assert window_phrase("15m") == "за последние 15 минут перед срабатыванием"
    assert window_phrase("60m") == "за 60 минут до срабатывания"
    assert [minutes_word(n) for n in (1, 2, 5, 11, 21, 22, 25)] == ["минуту", "минуты", "минут", "минут", "минуту", "минуты", "минут"]
    assert moment_phrase(T - timedelta(minutes=35), T) == "за 35 минут до срабатывания"
    assert moment_phrase(T - timedelta(minutes=1), T) == "за 1 минуту до срабатывания"
    assert moment_phrase(T, T) == "в момент срабатывания"


def write_example(path, data) -> str:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def ids_by_metric(card: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for fact in card["facts"]:
        if fact["source"] == "prometheus":
            out.setdefault(fact["metric"], []).append(fact["id"])
    return out


CARDFILE = {
    "alertname": "HighHttp5xx", "service": "payment",
    "prometheus": {
        "15m": {"http_5xx_pct": 13, "p95_ms": 1250, "bank_api_timeout_pct": 1, "oom_kills": 2.36, "cpu_pct": 30,
                "memory_limit_used_pct": 99, "disk_limit_used_pct": 45},
        "60m": {"http_5xx_pct": 4, "p95_ms": 840, "bank_api_timeout_pct": 0.67, "oom_kills": 4.06, "cpu_pct": 27,
                "memory_limit_used_pct": 99, "disk_limit_used_pct": 45}},
    "gitlab": [],
}


async def test_card_like_33_publishes_only_verified_claims(stand_factory, tmp_path):
    stand = await stand_factory(replay_file=write_example(tmp_path / "card33.json", CARDFILE))
    posted = (await stand.client.post("/webhooks/alertmanager", json=webhook([alert_payload()]))).json()["items"][0]
    # Модель ссылается на память, диск и OOM и пишет про диск — как в карточке 33.
    original = stand.model.handler

    def handler(request):
        if request.url.path == "/api/chat":
            sent = json.loads(request.content)
            facts = json.loads(sent["messages"][1]["content"])["facts"]
            by_metric = {}
            for fact in facts:
                by_metric.setdefault(fact.get("metric"), []).append(fact["id"])
            stand.model.reply = json.dumps({
                "status": "ready", "class": "resources", "cause": "memory_pressure",
                "text": "Исчерпание ресурсов: память и диск превышают лимиты.",
                "fact_ids": by_metric["memory_limit_used_pct"] + by_metric["disk_limit_used_pct"] + by_metric["oom_kills"],
            })
        return original(request)

    net.set_transport_override("model", httpx.MockTransport(handler))

    card = await wait_terminal(stand.client, posted["id"])
    assert card["status"] == STATUS_READY, card
    text = card["hypothesis"]["text"]
    assert "диск" not in text.lower() and "99 %" in text and "2,36" in text
    assert card["hypothesis"]["text_source"] == "facts" and card["hypothesis"]["cause"] == "memory_pressure"
    ids = ids_by_metric(card)
    assert set(card["hypothesis"]["fact_ids"]) == set(ids["memory_limit_used_pct"] + ids["oom_kills"]), "ссылки — только подтверждающие факты"
    grounding = card["grounding"]
    assert grounding["status"] == "supported" and sorted(grounding["unrelated"]) == sorted(ids["disk_limit_used_pct"])
    assert card["model_answer"]["text"] == "Исчерпание ресурсов: память и диск превышают лимиты.", "исходная формулировка сохранена"
    assert card["model_answer"]["class"] == "ресурсы" and card["model_answer"]["cause"] == "memory_pressure"
    page = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert "Текст собран на сервере из фактов" in page and "Проверка обоснования" in page
    assert "Формулировка модели — исходная" in page and "диск превышают лимиты" in page, "исходный текст показан, а не переписан"
    async with stand.ctx.sessions() as session:
        raw = (await session.execute(
            __import__("sqlalchemy").text("select raw_response from analyses where id = :id"), {"id": card["id"]}
        )).scalar_one()
    assert json.loads(raw)["text"] == "Исчерпание ресурсов: память и диск превышают лимиты.", "сырой ответ сохранён дословно"


async def test_contradicted_explanation_is_not_published(stand_factory, tmp_path):
    stand = await stand_factory(replay_file=write_example(tmp_path / "card33.json", CARDFILE))
    item = (await stand.client.post("/webhooks/alertmanager", json=webhook([alert_payload()]))).json()["items"][0]
    original = stand.model.handler

    def handler(request):
        if request.url.path == "/api/chat":
            facts = json.loads(json.loads(request.content)["messages"][1]["content"])["facts"]
            disk = [f["id"] for f in facts if f.get("metric") == "disk_limit_used_pct"]
            stand.model.reply = json.dumps({"status": "ready", "class": "resources", "cause": "disk_pressure",
                                            "text": "Диск payment переполнен.", "fact_ids": disk})
        return original(request)

    net.set_transport_override("model", httpx.MockTransport(handler))
    card = await wait_terminal(stand.client, item["id"])
    assert card["status"] == STATUS_ERROR and card["hypothesis"] is None
    assert "не подтверждается фактами" in card["explanation"] and "Давление на диск" in card["explanation"]
    assert card["grounding"]["status"] == "contradicted" and "45 %" in card["grounding"]["contradictions"][0]["reason"]
    assert card["model_answer"]["class"] == "ресурсы" and card["model_answer"]["text"] == "Диск payment переполнен."
    assert card["facts"], "факты сохранены"
    page = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert "Проверка обоснования" in page and "Диск payment переполнен." in page and "Подтвердить" not in page


async def test_historical_card_without_grounding_renders_as_before(stand_factory):
    stand = await stand_factory()
    _, card = await send_and_wait(stand.client)
    # Карточка, созданная до миграции 0003: у гипотезы нет причины и проверки обоснования.
    async with stand.ctx.sessions() as session, session.begin():
        from sqlalchemy import text
        await session.execute(text("update analyses set grounding = null, model_class = null where id = :id"), {"id": card["id"]})
        await session.execute(text("update hypotheses set cause = null, text_source = null where analysis_id = :id"), {"id": card["id"]})
    old = (await stand.client.get(f"/api/alerts/{card['id']}")).json()
    assert old["grounding"] is None and old["model_answer"] is None and old["hypothesis"]["cause"] is None
    page = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert "Текст собран на сервере" not in page and "Проверка обоснования" not in page and old["hypothesis"]["text"] in page


def test_phrase_period_follows_each_fact_window():
    """Период в фразе берётся из окна факта: час не выдаётся за последние 15 минут; оба окна — в любом порядке."""
    cpu15, cpu60 = metric("cpu_pct", 96), metric("cpu_pct", 93, "60m")
    assert check("cpu_pressure", [cpu15]).text == ("Загрузка CPU payment почти достигает лимита: в среднем 96 %"
                                                   " за последние 15 минут перед срабатыванием.")
    hour_only = check("cpu_pressure", [cpu60]).text
    assert hour_only == ("Загрузка CPU payment близка к лимиту: в среднем 93 % за 60 минут до срабатывания.")
    assert "15 минут" not in hour_only
    both = ("Загрузка CPU payment почти достигает лимита: в среднем 96 % за последние 15 минут перед срабатыванием,"
            " за 60 минут до срабатывания — 93 %.")
    assert check("cpu_pressure", [cpu15, cpu60]).text == both
    assert check("cpu_pressure", [cpu60, cpu15]).text == both
    # Доля: час отдельно и как сравнение с коротким окном.
    assert check("dependency_timeout", [metric("bank_api_timeout_pct", 12, "60m")]).text == (
        "Доля таймаутов вызовов bank_api достигает 12 % за 60 минут до срабатывания.")
    # Доступность — минимум за окно: ноль означает хотя бы один неуспешный замер, а не непрерывный простой.
    down = check("dependency_unavailable", [metric("bank_api_up", 0, "60m", unit="")]).text
    assert down == ("Доступность bank_api: за 60 минут до срабатывания — 0."
                    " Был хотя бы один неуспешный замер: зависимый компонент не отвечал.")
    assert "15 минут" not in down and "непрерывн" not in down


def test_phrase_does_not_merge_different_metrics_into_windows():
    """Разные метрики одной причины описываются отдельно и не склеиваются в сравнение двух окон."""
    failures, flag = metric("readiness_probe_failures", 14, unit=""), metric("readiness_up", 0, "60m", unit="")
    text = check("readiness_check_failing", [flag, failures]).text
    assert text == ("За последние 15 минут перед срабатыванием зафиксированы неудачные проверки готовности payment — 14."
                    " Флаг готовности payment: за 60 минут до срабатывания — 0."
                    " Был хотя бы один неуспешный замер: сервис не был готов принимать запросы.")
    # Память и сопутствующие OOM: каждое — по своим окнам, а не «память за 15 минут против OOM за час».
    mixed = check("memory_pressure", [metric("oom_kills", 3, unit=""), metric("memory_limit_used_pct", 99)]).text
    assert mixed == ("Память payment почти достигает лимита: пик 99 % за последние 15 минут перед срабатыванием."
                     " За последние 15 минут перед срабатыванием зафиксированы завершения payment по OOM — 3.")


def test_memory_pressure_with_only_oom_reference():
    """Ссылка только на OOM: текст только по наблюдениям OOM, процент памяти не додумывается."""
    oom15, oom60 = metric("oom_kills", 2.36, estimate=True, unit=""), metric("oom_kills", 4.06, "60m", estimate=True, unit="")
    result = check("memory_pressure", [oom15])
    assert result.status == g.SUPPORTED and result.supports == [oom15.key]
    assert result.text == "За последние 15 минут перед срабатыванием зафиксированы завершения payment по OOM — оценка прироста ≈2,36."
    assert "%" not in result.text and "Память" not in result.text and "утеч" not in result.text
    both = check("memory_pressure", [oom60, oom15]).text
    assert both == ("За последние 15 минут перед срабатыванием зафиксированы завершения payment по OOM — оценка прироста ≈2,36,"
                    " за 60 минут до срабатывания — оценка прироста ≈4,06.")
