"""Метрики прогона: результаты + эталонные метки → показатели качества (docs/analysis.md).

Модуль вызывается только после получения результатов: лаунчер метки не читает и не
импортирует этот модуль. Правила оценки: Accuracy считается по исходному ответу модели;
отказы, тайм-ауты, технические ошибки и невалидные ответы считаются некорректной
классификацией и не исключаются из знаменателя; решение дежурного на оценку не влияет
(R-06). Корректность класса и обоснованность гипотезы оцениваются отдельно.
"""
from __future__ import annotations

import hashlib
import json
import statistics
from pathlib import Path

# Код → класс карточки. Копия четырёх записей app.config.CLASS_CODES: инструмент независим
# от приложения и не импортирует его ради меток (R-05).
CLASS_CODES = {"pipeline": "pipeline", "dependency": "зависимость", "resources": "ресурсы", "config": "конфиг"}
CLASS_ORDER = ("pipeline", "dependency", "resources", "config")
NO_CLASS = "нет классификации"
GROUNDING_REJECTED = ("contradicted", "unsupported")
# Ошибки уровня запуска, после которых результат сценария недействителен: доставка не состоялась,
# клиент сбойнул или окружение сценария не воспроизведено (например, источник должен был отказать).
INVALID_RESULTS = ("delivery_error", "client_error", "fault_not_applied")
CONTROL_CLASSES = 4
CONTROL_PER_CLASS = 5


class LabelError(ValueError):
    """Эталонные метки заданы неверно."""


def normalize_class(value: object) -> str:
    """Код класса по русской или английской записи; неизвестное значение — ошибка."""
    code = str(value).strip().lower()
    if code in CLASS_CODES:
        return code
    for known, title in CLASS_CODES.items():
        if code == title.lower():
            return known
    allowed = ", ".join(CLASS_CODES) + " или по-русски: " + ", ".join(CLASS_CODES.values())
    raise LabelError(f"неизвестный класс «{value}» (допустимо: {allowed})")


def normalize_labels(raw: dict, *, where: str = "метки") -> dict:
    """Нормализует метки: ровно одна из class/refusal/technical_error на сценарий, note опционален.

    Уже нормализованные записи (с ключом kind) проходят без изменений.
    """
    labels: dict[str, dict] = {}
    for scenario_id, entry in raw.items():
        if not isinstance(entry, dict):
            raise LabelError(f"{where}: {scenario_id}: метка должна быть объектом")
        if "kind" in entry:
            labels[scenario_id] = entry
            continue
        kinds = [key for key in ("class", "refusal", "technical_error") if key in entry]
        if len(kinds) != 1:
            raise LabelError(f"{where}: {scenario_id}: ровно одна метка из class/refusal/technical_error, есть {kinds}")
        extra = sorted(set(entry) - {"class", "refusal", "technical_error", "note"})
        if extra:
            raise LabelError(f"{where}: {scenario_id}: лишние ключи: {', '.join(extra)}")
        note = entry.get("note")
        if note is not None and not isinstance(note, str):
            raise LabelError(f"{where}: {scenario_id}: note должен быть строкой")
        if "class" in entry:
            labels[scenario_id] = {"kind": "class", "class": normalize_class(entry["class"]), "note": note}
        else:
            labels[scenario_id] = {"kind": kinds[0], "class": None, "note": note}
    return labels


