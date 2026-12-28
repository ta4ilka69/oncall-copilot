"""Генератор стенда: счётчик OOM растёт дискретными событиями, а не непрерывно.

Дополнительно: новые ряды генератора (ошибки/доступность/задержка банка, отказы
readiness-пробы, файловые дескрипторы) и имитация GitLab API для сценариев
ci_yaml, env, artifact.
"""
from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "generator", Path(__file__).resolve().parents[1] / "stand" / "generator" / "generator.py"
)
generator = importlib.util.module_from_spec(_SPEC)
sys.modules["generator"] = generator
_SPEC.loader.exec_module(generator)

MOCK_PATH = Path(__file__).resolve().parents[1] / "stand" / "gitlab-mock" / "mock.py"

ONSET = 1_000_000.0
OOM = {"events_s": (120.0, 150.0, 180.0), "every_s": 600.0}
READINESS = {"events_s": (30.0, 90.0), "every_s": 60.0}

NEW_SCENARIOS = ("bank_down", "bank_errors", "bank_slow", "readiness", "fds")
NEW_SERIES = (
    'payment_bank_api_requests_total{status="error"}',
    "payment_bank_api_up",
    "payment_bank_api_latency_ms",
    "payment_readiness_probe_failures_total",
    "payment_file_descriptors_used",
    "payment_file_descriptors_limit",
)


def oom(dt):
    return generator.oom_total(ONSET + dt, ONSET, OOM)


def readiness(dt):
    return generator.events_total(ONSET + dt, ONSET, READINESS)


def _value(params, t, series):
    """Числовое значение ряда из samples(); ряд обязан отдаться ровно один раз."""
    found = [float(line.partition(" ")[2]) for line in generator.samples(params, ONSET, t, None)
             if line.partition(" ")[0] == series]
    assert len(found) == 1, f"ряд {series} отдан {len(found)} раз"
    return found[0]


