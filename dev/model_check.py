"""Проверка локальной модели на отладочных примерах и, по желанию, на фактах живых карточек.

Только для настройки и выбора модели, не для оценки качества; контрольный набор из 20 сценариев
не используется. Для каждой модели и каждой попытки выполняется ровно тот же путь, что в сервисе:
тот же вход (включая статус отключённого Loki), тот же промпт и параметры, та же проверка схемы
и та же проверка обоснования.

    python dev/model_check.py --model qwen2.5:3b-instruct --runs 10 --out local-results/3b
    python dev/model_check.py --model qwen2.5:7b-instruct --runs 10 --out local-results/7b
    python dev/model_check.py --cards 51:resources,52:pipeline --out local-results/live
    python dev/model_check.py --order reverse --out local-results/3b-reverse   # чувствительность к порядку
    python dev/order_report.py local-results/*.json                              # таблица по порядкам фактов

Что фиксируется, чтобы сравнение было честным:
- одно время T для всех входов, моделей и попыток (в сервисе T — время начала срабатывания);
- хеш нормализованного входа: у двух моделей и у всех попыток одного входа он одинаковый;
- модель и её версия по данным сервера, параметры генерации, результат каждой попытки;
- класс, валидность и обоснование оцениваются раздельно. Повтор одного входа — не отдельный
  инцидент: сводка считается по входам.

Роль модели (сколько ей действительно оставлено выбрать): для каждого входа считаются кандидаты,
отобранные сервером (сколько причин и сколько классов), и два детерминированных выбора без модели —
«первый кандидат» и «самый сильный признак». Сравнение показывает, что решает сервер, а что модель.

Пишет два файла: <out>.json (каждая попытка) и <out>.md (сводка).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# В Git Bash и при перенаправлении вывода Python по умолчанию пишет в кодировке локали,
# а терминал ждёт UTF-8: кириллица превращается в кракозябры.
if sys.platform == "win32" and (os.environ.get("MSYSTEM") or not sys.stdout.isatty()):
    sys.stdout.reconfigure(encoding="utf-8")

from app.collectors import collect_all  # noqa: E402
from app.collectors.types import SourceResult  # noqa: E402
from app.config import CLASS_CODES, Settings  # noqa: E402
from app.db import parse_iso  # noqa: E402
from app.facts import FactDraft, build_fact_drafts, minutes_before  # noqa: E402
from app.llm.causes import CAUSES  # noqa: E402
from app.llm.grounding import check as check_grounding  # noqa: E402
from app.llm.grounding import evidence_rank  # noqa: E402
from app.llm.ollama import ModelError, chat, warmup  # noqa: E402
from app.llm.prompt import DEFAULT_ORDER, FACT_ORDERS, SYSTEM_PROMPT, build_messages  # noqa: E402
from app.llm.validate import evaluate  # noqa: E402

# Единое время начала срабатывания для всех входов, моделей и попыток.
FIXED_T = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)

# имя → (тип алерта, ожидаемый исход). d0* — примеры комплекта в dev/, c* — отладочные случаи в dev/cases.
EXAMPLES = {
    "d01": ("HighHttp5xx", "resources"),
    "d02": ("DeployFailed", "pipeline"),
    "d03": ("HighHttp5xx", "dependency"),
    "d04": ("DeployFailed", "config"),
    "d05": ("HighHttp5xx", "insufficient"),
    "c1_old_cancel_plus_oom": ("HighHttp5xx", "resources"),
    "c2_memory_full_disk_ok": ("HighHttp5xx", "resources"),
    "c3_bank_timeouts_normal_resources": ("HighHttp5xx", "dependency"),
    "c4_only_5xx": ("HighHttp5xx", "insufficient"),
}
# Отладочный набор инструмента оценки: входы — в evaluation/scenarios/debug, ожидаемый исход — в отдельном
# файле разметки. Сценарии с отказом окружения (SOURCE_SKIP) запускает только инструмент оценки.
DEBUG_DIR = ROOT / "evaluation" / "scenarios" / "debug"
DEBUG_LABELS = ROOT / "evaluation" / "labels" / "debug.json"
SOURCE_SKIP = {"neg-04", "neg-05", "neg-06"}
STAT_KEYS = ("attempts", "errors", "invalid", "valid")
# Локальный стенд не ходит через системный прокси (в Windows он берётся из реестра).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def debug_names() -> list[str]:
    if not DEBUG_DIR.is_dir():
        return []
    return sorted(path.stem for path in DEBUG_DIR.glob("*.json") if path.stem not in SOURCE_SKIP)


def default_examples() -> list[str]:
    return list(EXAMPLES) + debug_names()


def resolve_example(name: str) -> tuple[str, str, str, str]:
    """Путь к входу, тип алерта, ожидаемый исход и источник ожидания."""
    if name in EXAMPLES:
        alertname, expected = EXAMPLES[name]
        return str(ROOT / ("dev" if name.startswith("d0") else "dev/cases") / f"{name}.json"), alertname, expected, "dev"
    labels = json.loads(DEBUG_LABELS.read_text(encoding="utf-8")) if DEBUG_LABELS.is_file() else {}
    label = labels.get(name)
    if label is None:
        raise SystemExit(f"У отладочного сценария {name} нет ни записи в EXAMPLES, ни метки в {DEBUG_LABELS}")
    path = DEBUG_DIR / f"{name}.json"
    alertname = json.loads(path.read_text(encoding="utf-8"))["alertname"]
    if label.get("refusal"):
        expected = "insufficient"
    elif label.get("class"):
        expected = CLASS_CODES.get(label["class"], label["class"])
    else:
        raise SystemExit(f"У сценария {name} метка без класса и без отказа — для прямой проверки модели не годится")
    return str(path), alertname, expected, "debug"


@dataclass(slots=True)
class Input:
    name: str
    expected: str  # код класса или insufficient
    alertname: str
    messages: list[dict]
    drafts: dict[str, FactDraft]

    @property
    def input_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.messages, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


async def example_input(name: str, order: str) -> Input:
    """Тот же вход, что сервис строит в режиме replay: те же сборщики, тот же отключённый Loki."""
    path, alertname, expected, _ = resolve_example(name)
    settings = Settings(_env_file=None, prometheus_mode="replay", gitlab_mode="replay", loki_mode="off", replay_file=path)
    results = await collect_all(SimpleNamespace(settings=settings), FIXED_T)
    assert all(result.status == "ok" for result in results if result.source != "loki"), name
    drafts = build_fact_drafts(results, FIXED_T)
    for index, draft in enumerate(drafts, start=1):
        draft.key = f"F{index}"
    messages = build_messages(alertname, "payment", FIXED_T, results, drafts, order)
    return Input(name, expected, alertname, messages, {draft.key: draft for draft in drafts})


def card_input(card: dict, expected: str, order: str = DEFAULT_ORDER) -> Input:
    """Запрос из сохранённых фактов и статусов источников карточки — только по структурированным полям API."""
    drafts = []
    for fact in card["facts"]:
        draft = FactDraft(source=fact["source"], time_label=fact["period"], text=fact["text"])
        if fact["source"] == "prometheus":
            draft.metric, draft.value, draft.unit = fact["metric"], fact["value"], fact["unit"]
            draft.window = {"[T−15м, T]": "15m", "[T−60м, T]": "60m"}.get(fact["period"])
            draft.estimate = bool(fact.get("estimate"))
            draft.interval_start = parse_iso(fact["interval"]["from"])
            draft.interval_end = parse_iso(fact["interval"]["to"])
        else:
            event = fact.get("event")
            if not event:
                raise SystemExit(
                    f"У факта {fact['id']} карточки {card['id']} нет структурированных полей события: она создана "
                    "до миграции 0002. Возьмите карточку, созданную после обновления."
                )
            draft.kind, draft.status, draft.detail = event["kind"], event["status"], event["detail"]
            draft.observed_at = parse_iso(fact["observed_at"])
            draft.created_at = parse_iso(event.get("created_at")) or draft.observed_at
            draft.finished_at = parse_iso(event.get("finished_at")) or draft.observed_at
        draft.key = fact["id"]
        drafts.append(draft)
    sources = [
        SourceResult(s["source"], s["status"], s["mode"], reason=s["reason"], notes=list(s["notes"]))
        for s in card["sources"]
    ]
    reference = parse_iso(card["reference_at"])
    messages = build_messages(card["alert"]["alertname"], card["alert"]["service"], reference, sources, drafts, order)
    return Input(f"карточка {card['id']}", expected, card["alert"]["alertname"], messages, {d.key: d for d in drafts})


def load_cards(spec: str | None, base: str, order: str) -> list[Input]:
    inputs = []
    for item in (spec or "").split(","):
        if not item:
            continue
        card_id, expected = item.split(":", 1)
        with OPENER.open(f"{base.rstrip('/')}/api/alerts/{card_id}", timeout=10) as response:
            inputs.append(card_input(json.load(response), expected, order))
    return inputs


def model_details(settings: Settings) -> dict:
    """Версия модели по данным сервера (семейство, размер, квантование, digest)."""
    try:
        request = urllib.request.Request(
            settings.ollama_url.rstrip("/") + "/api/show",
            data=json.dumps({"model": settings.ollama_model}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with OPENER.open(request, timeout=10) as response:
            body = json.load(response)
        details = body.get("details") or {}
        # В ряде версий Ollama /api/show не отдаёт digest — берём из списка моделей.
        digest = body.get("digest") or details.get("digest")
        if not digest:
            with OPENER.open(settings.ollama_url.rstrip("/") + "/api/tags", timeout=10) as response:
                digest = next((m.get("digest") for m in json.load(response).get("models") or []
                               if str(m.get("model", "")).startswith(settings.ollama_model)), None)
        return {
            "requested": settings.ollama_model,
            "digest": digest,
            "family": details.get("family"),
            "parameter_size": details.get("parameter_size"),
            "quantization_level": details.get("quantization_level"),
        }
    except OSError:
        return {"requested": settings.ollama_model}


def loaded_vram_mb(settings: Settings) -> int | None:
    """Видеопамять загруженной модели по данным сервера (api/ps), МБ."""
    try:
        with OPENER.open(settings.ollama_url.rstrip("/") + "/api/ps", timeout=10) as response:
            models = json.load(response).get("models") or []
        loaded = [m for m in models if str(m.get("name", "")).startswith(settings.ollama_model)]
        return round(loaded[0]["size_vram"] / 1024 / 1024) if loaded else None
    except (OSError, KeyError, TypeError):
        return None


def generation_speed(attempts: list[dict]) -> float | None:
    tokens = sum(a["eval_count"] or 0 for a in attempts)
    ms = sum(a["eval_ms"] or 0 for a in attempts)
    return round(tokens / (ms / 1000), 1) if ms else None


# ---- Роль модели: кандидаты сервера и детерминированный выбор без модели -----------------------------

def strength(cause_code: str, draft: FactDraft, reference: datetime) -> float:
    """Сила признака — тот же приоритет, каким сервер упорядочивает кандидатов в запросе."""
    return evidence_rank(cause_code, draft, reference)


def candidate_profile(item: Input) -> dict:
    """Кандидаты, отобранные сервером, и два детерминированных выбора из них."""
    reference = parse_iso(json.loads(item.messages[1]["content"])["alert"]["starts_at"])
    candidates = json.loads(item.messages[1]["content"])["candidates"]
    profile = {
        "count": len(candidates),
        "causes": [c["cause"] for c in candidates],
        "classes": list(dict.fromkeys(CAUSES[c["cause"]].hypothesis_class for c in candidates)),
    }
    if candidates:
        by_key = {c["cause"]: [item.drafts[key] for key in c["fact_ids"]] for c in candidates}
        scores = {code: max(strength(code, draft, reference) for draft in drafts) for code, drafts in by_key.items()}
        best = max(scores.values())
        profile["deterministic"] = {
            "first": candidates[0]["cause"],
            "strongest": next(code for code in profile["causes"] if scores[code] == best),
            "scores": scores,
        }
    return profile


def role_summary(summary: dict[str, dict]) -> dict:
    """Сколько входов оставлено на выбор модели и насколько её выбор совпадает с детерминированным."""
    rows = list(summary.values())
    multi = [row for row in rows if row["candidates"]["count"] >= 2]
    return {
        "inputs": len(rows),
        "no_candidates": sum(1 for row in rows if row["candidates"]["count"] == 0),
        "single_candidate": sum(1 for row in rows if row["candidates"]["count"] == 1),
        "several_candidates": len(multi),
        "several_single_class": sum(1 for row in multi if len(row["candidates"]["classes"]) == 1),
        "several_multi_class": sum(1 for row in multi if len(row["candidates"]["classes"]) >= 2),
        "model_agrees_with_first": _share(rows, "first"),
        "model_agrees_with_strongest": _share(rows, "strongest"),
        "model_class_accuracy": _accuracy(rows, "class_matches"),
        "first_class_accuracy": _accuracy(rows, "first_matches"),
        "strongest_class_accuracy": _accuracy(rows, "strongest_matches"),
    }


def _share(rows: list[dict], policy: str) -> float | None:
    pairs = [(row, row["model_causes"]) for row in rows if row["candidates"]["count"] >= 1]
    total = sum(count for _, counts in pairs for count in counts.values())
    if not total:
        return None
    agreed = sum(count for row, counts in pairs for cause, count in counts.items()
                 if cause == row["candidates"]["deterministic"][policy])
    return round(agreed / total, 3)


def _accuracy(rows: list[dict], key: str) -> float | None:
    attempts = sum(row["attempts"] for row in rows)
    return round(sum(row[key] for row in rows) / attempts, 3) if attempts else None


async def run(settings: Settings, runs: int, inputs: list[Input], order: str) -> tuple[list[dict], dict]:
    info = await warmup(settings)
    details = model_details(settings)
    attempts: list[dict] = []
    for item in inputs:
        profile = candidate_profile(item)
        reference = parse_iso(json.loads(item.messages[1]["content"])["alert"]["starts_at"])
        for attempt in range(1, runs + 1):
            record = {
                "input": item.name,
                "input_hash": item.input_hash,
                "expected": item.expected,
                "attempt": attempt,
                "model": details,
                "params": {
                    "temperature": settings.model_temperature, "num_predict": settings.model_num_predict,
                    "num_ctx": settings.model_num_ctx, "seed": settings.model_seed, "format": "json",
                    "stream": False, "fact_order": order,
                },
                "request_ms": None, "eval_count": None, "eval_ms": None, "truncated": False,
                "outcome": None, "grounding": None, "model_text": None, "published_text": None, "error": None,
            }
            try:
                reply = await chat(settings, item.messages)
            except ModelError as exc:
                record["error"] = str(exc)
                attempts.append(record)
                continue
            outcome = evaluate(reply.text, set(item.drafts), None)
            record.update(
                request_ms=reply.params.get("request_ms"), eval_count=reply.params.get("eval_count"),
                eval_ms=reply.params.get("eval_ms"), truncated=reply.params.get("done_reason") == "length",
                model_text=outcome.text,
                outcome={"status": outcome.status, "class": outcome.hypothesis_class, "cause": outcome.cause,
                         "fact_ids": outcome.fact_ids, "explanation": outcome.explanation,
                         "valid": outcome.status != "ERROR"},
            )
            if outcome.status == "READY":
                grounding = check_grounding(outcome.cause, outcome.fact_ids, item.drafts, reference, item.alertname)
                record["grounding"] = grounding.as_dict()
                record["published_text"] = grounding.text if grounding.status == "supported" else None
            attempts.append(record)
    return attempts, {"loaded": info["loaded"], "server_version": info["server_version"],
                      "vram_mb": loaded_vram_mb(settings), **details}


def summarize(attempts: list[dict]) -> dict[str, dict]:
    """По каждому входу: класс, валидность и обоснование — раздельно."""
    summary: dict[str, dict] = {}
    for name in dict.fromkeys(a["input"] for a in attempts):
        rows = [a for a in attempts if a["input"] == name]
        expected = rows[0]["expected"]
        want = CLASS_CODES.get(expected, expected)
        got_classes: dict[str, int] = {}
        model_causes: dict[str, int] = {}
        for row in rows:
            key = "ошибка" if row["error"] else (row["outcome"]["class"] or row["outcome"]["status"].lower()) if row["outcome"] else "—"
            got_classes[key] = got_classes.get(key, 0) + 1
            cause = row["outcome"]["cause"] if row["outcome"] and row["outcome"]["cause"] else "insufficient"
            model_causes[cause] = model_causes.get(cause, 0) + 1
        summary[name] = {
            "expected": want,
            "attempts": len(rows),
            "errors": sum(1 for r in rows if r["error"]),
            "invalid": sum(1 for r in rows if r["outcome"] and not r["outcome"]["valid"]),
            "valid": sum(1 for r in rows if r["outcome"] and r["outcome"]["valid"]),
            "class_matches": sum(
                1 for r in rows if r["outcome"] and (
                    r["outcome"]["status"] == "INSUFFICIENT" if want == "insufficient"
                    else r["outcome"]["class"] == want)),
            "grounding": {
                status: sum(1 for r in rows if r["grounding"] and r["grounding"]["status"] == status)
                for status in ("supported", "contradicted", "unsupported")
            },
            "published": sum(1 for r in rows if r["published_text"]),
            "truncated": sum(1 for r in rows if r.get("truncated")),
            "request_ms_avg": round(sum(r["request_ms"] or 0 for r in rows) / len(rows)) if any(r["request_ms"] for r in rows) else None,
            "got": got_classes,
        }
    return summary


def attach_profiles(summary: dict[str, dict], inputs: list[Input], attempts: list[dict]) -> dict[str, dict]:
    """Кандидаты сервера, детерминированный выбор, причины модели и совпадения — по каждому входу."""
    profiles = {item.name: candidate_profile(item) for item in inputs}
    for name, row in summary.items():
        row["candidates"] = profiles.get(name, {"count": 0, "causes": [], "classes": []})
        deterministic = row["candidates"].get("deterministic") or {}
        counts: dict[str, int] = {}
        for attempt in (a for a in attempts if a["input"] == name):
            cause = attempt["outcome"]["cause"] if attempt["outcome"] and attempt["outcome"]["cause"] else "insufficient"
            counts[cause] = counts.get(cause, 0) + 1
        row["model_causes"] = counts
        want = row["expected"]
        for policy, key in (("first", "first_matches"), ("strongest", "strongest_matches")):
            code = deterministic.get(policy)
            # Без кандидатов детерминированный выбор — отказ; иначе класс выбранной причины.
            row[key] = row["attempts"] if (want == "insufficient" if code is None else CAUSES[code].hypothesis_class == want) else 0
    return summary


def write_outputs(out: Path, model: str, runs: int, order: str, attempts: list[dict], meta: dict, inputs: list[Input]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    summary = attach_profiles(summarize(attempts), inputs, attempts)
    totals = {
        "attempts": len(attempts),
        "errors": sum(1 for a in attempts if a["error"]),
        "invalid": sum(1 for a in attempts if a["outcome"] and not a["outcome"]["valid"]),
        "valid": sum(1 for a in attempts if a["outcome"] and a["outcome"]["valid"]),
        "class_matches": sum(s["class_matches"] for s in summary.values()),
        "first_matches": sum(s["first_matches"] for s in summary.values()),
        "strongest_matches": sum(s["strongest_matches"] for s in summary.values()),
        "grounding_supported": sum(s["grounding"]["supported"] for s in summary.values()),
        "grounding_contradicted": sum(s["grounding"]["contradicted"] for s in summary.values()),
        "grounding_unsupported": sum(s["grounding"]["unsupported"] for s in summary.values()),
        "published": sum(s["published"] for s in summary.values()),
        "truncated": sum(s["truncated"] for s in summary.values()),
    }
    input_hashes = {name: next(a for a in attempts if a["input"] == name)["input_hash"] for name in summary}
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    prompt_hash = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:12]
    # Хеш правил — по нормализованному тексту файлов, как в инструменте оценки (evaluation/launcher.py):
    # иначе окончания строк рабочей копии давали бы другой хеш при том же коде.
    rules_hash = hashlib.sha256("".join((ROOT / "app/llm" / name).read_text(encoding="utf-8")
                                        for name in ("causes.py", "grounding.py", "validate.py", "prompt.py")
                                        ).encode("utf-8")).hexdigest()[:12]
    out.with_suffix(".json").write_text(
        json.dumps({"model": model, "runs": runs, "order": order, "fixed_T": FIXED_T.isoformat(),
                    "prompt_sha256": prompt_hash, "rules_sha256": rules_hash, "meta": meta, "stamp": stamp,
                    "inputs": input_hashes, "role": role_summary(summary), "summary": summary, "totals": totals,
                    "attempts": attempts}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    speed = generation_speed([a for a in attempts if not a["error"]])
    lines = [
        f"# Проверка модели {model} — {stamp}",
        "",
        f"Прогонов на вход: {runs}. Порядок фактов: {order}. Промпт sha256 {prompt_hash}, правила sha256 {rules_hash}."
        f" Единое время T: {FIXED_T.isoformat()}. Параметры: temperature {attempts[0]['params']['temperature']},"
        f" num_ctx {attempts[0]['params']['num_ctx']}, seed {attempts[0]['params']['seed']}, формат json.",
        "",
        f"Модель по данным сервера: {meta.get('requested')}; семейство {meta.get('family')},"
        f" параметры {meta.get('parameter_size')}, квантование {meta.get('quantization_level')},"
        f" digest {(meta.get('digest') or '—')[:19]}, видеопамять {meta.get('vram_mb') or '—'} МБ.",
        "",
        "## Сводка по входам",
        "",
        "Ожидаемый класс — ориентир для отладки, а не эталонная разметка. «Совпал класс» — класс из ответа модели."
        " «Обоснование» — серверная проверка: подтверждают ли процитированные факты названную причину"
        " (подтверждено / противоречит / не относится). Повторы одного входа — не отдельные инциденты.",
        "",
        "| вход | ожидался | попыток | ошибок | невалидных | совпал класс | обоснование (п/пр/но) | опубликовано |"
        " кандидаты (причин / классов) | выбор модели | детерминированно: первый / сильнейший |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, s in summary.items():
        g = s["grounding"]
        got = ", ".join(f"{key} × {count}" for key, count in s["model_causes"].items())
        det = s["candidates"].get("deterministic") or {}
        lines.append(
            f"| {name} | {s['expected']} | {s['attempts']} | {s['errors']} | {s['invalid']} | {s['class_matches']} |"
            f" {g['supported']} / {g['contradicted']} / {g['unsupported']} | {s['published']} |"
            f" {s['candidates']['count']} / {len(s['candidates']['classes'])} | {got} |"
            f" {det.get('first', '—')} / {det.get('strongest', '—')} |"
        )
    role = role_summary(summary)
    lines += [
        "",
        f"Всего: попыток {totals['attempts']}, ошибок {totals['errors']}, невалидных {totals['invalid']},"
        f" совпадений класса {totals['class_matches']}, обоснование подтверждено {totals['grounding_supported']},"
        f" противоречит {totals['grounding_contradicted']}, не относится {totals['grounding_unsupported']},"
        f" опубликовано {totals['published']}, усечено {totals['truncated']}."
        + (f" Скорость генерации ~{speed} ток/с." if speed else ""),
        "",
        "## Роль модели",
        "",
        f"Входов {role['inputs']}: без кандидатов {role['no_candidates']}, с одним кандидатом {role['single_candidate']},"
        f" с несколькими {role['several_candidates']} (из них один класс {role['several_single_class']},"
        f" несколько классов {role['several_multi_class']}).",
        f"Выбор модели совпадает с детерминированным: «первый кандидат» — {_pct(role['model_agrees_with_first'])},"
        f" «самый сильный признак» — {_pct(role['model_agrees_with_strongest'])}.",
        f"Доля совпадений с ожидаемым классом по попыткам: модель {_pct(role['model_class_accuracy'])},"
        f" «первый» {_pct(role['first_class_accuracy'])}, «сильнейший» {_pct(role['strongest_class_accuracy'])}.",
        "",
        "## Оценка текста человеком",
        "",
        "| вход | класс модели | текст модели | текст публикации | подтверждён ли смысл (заполняет человек) |",
        "|---|---|---|---|---|",
    ]
    seen = set()
    for a in attempts:
        if a["input"] in seen or not a["outcome"] or not a["outcome"]["valid"] or a["outcome"]["status"] != "READY":
            continue
        seen.add(a["input"])
        text = (a["model_text"] or "").replace("|", "\\|")
        lines.append(f"| {a['input']} | {a['outcome']['class']} | {text} | {a['published_text'] or '—'} |  |")
    lines += ["", f"Хеш входов: {', '.join(f'{name} {value}' for name, value in input_hashes.items())}.", ""]
    out.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{round(value * 100, 1)}%".replace(".0%", "%")


async def main_async(args) -> int:
    settings = Settings(
        _env_file=None,
        **({"ollama_model": args.model} if args.model else {}),
        **({"ollama_url": args.url} if args.url else {}),
        prometheus_mode="replay",
        gitlab_mode="replay",
    )
    names = args.examples.split(",") if args.examples else default_examples()
    inputs = [await example_input(name, args.order) for name in names]
    inputs += load_cards(args.cards, args.base, args.order)
    print(f"Модель: {settings.ollama_model} | прогонов на вход: {args.runs} | порядок фактов: {args.order}"
          f" | входов: {len(inputs)} | T: {FIXED_T.isoformat()}")
    profiles = {item.name: candidate_profile(item) for item in inputs}
    for item in inputs:
        profile = profiles[item.name]
        deterministic = profile.get("deterministic") or {}
        print(f"  {item.name}: ожидался {CLASS_CODES.get(item.expected, item.expected)} | кандидатов"
              f" {profile['count']} ({', '.join(profile['causes']) or 'нет'}), классы"
              f" {', '.join(profile['classes']) or '—'} | детерминированно: {deterministic.get('first', '—')}"
              f" / {deterministic.get('strongest', '—')}")
    if args.dry_run:  # только кандидаты сервера, без обращения к модели
        print(role_line({name: profile["count"] for name, profile in profiles.items()}, profiles))
        return 0
    attempts, meta = await run(settings, args.runs, inputs, args.order)
    summary = attach_profiles(summarize(attempts), inputs, attempts)
    print_summary(summary)
    speed = generation_speed([a for a in attempts if not a["error"]])
    if speed:
        print(f"Скорость генерации: ~{speed} ток/с")
    if args.out:
        out = Path(args.out)
        write_outputs(out, settings.ollama_model, args.runs, args.order, attempts, meta, inputs)
        print(f"Результаты: {out.with_suffix('.json')} и {out.with_suffix('.md')}")
    errors = sum(s["errors"] for s in summary.values())
    invalid = sum(s["invalid"] for s in summary.values())
    return 0 if errors == 0 and invalid == 0 else 1


def role_line(counts: dict[str, int], profiles: dict[str, dict], role: dict | None = None) -> str:
    """Сколько входов оставлено на выбор модели; с role — ещё и совпадения с детерминированным выбором."""
    values = list(counts.values())
    line = (f"Кандидаты сервера: входов {len(values)}, без кандидатов {values.count(0)}, один кандидат"
            f" {values.count(1)}, несколько {sum(1 for c in values if c >= 2)} (из них один класс"
            f" {sum(1 for p in profiles.values() if p['count'] >= 2 and len(p['classes']) == 1)}, несколько классов"
            f" {sum(1 for p in profiles.values() if len(p['classes']) >= 2)})")
    if role is not None:
        line += (f"; совпадение модели с «первым» {_pct(role['model_agrees_with_first'])}, с «сильнейшим»"
                 f" {_pct(role['model_agrees_with_strongest'])}; доля совпадений с ожидаемым классом: модель"
                 f" {_pct(role['model_class_accuracy'])}, «первый» {_pct(role['first_class_accuracy'])},"
                 f" «сильнейший» {_pct(role['strongest_class_accuracy'])}")
    return line


def print_summary(summary: dict[str, dict]) -> None:
    for name, s in summary.items():
        g = s["grounding"]
        got = ", ".join(f"{key} × {count}" for key, count in s["model_causes"].items())
        print(f"| {name} | ожидался {s['expected']} | попыток {s['attempts']} | ошибок {s['errors']} |"
              f" невалидных {s['invalid']} | совпал класс {s['class_matches']} |"
              f" обоснование {g['supported']}/{g['contradicted']}/{g['unsupported']} | опубликовано {s['published']} |"
              f" кандидаты {s['candidates']['count']}/{len(s['candidates']['classes'])} | модель: {got} |")
    role = role_summary(summary)
    print("Роль модели: " + role_line({name: row["candidates"]["count"] for name, row in summary.items()},
                                      {name: row["candidates"] for name, row in summary.items()}, role))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=None, help="имя модели в Ollama")
    parser.add_argument("--url", default=None, help="адрес сервера Ollama")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--examples", default=None,
                        help="имена входов через запятую (по умолчанию все отладочные: dev/, dev/cases, набор оценки)")
    parser.add_argument("--cards", default=None, help="например 51:resources,52:pipeline — факты живых карточек")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="адрес сервиса для --cards")
    parser.add_argument("--order", default=DEFAULT_ORDER, choices=FACT_ORDERS, help="порядок метрик внутри окна")
    parser.add_argument("--out", default=None, help="префикс файлов результатов (без расширения)")
    parser.add_argument("--dry-run", action="store_true", help="только кандидаты сервера, без обращения к модели")
    args = parser.parse_args()
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