def labels_fingerprint(labels: dict) -> str:
    """Хеш нормализованной разметки: по нему пересборка отчёта замечает изменение эталонов."""
    canonical = json.dumps(normalize_labels(labels), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def load_labels(path: str | Path) -> dict:
    """Читает файл эталонных меток и нормализует его."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LabelError(f"{path}: метки не читаются ({type(exc).__name__}: {exc})") from exc
    if not isinstance(data, dict) or not data:
        raise LabelError(f"{path}: метки должны быть непустым объектом JSON")
    return normalize_labels(data, where=str(path))


# --------------------------------------------------------------------------------------
# Чистые функции над одной строкой результата
# --------------------------------------------------------------------------------------


def model_class_of(result: dict) -> str | None:
    """Класс из исходного ответа модели, приведённый к коду; классификации нет — None.

    В карточке класс хранится по-русски (зависимость, ресурсы…); метки и метрики — в кодах.
    """
    answer = (result.get("card") or {}).get("model_answer")
    if not answer:
        return None
    try:
        return normalize_class(answer.get("class"))
    except LabelError:
        return str(answer.get("class"))  # неизвестный класс — ошибка модели, сохраняем как есть


def outcome_of(result: dict) -> str:
    """Вид исхода: classified / refusal / invalid_response / technical_error / timeout / missing.

    Валидный ответ, публикацию которого отклонила проверка обоснования, остаётся classified:
    сохраняется и класс модели, и итоговый ERROR — он не прячется.
    """
    if result.get("timed_out") or result.get("error") == "timeout":
        return "timeout"
    if result.get("error") in INVALID_RESULTS:
        return "missing"  # результат недействителен, даже если карточка и была получена
    card = result.get("card")
    if not card:
        return "missing"  # ошибка доставки или результат отсутствует
    status = card.get("status")
    if status == "READY":
        return "classified"
    if status == "INSUFFICIENT":
        return "refusal"
    if status == "ERROR":
        if card.get("model_answer"):
            return "classified"
        if card.get("model"):
            return "invalid_response"  # модель ответила, но ответ не прошёл проверку
        return "technical_error"  # модель недоступна, тайм-аут или внутренний сбой
    return "missing"


def is_correct(label: dict, result: dict) -> bool:
    """Совпадение с эталоном: класс — по исходному ответу; отказ — INSUFFICIENT;
    техническая ошибка — исход technical_error (ERROR без ответа модели) при наличии фактов."""
    kind = label["kind"]
    if kind == "class":
        return model_class_of(result) == label["class"]
    if kind == "refusal":
        return outcome_of(result) == "refusal"
    if kind == "technical_error":
        card = result.get("card") or {}
        return outcome_of(result) == "technical_error" and bool(card.get("facts"))
    raise LabelError(f"неизвестный вид метки: {kind}")


def pct(numerator: float, denominator: float) -> float | None:
    """Процент с детерминированным округлением до 0,1; пустой знаменатель — None."""
    return round(numerator / denominator * 100, 1) if denominator else None


# --------------------------------------------------------------------------------------
# Метрики набора
# --------------------------------------------------------------------------------------


def _deduplicate(results: list[dict]) -> tuple[dict[str, dict], list[str]]:
    """Первое вхождение сценария; повторные прогонки того же инцидента — не разные контрольные."""
    first: dict[str, dict] = {}
    repeats: list[str] = []
    for result in results:
        scenario_id = result.get("scenario_id")
        if scenario_id in first:
            repeats.append(scenario_id)
        else:
            first[scenario_id] = result
    return first, repeats


def align_results(results: list[dict], expected_ids: list[str] | None) -> tuple[dict[str, dict], list[str]]:
    """Результаты по ID сценариев: первый вхождение, повторные прогонки отброшены.

    Ожидаемые ID — список сценариев, которые прогон должен был выполнить. Любой ожидаемый сценарий
    без строки результата получает отсутствующую строку: потерянный ответ не исчезает из отчёта.
    """
    first, repeats_ignored = _deduplicate(results)
    expected = list(expected_ids) if expected_ids is not None else []
    for scenario_id in expected:
        if scenario_id not in first:
            first[scenario_id] = {"scenario_id": scenario_id, "error": "missing", "delivered": False,
                                  "timed_out": False, "card": None}
    return first, repeats_ignored


def validate_control_set(expected: list[str], labels: dict) -> None:
    """Контрольный отчёт строится только по полному сбалансированному набору с эталонными классами."""
    without_label = [scenario_id for scenario_id in expected if scenario_id not in labels]
    if without_label:
        raise LabelError("контрольный отчёт отклонён: нет эталонной метки для сценариев: "
                         + ", ".join(without_label))
    not_class = [scenario_id for scenario_id in expected if labels[scenario_id]["kind"] != "class"]
    if not_class:
        raise LabelError("контрольный отчёт отклонён: эталон контрольного инцидента — класс причины, "
                         "а не отказ или техническая ошибка: " + ", ".join(not_class))
    counts = {code: 0 for code in CLASS_ORDER}
    for scenario_id in expected:
        counts[labels[scenario_id]["class"]] += 1
    wanted = {code: CONTROL_PER_CLASS for code in CLASS_ORDER}
    if len(expected) != CONTROL_CLASSES * CONTROL_PER_CLASS or counts != wanted:
        detail = ", ".join(f"{CLASS_CODES[code]}: {counts[code]}" for code in CLASS_ORDER)
        raise LabelError(
            f"контрольный отчёт отклонён: набор не сбалансирован — инцидентов {len(expected)}, по классам {detail};"
            f" нужно {CONTROL_CLASSES * CONTROL_PER_CLASS} по {CONTROL_PER_CLASS} на класс"
        )


def _check_unique_analyses(results: list[dict]) -> None:
    """Дубликат analysis_id — ошибка данных прогона, метрики по таким результатам не считаются."""
    seen: dict = {}
    for result in results:
        analysis_id = result.get("analysis_id")
        if analysis_id is not None:
            if analysis_id in seen:
                raise ValueError(
                    f"повторный analysis_id {analysis_id} (сценарии {seen[analysis_id]} и "
                    f"{result.get('scenario_id')}): один инцидент не может быть двумя контрольными"
                )
            seen[analysis_id] = result.get("scenario_id")


def _status_counts(first: dict[str, dict]) -> dict[str, int]:
    counts = {"READY": 0, "INSUFFICIENT": 0, "ERROR": 0, "missing": 0, "timeout": 0}
    for result in first.values():
        if result.get("timed_out") or result.get("error") == "timeout":
            counts["timeout"] += 1
            continue
        card = result.get("card")
        if card is None or result.get("error") in INVALID_RESULTS:
            counts["missing"] += 1  # ошибка доставки, невоспроизведённое окружение или результат отсутствует
            continue
        status = card.get("status")
        if status in counts:
            counts[status] += 1
        else:
            counts["timeout"] += 1  # карточка есть, конечного статуса нет
    return counts


def _control_target(complete: bool, class_rows: list[dict], correct: int) -> dict:
    """Целевой показатель контрольного набора: полный прогон, ровно 4×5 инцидентов, не менее 16 верных."""
    counts = {code: sum(1 for row in class_rows if row["expected"] == code) for code in CLASS_ORDER}
    problems: list[str] = []
    if not complete:
        problems.append("прогон неполный: есть сценарии без результата или с тайм-аутом")
    if len(class_rows) != 20:
        problems.append(f"инцидентов с эталонным классом {len(class_rows)}, нужно ровно 20")
    unbalanced = [f"{CLASS_CODES[code]}: {count}" for code, count in counts.items() if count != 5]
    if unbalanced:
        problems.append("не по 5 инцидентов в классе: " + ", ".join(unbalanced))
    if correct < 16:
        problems.append(f"корректных ответов {correct}, нужно не менее 16")
    return {"met": not problems, "reason": None if not problems else "; ".join(problems)}


def compute_metrics(
    results: list[dict], labels: dict, *, kind: str = "debug", interrupted: bool = False,
    expected_ids: list[str] | None = None,
) -> dict:
    """Считает все метрики прогона. Чистая функция: только переданные данные, без файлов и сети.

    labels — нормализованные метки из load_labels; kind — debug или control; interrupted — прогон
    оборван (частичные результаты). expected_ids — ID сценариев, которые прогон должен был выполнить
    (сохранённый список прогона); без него ожидаемыми считаются все сценарии с метками. Ожидаемый
    сценарий без результата входит в знаменатель как некорректный и попадает во все разбивки.
    Повторные ID сценариев отбрасываются в пользу первого вхождения, дубликат analysis_id — ошибка.
    Для контрольного набора отчёт строится только по полному сбалансированному набору меток;
    частичный прогон (--only) помечается и вывода о приёмке не даёт.
    """
    _check_unique_analyses(results)
    labels = normalize_labels(labels)
    expected = list(expected_ids) if expected_ids is not None else list(labels)
    # Частичный прогон: выбрана часть размеченных сценариев. ID без метки — не частичный прогон,
    # а отсутствие эталона: для контрольного набора это ошибка.
    partial = set(expected) < set(labels)
    if kind == "control" and not partial:
        validate_control_set(expected, labels)
    first, repeats_ignored = align_results(results, expected)
    missing_ids = [scenario_id for scenario_id in expected if outcome_of(first[scenario_id]) in ("missing", "timeout")]
    unlabelled = sorted(scenario_id for scenario_id in first if scenario_id not in labels)

    rows: list[dict] = []
    for scenario_id, result in first.items():
        label = labels.get(scenario_id)
        if label:
            rows.append({
                "scenario_id": scenario_id,
                "label_kind": label["kind"],
                "expected": label.get("class"),
                "predicted": model_class_of(result),
                "outcome": outcome_of(result),
                "correct": is_correct(label, result),
                "url": result.get("card_url"),
                "result": result,
            })

    class_rows = [row for row in rows if row["expected"] is not None]
    correct = sum(1 for row in class_rows if row["correct"])
    accuracy = pct(correct, len(class_rows))

    per_class = {}
    for code in CLASS_ORDER:
        subset = [row for row in class_rows if row["expected"] == code]
        subset_correct = sum(1 for row in subset if row["correct"])
        per_class[code] = {
            "total": len(subset),
            "correct": subset_correct,
            "incorrect": len(subset) - subset_correct,
            "accuracy": pct(subset_correct, len(subset)),
        }

    columns = CLASS_ORDER + (NO_CLASS,)
    confusion = {expected: {predicted: 0 for predicted in columns} for expected in columns}
    for row in rows:
        confusion[row["expected"] or NO_CLASS][row["predicted"] or NO_CLASS] += 1

    statuses = _status_counts(first)
    outcomes = [outcome_of(result) for result in first.values()]
    technical = [
        {"scenario_id": result["scenario_id"], "url": result["url"]}
        for result in rows if result["outcome"] == "technical_error"
    ]
    timeouts = [
        {"scenario_id": result["scenario_id"], "url": result["url"]}
        for result in rows if result["outcome"] == "timeout"
    ]

    # Обоснование: подтверждено / отклонено; внутри отклонённых — противоречие и «не относится».
    grounding = {"supported": 0, "rejected": 0, "contradicted": 0, "unsupported": 0}
    rejected_valid: list[dict] = []
    for result in first.values():
        card = result.get("card") or {}
        report_card = card.get("grounding")
        status = report_card.get("status") if isinstance(report_card, dict) else None
        if status == "supported":
            grounding["supported"] += 1
        elif status in GROUNDING_REJECTED:
            grounding["rejected"] += 1
            grounding[status] += 1
        if card.get("status") == "ERROR" and card.get("model_answer"):
            # Валидный ответ, публикация отклонена проверкой обоснования: класс модели сохранён.
            rejected_valid.append({
                "scenario_id": result.get("scenario_id"),
                "url": result.get("card_url"),
                "model_class": model_class_of(result),
                "grounding": status,
            })

    times: list[int] = []
    ready = 0
    for result in first.values():
        card = result.get("card") or {}
        if card.get("status") == "READY" and result.get("error") not in INVALID_RESULTS:
            ready += 1
        if isinstance(card.get("elapsed_ms"), int):
            times.append(card["elapsed_ms"])

    matched = sum(1 for row in rows if row["correct"])
    complete = not interrupted and not missing_ids
    target = None
    if kind == "control":
        target = ({"met": False, "reason": "частичный прогон (--only): вывод о приёмке не делается"}
                  if partial else _control_target(complete, class_rows, correct))

    return {
        "kind": kind,
        "interrupted": interrupted,
        "complete": complete,
        "partial": partial,
        "expected_ids": expected,
        "missing_ids": missing_ids,
        "scenarios": len(first),
        "labelled": len(rows),
        "unlabelled": unlabelled,
        "repeats_ignored": repeats_ignored,
        "class_labelled": len(class_rows),
        "correct": correct,
        "accuracy": accuracy,
        "match_rate": pct(matched, len(rows)),
        "target": target,
        "per_class": per_class,
        "confusion": {"columns": list(columns), "rows": confusion},
        "statuses": statuses,
        "refusals": sum(1 for outcome in outcomes if outcome == "refusal"),
        "invalid_answers": sum(1 for outcome in outcomes if outcome == "invalid_response"),
        "technical_error_count": len(technical),
        "technical_errors": technical,
        "timeout_count": len(timeouts),
        "timeout_cases": timeouts,
        "grounding": grounding,
        "grounding_rejected_valid": rejected_valid,
        "published_share": pct(ready, len(first)),
        "elapsed_ms": {
            "mean": round(statistics.fmean(times)) if times else None,
            "median": round(statistics.median(times)) if times else None,
            "max": max(times) if times else None,
        },
        # Решения дежурного считаются в отчёте по инцидентам и на метрики не влияют (R-06).
        "misclassifications": [
            {
                "scenario_id": row["scenario_id"],
                "url": row["url"],
                "expected": row["expected"],
                "predicted": row["predicted"],
            }
            for row in class_rows if not row["correct"]
        ],
        "refusal_cases": _label_cases(rows, "refusal"),
        "technical_label_cases": _label_cases(rows, "technical_error"),
    }


def _label_cases(rows: list[dict], kind: str) -> list[dict]:
    """Сценарии с меткой отказа/технической ошибки: итог и совпадение с эталоном."""
    return [
        {
            "scenario_id": row["scenario_id"],
            "url": row["url"],
            "status": (row["result"].get("card") or {}).get("status"),
            "matched": row["correct"],
        }
        for row in rows if row["label_kind"] == kind
    ]
