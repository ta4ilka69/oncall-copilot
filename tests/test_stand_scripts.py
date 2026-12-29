"""Адреса и тома скриптов стенда берутся из фактической конфигурации Compose, а не из зашитых имён.

Изолированная копия стенда (другое COMPOSE_PROJECT_NAME и *_PORT) не должна удалять тома основной
копии и обращаться к её адресам. Скрипты загружаются по пути; docker не вызывается.
"""
from __future__ import annotations

import importlib.util
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_run():
    spec = importlib.util.spec_from_file_location("stand_run", ROOT / "stand" / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(project: str, prometheus_port: int) -> dict:
    return {
        "name": project,
        "volumes": {key: {"name": f"{project}_{key}"} for key in ("pgdata", "promdata", "alertmanagerdata")},
        "services": {"prometheus": {"ports": [{"published": str(prometheus_port)}]},
                     "alertmanager": {"ports": [{"published": "9093"}]},
                     "generator": {"ports": [{"published": "8081"}]}},
    }


def test_main_stand_resolves_its_own_volumes_and_urls():
    run = load_run()
    stand = run.resolve_stand(config("oncall", 9090))
    assert stand == {"project": "oncall", "reset_volumes": ["oncall_promdata", "oncall_alertmanagerdata"],
                     "urls": {"prometheus": "http://127.0.0.1:9090", "alertmanager": "http://127.0.0.1:9093",
                              "generator": "http://127.0.0.1:8081"}}


def test_isolated_copy_never_targets_main_stand_volumes():
    run = load_run()
    stand = run.resolve_stand(config("oncall-check", 19090))
    assert stand["reset_volumes"] == ["oncall-check_promdata", "oncall-check_alertmanagerdata"]
    assert not set(stand["reset_volumes"]) & {"oncall_promdata", "oncall_alertmanagerdata", "oncall_pgdata"}
    assert "pgdata" not in " ".join(stand["reset_volumes"]), "том с карточками не сбрасывается никогда"
    assert stand["urls"]["prometheus"] == "http://127.0.0.1:19090"


def test_unexpected_volume_name_stops_before_any_removal():
    run = load_run()
    broken = config("oncall-check", 19090)
    broken["volumes"]["promdata"]["name"] = "oncall_promdata"  # чужое имя — сброс отменён
    with pytest.raises(SystemExit, match="сброс отменён"):
        run.resolve_stand(broken)


def test_demo_uses_port_of_the_actual_project(monkeypatch):
    monkeypatch.setenv("COPILOT_PORT", "18000")
    monkeypatch.delenv("COPILOT_BASE", raising=False)
    namespace = runpy.run_path(str(ROOT / "dev" / "demo.py"))
    assert namespace["BASE"] == "http://127.0.0.1:18000"
    monkeypatch.setenv("COPILOT_BASE", "http://10.0.0.5:8000")
    assert runpy.run_path(str(ROOT / "dev" / "demo.py"))["BASE"] == "http://10.0.0.5:8000"
    monkeypatch.delenv("COPILOT_BASE")
    monkeypatch.delenv("COPILOT_PORT")
    assert runpy.run_path(str(ROOT / "dev" / "demo.py"))["BASE"] == "http://127.0.0.1:8000"
