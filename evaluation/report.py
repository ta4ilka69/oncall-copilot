"""Отчёты прогона: JSON/CSV/Markdown из сохранённого каталога результатов.

Только представление: результаты + метрики → тексты. Метки читает вызывающий код
(run.py) через scoring.load_labels и передаёт готовый словарь — отчёты можно
пересобрать без стенда и без обращения к модели.
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from . import scoring
from .scoring import CLASS_CODES, CLASS_ORDER, NO_CLASS

CSV_COLUMNS = (
    "scenario_id", "analysis_id", "status", "outcome", "label_kind", "expected", "predicted",
    "correct", "grounding", "sources", "elapsed_ms", "url", "error",
)
DEBUG_TARGET_NOTE = (
    "Целевой показатель 80 % на отладочном наборе не оценивается: критерий приёмки относится "
    "только к контрольному набору (20 инцидентов, по 5 на класс, не менее 16 верных)."
)


def load_run(run_dir: Path) -> tuple[dict, list[dict]]:
    """Читает сохранённые метаданные и результаты прогона."""
    data = json.loads((Path(run_dir) / "results.json").read_text(encoding="utf-8"))
    return data["meta"], data["results"]


def dataset_composition(results: list[dict], labels: dict) -> dict:
    """Состав набора по эталонным меткам; считается на этапе отчёта, а не в лаунчере."""
    labels = scoring.normalize_labels(labels)
    seen: set[str] = set()
    per_class: dict[str, int] = {}
    refusal = technical = 0
    for result in results:
        scenario_id = result.get("scenario_id")
        label = labels.get(scenario_id)
        if scenario_id in seen or label is None:
            continue
        seen.add(scenario_id)
        if label["kind"] == "class":
            per_class[label["class"]] = per_class.get(label["class"], 0) + 1
        elif label["kind"] == "refusal":
            refusal += 1
        else:
            technical += 1
    return {"count": len(seen), "per_class": per_class, "refusal": refusal, "technical_error": technical}


def _modes_line(modes: dict | None) -> str:
    """Режимы источников инцидента одной строкой: prometheus=replay, gitlab=replay."""
    return ", ".join(f"{source}={mode}" for source, mode in (modes or {}).items()) or "—"


def expected_ids_of(meta: dict) -> list[str] | None:
    """ID сценариев, которые прогон должен был выполнить, — сохранённый список прогона."""
    scenarios = (meta.get("dataset") or {}).get("scenarios")
    return [item["id"] for item in scenarios] if scenarios else None


def build_incidents(results: list[dict], labels: dict, expected_ids: list[str] | None = None) -> list[dict]:
    """По строке на инцидент: статус, исход, эталон, прогноз, корректность, обоснование.

    Ожидаемый сценарий без результата попадает в перечень как отсутствующий — в тех же разбивках,
    что и в метриках.
    """
    labels = scoring.normalize_labels(labels)
    first, _ = scoring.align_results(results, expected_ids)
    incidents = []
    for scenario_id, result in first.items():
        label = labels.get(scenario_id)
        card = result.get("card") or {}
        grounding = card.get("grounding")
        decision = card.get("decision")
        incidents.append({
            "scenario_id": scenario_id,
            "analysis_id": result.get("analysis_id"),
            "status": card.get("status"),
            "outcome": scoring.outcome_of(result),
            "label_kind": label["kind"] if label else None,
            "expected": label.get("class") if label else None,
            "predicted": scoring.model_class_of(result),
            "correct": scoring.is_correct(label, result) if label else None,
            "grounding": grounding.get("status") if isinstance(grounding, dict) else None,
            # Режимы источников на момент анализа — из карточки.
            "sources": _modes_line(result.get("source_modes")),
            "elapsed_ms": card.get("elapsed_ms"),
            "url": result.get("card_url"),
            # Ошибка уровня запуска (доставка, клиент, невоспроизведённое окружение) или «нет результата».
            "error": result.get("error") if result.get("error") != "missing" else "нет результата",
            # Информационно: решение дежурного сохраняется отдельно и на оценку не влияет (R-06).
            "decision": decision.get("result") if isinstance(decision, dict) else None,
        })
    return incidents


def build_report(meta: dict, metrics: dict, incidents: list[dict]) -> dict:
    """report.json: метаданные, метрики и перечень инцидентов."""
    return {"meta": meta, "metrics": metrics, "incidents": incidents}


def render_json(meta: dict, metrics: dict, incidents: list[dict]) -> str:
    """report.json как текст."""
    return json.dumps(build_report(meta, metrics, incidents), ensure_ascii=False, indent=1) + "\n"


def render_csv(incidents: list[dict]) -> str:
    """CSV: одна строка на инцидент, без форматирования значений."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for incident in incidents:
        writer.writerow(["" if incident.get(column) is None else incident.get(column) for column in CSV_COLUMNS])
    return buffer.getvalue()


