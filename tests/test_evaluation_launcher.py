"""Прогон мини-набора через приложение в процессе: доставка, дедупликация, устойчивость к ошибкам.

Приложение поднимается фикстурой running_app (имитация модели, SQLite), docker не нужен.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from evaluation import launcher, report

SECRET_NOTE = "секретная-эталонная-заметка-не-для-модели"

MEMORY_INPUT = {
    "alertname": "HighHttp5xx",
    "service": "payment",
    "prometheus": {
        "15m": {"http_5xx_pct": 13, "p95_ms": 1250, "memory_limit_used_pct": 99, "oom_kills": 3},
        "60m": {"http_5xx_pct": 4, "p95_ms": 490, "memory_limit_used_pct": 99, "oom_kills": 3},
    },
    "gitlab": [],
}
PIPELINE_INPUT = {
    "alertname": "DeployFailed",
    "service": "payment",
    "prometheus": {"15m": {"http_5xx_pct": 0.2, "p95_ms": 135}, "60m": {"http_5xx_pct": 0.2, "p95_ms": 136}},
    "gitlab": [{"minutes_ago": 8, "kind": "pipeline", "status": "failed", "detail": "упал раннер, задание не выполнено"}],
}
EMPTY_INPUT = {"alertname": "HighHttp5xx", "service": "payment", "prometheus": {}, "gitlab": []}


class BridgeClient:
    """Синхронный адаптер поверх AsyncClient тестов: вызовы уходят в цикл событий основного потока."""

    base_url = "http://test"

    def __init__(self, inner, loop: asyncio.AbstractEventLoop) -> None:
        self.inner = inner
        self.loop = loop

    def _call(self, coroutine, timeout: float = 60.0):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout=timeout)

    def get(self, path: str) -> dict:
        async def call():
            response = await self.inner.get(path)
            if response.status_code != 200:
                raise launcher.ClientError(f"GET {path}: HTTP {response.status_code}")
            return response.json()

        return self._call(call())

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        async def call():
            response = await self.inner.post(path, json=body)
            try:
                data = response.json()
            except ValueError:
                data = {}
            return response.status_code, data

        return self._call(call())


def write_input(tmp_path: Path, scenario_id: str) -> str:
    """Файл исходных данных сценария (только формат replay) и путь к нему от корня репозитория."""
    path = tmp_path / f"{scenario_id}.json"
    path.write_text(json.dumps({"alertname": "HighHttp5xx", "prometheus": {"15m": {"http_5xx_pct": 10}, "60m": {}},
                                "gitlab": []}), encoding="utf-8")
    return str(path)


class NoopStand:
    """Замена ComposeStand для приложения в процессе: окружение уже задано фикстурой."""

    def __init__(self, client) -> None:
        self.client = client
        self.applied: list[dict] = []
        self.restored = False

    def check_environment(self, environment: dict) -> None:
        pass  # как ComposeStand: воспроизводит любое допустимое окружение

    def apply(self, environment: dict) -> None:
        self.applied.append(dict(environment))

    def restore(self) -> None:
        self.restored = True

    def current_modes(self) -> dict:
        return dict(self.client.get("/healthz")["sources"])

    def fingerprint(self) -> dict:
        return {"version": "test", "commit": None, "prompt_sha256": "test", "rules_sha256": "test",
                "fingerprint_source": "local", "git_commit": None, "git_dirty": False}


def write_set(tmp_path: Path, scenarios: list[tuple[str, dict]]) -> tuple[Path, Path, dict]:
    """Мини-набор: файлы данных, манифест и метки в tmp_path (input ищется рядом с манифестом)."""
    all_labels = {
        "mem": {"class": "ресурсы", "note": SECRET_NOTE},
        "pipe": {"class": "pipeline"},
        "empty": {"refusal": True},
    }
    entries = []
    for scenario_id, data in scenarios:
        (tmp_path / f"{scenario_id}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        entries.append({"id": scenario_id, "input": f"{scenario_id}.json"})
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"name": "tiny", "kind": "debug", "scenarios": entries}, ensure_ascii=False),
                        encoding="utf-8")
    labels = {key: value for key, value in all_labels.items() if key in dict(scenarios)}
    labels_path = tmp_path / "labels.json"
    labels_path.write_text(json.dumps(labels, ensure_ascii=False), encoding="utf-8")
    return manifest, labels_path, labels


async def run_tiny_set(stand, tmp_path, client=None, **kwargs):
    loop = asyncio.get_running_loop()
    replay = tmp_path / "_evaluation" / "current.json"
    manifest, _labels_path, labels = write_set(
        tmp_path, [("mem", MEMORY_INPUT), ("pipe", PIPELINE_INPUT), ("empty", EMPTY_INPUT)]
    )
    client = client or BridgeClient(stand.client, loop)
    outcome = await asyncio.to_thread(
        launcher.run_set,
        manifest_path=manifest, client=client, stand=NoopStand(client),
        replay_path=replay, out_dir=tmp_path / "out", timeout_s=30,
        ollama_url="http://127.0.0.1:9", **kwargs,
    )
    return outcome, replay, labels


@pytest.fixture
async def tiny_stand(stand_factory, tmp_path):
    """Приложение читает нейтральный файл, куда лаунчер пишет данные сценариев."""
    return await stand_factory(replay_file=str(tmp_path / "_evaluation" / "current.json"),
                               prometheus_mode="replay", gitlab_mode="replay")


async def test_run_set_delivers_all_and_restores(tiny_stand, tmp_path):
    outcome, replay, labels = await run_tiny_set(tiny_stand, tmp_path)

    assert outcome.complete_run and outcome.restored
    assert len(outcome.results) == 3
    analysis_ids = [result["analysis_id"] for result in outcome.results]
    assert len(set(analysis_ids)) == 3 and all(analysis_ids)  # три новые карточки
    for result in outcome.results:
        assert result["delivered"] and not result["timed_out"] and result["error"] is None
        card = result["card"]
        assert card["status"] in {"READY", "INSUFFICIENT", "ERROR"}
        assert result["source_modes"] == {"prometheus": "replay", "gitlab": "replay", "loki": "off"}
        # Повторная доставка: прежний ID, без создания карточки и без второго анализа.
        # repeat_count берётся из карточки после повторной доставки; снимок card — до неё.
        assert result["repeat_check"] == {"same_id": True, "created": False, "repeat_count": 1, "ok": True}
    assert outcome.results[0]["card"]["status"] == "READY"  # память под лимитом → гипотеза публикуется
    assert outcome.results[1]["card"]["status"] == "ERROR"
    # Валидный ответ модели (класс есть), публикацию отклонила проверка обоснования: итоговый ERROR не прячется.
    assert outcome.results[1]["card"]["model_answer"] is not None
    assert outcome.results[2]["card"]["status"] == "INSUFFICIENT"  # фактов нет → отказ без вызова модели
    assert not outcome.meta["interrupted"] and outcome.meta["app"]["version"] == "test"

    # Нейтральный файл удалён вместе с каталогом.
    assert not replay.exists() and not replay.parent.exists()

    # results.json не содержит эталонных значений.
    saved = (outcome.run_dir / "results.json").read_text(encoding="utf-8")
    assert SECRET_NOTE not in saved
    assert "эталон" not in saved.lower()

    # Отчёты собираются по сохранённым результатам и пересобираются без HTTP (бит-в-бит).
    written = report.write_reports(outcome.run_dir, labels)
    assert (outcome.run_dir / "metrics.json").exists()
    _meta, results = report.load_run(outcome.run_dir)
    incidents = report.build_incidents(results, labels)
    assert report.render_markdown(written["meta"], written["metrics"], incidents) == written["texts"]["report.md"]
    assert report.render_csv(incidents) == written["texts"]["report.csv"]
    assert report.render_json(written["meta"], written["metrics"], incidents) == written["texts"]["report.json"]
    assert written["metrics"]["statuses"]["missing"] == 0
    assert written["meta"]["dataset"]["composition"]["count"] == 3


async def test_delivery_error_does_not_stop_others(stand, tmp_path):
    class FailingPostClient(BridgeClient):
        """Один сценарий отвечает 503 на доставку: ошибка сценария, остальные продолжаются."""

        def post(self, path, body):
            if path == "/webhooks/alertmanager" and body["alerts"][0]["labels"]["alertname"] == "DeployFailed":
                return 503, {"detail": {"message": "часть алертов не сохранилась"}}
            return super().post(path, body)

    outcome, replay, _labels = await run_tiny_set(stand, tmp_path, client=FailingPostClient(stand.client,
                                                                                           asyncio.get_running_loop()))
    by_id = {result["scenario_id"]: result for result in outcome.results}
    failed = by_id["pipe"]
    assert failed["delivered"] is False and failed["error"] == "delivery_error"
    assert failed["analysis_id"] is None and failed["card"] is None and failed["repeat_check"] is None
    assert failed["error_detail"].startswith("HTTP 503")
    for scenario_id in ("mem", "empty"):
        assert by_id[scenario_id]["delivered"] and by_id[scenario_id]["repeat_check"]["ok"]
    assert outcome.complete_run is False  # неполный прогон → код возврата 1
    assert (outcome.run_dir / "results.json").exists()
    assert not replay.exists()


async def test_run_dir_is_never_overwritten(tmp_path):
    """Каталог прогона с тем же именем не перезаписывается — добавляется суффикс."""
    moment = datetime.now(timezone.utc)
    first = launcher.make_run_dir(tmp_path, moment, "debug")
    second = launcher.make_run_dir(tmp_path, moment, "debug")
    assert first.exists() and second.exists() and first != second
    assert second.name.startswith(first.name)


def test_build_webhook_shape():
    payload = launcher.build_webhook("HighHttp5xx")
    assert set(payload) == {"version", "status", "alerts"}
    alert = payload["alerts"][0]
    assert alert["labels"] == {"alertname": "HighHttp5xx", "service": "payment"}
    assert alert["endsAt"] == "0001-01-01T00:00:00Z"
    assert alert["startsAt"].endswith("Z") and "." in alert["startsAt"]  # UTC с микросекундами


def test_input_validation_rejects_hints(tmp_path):
    assert launcher.validate_input({"alertname": "HighHttp5xx", "prometheus": {}, "gitlab": []}) == []
    assert "лишние ключи" in launcher.validate_input({"alertname": "x", "unexpected": 1})[0]
    nested = {"alertname": "x", "gitlab": [{"minutes_ago": 1, "kind": "pipeline", "note": "подсказка"}]}
    assert launcher.forbidden_keys(nested) == ["gitlab.[0].note"]
    assert launcher.validate_input(nested)
    assert launcher.validate_input({"prometheus": {}})  # нет alertname


def test_normalize_environment():
    assert launcher.normalize_environment({}, "манифест", "s") == launcher.ENVIRONMENT_DEFAULTS
    assert launcher.normalize_environment({"model": "down"}, "манифест", "s")["model"] == "down"
    with pytest.raises(launcher.LauncherError, match="неизвестные ключи окружения"):
        launcher.normalize_environment({"loki": "down"}, "манифест", "s")
    with pytest.raises(launcher.LauncherError, match="prometheus='off'"):
        launcher.normalize_environment({"prometheus": "off"}, "манифест", "s")


def test_compose_env_faults():
    base = {"PROMETHEUS_MODE": "replay", "GITLAB_MODE": "replay", "REPLAY_FILE": launcher.CONTAINER_REPLAY_PATH}
    assert launcher.compose_env(launcher.ENVIRONMENT_DEFAULTS) == base
    down = launcher.compose_env({"prometheus": "down", "gitlab": "down", "model": "down"})
    assert down["PROMETHEUS_MODE"] == "live" and down["PROMETHEUS_URL"] == "http://127.0.0.1:9"
    assert down["GITLAB_MODE"] == "live" and down["GITLAB_TOKEN"] == "fault"
    assert down["OLLAMA_URL"] == "http://127.0.0.1:9"


def test_external_stand_rejects_faults():
    with pytest.raises(launcher.LauncherError, match="отказы источников недопустимы"):
        launcher.ExternalStand(None).apply({"prometheus": "down"})
    launcher.ExternalStand(None).apply(launcher.ENVIRONMENT_DEFAULTS)  # штатное окружение допустимо


def test_dataset_id_is_order_independent(tmp_path):
    for name, content in (("a.json", {"alertname": "HighHttp5xx"}), ("b.json", {"alertname": "DeployFailed"})):
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    first = launcher.Scenario("s-1", "a.json", tmp_path / "a.json", dict(launcher.ENVIRONMENT_DEFAULTS), {})
    second = launcher.Scenario("s-2", "b.json", tmp_path / "b.json", dict(launcher.ENVIRONMENT_DEFAULTS), {})
    assert launcher.dataset_id([first, second]) == launcher.dataset_id([second, first])
    changed = launcher.Scenario("s-1", "a.json", tmp_path / "b.json", dict(launcher.ENVIRONMENT_DEFAULTS), {})
    assert launcher.dataset_id([first, second]) != launcher.dataset_id([changed, second])


def test_release_removes_only_what_the_run_created(tmp_path):
    replay = tmp_path / "_evaluation" / "current.json"
    replay.parent.mkdir()
    replay.write_text("{}", encoding="utf-8")
    launcher.remove_replay_file(replay, created_dir=True)
    assert not replay.exists() and not replay.parent.exists()

    replay.parent.mkdir()  # каталог существовал до запуска — его не трогаем
    replay.write_text("{}", encoding="utf-8")
    launcher.remove_replay_file(replay, created_dir=False)
    assert not replay.exists() and replay.parent.exists()


def test_claim_is_exclusive_and_never_touches_a_foreign_file(tmp_path):
    replay = tmp_path / "dev" / "_evaluation" / "current.json"
    assert launcher.claim_replay_path(replay) is True, "каталог создан этим запуском"
    assert replay.exists() and replay.read_text(encoding="utf-8") == ""
    with pytest.raises(launcher.LauncherError, match="уже существует"):
        launcher.claim_replay_path(replay), "параллельный прогон в тот же путь не начинается"
    launcher.write_replay_file(replay, {"a": 1})
    assert json.loads(replay.read_text(encoding="utf-8")) == {"a": 1}

    foreign = tmp_path / "user.json"
    foreign.write_text('{"keep": 42}', encoding="utf-8")
    with pytest.raises(launcher.LauncherError, match="уже существует"):
        launcher.claim_replay_path(foreign)
    assert foreign.read_text(encoding="utf-8") == '{"keep": 42}', "чужой файл не перезаписан и не удалён"


def test_verify_sources_checks_real_statuses_and_facts():
    def card(sources, fact_sources):
        return {"card": {"sources": [{"source": s, "status": st} for s, st in sources],
                         "facts": [{"source": s} for s in fact_sources]}}

    ok = launcher.verify_sources(card([("prometheus", "error"), ("gitlab", "ok")], ["gitlab"]),
                                 {"prometheus": "down", "gitlab": "replay"})
    assert ok == {"ok": True, "problems": [], "checked": True}
    # Источник должен был отказать, но ответил: итог карточки при таком окружении недействителен.
    silent = launcher.verify_sources(card([("prometheus", "ok"), ("gitlab", "ok")], ["prometheus", "gitlab"]),
                                     {"prometheus": "down", "gitlab": "replay"})
    assert silent["ok"] is False and any("prometheus: статус 'ok'" in p for p in silent["problems"])
    leaked = launcher.verify_sources(card([("prometheus", "error")], ["prometheus"]), {"prometheus": "down"})
    assert leaked["ok"] is False and any("есть его факты" in p for p in leaked["problems"])
    assert launcher.verify_sources({"card": None}, {})["checked"] is False


def test_compose_config_is_verified_before_apply_without_printing_secrets(monkeypatch, tmp_path):
    stand = launcher.ComposeStand(launcher.Client("http://127.0.0.1:9"), repo=tmp_path)
    stand.client = Mock()
    seen = []

    def compose(args, extra_env, capture=False):
        seen.append(dict(extra_env))
        if "config" in args:
            effective = {key: value for key, value in extra_env.items() if key != "PROMETHEUS_URL"}
            effective.update(PROMETHEUS_URL="http://prometheus:9090", GITLAB_TOKEN="fault")
            return json.dumps({"services": {"copilot": {"environment": effective}}})
        return ""

    monkeypatch.setattr(stand, "_compose", compose)
    with pytest.raises(launcher.LauncherError, match="PROMETHEUS_URL") as caught:
        stand.apply({"prometheus": "down"})
    assert "fault" not in str(caught.value), "значение токена не попадает в сообщение"
    assert seen and "up" not in str(seen), "перезапуск не выполняется, пока конфигурация не подтверждена"

    def good(args, extra_env, capture=False):
        if "config" in args:
            return json.dumps({"services": {"copilot": {"environment": dict(extra_env)}}})
        return ""

    monkeypatch.setattr(stand, "_compose", good)
    monkeypatch.setattr(launcher, "wait_healthy", lambda *args, **kwargs: {"status": "ok"})
    stand.apply({"prometheus": "down"})
    assert stand.check_environment({"prometheus": "down"}) is None


def test_cards_snapshot_uses_per_id_requests_and_reports_coverage():
    client = Mock()
    client.get.side_effect = lambda path: (
        [{"id": 3}, {"id": 1}] if path == "/api/alerts"
        else {"id": int(path.rsplit("/", 1)[1]), "status": "READY", "facts": [{"id": "F1", "text": "x", "value": 1.0}],
              "elapsed_ms": 5, "alert": {"repeat_count": 0}}
    )
    before = launcher.snapshot_cards(client)
    assert sorted(before) == ["1", "2", "3"] and client.get.call_count == 1 + 3
    assert launcher.cards_unchanged(before, dict(before)) == {"checked": 3, "changed": [], "gone": [], "unchanged": True}
    after = dict(before)
    after["2"] = "changed"
    del after["3"]
    result = launcher.cards_unchanged(before, after)
    assert result["unchanged"] is False and result["changed"] == ["2"] and result["gone"] == ["3"]
    assert launcher.cards_unchanged({}, {})["unchanged"] is False, "пустая сверка — не «не изменены»"


def test_external_mode_refuses_faults_before_any_action(tmp_path):
    manifest = tmp_path / "set.json"
    manifest.write_text(json.dumps({"name": "x", "kind": "debug", "scenarios": [
        {"id": "a", "input": write_input(tmp_path, "a")},
        {"id": "b", "input": write_input(tmp_path, "b"), "environment": {"prometheus": "down"}},
    ]}), encoding="utf-8")
    replay = tmp_path / "neutral.json"
    client = Mock()
    stand = launcher.ExternalStand(client)
    with pytest.raises(launcher.LauncherError, match="внешний режим"):
        launcher.run_set(manifest_path=manifest, client=client, stand=stand, replay_path=replay, out_dir=tmp_path / "runs")
    assert not replay.exists() and not (tmp_path / "runs").exists()
    assert not client.mock_calls, "ни одного обращения к приложению до отказа"


async def test_wait_worker_idle_passes_quickly(stand):
    loop = asyncio.get_running_loop()
    client = BridgeClient(stand.client, loop)
    await asyncio.to_thread(launcher.wait_worker_idle, client)
