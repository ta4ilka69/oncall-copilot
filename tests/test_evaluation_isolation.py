"""Изоляция эталонных меток (R-05): во входах, webhook и запросах к модели подсказок нет.

Лаунчер не импортирует метки и модули оценки; приложение не зависит от evaluation.
"""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import pytest

from evaluation import launcher, scoring
from evaluation import report as report_module

REPO = Path(__file__).resolve().parents[1]
SCENARIOS_DIR = REPO / "evaluation" / "scenarios"
DEBUG_MANIFEST = REPO / "evaluation" / "sets" / "debug.json"
DEBUG_LABELS = REPO / "evaluation" / "labels" / "debug.json"


def test_scenario_inputs_contain_only_source_data():
    """Каждый исходный файл: белый список ключей верхнего уровня, без ключей-подсказок на любой глубине."""
    files = sorted(SCENARIOS_DIR.glob("**/*.json"))
    assert len(files) == 27, files
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert launcher.validate_input(data) == [], path.name
        assert not launcher.forbidden_keys(data), path.name
        assert set(data) <= launcher.INPUT_KEYS, path.name


def test_webhook_payloads_are_whitelisted_and_hint_free():
    """Webhook содержит только штатные поля Alertmanager; имён сценариев, файлов и меток в нём нет."""
    manifest = launcher.load_manifest(DEBUG_MANIFEST)
    raw_labels = json.loads(DEBUG_LABELS.read_text(encoding="utf-8"))
    strings = sorted({scenario_id for scenario_id in raw_labels}
                     | {key for entry in raw_labels.values() for key in entry}
                     | {value for entry in raw_labels.values() for value in entry.values() if isinstance(value, str)})
    assert strings  # проверка не на пустом списке
    for scenario in manifest["scenarios"]:
        payload = launcher.build_webhook(scenario.data["alertname"], scenario.data.get("service") or "payment")
        text = json.dumps(payload, ensure_ascii=False)
        assert set(payload) == {"version", "status", "alerts"}
        alert = payload["alerts"][0]
        assert set(alert) <= {"status", "labels", "startsAt", "endsAt", "fingerprint"}
        assert set(alert["labels"]) == {"alertname", "service"}
        assert scenario.id not in text and scenario.path.name not in text
        for value in strings:
            assert value not in text, f"{scenario.id}: {value!r} попало в webhook"


def test_fingerprint_is_random_per_delivery():
    """fingerprint случаен при каждой доставке и не выводится из имени сценария."""
    first = launcher.build_webhook("HighHttp5xx")["alerts"][0]["fingerprint"]
    second = launcher.build_webhook("HighHttp5xx")["alerts"][0]["fingerprint"]
    assert first != second and len(first) == 32
    assert set(first) <= set("0123456789abcdef")
    assert "dbg" not in first and "dbg" not in second


def _imported_modules(source: str) -> set[str]:
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.add(node.module or "")
    return modules


def test_launcher_does_not_import_labels_or_scoring():
    """Модуль лаунчера не импортирует метки, scoring и report: правильный ответ ему не нужен."""
    source = (REPO / "evaluation" / "launcher.py").read_text(encoding="utf-8")
    for module in _imported_modules(source):
        forbidden = ("scoring", "report", "labels")
        assert not any(name in module.split(".") for name in forbidden), module
        assert not module.startswith("evaluation.scoring")
        assert not module.startswith("evaluation.report")


def test_app_never_imports_evaluation():
    """Приложение не зависит от инструмента оценки: зависимость односторонняя."""
    app_sources = sorted((REPO / "app").rglob("*.py"))
    assert app_sources
    for path in app_sources:
        for module in _imported_modules(path.read_text(encoding="utf-8")):
            assert not module.startswith("evaluation"), f"{path}: {module}"


async def test_launcher_completes_while_label_loading_raises(stand_factory, tmp_path, monkeypatch):
    """Runtime-проверка: лаунчер доводит прогон до конца, даже если чтение меток сломано."""

    def forbidden(*args, **kwargs):
        raise AssertionError("лаунчер не должен читать эталонные метки")

    monkeypatch.setattr(scoring, "load_labels", forbidden)
    monkeypatch.setattr(report_module, "write_reports", forbidden)

    replay = tmp_path / "_evaluation" / "current.json"
    (tmp_path / "inp.json").write_text(json.dumps({
        "alertname": "HighHttp5xx", "service": "payment",
        "prometheus": {"15m": {"http_5xx_pct": 13, "p95_ms": 1250, "memory_limit_used_pct": 99, "oom_kills": 3},
                        "60m": {"http_5xx_pct": 4, "p95_ms": 490, "memory_limit_used_pct": 99, "oom_kills": 3}},
        "gitlab": [],
    }, ensure_ascii=False), encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "name": "tiny", "kind": "debug",
        "scenarios": [{"id": "t-01", "input": "inp.json"}],
    }), encoding="utf-8")
    labels_path = tmp_path / "labels.json"

    stand = await stand_factory(replay_file=str(replay), prometheus_mode="replay", gitlab_mode="replay")
    loop = asyncio.get_running_loop()
    client = _BridgeClient(stand.client, loop)
    outcome = await asyncio.to_thread(
        launcher.run_set,
        manifest_path=manifest, client=client, stand=_NoopStand(client),
        replay_path=replay, out_dir=tmp_path / "out", timeout_s=30,
        ollama_url="http://127.0.0.1:9",
    )
    assert outcome.complete_run and outcome.restored
    assert outcome.results[0]["card"]["status"] in {"READY", "INSUFFICIENT", "ERROR"}
    assert labels_path.exists() is False  # метки вообще не создавались


class _BridgeClient:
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


class _NoopStand:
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


@pytest.mark.parametrize("scenario_id", ["dbg-09"])
async def test_model_request_does_not_leak_labels(stand_factory, tmp_path, scenario_id):
    """Запрос к модели не содержит id сценария, имени файла и свободного текста меток (notes)."""
    manifest = launcher.load_manifest(DEBUG_MANIFEST)
    scenario = next(item for item in manifest["scenarios"] if item.id == scenario_id)
    raw_labels = json.loads(DEBUG_LABELS.read_text(encoding="utf-8"))
    forbidden = [scenario.id, scenario.path.name]
    forbidden += [entry["note"] for entry in raw_labels.values() if isinstance(entry.get("note"), str)]
    assert len(forbidden) > 5  # в метках отладочного набора есть заметки

    replay = tmp_path / "_evaluation" / "current.json"
    stand = await stand_factory(replay_file=str(replay), prometheus_mode="replay", gitlab_mode="replay")
    loop = asyncio.get_running_loop()
    client = _BridgeClient(stand.client, loop)
    outcome = await asyncio.to_thread(
        launcher.run_set,
        manifest_path=DEBUG_MANIFEST, client=client, stand=_NoopStand(client),
        replay_path=replay, out_dir=tmp_path / "out", timeout_s=30,
        only=[scenario_id], ollama_url="http://127.0.0.1:9",
    )
    payloads = stand.model.payloads()
    assert outcome.complete_run
    assert payloads, "запрос к модели не зафиксирован"
    for payload in payloads:
        text = json.dumps(payload, ensure_ascii=False)
        for value in forbidden:
            assert value not in text, f"в запросе к модели найдено {value!r}"
