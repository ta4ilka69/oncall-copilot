"""Запуск набора сценариев через настоящий путь приложения: webhook → worker → база → модель.

Лаунчер не знает правильных ответов: эталонные метки живут отдельно и читаются только
модулями оценки (scoring, report) после получения результатов. В приложение и модель
попадают только исходные данные инцидента (R-05): нейтральный файл replay без имён
сценариев, случайный fingerprint, стандартные поля webhook Alertmanager. Решения по
гипотезам не отправляются; из методов приложения используются только POST
/webhooks/alertmanager и GET.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

TOOL_VERSION = "oncall-evaluation/0.1.0"
BASE_URL = "http://127.0.0.1:8000"

# Нейтральный файл replay — единственный канал исходных данных в приложение.
REPLAY_DIRNAME = "dev/_evaluation"
REPLAY_FILENAME = "current.json"
CONTAINER_REPLAY_PATH = "/app/dev/_evaluation/current.json"

TERMINAL_STATUSES = ("READY", "INSUFFICIENT", "ERROR")
POLL_INTERVAL_S = 0.5
WORKER_IDLE_TIMEOUT_S = 60.0
HEALTHY_TIMEOUT_S = 360.0

# Белый список ключей исходных данных сценария (формат replay) и ключи-подсказки,
# запрещённые на любой глубине: эталонные метки во входах не хранятся (R-05).
INPUT_KEYS = {"alertname", "service", "prometheus", "gitlab"}
FORBIDDEN_KEYS = {
    "expected", "label", "class", "cause", "hint", "answer", "comment", "description", "note", "oracle",
}

ENVIRONMENT_DEFAULTS = {"prometheus": "replay", "gitlab": "replay", "model": "ok"}
ENVIRONMENT_VALUES = {"prometheus": ("replay", "down"), "gitlab": ("replay", "down"), "model": ("ok", "down")}

# Параметры генерации, попадающие в метаданные прогона из карточек (model.params).
GENERATION_PARAM_KEYS = ("temperature", "num_predict", "num_ctx", "seed", "format", "stream", "timeout_s")


class LauncherError(ValueError):
    """Неустранимая ошибка запуска (код возврата 2)."""


class ClientError(RuntimeError):
    """Сбой HTTP-обращения к приложению."""


# --------------------------------------------------------------------------------------
# HTTP-клиент приложения
# --------------------------------------------------------------------------------------


class Client:
    """HTTP-клиент приложения: GET возвращает разобранный JSON, POST — (код, JSON).

    Локальный стенд не должен ходить через системный прокси (в Windows он берётся из реестра).
    """

    def __init__(self, base_url: str, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, path: str, body: dict | None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST" if body is not None else "GET",
        )
        return self.opener.open(request, timeout=self.timeout)

    def get(self, path: str) -> dict:
        try:
            with self._request(path, None) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise ClientError(f"GET {path}: HTTP {exc.code} {detail}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ClientError(f"GET {path}: {type(exc).__name__}: {exc}") from exc

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        try:
            with self._request(path, body) as response:
                try:
                    data = json.load(response)
                except ValueError:
                    data = {}
                return response.status, data
        except urllib.error.HTTPError as exc:
            # 503/400 — штатный ответ приложения: ошибка доставки конкретного сценария, не падение.
            try:
                data = json.load(exc)
            except Exception:
                data = {}
            return exc.code, data
        except (urllib.error.URLError, OSError) as exc:
            raise ClientError(f"POST {path}: {type(exc).__name__}: {exc}") from exc


# --------------------------------------------------------------------------------------
# Манифест набора и исходные данные сценариев
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class Scenario:
    """Сценарий набора: id, путь к исходным данным, окружение стенда и сами данные."""

    id: str
    input: str
    path: Path
    environment: dict
    data: dict


def validate_input(data: object) -> list[str]:
    """Проверка исходных данных: белый список ключей, отсутствие ключей-подсказок на любой глубине."""
    if not isinstance(data, dict):
        return ["ожидается объект JSON"]
    errors: list[str] = []
    extra = sorted(set(data) - INPUT_KEYS)
    if extra:
        errors.append("лишние ключи: " + ", ".join(extra))
    if "alertname" not in data:
        errors.append("нет ключа alertname")
    elif not isinstance(data["alertname"], str) or not data["alertname"].strip():
        errors.append("alertname должен быть непустой строкой")
    hints = forbidden_keys(data)
    if hints:
        errors.append("ключи-подсказки запрещены: " + ", ".join(hints))
    return errors


def forbidden_keys(value: object, prefix: str = "") -> list[str]:
    """Ключи-подсказки (эталонные метки) на любой глубине структуры."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            if name.lower() in FORBIDDEN_KEYS:
                found.append(f"{prefix}{name}")
            found.extend(forbidden_keys(item, f"{prefix}{name}."))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(forbidden_keys(item, f"{prefix}[{index}]."))
    return found


