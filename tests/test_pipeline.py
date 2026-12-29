"""FR-05…FR-07, R-07, NFR-02, NFR-05: три исхода анализа, сбой модели, интервалы, сбой источника, перезапуск."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select, update

from app import net
from app.db import iso, parse_iso
from app.models import Analysis, Fact
from conftest import alert_payload, send_and_wait, wait_terminal, webhook

TERMINAL = {"READY", "INSUFFICIENT", "ERROR"}


def write_example(path, data) -> str:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def event(minutes_ago: int, kind="pipeline", status="failed", detail="детали") -> dict:
    return {"minutes_ago": minutes_ago, "kind": kind, "status": status, "detail": detail}


async def test_ready_card_has_numbered_facts_bound_to_t_and_source_states(stand):
    starts_at = datetime.now(timezone.utc) - timedelta(minutes=3)
    _, card = await send_and_wait(stand.client, [alert_payload(starts_at=starts_at)])

    assert card["status"] == "READY"
    keys = [fact["id"] for fact in card["facts"]]
    assert keys == [f"F{i + 1}" for i in range(len(keys))] and len(keys) > 5
    assert card["reference_at"] == iso(starts_at), "окна привязаны к startsAt, а не ко времени опроса"
    for fact in card["facts"]:
        assert fact["source"] in {"prometheus", "gitlab"}
        assert fact["period"] and (fact["value"] is not None or fact["text"])
    windows = {(fact["interval"]["from"], fact["interval"]["to"]) for fact in card["facts"] if fact["source"] == "prometheus"}
    assert iso(parse_iso(card["reference_at"])) in {to for _, to in windows}
    assert any(parse_iso(to) - parse_iso(from_) == timedelta(minutes=15) for from_, to in windows)
    assert any(parse_iso(to) - parse_iso(from_) == timedelta(minutes=60) for from_, to in windows)

    sources = {source["source"]: source for source in card["sources"]}
    assert sources["prometheus"]["status"] == "ok" and sources["prometheus"]["mode"] == "replay"
    assert sources["gitlab"]["status"] == "ok"
    assert sources["loki"] == {"source": "loki", "title": "Loki", "status": "off", "mode": "off", "reason": "Не подключён", "notes": []}
    assert any("Loki" in item for item in card["limitations"])
    received, published = parse_iso(card["received_at"]), parse_iso(card["published_at"])
    assert card["elapsed_ms"] == round((published - received).total_seconds() * 1000)


async def test_model_insufficient_shows_gap_and_next_step_without_hypothesis(stand):
    stand.model.reply = json.dumps(
        {"status": "insufficient", "missing": "Нет данных о состоянии вызываемого сервиса.",
         "next_step": "Проверить ошибки вызовов зависимости за последние 15 минут."}
    )
    _, card = await send_and_wait(stand.client)

    assert card["status"] == "INSUFFICIENT"
    assert card["hypothesis"] is None and card["explanation"] and card["facts"]
    assert "вызываемого" in card["missing"] and "зависимости" in card["next_step"]
    response = await stand.client.post(f"/api/alerts/{card['id']}/decision", json={"decision": "confirmed"})
    assert response.status_code == 409
    page = await stand.client.get(f"/alerts/{card['id']}")
    assert "Что проверить дальше" in page.text and "Недостаточно данных" in page.text
    assert "Подтвердить" not in page.text


async def test_no_facts_at_all_finishes_insufficient_without_model(stand_factory, tmp_path):
    empty = write_example(tmp_path / "empty.json", {"prometheus": {"15m": {}, "60m": {}}, "gitlab": []})
    stand = await stand_factory(replay_file=empty)
    _, card = await send_and_wait(stand.client)

    assert card["status"] == "INSUFFICIENT"
    assert card["hypothesis"] is None and card["facts"] == []
    assert "Не собрано ни одного факта" in card["explanation"] and card["next_step"]
    assert stand.model.chat_requests() == []


@pytest.mark.parametrize(
    ("failure", "reply", "fragment"),
    [
        ("connect", None, "нет соединения"),
        ("timeout", None, "тайм-аут"),
        ("http500", None, "HTTP 500"),
        (None, "это не JSON", "JSON"),
        (None, "[1, 2, 3]", "объект"),
        (None, json.dumps({"status": "ready", "cause": "сеть", "text": "x", "fact_ids": ["F1"]}), "неизвестная причина"),
        (None, json.dumps({"status": "ready", "class": "pipeline", "cause": "memory_pressure", "text": "x", "fact_ids": ["F1"]}), "не соответствует"),
        (None, json.dumps({"status": "ready", "cause": "deploy_config_error", "text": "   ", "fact_ids": ["F1"]}), "пустое объяснение"),
        (None, json.dumps({"status": "ready", "cause": "deploy_config_error", "text": "x", "fact_ids": []}), "fact_ids"),
        (None, json.dumps({"status": "ready", "cause": "deploy_config_error", "text": "x", "fact_ids": ["F99"]}), "F99"),
        (None, json.dumps({"status": "maybe", "text": "x"}), "статус"),
        (None, json.dumps({"status": "insufficient", "missing": "", "next_step": "x"}), "insufficient"),
    ],
)
async def test_model_failure_keeps_facts_and_ends_with_error(stand, failure, reply, fragment):
    if failure:
        stand.model.fail = failure
    if reply is not None:
        stand.model.reply = reply
    _, card = await send_and_wait(stand.client)

    assert card["status"] == "ERROR", card
    assert card["hypothesis"] is None and fragment in card["explanation"], card["explanation"]
    assert card["facts"], "факты сохранены при любом исходе"
    assert {source["source"]: source["status"] for source in card["sources"]}["prometheus"] == "ok"
    assert len(stand.model.chat_requests()) == 1, "неверный ответ не исправляется повторным запросом"

    async with stand.ctx.sessions() as session:
        raw = (await session.execute(select(Analysis.raw_response).where(Analysis.id == card["id"]))).scalar_one()
        facts = (await session.execute(select(Fact).where(Fact.analysis_id == card["id"]))).scalars().all()
    assert len(facts) == len(card["facts"])
    assert raw == reply, "неверный ответ хранится отдельно"
    assert "raw_response" not in json.dumps(card)
    page = await stand.client.get(f"/alerts/{card['id']}")
    assert "Ошибка анализа" in page.text
    assert not reply or reply[:20] not in page.text, "сырой ответ не показывается на странице"


async def test_intervals_keep_five_latest_events_and_cut_old_and_future(stand_factory, tmp_path):
    example = write_example(
        tmp_path / "events.json",
        {
            "prometheus": {"15m": {"http_5xx_pct": 9}, "60m": {"http_5xx_pct": 3}},
            "gitlab": [event(minutes) for minutes in (50, 45, 40, 30, 20, 10, 5)] + [event(90), event(-5)],
        },
    )
    stand = await stand_factory(replay_file=example)
    _, card = await send_and_wait(stand.client)

    gitlab = [fact for fact in card["facts"] if fact["source"] == "gitlab"]
    assert [fact["period"] for fact in gitlab] == ["T−5м", "T−10м", "T−20м", "T−30м", "T−40м"]
    assert all(timedelta(0) <= parse_iso(card["reference_at"]) - parse_iso(fact["observed_at"]) <= timedelta(hours=1) for fact in gitlab)


async def test_gitlab_down_is_visible_and_prometheus_facts_remain(stand_factory):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    stand = await stand_factory(gitlab_mode="live")
    net.set_transport_override("gitlab", httpx.MockTransport(refuse))
    _, card = await send_and_wait(stand.client)

    sources = {source["source"]: source for source in card["sources"]}
    assert sources["gitlab"]["status"] == "error" and "нет соединения" in sources["gitlab"]["reason"]
    assert sources["gitlab"]["mode"] == "live"
    assert sources["prometheus"]["status"] == "ok"
    assert {fact["source"] for fact in card["facts"]} == {"prometheus"}
    assert any("GitLab недоступен" in item for item in card["limitations"])
    assert card["status"] == "READY", "сбой одного источника не превращает анализ в ошибку"


async def test_empty_successful_gitlab_is_available_not_failed(stand_factory):
    stand = await stand_factory(gitlab_mode="live")
    net.set_transport_override("gitlab", httpx.MockTransport(lambda request: httpx.Response(200, json=[])))
    _, card = await send_and_wait(stand.client)

    gitlab = {source["source"]: source for source in card["sources"]}["gitlab"]
    assert gitlab["status"] == "ok" and gitlab["reason"] is None
    assert not [fact for fact in card["facts"] if fact["source"] == "gitlab"]


async def test_all_sources_down_finishes_insufficient_without_model(stand_factory):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    stand = await stand_factory(prometheus_mode="live", gitlab_mode="live")
    net.set_transport_override("prometheus", httpx.MockTransport(refuse))
    net.set_transport_override("gitlab", httpx.MockTransport(refuse))
    _, card = await send_and_wait(stand.client)

    assert card["status"] == "INSUFFICIENT" and card["facts"] == []
    assert card["hypothesis"] is None and stand.model.chat_requests() == []
    assert any("Prometheus недоступен" in item for item in card["limitations"])
    assert any("GitLab недоступен" in item for item in card["limitations"])


async def test_source_text_is_escaped_on_the_page(stand_factory, tmp_path):
    example = write_example(
        tmp_path / "xss.json",
        {"prometheus": {"15m": {"http_5xx_pct": 1}, "60m": {}}, "gitlab": [event(3, detail="<script>alert(1)</script>")]},
    )
    stand = await stand_factory(replay_file=example)
    _, card = await send_and_wait(stand.client)

    page = await stand.client.get(f"/alerts/{card['id']}")
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text


async def test_interrupted_process_is_settled_after_restart(stand_factory):
    first = await stand_factory(worker_enabled=False, prometheus_mode="off", gitlab_mode="off")
    one = (await first.client.post("/webhooks/alertmanager", json=webhook([alert_payload(fingerprint="1" * 16)]))).json()["items"][0]["id"]
    two = (await first.client.post("/webhooks/alertmanager", json=webhook([alert_payload(fingerprint="2" * 16)]))).json()["items"][0]["id"]
    async with first.ctx.sessions() as session, session.begin():
        session.add(Fact(analysis_id=one, key="F1", source="prometheus", time_label="[T−15м, T]", text="Доля 5xx 13%", value=13, unit="%"))
        await session.execute(
            update(Analysis).where(Analysis.id.in_([one, two])).values(status="GENERATING")
        )
        (await session.execute(update(Analysis).where(Analysis.id == two).values(status="COLLECTING"))).rowcount

    second = await stand_factory(keep_db=True)

    interrupted = (await second.client.get(f"/api/alerts/{one}")).json()
    assert interrupted["status"] == "ERROR" and "прерван перезапуском" in interrupted["explanation"]
    assert [fact["id"] for fact in interrupted["facts"]] == ["F1"], "сохранённые факты остаются видны"
    assert interrupted["hypothesis"] is None
    requeued = (await second.client.get(f"/api/alerts/{two}")).json()
    if requeued["status"] not in TERMINAL:
        requeued = await wait_terminal(second.client, two)
    assert requeued["status"] == "READY", "недособранный анализ доделан после перезапуска"


async def test_card_is_readable_by_the_same_url_after_restart(stand_factory):
    first = await stand_factory()
    _, card = await send_and_wait(first.client)
    second = await stand_factory(keep_db=True)

    again = (await second.client.get(f"/api/alerts/{card['id']}")).json()
    assert again == {**card, "elapsed_ms": again["elapsed_ms"]}
    assert (await second.client.get(f"/alerts/{card['id']}")).status_code == 200
    assert (await second.client.get("/")).status_code == 200 and f"/alerts/{card['id']}" in (await second.client.get("/")).text


ONLY_5XX = {
    "prometheus": {"15m": {"http_5xx_pct": 13, "p95_ms": 1250}, "60m": {"http_5xx_pct": 4, "p95_ms": 490}}, "gitlab": [],
}


async def _raw(stand, analysis_id: int) -> str:
    async with stand.ctx.sessions() as session:
        return (await session.execute(select(Analysis.raw_response).where(Analysis.id == analysis_id))).scalar_one()


async def test_off_list_cause_is_rejected_and_kept_for_audit(stand_factory, tmp_path):
    """Модель назвала причину вне списка кандидатов: ответ отклонён с названной причиной, исходный ответ сохранён.

    FR-05, R-07: без подтверждающих фактов гипотеза не публикуется. Выбор модели не заменяется «правильным»:
    класс и причина модели сохраняются для оценки точности.
    """
    stand = await stand_factory(replay_file=write_example(tmp_path / "only5xx.json", ONLY_5XX))
    stand.model.reply = json.dumps({"status": "ready", "cause": "dependency_unavailable", "text": "Компонент недоступен.",
                                    "fact_ids": ["F3"]})
    _, card = await send_and_wait(stand.client)

    assert card["status"] == "ERROR", card
    assert card["hypothesis"] is None and card["facts"]
    assert card["model_answer"]["class"] == "зависимость" and card["model_answer"]["cause"] == "dependency_unavailable"
    assert card["grounding"]["status"] == "unsupported" and card["grounding"]["supports"] == []
    reason = card["grounding"]["reason"]
    assert reason and "не было в списке возможных причин" in reason and "Недоступность внешнего компонента" in reason
    assert card["explanation"] == "Ответ модели не прошёл проверку: " + reason
    assert len(stand.model.chat_requests()) == 1, "повторного обращения к модели нет"
    assert "dependency_unavailable" in await _raw(stand, card["id"]), "исходный ответ модели сохранён дословно"
    page = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert "Ошибка анализа" in page and "не было в списке возможных причин" in page and "Подтвердить" not in page


async def test_without_candidates_model_errors_stay_errors(stand_factory, tmp_path):
    """Кандидатов нет: отказ модели даёт INSUFFICIENT с её формулировками; невалидный ответ и сбой вызова — ERROR (FR-05).

    Технический сбой не выдаётся за «недостаточно данных», и карточка не приписывает модели предложенный вариант,
    когда ответа не было.
    """
    stand = await stand_factory(replay_file=write_example(tmp_path / "only5xx.json", ONLY_5XX))
    cases = (
        (json.dumps({"status": "ready", "cause": "resource_exhaustion", "text": "Ресурсы.", "fact_ids": ["F1"]}),
         "ERROR", "неизвестная причина"),
        ("это не JSON", "ERROR", "не является JSON"),
        (json.dumps({"status": "insufficient", "missing": "Нет данных о ресурсах.", "next_step": "Проверить память."}),
         "INSUFFICIENT", "модель отказалась назвать причину"),
        ("fail:connect", "ERROR", "Модель не дала ответ: сервер модели недоступен"),
        ("fail:timeout", "ERROR", "Модель не дала ответ: тайм-аут"),
    )
    for reply, status, fragment in cases:
        stand.model.fail = reply[5:] if reply.startswith("fail:") else None
        stand.model.reply = json.dumps({"status": "ready", "cause": "cpu_pressure", "text": "x", "fact_ids": ["F1"]})
        if not reply.startswith("fail:"):
            stand.model.reply = reply
        _, card = await send_and_wait(stand.client)
        assert card["status"] == status, (reply, card["status"], card["explanation"])
        assert card["hypothesis"] is None and card["facts"], "факты сохранены при любом итоге"
        assert fragment in card["explanation"], (reply, card["explanation"])
        if status == "INSUFFICIENT":
            assert card["missing"] == "Нет данных о ресурсах." and card["next_step"] == "Проверить память."
            assert card["model_answer"] is None
        else:
            assert "предложила" not in card["explanation"], "карточка не приписывает модели предложенный вариант"
    assert len(stand.model.chat_requests()) == len(cases), "по одному обращению к модели на анализ"


HELM_DEPLOY = {"minutes_ago": 3, "kind": "deploy", "status": "failed", "detail": "Helm values: invalid type for replicas"}
FAILED_TESTS = {"minutes_ago": 20, "kind": "pipeline", "status": "failed",
                "detail": "задание test: failed, script_failure; лог: 2 of 42 tests failed"}


async def test_generic_pipeline_cause_is_valid_only_for_event_without_specific_cause(stand_factory, tmp_path):
    """Несколько событий: общий сбой допустим лишь для того, у которого нет конкретной причины."""
    stand = await stand_factory(replay_file=write_example(
        tmp_path / "two.json", {"prometheus": {}, "gitlab": [HELM_DEPLOY, FAILED_TESTS]}))
    original = stand.model.handler

    def responder(cause: str, cited: str):
        def handler(request):
            if request.url.path == "/api/chat":
                prompt = json.loads(json.loads(request.content)["messages"][1]["content"])
                helm = next(f["id"] for f in prompt["facts"] if f.get("detail") == HELM_DEPLOY["detail"])
                tests = next(f["id"] for f in prompt["facts"] if f.get("detail") == FAILED_TESTS["detail"])
                ids = {"helm": [helm], "tests": [tests], "both": [helm, tests]}[cited]
                stand.model.reply = json.dumps({"status": "ready", "cause": cause, "text": "Сбой доставки.", "fact_ids": ids})
            return original(request)
        return handler

    for cause, cited, status, fragment in (
        ("pipeline_failure", "tests", "READY", "Упавший pipeline"),
        ("pipeline_failure", "helm", "ERROR", "точнее описывается причиной «Ошибка настройки deploy»"),
        ("pipeline_failure", "both", "ERROR", "точнее описывается причиной «Ошибка настройки deploy»"),
        ("deploy_config_error", "tests", "ERROR", "нет признака этой причины"),
        ("deploy_config_error", "helm", "READY", "Deploy упал из-за настройки"),
    ):
        net.set_transport_override("model", httpx.MockTransport(responder(cause, cited)))
        _, card = await send_and_wait(
            stand.client, [alert_payload(alertname="DeployFailed", fingerprint=f"fp{cited}{cause}"[:16].ljust(16, "0"))])
        prompt = json.loads(stand.model.payloads()[-1]["messages"][-1]["content"])
        assert [c["cause"] for c in prompt["candidates"]] == ["deploy_config_error", "pipeline_failure"]
        assert card["status"] == status, (cause, cited, card["status"], card["explanation"])
        assert fragment in (card["hypothesis"]["text"] if status == "READY" else card["explanation"])
        assert card["model_answer"]["cause"] == cause, "выбор модели сохранён как есть, а не заменён правильным"
