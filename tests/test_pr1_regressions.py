"""Проверки для PR #1 (9592fc2). Поместить в tests/, запускать из корня проекта.
python -m pytest -q tests/test_pr1_regressions.py
Только синтетические данные и штатные фикстуры. Запущенный стенд не нужен.
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.facts import FactDraft
from app.llm.grounding import check
from conftest import alert_payload, send_and_wait
from evaluation import launcher, scoring
from evaluation import run as cli

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc)


def observation(name, value, window, unit):
    return FactDraft(source="prometheus", metric=name, window=window, unit=unit,
                     key="F1", time_label=window, value=value, text="")


def test_only_oom_reference_does_not_crash():
    # Можно вернуть явное отклонение или текст только из наблюдений OOM.
    fact = observation("oom_kills", 3, "15m", "")
    result = check("memory_pressure", ["F1"], {"F1": fact}, NOW, "HighHttp5xx")
    if result.status == "supported":
        assert "OOM" in result.text and "%" not in result.text
    else:
        assert result.status in ("unsupported", "contradicted")


@pytest.mark.parametrize("cause,metric,value,unit", [
    ("cpu_pressure", "cpu_pct", 93, "%"),
    ("dependency_unavailable", "bank_api_up", 0, ""),
])
def test_one_hour_evidence_is_not_presented_as_last_15_minutes(cause, metric, value, unit):
    fact = observation(metric, value, "60m", unit)
    result = check(cause, ["F1"], {"F1": fact}, NOW, "HighHttp5xx")
    if result.status == "supported":
        assert "15 минут" not in result.text, result.text
        assert "60 минут" in result.text or "час" in result.text, result.text


@pytest.mark.parametrize("fault", ["connect", "timeout", "invalid_json"])
async def test_no_candidates_does_not_hide_model_error(stand_factory, tmp_path, fault):
    path = tmp_path / "symptom.json"
    path.write_text(json.dumps({"prometheus": {"15m": {"http_5xx_pct": 12},
                                                 "60m": {"http_5xx_pct": 4}}, "gitlab": []}),
                    encoding="utf-8")
    stand = await stand_factory(replay_file=str(path))
    if fault == "invalid_json":
        stand.model.reply = "bad JSON"
    else:
        stand.model.fail = fault
    _, card = await send_and_wait(stand.client)
    assert card["facts"] and card["hypothesis"] is None
    assert card["status"] == "ERROR", (fault, card["status"], card["explanation"])
    assert not scoring.is_correct({"kind": "refusal"}, {"card": card})


def test_control_missing_row_keeps_denominator():
    # 20 синтетических меток, 19 полученных ответов. Никаких файлов контрольного набора.
    labels = {f"x{i}": {"class": scoring.CLASS_ORDER[i // 5]} for i in range(20)}
    results = [{"scenario_id": key, "analysis_id": i + 1,
                "card": {"status": "READY", "model_answer": label}}
               for i, (key, label) in enumerate(labels.items()) if i < 19]
    metrics = scoring.compute_metrics(results, labels, kind="control")
    assert (metrics["accuracy"], metrics["complete"], metrics["statuses"]["missing"]) == (95.0, False, 1)


def test_cli_cannot_claim_success_without_labels(monkeypatch, tmp_path):
    fake = Mock(run_dir=tmp_path, complete_run=True, restored=True, fatal=None)
    monkeypatch.setattr(launcher, "run_set", lambda **kw: fake)
    rc = cli.main(["run", "--set", str(ROOT / "evaluation/sets/debug.json"),
                   "--only", "dbg-01", "--labels", str(tmp_path / "absent.json")])
    assert rc != 0, "CLI сообщил успех, хотя отчёт не собран"


def test_external_mode_preserves_existing_file_on_early_failure(tmp_path, monkeypatch):
    replay = tmp_path / "existing.json"
    replay.write_text('{"keep": 42}', encoding="utf-8")
    client = Mock()
    client.get.side_effect = lambda path: [] if path == "/api/alerts" else {
        "status": "ok", "sources": {}, "worker": {"running": 0}}
    stand = launcher.ExternalStand(client)
    monkeypatch.setattr(stand, "fingerprint", lambda: {})
    monkeypatch.setattr(launcher, "model_digest", lambda *args: None)
    # Отказ до первой записи данных. Файл заранее принадлежит пользователю.
    monkeypatch.setattr(stand, "apply", Mock(side_effect=launcher.LauncherError("stop")))
    try:
        launcher.run_set(manifest_path=ROOT / "evaluation/sets/debug.json",
                         client=client, stand=stand, replay_path=replay,
                         out_dir=tmp_path / "runs", only=["dbg-01"])
    except (launcher.LauncherError, FileExistsError):
        pass
    assert replay.exists() and replay.read_text(encoding="utf-8") == '{"keep": 42}'


def test_prometheus_down_can_override_compose_url():
    # Проверяет текущий механизм подмены URL в compose_env. Для другого механизма
    # замените на эквивалентную проверку фактического окружения контейнера.
    env = launcher.compose_env({"prometheus": "down"})
    compose = (ROOT / "stand/docker-compose.yml").read_text(encoding="utf-8")
    assert env["PROMETHEUS_URL"] == "http://127.0.0.1:9"
    assert "${PROMETHEUS_URL" in compose, "Compose не использует переданный PROMETHEUS_URL"


async def test_excluded_generic_pipeline_cause_is_not_published(stand_factory, tmp_path):
    path = tmp_path / "deploy.json"
    data = {"prometheus": {}, "gitlab": [
        {"minutes_ago": 3, "kind": "deploy", "status": "failed",
         "detail": "Helm values: invalid type for replicas"}
    ]}
    path.write_text(json.dumps(data), encoding="utf-8")
    stand = await stand_factory(replay_file=str(path))
    stand.model.reply = json.dumps({
        "status": "ready", "cause": "pipeline_failure",
        "fact_ids": ["F1"], "text": "Сбой доставки."
    })
    _, card = await send_and_wait(stand.client, [alert_payload("DeployFailed")])
    prompt = stand.model.payloads()[-1]["messages"][-1]["content"]
    assert [c["cause"] for c in json.loads(prompt)["candidates"]] == ["deploy_config_error"]
    assert card["hypothesis"] is None, card["hypothesis"]
    assert card["status"] == "ERROR"
