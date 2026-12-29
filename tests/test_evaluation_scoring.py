"""Метрики на искусственных результатах: правила docs/analysis.md, без приложения и модели."""
from __future__ import annotations

import copy
import json

import pytest

from evaluation import report, scoring

CLASSES = ("pipeline", "dependency", "resources", "config")


def make_card(status="READY", *, model_answer=True, model=True, grounding=None, elapsed_ms=1000, decision=None):
    """Карточка-заглушка: ответ модели классом resources; факты есть, если модель отвечала."""
    return {
        "status": status,
        "elapsed_ms": elapsed_ms,
        "facts": [{"id": "F1"}, {"id": "F2"}] if status != "INSUFFICIENT" else [{"id": "F1"}],
        "model_answer": {"class": "resources", "cause": "memory_pressure", "text": "t", "fact_ids": ["F1"]}
        if model_answer else None,
        "model": {"version": "test:1b", "params": {}} if model else None,
        "grounding": grounding,
        "decision": decision,
        "hypothesis": None,
    }


COUNTER = iter(range(1, 10_000))


def make_result(scenario_id, card=None, *, timed_out=False, error=None, url=None):
    return {
        "scenario_id": scenario_id,
        "input": f"{scenario_id}.json",
        "environment": {},
        "delivered": card is not None or error == "timeout",
        "error": error,
        "error_detail": None,
        "timed_out": timed_out,
        "analysis_id": None if card is None else next(COUNTER),
        "card_url": url,
        "repeat_check": {"ok": True},
        "card": card,
        "source_modes": {},
    }


def make_labels_20() -> dict:
    """Контрольный набор: по 5 инцидентов на каждый из 4 классов."""
    labels = {}
    for index in range(20):
        code = CLASSES[index % 4]
        labels[f"s-{index:02d}"] = {"kind": "class", "class": code, "note": None}
    return labels


def make_results_20(correct: int, labels: dict) -> list[dict]:
    """Результаты: первые correct сценариев классифицированы верно, остальные — неверно."""
    results = []
    for index in range(20):
        scenario_id = f"s-{index:02d}"
        expected = labels[scenario_id]["class"]
        predicted = expected if index < correct else CLASSES[(CLASSES.index(expected) + 1) % 4]
        card = make_card()
        card["model_answer"]["class"] = predicted
        results.append(make_result(scenario_id, card))
    return results


def test_accuracy_20_of_20_target_met():
    labels = make_labels_20()
    metrics = scoring.compute_metrics(make_results_20(20, labels), labels, kind="control")
    assert metrics["accuracy"] == 100.0
    assert metrics["correct"] == 20 and metrics["class_labelled"] == 20
    assert metrics["complete"] and metrics["target"] == {"met": True, "reason": None}


def test_accuracy_16_of_20_target_met():
    labels = make_labels_20()
    metrics = scoring.compute_metrics(make_results_20(16, labels), labels, kind="control")
    assert metrics["accuracy"] == 80.0
    assert metrics["target"]["met"] is True


def test_accuracy_15_of_20_target_not_met():
    labels = make_labels_20()
    metrics = scoring.compute_metrics(make_results_20(15, labels), labels, kind="control")
    assert metrics["accuracy"] == 75.0
    assert metrics["target"]["met"] is False
    assert "16" in metrics["target"]["reason"]


def test_accuracy_0_of_20():
    labels = make_labels_20()
    metrics = scoring.compute_metrics(make_results_20(0, labels), labels, kind="control")
    assert metrics["accuracy"] == 0.0 and metrics["target"]["met"] is False


def test_errors_timeouts_and_refusals_count_in_denominator():
    labels = make_labels_20()
    results = make_results_20(16, labels)
    # 16 верных + 4 некорректных разных видов: неверный класс, отказ, тайм-аут, потеря доставки.
    results[16]["card"]["model_answer"]["class"] = CLASSES[(CLASSES.index(labels["s-16"]["class"]) + 1) % 4]
    results[17] = make_result("s-17", make_card(status="INSUFFICIENT", model_answer=False))
    results[18] = make_result("s-18", make_card(status="COLLECTING", model_answer=False, model=False),
                              timed_out=True, error="timeout", url="/alerts/9")
    results[19] = make_result("s-19", None, error="delivery_error")
    metrics = scoring.compute_metrics(results, labels, kind="control")
    assert metrics["accuracy"] == 80.0  # 16 верных, знаменатель — все 20
    assert metrics["statuses"] == {"READY": 17, "INSUFFICIENT": 1, "ERROR": 0, "missing": 1, "timeout": 1}
    assert metrics["complete"] is False
    assert metrics["target"]["met"] is False
    assert metrics["refusals"] == 1 and metrics["timeout_count"] == 1
    assert metrics["timeout_cases"][0]["scenario_id"] == "s-18"