def load_input(path: Path) -> dict:
    """Читает и проверяет исходные данные одного сценария."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LauncherError(f"{path}: файл не читается ({exc.strerror or type(exc).__name__})") from exc
    except ValueError as exc:
        raise LauncherError(f"{path}: файл не разобрать как JSON ({exc})") from exc
    errors = validate_input(data)
    if errors:
        raise LauncherError(f"{path}: " + "; ".join(errors))
    return data


def resolve_input_path(manifest_path: Path, input_str: str) -> Path:
    """Путь исходных данных: относительно корня репозитория, иначе рядом с манифестом (удобно в тестах)."""
    candidate = REPO / input_str
    if candidate.exists():
        return candidate
    alternative = manifest_path.parent / input_str
    if alternative.exists():
        return alternative
    raise LauncherError(
        f"{manifest_path}: не найден файл сценария «{input_str}» (ищу от корня репозитория и рядом с манифестом)"
    )


def normalize_environment(raw: object, where: object, scenario_id: str) -> dict:
    """Допустимые ключи и значения окружения сценария + значения по умолчанию."""
    if not isinstance(raw, dict):
        raise LauncherError(f"{where}: сценарий «{scenario_id}»: environment должен быть объектом")
    unknown = sorted(str(key) for key in raw if key not in ENVIRONMENT_VALUES)
    if unknown:
        raise LauncherError(f"{where}: сценарий «{scenario_id}»: неизвестные ключи окружения: {', '.join(unknown)}")
    environment = dict(ENVIRONMENT_DEFAULTS)
    for key, value in raw.items():
        if value not in ENVIRONMENT_VALUES[key]:
            allowed = ", ".join(ENVIRONMENT_VALUES[key])
            raise LauncherError(f"{where}: сценарий «{scenario_id}»: {key}={value!r}, допустимо: {allowed}")
        environment[key] = value
    return environment


def load_manifest(path: Path) -> dict:
    """Манифест набора: имя, вид и сценарии в порядке следования (без группировки)."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LauncherError(f"{path}: манифест не читается ({exc.strerror or type(exc).__name__})") from exc
    except ValueError as exc:
        raise LauncherError(f"{path}: манифест не разобрать как JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise LauncherError(f"{path}: манифест должен быть объектом JSON")
    name, kind = data.get("name"), data.get("kind")
    if not isinstance(name, str) or not name.strip():
        raise LauncherError(f"{path}: нет имени набора (name)")
    if kind not in ("debug", "control"):
        raise LauncherError(f"{path}: kind должен быть debug или control, получено «{kind}»")
    entries = data.get("scenarios")
    if not isinstance(entries, list) or not entries:
        raise LauncherError(f"{path}: scenarios должен быть непустым списком")
    scenarios: list[Scenario] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip():
            raise LauncherError(f"{path}: сценарий #{index + 1} без непустого id")
        scenario_id = entry["id"]
        if scenario_id in seen:
            raise LauncherError(f"{path}: дубликат id сценария «{scenario_id}»")
        seen.add(scenario_id)
        input_str = entry.get("input")
        if not isinstance(input_str, str) or not input_str.strip():
            raise LauncherError(f"{path}: сценарий «{scenario_id}» без пути к исходным данным (input)")
        input_path = resolve_input_path(path, input_str)
        environment = normalize_environment(entry.get("environment") or {}, path, scenario_id)
        scenarios.append(Scenario(scenario_id, input_str, input_path, environment, load_input(input_path)))
    return {"name": name, "kind": kind, "scenarios": scenarios}


def dataset_id(scenarios: list[Scenario]) -> str:
    """Идентификатор набора: sha256 по отсортированным строкам «id + sha256 файла данных», 12 знаков."""
    lines = sorted(f"{scenario.id}{hashlib.sha256(scenario.path.read_bytes()).hexdigest()}" for scenario in scenarios)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------------------
# Нейтральный файл replay и webhook
# --------------------------------------------------------------------------------------


def claim_replay_path(path: Path) -> bool:
    """Захватывает нейтральный файл за этим запуском; возвращает, создан ли каталог этим запуском.

    Файл создаётся монопольно (x): существующий файл принадлежит не этому запуску — возможно, в тот же
    путь пишет параллельный прогон или прошлый оборвался до очистки. В таком случае отказ до любых
    действий со стендом; чужой файл не удаляется и не перезаписывается.
    """
    existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8"):
            pass
    except FileExistsError as exc:
        raise LauncherError(
            f"{path}: файл уже существует и не принадлежит этому запуску — возможно, идёт параллельный прогон. "
            "Удалите его, если прошлая попытка оборвалась до очистки."
        ) from exc
    return not existed


def write_replay_file(path: Path, data: dict) -> None:
    """Пишет исходные данные сценария в нейтральный файл (без имён сценариев и подсказок)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def remove_replay_file(path: Path, created_dir: bool = False) -> None:
    """Освобождает захваченный файл: удаляет его и пустой каталог, если каталог создан этим запуском."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return
    if created_dir:
        try:
            path.parent.rmdir()
        except OSError:
            pass  # каталог не пуст или занят — оставляем как есть


def build_webhook(
    alertname: str,
    service: str = "payment",
    *,
    starts_at: datetime | None = None,
    fingerprint: str | None = None,
) -> dict:
    """Стандартное уведомление Alertmanager: только штатные поля, без аннотаций и служебных меток.

    fingerprint случайный при каждой доставке: каждое срабатывание — новая карточка,
    идентификатор не связан с именем сценария.
    """
    moment = (starts_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": alertname, "service": service},
                "startsAt": moment.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "endsAt": "0001-01-01T00:00:00Z",
                "fingerprint": fingerprint or uuid.uuid4().hex,
            }
        ],
    }


