"""Настоящие HTTP-сборщики и replay формируют совместимый набор фактов; отказ любого источника виден.

Совместимость: один и тот же инцидент, поданный файлом примера и через имитацию HTTP-ответов Prometheus
и GitLab, даёт одинаковые метрики (ключ, окно, значение), события (вид, статус, завершение), кандидатов
и запрос к модели. Различие одно и оно намеренное: прирост счётчика из PromQL — оценка (estimate), число
из примера считается точным.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app import net
from app.collectors import collect_all
from app.collectors.gitlab import iso
from app.db import parse_iso
from app.llm import grounding as g
from app.facts import build_fact_drafts
from app.llm.prompt import build_candidates, build_messages
from conftest import alert_payload, make_settings, send_and_wait
from test_live_clients import GitLabStub, PrometheusStub, install_gitlab, install_prometheus

T = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
VALUES = {
    ("http_5xx_pct", "15m"): 13.0, ("http_5xx_pct", "60m"): 4.0, ("p95_ms", "15m"): 1250.0, ("p95_ms", "60m"): 490.0,
    ("bank_api_timeout_pct", "15m"): 1.2, ("bank_api_timeout_pct", "60m"): 0.8,
    ("bank_api_error_pct", "15m"): 0.4, ("bank_api_error_pct", "60m"): 0.3,
    ("bank_api_up", "15m"): 1.0, ("bank_api_up", "60m"): 1.0,
    ("bank_api_latency_ms", "15m"): 85.0, ("bank_api_latency_ms", "60m"): 82.0,
    ("oom_kills", "15m"): 3.0, ("oom_kills", "60m"): 3.0,
    ("readiness_probe_failures", "15m"): 0.0, ("readiness_probe_failures", "60m"): 0.0,
    ("cpu_pct", "15m"): 30.0, ("cpu_pct", "60m"): 27.0,
    ("memory_limit_used_pct", "15m"): 99.0, ("memory_limit_used_pct", "60m"): 99.0,
    ("disk_limit_used_pct", "15m"): 45.0, ("disk_limit_used_pct", "60m"): 45.0,
    ("file_descriptors_used_pct", "15m"): 38.0, ("file_descriptors_used_pct", "60m"): 37.0,
}
PIPELINE = {"id": 7, "status": "failed", "ref": "main", "sha": "abc" * 8,
            "created_at": iso(T - timedelta(minutes=40)), "updated_at": iso(T - timedelta(minutes=2)),
            "finished_at": iso(T - timedelta(minutes=2)), "web_url": "http://gitlab.test/p/7", "yaml_errors": None}
JOB = {"id": 70, "name": "deploy-prod", "stage": "deploy", "status": "failed", "failure_reason": "script_failure",
       "created_at": iso(T - timedelta(minutes=39)), "finished_at": iso(T - timedelta(minutes=2))}
ERROR_LINE = "Error: UPGRADE FAILED: execution error at (payment/templates/deployment.yaml:12:7): PAYMENT_PORT=abc"
TRACE = ERROR_LINE + "\nJOB status: failed"
# Как настоящий клиент описывает событие: до двух строк лога с ошибкой через « / », создание раньше завершения.
LIVE_DETAIL = f"pipeline #7 (main): failed; задание deploy-prod: failed, script_failure; лог: {ERROR_LINE} / JOB status: failed"
REPLAY_EVENT = {"minutes_ago": 2, "created_minutes_ago": 40, "kind": "pipeline", "status": "failed", "detail": LIVE_DETAIL}


@pytest.fixture(autouse=True)
def clean_transports():
    yield
    for source in ("prometheus", "gitlab", "model"):
        net.set_transport_override(source, None)


def drafts_of(results, reference=T):
    drafts = build_fact_drafts(results, reference)
    for index, draft in enumerate(drafts, start=1):
        draft.key = f"F{index}"
    return drafts


def pick(drafts, *fields):
    return [{field: getattr(d, field) for field in fields} for d in drafts]


def write_replay(path) -> str:
    path.write_text(json.dumps({
        "alertname": "HighHttp5xx", "service": "payment",
        "prometheus": {window: {key: value for (key, w), value in VALUES.items() if w == window}
                       for window in ("15m", "60m")},
        "gitlab": [REPLAY_EVENT],
    }, ensure_ascii=False), encoding="utf-8")
    return str(path)


async def collect(mode: str, **overrides):
    settings = make_settings(prometheus_mode=mode, gitlab_mode=mode, **overrides)
    return await collect_all(SimpleNamespace(settings=settings), T)


def without_estimate(payload_text: str) -> dict:
    payload = json.loads(payload_text)
    for fact in payload["facts"]:
        fact.pop("estimate", None)
    return payload


async def test_live_and_replay_produce_the_same_facts_candidates_and_request(tmp_path):
    install_prometheus(PrometheusStub(values=dict(VALUES), coverage_seconds=3600.0))
    install_gitlab(GitLabStub(pipelines=[PIPELINE], jobs={7: [JOB]}, traces={70: TRACE}))
    live_results, replay_results = await collect("live"), await collect("replay", replay_file=write_replay(tmp_path / "same.json"))

    live, replay = drafts_of(live_results), drafts_of(replay_results)
    metric_fields = ("source", "metric", "window", "value", "unit", "time_label", "interval_start", "interval_end")
    assert pick(live, *metric_fields) == pick(replay, *metric_fields), "метрики: те же ключи, окна, значения и единицы"
    exact = {d.metric for d in live if d.metric and not d.estimate}
    assert [d.text for d in live if d.metric in exact] == [d.text for d in replay if d.metric in exact]
    event_fields = ("kind", "status", "created_at", "finished_at", "observed_at", "detail")
    assert pick([d for d in live if d.kind], *event_fields) == pick([d for d in replay if d.kind], *event_fields)
    assert [d.key for d in live] == [d.key for d in replay], "нумерация фактов совпадает"
    # Намеренное различие: прирост счётчика из PromQL — оценка, число из примера считается точным.
    estimates = {(d.metric, d.window) for d in live if d.estimate}
    assert estimates == {("oom_kills", w) for w in ("15m", "60m")} | {("readiness_probe_failures", w) for w in ("15m", "60m")}
    assert not any(d.estimate for d in replay)
    assert [d.text for d in live if d.metric == "oom_kills"] != [d.text for d in replay if d.metric == "oom_kills"]

    expected = ["memory_pressure", "memory_oom", "deploy_config_error"]
    assert [c["cause"] for c in build_candidates(live, T, "HighHttp5xx")] == expected
    assert [c["cause"] for c in build_candidates(replay, T, "HighHttp5xx")] == expected
    live_payload = json.loads(build_messages("HighHttp5xx", "payment", T, live_results, live)[1]["content"])
    replay_payload = json.loads(build_messages("HighHttp5xx", "payment", T, replay_results, replay)[1]["content"])
    assert live_payload["candidates"] == replay_payload["candidates"]
    assert without_estimate(json.dumps(live_payload)) == {**replay_payload, "sources": live_payload["sources"]}
    assert "mode" not in json.dumps(live_payload["sources"]), "режим источника модели не передаётся"
    assert [(r.status, r.mode) for r in live_results] == [("ok", "live"), ("ok", "live"), ("off", "off")]
    assert [(r.status, r.mode) for r in replay_results] == [("ok", "replay"), ("ok", "replay"), ("off", "off")]


async def test_prometheus_down_is_visible_and_gitlab_facts_remain(stand_factory, tmp_path):
    """Отказ Prometheus: источник явно недоступен, событие GitLab сохранено, анализ доведён до итога."""
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    example = tmp_path / "runner.json"
    example.write_text(json.dumps({
        "alertname": "DeployFailed", "service": "payment",
        "prometheus": {"15m": {"http_5xx_pct": 0.2, "p95_ms": 135}, "60m": {"http_5xx_pct": 0.2, "p95_ms": 136}},
        "gitlab": [{"minutes_ago": 8, "kind": "pipeline", "status": "failed",
                    "detail": "Задание не запущено, у runner отсутствует связь с координатором"}],
    }, ensure_ascii=False), encoding="utf-8")
    stand = await stand_factory(replay_file=str(example), prometheus_mode="live")
    net.set_transport_override("prometheus", httpx.MockTransport(refuse))
    original = stand.model.handler

    def handler(request):
        if request.url.path == "/api/chat":  # модель выбирает единственный кандидат — событие GitLab
            events = [f["id"] for f in json.loads(json.loads(request.content)["messages"][1]["content"])["facts"]
                      if f["source"] == "gitlab"]
            stand.model.reply = json.dumps({"status": "ready", "cause": "runner_failure", "text": "Отказ runner.",
                                            "fact_ids": events})
        return original(request)

    net.set_transport_override("model", httpx.MockTransport(handler))
    _, card = await send_and_wait(stand.client, [alert_payload(alertname="DeployFailed")])

    sources = {source["source"]: source for source in card["sources"]}
    assert sources["prometheus"]["status"] == "error" and "нет соединения" in sources["prometheus"]["reason"]
    assert sources["prometheus"]["mode"] == "live" and sources["gitlab"]["status"] == "ok"
    assert {fact["source"] for fact in card["facts"]} == {"gitlab"}, "событие GitLab сохранено"
    assert any("Prometheus недоступен" in item for item in card["limitations"])
    assert card["status"] == "READY" and card["hypothesis"]["class"] == "pipeline"
    assert set(card["hypothesis"]["fact_ids"]) <= {f["id"] for f in card["facts"]}
    sent = json.loads(stand.model.payloads()[0]["messages"][1]["content"])
    assert sent["sources"]["prometheus"]["status"] == "error"
    assert [c["cause"] for c in sent["candidates"]] == ["runner_failure"], "кандидат — событие GitLab"


async def test_failed_build_is_not_published_as_cause_of_service_outage(stand_factory, tmp_path):
    """Упавшая сборка без deploy не кандидат для сбоя сервиса; ссылка модели на неё не публикуется."""
    example = tmp_path / "build.json"
    example.write_text(json.dumps({
        "alertname": "HighHttp5xx", "service": "payment",
        "prometheus": {"15m": {"http_5xx_pct": 9, "p95_ms": 700}, "60m": {"http_5xx_pct": 2, "p95_ms": 300}},
        "gitlab": [{"minutes_ago": 10, "kind": "pipeline", "status": "failed",
                    "detail": "задание test: failed, script_failure; лог: 2 of 42 tests failed"}],
    }, ensure_ascii=False), encoding="utf-8")
    stand = await stand_factory(replay_file=str(example))
    original = stand.model.handler

    def handler(request):
        if request.url.path == "/api/chat":
            events = [f["id"] for f in json.loads(json.loads(request.content)["messages"][1]["content"])["facts"]
                      if f["source"] == "gitlab"]
            stand.model.reply = json.dumps({"status": "ready", "cause": "pipeline_failure", "text": "Сборка упала.",
                                            "fact_ids": events})
        return original(request)

    net.set_transport_override("model", httpx.MockTransport(handler))
    _, card = await send_and_wait(stand.client)

    # Кандидатов нет вовсе, поэтому ссылка модели на сборку не публикуется и класс не присваивается:
    # итог — недостаток данных (R-07). Прямая ссылка на событие при проверке обоснования противоречит причине.
    assert card["status"] == "INSUFFICIENT" and card["hypothesis"] is None and card["model_answer"] is None
    assert card["facts"], "факты сохранены"
    build_fact = next(f for f in card["facts"] if f["source"] == "gitlab")
    from app.facts import FactDraft
    draft = FactDraft(source="gitlab", time_label=build_fact["period"], text=build_fact["text"], key=build_fact["id"],
                      kind=build_fact["event"]["kind"], status=build_fact["event"]["status"], detail=build_fact["event"]["detail"],
                      finished_at=parse_iso(build_fact["event"]["finished_at"]))
    rejected = g.check("pipeline_failure", [draft.key], {draft.key: draft}, parse_iso(card["reference_at"]), "HighHttp5xx")
    assert rejected.status == g.CONTRADICTED
    assert "упавшая сборка не меняет работающий сервис" in rejected.contradictions[0]["reason"]
