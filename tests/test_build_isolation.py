"""Изоляция эталонной разметки на уровне сборки и запуска: Dockerfile, .dockerignore, подключаемые каталоги.

Контрольные материалы (docs/scenarios.md, control/, evaluation/, ai stuff/) не должны попадать
ни в образ, ни в контейнер через монтирование; в каталоге, который монтируется в контейнер (dev/),
лежат только исходные данные без подсказок.
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest

from evaluation.launcher import validate_input

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = (
    "docs/scenarios.md", "control/labels.json", "control/scenario-01.json",
    "evaluation/labels/debug.json", "evaluation/scenarios/debug/dbg-01.json",
    "ai stuff/START-HERE.md", "tests/conftest.py", "stand/docker-compose.yml", ".env", "stand/.env",
    "local-results/evaluation/x/results.json", "dev/_evaluation/current.json", ".github/workflows/ci.yml",
)
REQUIRED = ("app/main.py", "app/llm/prompt.py", "dev/d01.json", "dev/cases/c1_old_cancel_plus_oom.json",
            "migrations/versions/0001_initial.py", "alembic.ini", "requirements.txt")


def ignore_patterns() -> list[str]:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def excluded(path: str, patterns: list[str]) -> bool:
    """Упрощённая семантика .dockerignore: шаблон — путь от корня контекста, каталог исключает своё содержимое."""
    for pattern in patterns:
        if pattern.startswith("!"):
            continue
        if path == pattern or path.startswith(pattern + "/"):
            return True
        if "/" in pattern and fnmatch.fnmatchcase(path, pattern.replace("**", "*")):
            return True
    return False


def test_control_materials_never_enter_the_build_context():
    patterns = ignore_patterns()
    for path in FORBIDDEN:
        assert excluded(path, patterns), f"{path} попадает в контекст сборки образа"
    for path in REQUIRED:
        assert not excluded(path, patterns), f"{path} исключён из образа, а нужен для работы"


def test_dockerfile_copies_only_service_code_and_debug_examples():
    copies = re.findall(r"^COPY\s+(\S+)", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.MULTILINE)
    assert set(copies) == {"requirements.txt", "alembic.ini", "migrations", "app", "dev"}, copies
    assert not any(".." in source or source in {"docs", "control", "evaluation", "tests", "stand"} for source in copies)
    assert "APP_COMMIT" in (ROOT / "Dockerfile").read_text(encoding="utf-8"), "коммит сборки передаётся в образ"


def test_container_mounts_only_the_debug_examples_directory():
    compose = (ROOT / "stand" / "docker-compose.yml").read_text(encoding="utf-8")
    mounts = re.findall(r"^\s+- (\.\./[^\s:]+):", compose, re.MULTILINE)
    assert mounts == ["../dev"], mounts
    for forbidden in ("docs", "control", "evaluation", "ai stuff", "tests"):
        assert forbidden not in mounts


@pytest.mark.parametrize("path", sorted((ROOT / "dev").rglob("*.json")), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_mounted_directory_contains_only_source_data_without_hints(path):
    import json

    assert validate_input(json.loads(path.read_text(encoding="utf-8"))) == [], path