def test_incomplete_run_missing_result():
    labels = make_labels_20()
    results = make_results_20(20, labels)
    results[19] = make_result("s-19", None, error="delivery_error")  # сценарий без карточки: 19 из 20 оценены
    metrics = scoring.compute_metrics(results, labels, kind="control")
    assert metrics["class_labelled"] == 20 and metrics["correct"] == 19
    assert metrics["accuracy"] == 95.0  # отсутствующий результат — некорректный, из знаменателя не исключён
    assert metrics["complete"] is False
    assert metrics["target"]["met"] is False and "неполный" in metrics["target"]["reason"]


def test_interrupted_run_counts_absent_scenarios_in_denominator():
    labels = make_labels_20()
    results = make_results_20(20, labels)[:19]  # прогон оборван: строки последних сценариев не записаны
    metrics = scoring.compute_metrics(results, labels, kind="control", interrupted=True)
    assert metrics["class_labelled"] == 20 and metrics["correct"] == 19
    assert metrics["accuracy"] == 95.0 and metrics["statuses"]["missing"] == 1
    assert metrics["complete"] is False and metrics["interrupted"] is True


def test_duplicate_analysis_id_raises():
    labels = make_labels_20()
    results = make_results_20(20, labels)
    results.append(dict(results[0]))  # тот же analysis_id под другим сценарием
    results[-1]["scenario_id"] = "s-99"
    with pytest.raises(ValueError, match="analysis_id"):
        scoring.compute_metrics(results, labels)


def test_repeated_scenario_ids_keep_first():
    labels = {"s-00": {"kind": "class", "class": "pipeline", "note": None}}
    first = make_result("s-00", make_card())
    first["card"]["model_answer"]["class"] = "pipeline"
    second = make_result("s-00", make_card())  # второй прогон того же инцидента — другой ответ
    metrics = scoring.compute_metrics([first, second], labels)
    assert metrics["repeats_ignored"] == ["s-00"]
    assert metrics["scenarios"] == 1 and metrics["correct"] == 1  # учтено только первое вхождение


def test_decision_change_does_not_affect_metrics():
    labels = make_labels_20()
    results = make_results_20(16, labels)
    baseline = scoring.compute_metrics(results, labels)
    changed = copy.deepcopy(results)
    for index, result in enumerate(changed):
        result["card"]["decision"] = {"result": "confirmed" if index % 2 else "rejected",
                                      "decided_at": "2026-01-01T00:00:00Z"}
    assert scoring.compute_metrics(changed, labels) == baseline  # R-06: решение не меняет оценку
    decisions = [incident["decision"] for incident in report.build_incidents(changed, labels)]
    assert decisions.count("confirmed") == 10 and decisions.count("rejected") == 10


def test_valid_answer_with_rejected_grounding_keeps_class():
    labels = {"s-00": {"kind": "class", "class": "resources", "note": None}}
    card = make_card(status="ERROR", grounding={"status": "unsupported", "cause": "memory_pressure"})
    metrics = scoring.compute_metrics([make_result("s-00", card)], labels)
    assert metrics["accuracy"] == 100.0  # класс модели сохранён и учтён
    assert metrics["statuses"]["ERROR"] == 1  # итоговый ERROR не спрятан
    assert metrics["grounding_rejected_valid"][0]["scenario_id"] == "s-00"
    assert metrics["grounding"]["rejected"] == 1