# --------------------------------------------------------------------------------------
# Ожидание готовности и освобождения обработчика
# --------------------------------------------------------------------------------------


def wait_healthy(client: Client, timeout_s: float = HEALTHY_TIMEOUT_S, progress=None) -> dict:
    """Ждёт status=ok и worker.ready: модель загружается с холодного диска дольше минуты."""
    say = progress or (lambda _: None)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            health = client.get("/healthz")
            if health.get("status") == "ok" and health.get("worker", {}).get("ready"):
                return health
        except ClientError:
            pass
        if time.monotonic() >= deadline:
            raise LauncherError(f"приложение не стало готовым за {timeout_s:g} с")
        say("жду готовности приложения")
        time.sleep(1.0)


def wait_worker_idle(client: Client, timeout_s: float = WORKER_IDLE_TIMEOUT_S) -> None:
    """Данные следующего сценария отправляются, только когда обработчик освободился: данные не смешиваются."""
    deadline = time.monotonic() + timeout_s
    while True:
        health = client.get("/healthz")
        if health.get("status") == "ok" and health.get("worker", {}).get("running", 0) == 0:
            return
        if time.monotonic() >= deadline:
            raise LauncherError(
                f"обработчик не освободился за {timeout_s:g} с — продолжение смешало бы данные сценариев"
            )
        time.sleep(POLL_INTERVAL_S)


# --------------------------------------------------------------------------------------
# Управление стендом: compose и внешний режим
# --------------------------------------------------------------------------------------