def _table(headers: list[str], rows: list[list]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    lines.extend("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows)
    return lines


def _title(code: str | None) -> str:
    return CLASS_CODES.get(code, code or "—")


def render_markdown(meta: dict, metrics: dict, incidents: list[dict]) -> str:
    """Человекочитаемый отчёт: параметры прогона, точность, разборы по классам и ошибкам."""
    dataset = meta.get("dataset", {})
    app = meta.get("app", {})
    model = meta.get("model", {})
    lines: list[str] = [f"# Оценка качества: набор «{dataset.get('name')}» ({dataset.get('kind')})", ""]

    dirty = app.get("git_dirty")
    dirty_text = "нет данных" if dirty is None else ("есть незакоммиченные изменения" if dirty else "чист")
    composition = dataset.get("composition") or {}
    per_class = ", ".join(f"{_title(code)}: {count}" for code, count in sorted(composition.get("per_class", {}).items()))
    lines.append("## Прогон")
    lines += [
        f"- Инструмент: {meta.get('tool')}; каталог: `{meta.get('run_dir', '—')}`",
        (f"- Начало (UTC): {meta.get('started_at_utc')}; конец: {meta.get('finished_at_utc')};"
         f" длительность: {meta.get('duration_s')} с"),
        (f"- Приложение: {app.get('version') or '—'}, коммит образа: {app.get('commit') or '—'}"
         f" (отпечаток: {app.get('fingerprint_source') or '—'})"),
        f"- Рабочий каталог: коммит {app.get('git_commit') or '—'}, {dirty_text}",
        f"- Модель: {model.get('version') or '—'}, digest: {model.get('digest') or '—'}",
        f"- Параметры генерации: {_params_line(meta.get('generation_params') or {})}",
        f"- Промпт: {app.get('prompt_sha256') or '—'}; правила: {app.get('rules_sha256') or '—'}",
        f"- Набор данных: «{dataset.get('name')}» (идентификатор {dataset.get('id') or '—'}),"
         f" сценариев: {dataset.get('count')}; по меткам: {per_class or '—'},"
         f" отказы: {composition.get('refusal', 0)}, технические ошибки: {composition.get('technical_error', 0)}",
        f"- Тайм-аут анализа: {meta.get('per_analysis_timeout_s')} с",
        (f"- Исходные режимы источников возвращены: {'да' if meta.get('restored') else '**нет**'};"
         f" {_cards_line(meta)}"),
        f"- Разметка (хеш эталонных меток): {metrics.get('labels_sha256') or '—'}",
    ]
    if meta.get("fatal_error"):
        lines.append(f"- Прогон остановлен ошибкой: {meta.get('fatal_error')}")
    lines.append("")

    lines.append("## Итог")
    if metrics.get("complete"):
        state = "полный"
    else:
        state = "**неполный** (есть сценарии без результата или с тайм-аутом)"
        if metrics.get("missing_ids"):
            state += ": " + ", ".join(metrics["missing_ids"])
    lines.append(f"- Прогон: {state}")
    if metrics.get("partial"):
        lines.append(f"- **Частичный прогон** (--only): {len(metrics.get('expected_ids') or [])} сценариев из набора;"
                     " вывод о приёмке по нему не делается")
    accuracy = metrics.get("accuracy")
    accuracy_text = "н/д" if accuracy is None else f"{accuracy}%"
    lines.append(
        f"- Точность классификации: **{accuracy_text}** ({metrics.get('correct')} из "
        f"{metrics.get('class_labelled')} инцидентов с эталонным классом)"
    )
    lines.append(f"- Совпадение с эталоном по всем меткам (match rate): {metrics.get('match_rate')}%")
    target = metrics.get("target")
    if target is None and metrics.get("partial"):
        lines.append("- Целевой показатель не оценивается: прогон частичный")
    elif target is None:
        lines.append(f"- {DEBUG_TARGET_NOTE}")
    elif target.get("met"):
        lines.append("- Целевой показатель контрольного набора: **достигнут**")
    else:
        lines.append(f"- Целевой показатель контрольного набора: **не достигнут** ({target.get('reason')})")
    lines.append("")

    statuses = metrics.get("statuses", {})
    lines.append("## Статусы анализов")
    lines += _table(
        ["READY", "INSUFFICIENT", "ERROR", "нет карточки", "тайм-аут"],
        [[statuses.get("READY", 0), statuses.get("INSUFFICIENT", 0), statuses.get("ERROR", 0),
          statuses.get("missing", 0), statuses.get("timeout", 0)]],
    )
    lines += ["", ("Итоговый ERROR не прячется: в него входят и невалидные ответы, и валидные ответы,"
                   " публикация которых отклонена проверкой обоснования."), ""]

    lines.append("## Точность по классам")
    per_class = metrics.get("per_class", {})
    rows = [
        [_title(code), per_class[code]["total"], per_class[code]["correct"], per_class[code]["incorrect"],
         "—" if per_class[code]["accuracy"] is None else f"{per_class[code]['accuracy']}%"]
        for code in CLASS_ORDER
    ]
    rows.append(["**Итого**", metrics.get("class_labelled"), metrics.get("correct"),
                 metrics.get("class_labelled") - metrics.get("correct"),
                 "—" if accuracy is None else f"{accuracy}%"])
    lines += _table(["Класс", "Всего", "Корректно", "Некорректно", "Точность"], rows)

    lines += ["", "## Матрица ожидание×прогноз"]
    confusion = metrics.get("confusion", {})
    columns = confusion.get("columns", [])
    header = ["Ожидание \\ Прогноз"] + [_title(column) for column in columns]
    matrix_rows = [
        [_title(expected)] + [confusion["rows"].get(expected, {}).get(column, 0) for column in columns]
        for expected in columns
    ]
    lines += _table(header, matrix_rows)

    lines += ["", "## Проверка обоснования"]
    grounding = metrics.get("grounding", {})
    lines += [
        (f"- Подтверждено фактами: {grounding.get('supported', 0)};"
         f" отклонено: {grounding.get('rejected', 0)}"
         f" (противоречие факту — {grounding.get('contradicted', 0)},"
         f" ни один факт не относится — {grounding.get('unsupported', 0)})"),
        f"- Доля опубликованных гипотез (READY от всех инцидентов): {metrics.get('published_share')}%",
    ]
    rejected_valid = metrics.get("grounding_rejected_valid") or []
    if rejected_valid:
        lines += ["", "### Валидный ответ, публикация отклонена проверкой обоснования"]
        lines += _table(
            ["Сценарий", "Класс модели", "Проверка", "Карточка"],
            [[item["scenario_id"], _title(item.get("model_class")), item.get("grounding"), item.get("url") or "—"]
             for item in rejected_valid],
        )

    lines += ["", "## Результаты по инцидентам"]
    lines += _table(
        ["Сценарий", "Итог", "Эталон", "Прогноз модели", "Верно", "Обоснование", "Источники", "мс", "Карточка", "Ошибка"],
        [[
            item["scenario_id"],
            item.get("status") or ("тайм-аут" if item.get("outcome") == "timeout" else "нет результата"),
            _title(item.get("expected")) if item.get("expected") else (item.get("label_kind") or "—"),
            _title(item.get("predicted")) if item.get("predicted") else NO_CLASS,
            {True: "да", False: "нет"}.get(item.get("correct"), "—"),
            item.get("grounding") or "—",
            item.get("sources"),
            item.get("elapsed_ms") if item.get("elapsed_ms") is not None else "—",
            item.get("url") or "—",
            item.get("error") or "—",
        ] for item in incidents],
    )

    misclassified = metrics.get("misclassifications") or []
    lines += ["", "## Ошибки классификации"]
    if misclassified:
        lines += _table(
            ["Сценарий", "Ожидался", "Получен", "Карточка"],
            [[item["scenario_id"], _title(item.get("expected")),
              _title(item.get("predicted")) if item.get("predicted") else NO_CLASS, item.get("url") or "—"]
             for item in misclassified],
        )
    else:
        lines.append("- Нет.")

    refusals = metrics.get("refusal_cases") or []
    lines += ["", "## Отказы от классификации (эталон: отказ)"]
    lines += _table(
        ["Сценарий", "Итог", "Совпало", "Карточка"],
        [[item["scenario_id"], item.get("status") or "—", "да" if item.get("matched") else "нет",
          item.get("url") or "—"] for item in refusals] or [["—", "—", "—", "—"]],
    )
    technical_labels = metrics.get("technical_label_cases") or []
    lines += ["", "## Технические ошибки (эталон: техническая ошибка)"]
    lines += _table(
        ["Сценарий", "Итог", "Совпало", "Карточка"],
        [[item["scenario_id"], item.get("status") or "—", "да" if item.get("matched") else "нет",
          item.get("url") or "—"] for item in technical_labels] or [["—", "—", "—", "—"]],
    )
    technical = metrics.get("technical_errors") or []
    lines += ["", "### Все технические ошибки и невалидные ответы"]
    lines += [
        (f"- Технических ошибок: {metrics.get('technical_error_count', 0)};"
         f" невалидных ответов модели: {metrics.get('invalid_answers', 0)};"
         f" отказов (INSUFFICIENT): {metrics.get('refusals', 0)};"
         f" тайм-аутов: {metrics.get('timeout_count', 0)}"),
    ]
    if technical:
        lines += ["", ("Сценарии с технической ошибкой: "
                       + ", ".join(f"{item['scenario_id']} ({item.get('url') or '—'})" for item in technical))]

    timeouts = metrics.get("timeout_cases") or []
    if timeouts:
        lines += ["", "Тайм-ауты: " + ", ".join(f"{item['scenario_id']} ({item.get('url') or '—'})" for item in timeouts)]

    unlabelled = metrics.get("unlabelled") or []
    repeats = metrics.get("repeats_ignored") or []
    elapsed = metrics.get("elapsed_ms") or {}
    decisions = {"confirmed": 0, "rejected": 0}
    for incident in incidents:
        if incident.get("decision") in decisions:
            decisions[incident["decision"]] += 1
    lines += [
        "",
        "## Прочее",
        (f"- Время обработки (elapsed_ms): среднее {elapsed.get('mean')}, медиана {elapsed.get('median')},"
         f" максимум {elapsed.get('max')}"),
        (f"- Решения дежурного (информационно, на оценку не влияют):"
         f" подтверждено {decisions['confirmed']}, отклонено {decisions['rejected']}"),
        (f"- Инциденты без эталонной метки (исключены из метрик):"
         f" {', '.join(unlabelled) if unlabelled else 'нет'}"),
        f"- Повторы сценариев (учтено первое вхождение): {', '.join(repeats) if repeats else 'нет'}",
    ]
    return "\n".join(lines).rstrip() + "\n"


def _params_line(params: dict) -> str:
    """Параметры генерации одной строкой для шапки отчёта."""
    items = [f"{key}={params[key]}" for key in sorted(params) if params.get(key) is not None]
    return ", ".join(items) if items else "—"


def _cards_line(meta: dict) -> str:
    """Как сверены существующие карточки: по каждому ID отдельным запросом; не проверено — так и пишем."""
    check = meta.get("existing_cards_check")
    if check is None:
        return "существующие карточки: **не проверены**"
    if not check.get("checked"):
        return "существующие карточки: до прогона их не было"
    changed = check.get("changed") or []
    gone = check.get("gone") or []
    if changed or gone:
        return (f"существующие карточки: **изменены** {', '.join(changed)}, пропали {', '.join(gone) or '—'}"
                f" (сверено {check['checked']} по отдельным запросам)")
    return f"существующие карточки не изменены (сверено {check['checked']} по отдельным запросам каждого ID)"


def write_reports(run_dir: Path, labels: dict, *, force: bool = False) -> dict:
    """Читает results.json и (пере)создаёт metrics.json, report.json, report.csv, report.md.

    Хеш разметки записывается в отчёт; при пересборке изменение эталонов замечается: пока оно не
    подтверждено (force), старый результат не пересчитывается по новым меткам незаметно.
    """
    run_dir = Path(run_dir)
    meta, results = load_run(run_dir)
    kind = meta.get("dataset", {}).get("kind", "debug")
    fingerprint = scoring.labels_fingerprint(labels)
    metrics_path = run_dir / "metrics.json"
    if metrics_path.is_file() and not force:
        try:
            previous = json.loads(metrics_path.read_text(encoding="utf-8")).get("labels_sha256")
        except ValueError:
            previous = None
        if previous is not None and previous != fingerprint:
            raise scoring.LabelError(
                f"разметка изменилась с прошлой сборки отчёта (хеш был {previous}, стал {fingerprint}). "
                "Чтобы пересчитать этот прогон по новым меткам, повторите с --force."
            )
    expected_ids = expected_ids_of(meta)
    metrics = scoring.compute_metrics(
        results, labels, kind=kind, interrupted=bool(meta.get("interrupted")), expected_ids=expected_ids
    )
    metrics["labels_sha256"] = fingerprint
    meta = {**meta, "run_dir": str(run_dir), "labels_sha256": fingerprint,
            "dataset": {**meta.get("dataset", {}), "composition": dataset_composition(results, labels)}}
    incidents = build_incidents(results, labels, expected_ids)
    texts = {
        "metrics.json": json.dumps(metrics, ensure_ascii=False, indent=1) + "\n",
        "report.json": render_json(meta, metrics, incidents),
        "report.csv": render_csv(incidents),
        "report.md": render_markdown(meta, metrics, incidents),
    }
    for name, text in texts.items():
        (run_dir / name).write_text(text, encoding="utf-8")
    return {"meta": meta, "metrics": metrics, "incidents": incidents, "texts": texts}