def test_russian_and_code_class_labels_both_accepted(tmp_path):
    labels_file = tmp_path / "labels.json"
    labels_file.write_text(json.dumps({
        "s-00": {"class": "зависимость"},
        "s-01": {"class": "dependency"},
    }, ensure_ascii=False), encoding="utf-8")
    labels = scoring.load_labels(labels_file)
    assert labels["s-00"]["class"] == "dependency" == labels["s-01"]["class"]
    results = [make_result("s-00", make_card()), make_result("s-01", make_card())]
    for result in results:
        result["card"]["model_answer"]["class"] = "dependency"  # код класса в ответе модели
    metrics = scoring.compute_metrics(results, labels)
    assert metrics["accuracy"] == 100.0


def test_refusal_and_technical_labels():
    labels = {
        "ok-refusal": {"kind": "refusal", "class": None, "note": None},
        "bad-refusal": {"kind": "refusal", "class": None, "note": None},
        "ok-technical": {"kind": "technical_error", "class": None, "note": None},
        "bad-technical": {"kind": "technical_error", "class": None, "note": None},
    }
    results = [
        make_result("ok-refusal", make_card(status="INSUFFICIENT", model_answer=False)),
        make_result("bad-refusal", make_card()),  # модель классифицировала, хотя эталон — отказ
        make_result("ok-technical", make_card(status="ERROR", model_answer=False, model=None)),
        make_result("bad-technical", make_card(status="ERROR", model_answer=False)),  # факты есть, но от модели
    ]
    metrics = scoring.compute_metrics(results, labels)
    matched = {case["scenario_id"]: case["matched"] for case in metrics["refusal_cases"]}
    technical = {case["scenario_id"]: case["matched"] for case in metrics["technical_label_cases"]}
    assert matched == {"ok-refusal": True, "bad-refusal": False}
    assert technical == {"ok-technical": True, "bad-technical": False}
    assert metrics["match_rate"] == 50.0
    assert metrics["target"] is None  # отладочный набор: 80 % не оценивается


def test_unlabelled_excluded_and_reported():
    labels = make_labels_20()
    results = make_results_20(20, labels)
    results.append(make_result("extra", make_card()))
    metrics = scoring.compute_metrics(results, labels)
    assert metrics["unlabelled"] == ["extra"]
    assert metrics["class_labelled"] == 20 and metrics["accuracy"] == 100.0


def test_confusion_matrix_with_no_class_row_and_column():
    labels = {
        "p1": {"kind": "class", "class": "pipeline", "note": None},
        "p2": {"kind": "class", "class": "pipeline", "note": None},
        "d1": {"kind": "class", "class": "dependency", "note": None},
        "r1": {"kind": "refusal", "class": None, "note": None},
    }
    results = [
        make_result("p1", make_card()),  # pipeline → resources: неверно
        make_result("p2", make_card(status="INSUFFICIENT", model_answer=False)),  # pipeline → нет классификации
        make_result("d1", make_card()),  # dependency → resources: неверно
        make_result("r1", make_card()),  # эталон отказ → модель дала resources
    ]
    metrics = scoring.compute_metrics(results, labels)
    rows = metrics["confusion"]["rows"]
    assert rows["pipeline"]["resources"] == 1
    assert rows["pipeline"][scoring.NO_CLASS] == 1
    assert rows["dependency"]["resources"] == 1
    assert rows[scoring.NO_CLASS]["resources"] == 1  # строка «нет классификации» для эталона без класса
    assert metrics["accuracy"] == 0.0 and metrics["match_rate"] == 0.0


def test_elapsed_and_published_share():
    labels = {"a": {"kind": "class", "class": "resources", "note": None},
              "b": {"kind": "class", "class": "resources", "note": None},
              "c": {"kind": "class", "class": "resources", "note": None}}
    results = [
        make_result("a", make_card(elapsed_ms=100)),
        make_result("b", make_card(elapsed_ms=2500)),
        make_result("c", make_card(status="INSUFFICIENT", model_answer=False, elapsed_ms=500)),
    ]
    metrics = scoring.compute_metrics(results, labels)
    assert metrics["elapsed_ms"] == {"mean": 1033, "median": 500, "max": 2500}
    assert metrics["published_share"] == 66.7  # READY 2 из 3
    assert metrics["statuses"]["INSUFFICIENT"] == 1