def run_compose(project_dir: Path, args: list[str], extra_env: dict, *, capture: bool = False) -> str:
    """Единая точка вызова docker compose: тесты подменяют только эту функцию."""
    completed = subprocess.run(
        [
            "docker", "compose",
            "-f", str(project_dir / "docker-compose.yml"),
            "--project-directory", str(project_dir),
            *args,
        ],
        check=True,
        env={**os.environ, **extra_env},
        text=True,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    return completed.stdout


def compose_env(environment: dict) -> dict:
    """Переменные окружения сервиса copilot для окружения сценария; отказы — через недоступные адреса."""
    env = {"PROMETHEUS_MODE": "replay", "GITLAB_MODE": "replay", "REPLAY_FILE": CONTAINER_REPLAY_PATH}
    if environment.get("prometheus") == "down":
        env.update(PROMETHEUS_MODE="live", PROMETHEUS_URL="http://127.0.0.1:9")
    if environment.get("gitlab") == "down":
        env.update(GITLAB_MODE="live", GITLAB_URL="http://127.0.0.1:9", GITLAB_TOKEN="fault")
    if environment.get("model") == "down":
        env["OLLAMA_URL"] = "http://127.0.0.1:9"
    return env


# Отпечаток внутри контейнера: версия приложения, APP_COMMIT образа и хэши промпта и правил.
CONTAINER_FINGERPRINT_SCRIPT = (
    "import hashlib, json\n"
    "from pathlib import Path\n"
    "import app.config as config\n"
    "from app.llm.prompt import SYSTEM_PROMPT\n"
    "files = ('app/llm/causes.py', 'app/llm/grounding.py', 'app/llm/validate.py', 'app/llm/prompt.py')\n"
    "rules = hashlib.sha256("
    "''.join(Path(name).read_text(encoding='utf-8') for name in files).encode('utf-8')).hexdigest()[:12]\n"
    "print(json.dumps({"
    "'version': config.APP_VERSION, "
    "'commit': __import__('os').environ.get('APP_COMMIT') or None, "
    "'prompt_sha256': hashlib.sha256(SYSTEM_PROMPT.encode('utf-8')).hexdigest()[:12], "
    "'rules_sha256': rules}))"
)

RULES_FILES = ("app/llm/causes.py", "app/llm/grounding.py", "app/llm/validate.py", "app/llm/prompt.py")


def _git_output(repo: Path, args: tuple[str, ...]) -> str | None:
    """Единая small-функция для git-команд хоста (только чтение)."""
    try:
        completed = subprocess.run(("git", *args), cwd=str(repo), capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout if completed.returncode == 0 else None


def host_git_info(repo: Path = REPO) -> dict:
    """Коммит и признак незакоммиченных изменений в рабочем каталоге на хосте; git недоступен — None."""
    commit = _git_output(repo, ("rev-parse", "HEAD"))
    status = _git_output(repo, ("status", "--porcelain"))
    return {"git_commit": commit.strip() or None if commit is not None else None,
            "git_dirty": bool(status.strip()) if status is not None else None}


def local_fingerprint(repo: Path = REPO) -> dict:
    """Хэши промпта и правил из локальной выгрузки; версия приложения из app.config."""
    import app.config as app_config
    from app.llm.prompt import (
        SYSTEM_PROMPT,  # локальный импорт: без него лаунчеру приложение не нужно
    )

    rules = hashlib.sha256(
        "".join((repo / name).read_text(encoding="utf-8") for name in RULES_FILES).encode("utf-8")
    ).hexdigest()[:12]
    return {
        "version": getattr(app_config, "APP_VERSION", None),
        "prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:12],
        "rules_sha256": rules,
    }


class ComposeStand:
    """Стенд в compose: применение окружения сценария перезапуском copilot, возврат к stand/.env."""

    def __init__(self, client: Client, repo: Path = REPO, wait_timeout_s: float = HEALTHY_TIMEOUT_S, progress=None):
        self.client = client
        self.repo = repo
        self.project_dir = repo / "stand"
        self.wait_timeout_s = wait_timeout_s
        self.progress = progress or (lambda _: None)

    def _compose(self, args: tuple[str, ...], extra_env: dict, capture: bool = False) -> str:
        return run_compose(self.project_dir, list(args), extra_env, capture=capture)

    # Ключи окружения сценария, которые обязаны попасть в итоговую конфигурацию Compose. Токен в перечень
    # не входит: его значение не выводится и не сравнивается.
    CONFIG_KEYS = ("PROMETHEUS_MODE", "PROMETHEUS_URL", "GITLAB_MODE", "GITLAB_URL", "REPLAY_FILE", "OLLAMA_URL")

    def check_environment(self, environment: dict) -> None:
        """Compose воспроизводит любой допустимый отказ окружения — ограничений нет."""

    def verify_environment(self, environment: dict) -> None:
        """Итоговая конфигурация Compose содержит переменные окружения сценария.

        Compose может проигнорировать переданную переменную, если она не подставлена в docker-compose.yml:
        тогда отказ источника не случился бы, а карточка выглядела бы как настоящая. Проверка до запуска.
        """
        expected = compose_env(environment)
        try:
            effective = json.loads(self._compose(("config", "--format", "json"), expected, capture=True))
            effective = effective["services"]["copilot"]["environment"]
        except (ValueError, KeyError, TypeError) as exc:
            raise LauncherError("не удалось разобрать итоговую конфигурацию Compose (docker compose config)") from exc
        # Сверяются только ключи, заданные окружением сценария; остальные берутся из stand/.env.
        ignored = [key for key in self.CONFIG_KEYS if key in expected and str(effective.get(key)) != expected[key]]
        if ignored:
            raise LauncherError(
                "Compose не подставляет переменные окружения: " + ", ".join(ignored)
                + " — проверьте stand/docker-compose.yml (${...} в environment сервиса copilot)"
            )

    def apply(self, environment: dict) -> None:
        """Перезапускает copilot с явными переменными; возвращает управление после готовности модели."""
        self.verify_environment(environment)
        self._compose(("up", "-d", "--wait", "copilot"), compose_env(environment))
        wait_healthy(self.client, self.wait_timeout_s, self.progress)

    def restore(self) -> None:
        """Возвращает конфигурацию из stand/.env (без дополнительных переменных) и ждёт готовности."""
        self._compose(("up", "-d", "--wait", "copilot"), {})
        wait_healthy(self.client, self.wait_timeout_s, self.progress)

    def current_modes(self) -> dict:
        return dict(self.client.get("/healthz")["sources"])

    def fingerprint(self) -> dict:
        """Отпечаток: версия и APP_COMMIT из контейнера; при сбое — /healthz и локальная выгрузка."""
        try:
            output = self._compose(
                ("exec", "-T", "copilot", "python", "-c", CONTAINER_FINGERPRINT_SCRIPT), {}, capture=True
            )
            lines = [line for line in output.splitlines() if line.strip().startswith("{")]
            data = json.loads(lines[-1]) if lines else None
            source = "container"
        except Exception:
            data, source = None, "local"
        if data is None:
            try:
                app_info = self.client.get("/healthz").get("app") or {}
            except ClientError:
                app_info = {}
            local = local_fingerprint(self.repo)
            data = {
                "version": app_info.get("version") or local["version"],
                "commit": app_info.get("commit"),
                "prompt_sha256": local["prompt_sha256"],
                "rules_sha256": local["rules_sha256"],
            }
        return {**data, "fingerprint_source": source, **host_git_info(self.repo)}


class ExternalStand:
    """Приложение запущено снаружи (--base): перезапусков нет, отказы окружения запрещены."""

    def __init__(self, client: Client, repo: Path = REPO) -> None:
        self.client = client
        self.repo = repo

    def check_environment(self, environment: dict) -> None:
        """Внешний режим не управляет стендом: отказы окружения объявляются до начала прогона."""
        faults = sorted(
            f"{key}={value}" for key, value in environment.items() if value != ENVIRONMENT_DEFAULTS[key]
        )
        if faults:
            raise LauncherError(
                "внешний режим (--base) не управляет окружением стенда, отказы источников недопустимы: "
                + ", ".join(faults)
            )

    def apply(self, environment: dict) -> None:
        self.check_environment(environment)

    def restore(self) -> None:
        pass  # перезапусков не было — возвращать нечего

    def current_modes(self) -> dict:
        return dict(self.client.get("/healthz")["sources"])

    def fingerprint(self) -> dict:
        """Отпечаток из локальной выгрузки (документированное ограничение внешнего режима)."""
        local = local_fingerprint(self.repo)
        try:
            app_info = self.client.get("/healthz").get("app") or {}
        except ClientError:
            app_info = {}
        data = {
            "version": app_info.get("version") or local["version"],
            "commit": app_info.get("commit"),
            "prompt_sha256": local["prompt_sha256"],
            "rules_sha256": local["rules_sha256"],
            "fingerprint_source": "local",
        }
        return {**data, **host_git_info(self.repo)}


def model_digest(ollama_url: str, model_version: str | None, timeout: float = 3.0) -> str | None:
    """Digest модели по данным Ollama: /api/show, а в версиях без него — список моделей /api/tags.

    Сервер недоступен или модель не найдена — None.
    """
    if not model_version:
        return None
    client = Client(ollama_url, timeout=timeout)
    try:
        status, data = client.post("/api/show", {"model": model_version})
        if status == 200 and isinstance(data, dict):
            info = data.get("model_info") or {}
            found = data.get("digest") or info.get("general.digest")
            if found:
                return str(found)
        for model in client.get("/api/tags").get("models") or []:
            # Карточка хранит версию с квантованием (model:tag-q4_K_M); сравниваем по префиксу.
            if str(model.get("model", "")) == model_version or str(model.get("name", "")).startswith(model_version):
                return str(model.get("digest")) if model.get("digest") else None
    except ClientError:
        return None
    return None


# --------------------------------------------------------------------------------------
# Прогон набора
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class RunOutcome:
    """Итог прогона: метаданные, результаты, каталог, признак полноты и возврата стенда."""

    meta: dict
    results: list[dict]
    run_dir: Path
    complete_run: bool
    restored: bool
    # Ошибка, остановившая прогон (не ошибка отдельного сценария): стенд не переключился, обработчик занят.
    fatal: str | None = None


def make_run_dir(out_dir: Path, moment: datetime, set_name: str) -> Path:
    """Каталог прогона с меткой UTC; существующий не перезаписывается — добавляется суффикс."""
    base = Path(out_dir) / f"{moment:%Y%m%d-%H%M%S}_{set_name}"
    run_dir, suffix = base, 1
    while run_dir.exists():
        run_dir = base.with_name(f"{base.name}-{suffix}")
        suffix += 1
    run_dir.mkdir(parents=True)
    return run_dir


# Содержимое карточки для сверки «не изменена»: без времени обработки и счётчика повторных доставок
# (его меняет сам Alertmanager стенда, а не инструмент).
CARD_KEYS = ("status", "model_answer", "grounding", "hypothesis", "explanation", "missing", "next_step",
             "decision", "sources")


def card_fingerprint(card: dict) -> str:
    facts = [[fact.get("id"), fact.get("text"), fact.get("value")] for fact in card.get("facts") or []]
    payload = {key: card.get(key) for key in CARD_KEYS}
    payload["facts"] = facts
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def snapshot_cards(client: Client) -> dict:
    """Снимок существующих карточек по отдельным запросам: id → отпечаток содержимого.

    Список отдаёт лишь последние 50 карточек, поэтому наибольший ID берётся из него, а затем опрашивается
    каждый ID до него: ответ 404 означает, что карточки с таким ID нет.
    """
    top = max((int(card["id"]) for card in client.get("/api/alerts")), default=0)
    snapshot: dict[str, str] = {}
    for card_id in range(1, top + 1):
        try:
            snapshot[str(card_id)] = card_fingerprint(client.get(f"/api/alerts/{card_id}"))
        except ClientError as exc:
            if "HTTP 404" not in str(exc):
                raise
    return snapshot


def cards_unchanged(before: dict, after: dict) -> dict:
    """Сверка по всем снятым ID. Пустой снимок — карточек до прогона не было, проверка не выполнялась."""
    changed = sorted(card_id for card_id, mark in before.items() if card_id in after and after[card_id] != mark)
    gone = sorted(card_id for card_id in before if card_id not in after)
    return {"checked": len(before), "changed": changed, "gone": gone,
            "unchanged": bool(before) and not changed and not gone}


def source_modes_from_card(card: dict | None) -> dict | None:
    """Режимы источников, записанные в карточке на момент анализа."""
    if not card:
        return None
    modes = {source.get("source"): source.get("mode") for source in card.get("sources") or []}
    return modes or None


def model_from_results(results: list[dict]) -> dict:
    """Версия модели и параметры генерации из карточек (берём первую карточку с ответом модели)."""
    for result in results:
        model = (result.get("card") or {}).get("model")
        if model:
            params = model.get("params") or {}
            return {
                "version": model.get("version"),
                "params": {key: params.get(key) for key in GENERATION_PARAM_KEYS},
            }
    return {"version": None, "params": {key: None for key in GENERATION_PARAM_KEYS}}


def _base_result(scenario: Scenario) -> dict:
    return {
        "scenario_id": scenario.id,
        "input": scenario.input,
        "environment": dict(scenario.environment),
        "delivered": False,
        "error": None,
        "error_detail": None,
        "timed_out": False,
        "analysis_id": None,
        "card_url": None,
        "repeat_check": None,
        "source_check": None,
        "card": None,
        "source_modes": None,
    }


def verify_sources(result: dict, environment: dict) -> dict:
    """Статусы источников карточки соответствуют окружению сценария, от отказавших фактов нет.

    Одного итога INSUFFICIENT мало: отказ мог не воспроизвестись (например, Compose проигнорировал адрес).
    Проверяются реальные статусы источников карточки и факты в ней.
    """
    card = result.get("card")
    if not card:
        return {"ok": True, "problems": [], "checked": False}
    sources = {source.get("source"): source.get("status") for source in card.get("sources") or []}
    fact_sources = {fact.get("source") for fact in card.get("facts") or []}
    problems = []
    for source in ("prometheus", "gitlab"):
        expected = "error" if environment.get(source) == "down" else "ok"
        if sources.get(source) != expected:
            problems.append(f"{source}: статус {sources.get(source)!r}, ожидался «{expected}»")
        if expected == "error" and source in fact_sources:
            problems.append(f"{source}: источник отказал, но в карточке есть его факты")
    return {"ok": not problems, "problems": problems, "checked": True}


def _deliver(client: Client, payload: dict) -> tuple[dict | None, str | None, str | None]:
    """POST webhook: (item, ошибка, подробности). 503/400 и пустой items — ошибка доставки сценария."""
    status, body = client.post("/webhooks/alertmanager", payload)
    if status != 200:
        detail = json.dumps(body, ensure_ascii=False)[:300]
        return None, "delivery_error", f"HTTP {status}: {detail}"
    items = body.get("items") or []
    if not items:
        return None, "delivery_error", (
            f"нет сохранённых алертов: skipped={body.get('skipped')}, failed={body.get('failed')}"
        )
    return items[0], None, None


def await_terminal(client: Client, analysis_id, timeout_s: float) -> tuple[dict | None, bool, str | None]:
    """Опрашивает карточку до конечного статуса: (карточка, истёк ли тайм-аут, последняя ошибка)."""
    deadline = time.monotonic() + timeout_s
    card, error = None, None
    while True:
        try:
            card = client.get(f"/api/alerts/{analysis_id}")
            error = None
        except ClientError as exc:
            error = str(exc)[:300]
        if card is not None and card.get("status") in TERMINAL_STATUSES:
            return card, False, None
        if time.monotonic() >= deadline:
            return card, True, error
        time.sleep(POLL_INTERVAL_S)


def repeat_delivery_check(client: Client, payload: dict, analysis_id) -> dict:
    """Повторная доставка того же уведомления: прежний ID, created=false, repeat_count=1, без нового анализа."""
    status, body = client.post("/webhooks/alertmanager", payload)
    items = body.get("items") or []
    created = items[0].get("created") if items else None
    same_id = bool(items) and items[0].get("id") == analysis_id and created is False
    repeat_count = None
    try:
        card = client.get(f"/api/alerts/{analysis_id}")
        repeat_count = card.get("alert", {}).get("repeat_count")
    except ClientError:
        pass
    return {"same_id": same_id, "created": created, "repeat_count": repeat_count,
            "ok": status == 200 and same_id and repeat_count == 1}


def _execute_scenario(scenario: Scenario, client: Client, timeout_s: float, result: dict) -> None:
    """Доставка одного сценария: webhook, ожидание итога, проверка повторной доставки."""
    payload = build_webhook(scenario.data["alertname"], scenario.data.get("service") or "payment")
    item, error, detail = _deliver(client, payload)
    if item is None:
        result["error"], result["error_detail"] = error, detail
        return
    result["delivered"] = True
    result["analysis_id"] = item.get("id")
    result["card_url"] = item.get("url")
    card, timed_out, poll_error = await_terminal(client, item["id"], timeout_s)
    result["timed_out"] = timed_out
    result["card"] = card
    result["source_modes"] = source_modes_from_card(card)
    if timed_out:
        result["error"], result["error_detail"] = "timeout", poll_error
    if card is not None and card.get("status") in TERMINAL_STATUSES:
        # Повторная доставка проверяется только после конечного статуса и не запускает второй анализ.
        result["repeat_check"] = repeat_delivery_check(client, payload, item["id"])
        result["source_check"] = verify_sources(result, scenario.environment)
        if not result["source_check"]["ok"]:
            # Итог получен при другом окружении: результат сценария недействителен.
            result["error"], result["error_detail"] = "fault_not_applied", "; ".join(result["source_check"]["problems"])


def _scenario_line(result: dict) -> str:
    """Прогресс по сценарию: итог, время, класс, повтор."""
    if not result["delivered"]:
        return f"{result['scenario_id']}: ошибка доставки — {result['error_detail']}"
    card = result.get("card") or {}
    hypothesis_class = (card.get("hypothesis") or {}).get("class") or "—"
    tail = " ТАЙМ-АУТ" if result["timed_out"] else ""
    if result.get("error") == "fault_not_applied":
        tail += " ИСТОЧНИКИ НЕ СОВПАЛИ: " + str(result.get("error_detail"))
    repeat = result.get("repeat_check") or {}
    return (
        f"{result['scenario_id']}: {card.get('status')} за {card.get('elapsed_ms')} мс, "
        f"класс {hypothesis_class}, повторов {repeat.get('repeat_count')}, повтор ok={repeat.get('ok')}{tail}"
    )


def _restore_and_verify(stand, modes_before: dict) -> tuple[bool, dict | None]:
    """Возвращает стенд к исходной конфигурации и сверяет режимы источников."""
    try:
        stand.restore()
        modes_after = stand.current_modes()
    except Exception:
        return False, None
    return modes_after == modes_before, modes_after


def run_set(
    *,
    manifest_path,
    client: Client,
    stand,
    replay_path,
    out_dir,
    timeout_s: float = 120.0,
    only: list[str] | None = None,
    progress=None,
    ollama_url: str = "http://127.0.0.1:11434",
) -> RunOutcome:
    """Прогоняет набор последовательно: подготовка данных → webhook → ожидание итога → сохранение.

    До любых действий со стендом проверяются ограничения режима (внешний режим не делает отказов)
    и захватывается нейтральный файл. Ошибка одного сценария не останавливает остальные; стенд
    возвращается к исходной конфигурации, пишется results.json — даже при прерывании, — и только
    созданный этим запуском файл удаляется.
    """
    say = progress or (lambda _: None)
    manifest = load_manifest(Path(manifest_path))
    scenarios = manifest["scenarios"]
    if only:
        wanted = [part.strip() for part in only if part.strip()]
        known = {scenario.id for scenario in scenarios}
        absent = [scenario_id for scenario_id in wanted if scenario_id not in known]
        if absent:
            raise LauncherError(f"в наборе нет сценариев: {', '.join(absent)}")
        scenarios = [scenario for scenario in scenarios if scenario.id in set(wanted)]
    for scenario in scenarios:
        stand.check_environment(scenario.environment)

    replay_path = Path(replay_path)
    created_dir = claim_replay_path(replay_path)
    try:
        return _run_scenarios(
            manifest, scenarios, stand, client, replay_path, out_dir, timeout_s, say, ollama_url,
            partial=bool(only), created_dir=created_dir,
        )
    finally:
        # Удаляется только файл, созданный этим запуском (захвачен монопольно выше).
        remove_replay_file(replay_path, created_dir)


def _run_scenarios(
    manifest: dict,
    scenarios: list[Scenario],
    stand,
    client: Client,
    replay_path: Path,
    out_dir,
    timeout_s: float,
    say,
    ollama_url: str,
    *,
    partial: bool,
    created_dir: bool,
) -> RunOutcome:
    """Тело прогона после захвата нейтрального файла; вызывается только из run_set."""
    started = datetime.now(timezone.utc)
    run_dir = make_run_dir(Path(out_dir), started, manifest["name"])
    say(f"каталог прогона: {run_dir}")

    modes_before = stand.current_modes()
    cards_before = snapshot_cards(client)
    results: list[dict] = []
    interrupted = False
    fatal: str | None = None
    current_env: dict | None = None
    try:
        for scenario in scenarios:
            # Данные следующего сценария — только после итога предыдущего и освобождения обработчика.
            wait_worker_idle(client)
            if scenario.environment != current_env:
                say(f"{scenario.id}: применяю окружение {scenario.environment}")
                stand.apply(scenario.environment)
                current_env = dict(scenario.environment)
            write_replay_file(replay_path, scenario.data)
            result = _base_result(scenario)
            try:
                _execute_scenario(scenario, client, timeout_s, result)
            except ClientError as exc:
                result["error"], result["error_detail"] = "client_error", str(exc)[:500]
            results.append(result)
            say(_scenario_line(result))
    except (KeyboardInterrupt, SystemExit):
        interrupted = True
        say("прогон прерван: сохраняю частичные результаты как неполный прогон")
    except Exception as exc:
        # Сбой стенда (не отдельного сценария): продолжать нельзя — данные сценариев смешались бы.
        # Оставшиеся сценарии остаются без результата и входят в отчёт как отсутствующие.
        interrupted, fatal = True, f"{type(exc).__name__}: {exc}"[:500]
        say(f"прогон остановлен: {fatal}")
    finally:
        restored, modes_after = _restore_and_verify(stand, modes_before)
        try:
            cards_check: dict | None = cards_unchanged(cards_before, snapshot_cards(client))
        except ClientError:
            cards_check = None
        try:
            fingerprint = stand.fingerprint()
        except Exception as exc:  # отпечаток полезен, но не обязателен
            fingerprint = {"error": f"{type(exc).__name__}: {exc}"}
        finished = datetime.now(timezone.utc)
        model = model_from_results(results)
        meta = {
            "tool": TOOL_VERSION,
            "stand": type(stand).__name__,
            "dataset": {
                "name": manifest["name"],
                "kind": manifest["kind"],
                "id": dataset_id(scenarios),
                "count": len(scenarios),
                # Частичный прогон (--only): выбранные ID сохранены, вывод о приёмке по нему не делается.
                "partial": partial,
                "scenarios": [
                    {"id": scenario.id, "input": scenario.input, "environment": dict(scenario.environment)}
                    for scenario in scenarios
                ],
            },
            "started_at_utc": started.isoformat(),
            "started_at_local": started.astimezone().isoformat(),
            "finished_at_utc": finished.isoformat(),
            "finished_at_local": finished.astimezone().isoformat(),
            "duration_s": round((finished - started).total_seconds(), 1),
            "app": fingerprint,
            "model": {"version": model["version"], "digest": model_digest(ollama_url, model["version"])},
            "generation_params": model["params"],
            "modes_before": modes_before,
            "modes_after": modes_after,
            "restored": restored,
            # Сверка существующих карточек по отдельному запросу каждого ID; None — проверить не удалось.
            "existing_cards_check": cards_check,
            "existing_cards_unchanged": None if cards_check is None else cards_check["unchanged"],
            "interrupted": interrupted,
            "fatal_error": fatal,
            "per_analysis_timeout_s": timeout_s,
            "replay_path": str(replay_path),
            "source_modes": {result["scenario_id"]: result["source_modes"] for result in results},
        }
        (run_dir / "results.json").write_text(
            json.dumps({"meta": meta, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        say(f"результаты: {run_dir / 'results.json'}")
    complete = not interrupted and all(
        result["delivered"] and not result["timed_out"] and result["error"] is None for result in results
    )
    return RunOutcome(
        meta=meta, results=results, run_dir=run_dir, complete_run=complete, restored=restored, fatal=fatal
    )