def _load_mock(monkeypatch, module_name, scenario):
    """mock.py читает SCENARIO из окружения при импорте: задаём её до загрузки модуля."""
    monkeypatch.setenv("SCENARIO", scenario)
    spec = importlib.util.spec_from_file_location(module_name, MOCK_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def test_oom_counter_steps_at_discrete_moments():
    assert [oom(dt) for dt in (0, 60, 119.9)] == [0.0, 0.0, 0.0]
    assert [oom(dt) for dt in (120.0, 149.9, 150.0, 180.0, 400.0)] == [1.0, 1.0, 2.0, 3.0, 3.0], "между событиями счётчик не растёт"
    assert oom(779.9) == 3.0 and oom(780.0) == 4.0 and oom(1380.0) == 5.0, "далее — по одному событию раз в every_s"
    assert {oom(dt) for dt in range(0, 2000, 7)} <= {0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0}, "только целые события"
    assert generator.oom_total(999_999.0, 1_000_000.0, OOM) == 0.0 and generator.oom_total(1_000_010.0, 1_000_000.0, None) == 0.0


def test_memory_scenario_uses_discrete_oom():
    memory = generator.SCENARIOS["memory"]
    assert "events_s" in memory["oom"] and "ramp_to" not in memory["oom"]


def test_new_series_emitted_once_for_every_scenario():
    for name in ("baseline",) + NEW_SCENARIOS:
        params = generator.SCENARIOS[name]
        emitted = [line.partition(" ")[0] for line in generator.samples(params, ONSET, ONSET + 600.0, None)]
        for series in NEW_SERIES:
            assert emitted.count(series) == 1, f"{name}: ряд {series} отдан {emitted.count(series)} раз"


def test_bank_down_up_gauge_steps_to_zero():
    params = generator.SCENARIOS["bank_down"]
    assert _value(params, ONSET - 60.0, "payment_bank_api_up") == 1.0
    assert _value(params, ONSET + 60.0, "payment_bank_api_up") == 0.0, "после начала аварии зависимость не отвечает"


def test_bank_errors_counter_split_integrates_to_all_calls():
    params = generator.SCENARIOS["bank_errors"]
    for dt in (0.0, 100.0, 150.0, 300.0, 900.0, 1800.0):
        t = ONSET + dt
        parts = {}
        for line in generator.samples(params, ONSET, t, None):
            metric, _, raw = line.partition(" ")
            if metric.startswith("payment_bank_api_requests_total{status="):
                parts[metric.split('"')[1]] = float(raw)
        assert set(parts) == {"timeout", "error", "ok"}
        total = generator.BANK_RPS * (t - generator.EPOCH)
        assert sum(parts.values()) == pytest.approx(total), f"dt={dt}: {sum(parts.values())} != {total}"


def test_readiness_counter_steps_at_discrete_moments():
    assert generator.SCENARIOS["readiness"]["readiness_failures"] == READINESS
    assert [readiness(dt) for dt in (0, 29.9)] == [0.0, 0.0]
    assert [readiness(dt) for dt in (30.0, 60.0, 89.9, 90.0)] == [1.0, 1.0, 1.0, 2.0], "между событиями счётчик не растёт"
    assert readiness(149.9) == 2.0 and readiness(150.0) == 3.0, "далее — по одному событию раз в every_s"
    assert readiness(209.9) == 3.0 and readiness(210.0) == 4.0
    assert generator.events_total(ONSET - 1.0, ONSET, READINESS) == 0.0
    assert generator.events_total(ONSET + 10.0, ONSET, None) == 0.0


def test_fds_ratio_matches_ramped_percentage():
    params = generator.SCENARIOS["fds"]
    for dt, pct in ((450.0, 65.0), (900.0, 100.0)):  # 30 -> 100% за 900 с
        used = _value(params, ONSET + dt, "payment_file_descriptors_used")
        limit = _value(params, ONSET + dt, "payment_file_descriptors_limit")
        assert limit == generator.FD_LIMIT == 65536
        assert used / limit * 100.0 == pytest.approx(pct), f"dt={dt}: занято {used / limit * 100.0}% лимита"


def test_mock_ci_yaml(monkeypatch):
    mock = _load_mock(monkeypatch, "mock_ci_yaml", "ci_yaml")
    now = time.time()
    pipelines, deployments, jobs, traces = mock.build_state(now)
    failed, ok = pipelines[0], pipelines[1]
    assert (failed["id"], failed["status"]) == (mock.PIPELINE_CI_ID, "failed")
    assert failed["duration"] == 5.0
    assert failed["yaml_errors"] == "did not find expected key while parsing a block mapping at line 12"
    assert abs(mock.parse_iso(failed["updated_at"]) - (now - 600.0)) < 5.0, "пайплайн завершён 10 минут назад"
    assert jobs.get(mock.PIPELINE_CI_ID) == [], "у пайплайна со сломанным YAML заданий нет: пустой список, как у настоящего GitLab"
    assert (ok["id"], ok["status"]) == (mock.PIPELINE_OK_ID, "success")
    assert abs(mock.parse_iso(ok["updated_at"]) - (now - 55 * 60.0)) < 5.0
    assert deployments == []


def test_mock_env(monkeypatch):
    mock = _load_mock(monkeypatch, "mock_env", "env")
    now = time.time()
    pipelines, deployments, jobs, traces = mock.build_state(now)
    failed = pipelines[0]
    assert (failed["id"], failed["status"]) == (mock.PIPELINE_ENV_ID, "failed")
    assert abs(mock.parse_iso(failed["updated_at"]) - (now - 540.0)) < 5.0, "пайплайн завершён 9 минут назад"
    by_name = {job["name"]: job for job in jobs[mock.PIPELINE_ENV_ID]}
    assert by_name["build"]["status"] == "success" and by_name["test"]["status"] == "success"
    deploy = by_name["deploy-prod"]
    assert (deploy["status"], deploy["failure_reason"]) == ("failed", "script_failure")
    assert deploy["id"] == mock.JOB_ENV_DEPLOY_ID
    trace = traces[deploy["id"]]
    assert "$ helm upgrade payment ./chart\n" in trace
    assert "Error: UPGRADE FAILED: execution error at (payment/templates/deployment.yaml:12:7): PAYMENT_PORT=abc" in trace
    assert 'Error: Invalid value: "abc": cannot convert to integer, environment variable PAYMENT_PORT must be a number' in trace
    assert trace.endswith("JOB status: failed")
    assert deployments and deployments[0]["status"] == "failed"
    assert deployments[0]["deployable"]["status"] == "failed"


def test_mock_artifact(monkeypatch):
    mock = _load_mock(monkeypatch, "mock_artifact", "artifact")
    now = time.time()
    pipelines, deployments, jobs, traces = mock.build_state(now)
    failed = pipelines[0]
    assert (failed["id"], failed["status"]) == (mock.PIPELINE_ARTIFACT_ID, "failed")
    assert abs(mock.parse_iso(failed["updated_at"]) - (now - 720.0)) < 5.0, "пайплайн завершён 12 минут назад"
    build = jobs[mock.PIPELINE_ARTIFACT_ID][0]
    assert (build["name"], build["status"]) == ("build", "failed")
    assert build["failure_reason"] == "script_failure"
    assert build["id"] == mock.JOB_ARTIFACT_BUILD_ID
    trace = traces[build["id"]]
    assert "$ make build\nDownloading artifacts from the previous stage..." in trace
    assert "ERROR: Job failed: failed to fetch artifact: 503 Service Unavailable from artifacts server" in trace
    assert trace.endswith("JOB status: failed")