def test_deterministic_rounding():
    labels = {f"s-{i}": {"kind": "class", "class": "pipeline", "note": None} for i in range(3)}
    results = [make_result("s-0", make_card()), make_result("s-1", make_card()), make_result("s-2", make_card())]
    for result in results[:2]:
        result["card"]["model_answer"]["class"] = "pipeline"
    results[2]["card"]["model_answer"]["class"] = "config"
    assert scoring.compute_metrics(results, labels)["accuracy"] == 66.7


def test_report_renders_from_metrics(tmp_path):
    """Отчёты строятся из результатов и меток: markdown показывает итог, ошибки и цель."""
    labels = make_labels_20()
    results = make_results_20(17, labels)
    results[19] = make_result("s-19", None, error="delivery_error")  # неполный прогон
    metrics = scoring.compute_metrics(results, labels, kind="control")
    meta = {
        "tool": "oncall-evaluation/0.1.0",
        "run_dir": str(tmp_path),
        "dataset": {"name": "control", "kind": "control", "id": "abc123", "count": 20},
        "started_at_utc": "2026-01-01T00:00:00+00:00",
        "app": {"version": "0.2.0", "prompt_sha256": "abc", "rules_sha256": "def"},
        "model": {"version": "test:1b", "digest": None},
    }
    incidents = report.build_incidents(results, labels)
    markdown = report.render_markdown(meta, metrics, incidents)
    assert "17 из 20" in markdown
    assert "неполный" in markdown and "не достигнут" in markdown
    assert scoring.NO_CLASS in markdown
    assert report.render_csv(incidents).splitlines()[0].startswith("scenario_id")


# --------------------------------------------------------------------------------------
# Ревью PR #1: ожидаемые ID прогона, частичный прогон, контрольный набор, хеш разметки
# --------------------------------------------------------------------------------------


def test_lost_answer_is_counted_in_denominator_and_every_breakdown():
    """20 эталонов, 19 доставленных ответов: потерянный ответ даёт 19/20 и виден во всех разбивках."""
    labels = make_labels_20()
    results = make_results_20(20, labels)[:19]
    metrics = scoring.compute_metrics(results, labels, kind="control")
    assert (metrics["accuracy"], metrics["correct"], metrics["class_labelled"]) == (95.0, 19, 20)
    assert metrics["complete"] is False and metrics["missing_ids"] == ["s-19"]
    assert metrics["statuses"]["missing"] == 1 and metrics["statuses"]["READY"] == 19
    assert metrics["target"]["met"] is False
    lost = next(item for item in metrics["misclassifications"] if item["scenario_id"] == "s-19")
    assert lost["predicted"] is None
    row = metrics["confusion"]["rows"][labels["s-19"]["class"]]
    assert row[scoring.NO_CLASS] == 1, "отсутствие классификации учтено в матрице"
    incidents = report.build_incidents(results, labels, [f"s-{i:02d}" for i in range(20)])
    last = incidents[-1]
    assert (last["scenario_id"], last["status"], last["outcome"], last["error"]) == ("s-19", None, "missing", "нет результата")
    text = report.render_csv(incidents)
    assert "s-19" in text and "missing" in text


def test_partial_run_uses_saved_selected_ids_and_makes_no_acceptance_verdict():
    labels = make_labels_20()
    results = make_results_20(20, labels)[:3]
    selected = [f"s-{i:02d}" for i in range(3)]
    metrics = scoring.compute_metrics(results, labels, kind="control", expected_ids=selected)
    assert metrics["partial"] is True and metrics["complete"] is True
    assert metrics["accuracy"] == 100.0 and metrics["class_labelled"] == 3
    assert metrics["target"] == {"met": False, "reason": "частичный прогон (--only): вывод о приёмке не делается"}
    # Выбранный, но не выполненный сценарий остаётся в знаменателе и без флага прерывания.
    metrics = scoring.compute_metrics(results[:2], labels, kind="control", expected_ids=selected)
    assert metrics["accuracy"] == 66.7 and metrics["complete"] is False and metrics["missing_ids"] == ["s-02"]


@pytest.mark.parametrize(
    ("labels", "reason"),
    [
        ({f"s-{i:02d}": {"class": CLASSES[i % 4]} for i in range(19)}, "не сбалансирован"),
        ({f"s-{i:02d}": {"class": "pipeline"} for i in range(20)}, "не сбалансирован"),
        ({**{f"s-{i:02d}": {"class": CLASSES[i % 4]} for i in range(19)}, "s-19": {"refusal": True}}, "класс причины"),
    ],
)
def test_control_report_is_rejected_for_unbalanced_or_unlabelled_set(labels, reason):
    results = [{"scenario_id": key, "analysis_id": index + 1, "card": make_card()} for index, key in enumerate(labels)]
    with pytest.raises(scoring.LabelError, match="контрольный отчёт отклонён"):
        scoring.compute_metrics(results, labels, kind="control")
    # Прогон должен был выполнить 20 сценариев, а метка у одного пропала — отказ, а не исключение из знаменателя.
    full = make_labels_20()
    results = make_results_20(20, full)
    expected_ids = [f"s-{i:02d}" for i in range(20)]
    without_one = {key: value for key, value in full.items() if key != "s-19"}
    with pytest.raises(scoring.LabelError, match="нет эталонной метки"):
        scoring.compute_metrics(results, without_one, kind="control", expected_ids=expected_ids)
    # Тот же набор как отладочный отчёту не мешает: потерянная метка — не эталонный инцидент.
    assert scoring.compute_metrics(results, without_one, expected_ids=expected_ids)["accuracy"] == 100.0


def test_invalid_run_level_result_is_not_a_valid_answer():
    """Карточка получена при невоспроизведённом окружении: результат недействителен, а не READY."""
    card = make_card()
    results = [make_result("s-00", card), make_result("s-01", card, error="fault_not_applied"),
               make_result("s-02", card, error="delivery_error")]
    assert [scoring.outcome_of(result) for result in results] == ["classified", "missing", "missing"]
    metrics = scoring.compute_metrics(results, {"s-00": {"class": "resources"}, "s-01": {"class": "resources"},
                                                "s-02": {"class": "resources"}})
    assert metrics["statuses"]["missing"] == 2 and metrics["statuses"]["READY"] == 1
    assert metrics["published_share"] == 33.3 and metrics["complete"] is False


def test_rebuild_refuses_changed_labels_until_confirmed(tmp_path):
    labels = make_labels_20()
    results = make_results_20(16, labels)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "results.json").write_text(json.dumps({"meta": {"dataset": {"name": "x", "kind": "debug"}}, "results": results}),
                                          encoding="utf-8")
    first = report.write_reports(run_dir, labels)["metrics"]
    assert first["labels_sha256"] == scoring.labels_fingerprint(labels)
    again = report.write_reports(run_dir, labels)["metrics"]
    assert again == first, "та же разметка — тот же результат"

    changed = copy.deepcopy(labels)
    changed["s-00"] = {"class": "config"}
    assert scoring.labels_fingerprint(changed) != first["labels_sha256"]
    with pytest.raises(scoring.LabelError, match="разметка изменилась"):
        report.write_reports(run_dir, changed)
    assert json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))["labels_sha256"] == first["labels_sha256"], (
        "старый отчёт не пересчитан незаметно")
    forced = report.write_reports(run_dir, changed, force=True)["metrics"]
    assert forced["labels_sha256"] == scoring.labels_fingerprint(changed) and forced["correct"] == 15


def test_markdown_names_missing_scenarios_and_cards_check(tmp_path):
    labels = make_labels_20()
    results = make_results_20(20, labels)[:18]
    meta = {"dataset": {"name": "control", "kind": "control", "partial": False,
                        "scenarios": [{"id": f"s-{i:02d}"} for i in range(20)]},
            "existing_cards_check": {"checked": 172, "changed": [], "gone": [], "unchanged": True}}
    metrics = scoring.compute_metrics(results, labels, kind="control", expected_ids=[f"s-{i:02d}" for i in range(20)])
    metrics["labels_sha256"] = "abc123def456"
    text = report.render_markdown(meta, metrics, report.build_incidents(results, labels, metrics["expected_ids"]))
    assert "**неполный**" in text and "s-18, s-19" in text
    assert "сверено 172 по отдельным запросам" in text and "abc123def456" in text
    assert "Точность классификации: **90.0%** (18 из 20 инцидентов с эталонным классом)" in text
    unverified = report.render_markdown({**meta, "existing_cards_check": None}, metrics, [])
    assert "не проверены" in unverified
