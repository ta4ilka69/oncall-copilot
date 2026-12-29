"""CLI оценки качества: прогон набора сценариев через стенд и сборка отчётов. Только стандартная библиотека.

    python evaluation/run.py run                       # набор debug, стенд в compose
    python evaluation/run.py run --dry-run             # проверить набор и метки без стенда
    python evaluation/run.py run --only dbg-01,dbg-02  # часть сценариев
    python evaluation/run.py run --base http://127.0.0.1:8000 --replay-path <путь>  # внешнее приложение
    python evaluation/run.py report local-results/evaluation/<каталог прогона>

Коды возврата run: 0 — все сценарии дали результат; 1 — прогон неполный (ошибка доставки,
тайм-аут или прерывание); 2 — неустранимая ошибка (стенд не готов или не возвращён).
Метки читаются только после прогона — модулями оценки, не лаунчером (R-05).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

if __package__ in (None, ""):  # запуск как сценарий: python evaluation/run.py из корня репозитория
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evaluation import launcher, report, scoring

REPO = Path(__file__).resolve().parents[1]
DEFAULT_SET = Path("evaluation/sets/debug.json")
DEFAULT_OUT = Path("local-results/evaluation")

# В Git Bash и при перенаправлении вывода Python по умолчанию пишет в кодировке локали,
# а терминал ждёт UTF-8: кириллица превращается в кракозябры.
if sys.platform == "win32" and (os.environ.get("MSYSTEM") or not sys.stdout.isatty()):
    sys.stdout.reconfigure(encoding="utf-8")


def say(message: str) -> None:
    print(f"[evaluation] {message}", flush=True)


def labels_path_for(set_name: str, override: str | None) -> Path:
    """Путь к меткам: явный или evaluation/labels/<имя набора>.json."""
    if override:
        return Path(override)
    return REPO / "evaluation" / "labels" / f"{set_name}.json"


def _only_scenarios(manifest: dict, only: str | None) -> tuple[list, list[str]]:
    scenarios = manifest["scenarios"]
    if not only:
        return scenarios, []
    wanted = [part.strip() for part in only.split(",") if part.strip()]
    known = {scenario.id for scenario in scenarios}
    absent = [scenario_id for scenario_id in wanted if scenario_id not in known]
    return [scenario for scenario in scenarios if scenario.id in set(wanted)], absent


def dry_run(manifest: dict, labels_path: Path, only: str | None) -> int:
    """Проверяет манифест, исходные данные и метки; стенд не затрагивается."""
    scenarios, absent = _only_scenarios(manifest, only)
    if absent:
        say(f"ОШИБКА: в наборе нет сценариев: {', '.join(absent)}")
        return 2
    try:
        labels = scoring.load_labels(labels_path)
    except scoring.LabelError as exc:
        say(f"ОШИБКА: {exc}")
        return 2
    unlabelled = [scenario.id for scenario in scenarios if scenario.id not in labels]
    say(f"набор «{manifest['name']}» ({manifest['kind']}): {len(scenarios)} сценариев; метки: {labels_path}")
    for scenario in scenarios:
        label = labels.get(scenario.id)
        if label:
            mark = label["kind"] + (f":{label['class']}" if label["class"] else "")
        else:
            mark = "НЕТ МЕТКИ"
        faults = [f"{key}={value}" for key, value in scenario.environment.items()
                  if value != launcher.ENVIRONMENT_DEFAULTS[key]]
        say(f"  {scenario.id}  {scenario.input}  окружение: {{{', '.join(faults) or 'штатное'}}}  метка: {mark}")
    if unlabelled:
        say(f"ПРЕДУПРЕЖДЕНИЕ: нет эталонных меток для: {', '.join(unlabelled)} (из метрик будут исключены)")
    say("проверка пройдена: манифест, исходные данные и метки корректны; стенд не затрагивался")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    try:
        manifest = launcher.load_manifest(Path(args.set))
    except launcher.LauncherError as exc:
        say(f"ОШИБКА: {exc}")
        return 2
    labels_path = labels_path_for(manifest["name"], args.labels)
    if args.dry_run:
        return dry_run(manifest, labels_path, args.only)
    if bool(args.base) != bool(args.replay_path):
        say("ОШИБКА: --base и --replay-path задаются вместе — это внешний режим без перезапусков")
        return 2
    if args.replay_path and args.base is None:
        say("ОШИБКА: --replay-path используется только вместе с --base (внешний режим)")
        return 2
    external = bool(args.base)
    client = launcher.Client(args.base or launcher.BASE_URL)
    if external:
        stand = launcher.ExternalStand(client)
        replay_path = Path(args.replay_path)
        say(f"внешний режим: приложение {client.base_url}, нейтральный файл {replay_path}")
    else:
        stand = launcher.ComposeStand(client, progress=say)
        replay_path = REPO / launcher.REPLAY_DIRNAME / launcher.REPLAY_FILENAME
        say(f"режим compose: стенд {client.base_url}, нейтральный файл {replay_path}")

    _scenarios, absent = _only_scenarios(manifest, args.only)
    if absent:
        say(f"ОШИБКА: в наборе нет сценариев: {', '.join(absent)}")
        return 2
    out_dir = Path(args.out) if Path(args.out).is_absolute() else REPO / args.out
    try:
        outcome = launcher.run_set(
            manifest_path=args.set,
            client=client,
            stand=stand,
            replay_path=replay_path,
            out_dir=out_dir,
            timeout_s=args.timeout,
            only=args.only.split(",") if args.only else None,
            progress=say,
            ollama_url=args.ollama_url,
        )
    except launcher.LauncherError as exc:
        say(f"ОШИБКА: {exc}")
        return 2
    except launcher.ClientError as exc:
        say(f"ОШИБКА: приложение недоступно: {exc}")
        return 2

    # Итог прогона сообщается до чтения меток: результаты уже сохранены, стенд возвращён.
    if not outcome.restored:
        say("ОШИБКА: конфигурация стенда не возвращена к исходной")
    if outcome.fatal:
        say(f"ОШИБКА: прогон остановлен: {outcome.fatal}")
    say(f"результаты сохранены: {outcome.run_dir / 'results.json'}")

    # Метки читаются только здесь: результаты уже получены и сохранены (R-05). Отчёт считается
    # собранным только после записи всех файлов; иначе — ненулевой код и инструкция для повторной сборки.
    try:
        labels = scoring.load_labels(labels_path)
        metrics = report.write_reports(outcome.run_dir, labels)["metrics"]
    except scoring.LabelError as exc:
        say(f"ОШИБКА: отчёт не собран: {exc}")
        say(f"Результаты сохранены в {outcome.run_dir / 'results.json'}.")
        say(f"Чтобы собрать отчёт: python evaluation/run.py report {outcome.run_dir} --labels <файл меток>")
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        say(f"ОШИБКА: отчёт не записан ({type(exc).__name__}: {exc}); результаты: {outcome.run_dir / 'results.json'}")
        return 2

    statuses = metrics.get("statuses") or {}
    accuracy = metrics.get("accuracy")
    say(
        f"итог: точность {'н/д' if accuracy is None else f'{accuracy}%'}; "
        f"статусы READY/{statuses.get('READY', 0)} INSUFFICIENT/{statuses.get('INSUFFICIENT', 0)} "
        f"ERROR/{statuses.get('ERROR', 0)} без результата/{statuses.get('missing', 0)} "
        f"тайм-аут/{statuses.get('timeout', 0)}; прогон {'полный' if metrics['complete'] else 'неполный'}"
        + ("; частичный (--only)" if metrics.get("partial") else "")
    )
    for name in ("report.md", "report.json", "report.csv", "metrics.json"):
        if not (outcome.run_dir / name).is_file():
            say(f"ОШИБКА: отчёт не записан полностью, нет файла {name}")
            return 2
    say(f"отчёт: {outcome.run_dir / 'report.md'}")
    if not outcome.restored or outcome.fatal:
        return 2
    if not outcome.complete_run:
        return 1
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir)
    try:
        meta, _ = report.load_run(run_dir)
    except (OSError, ValueError, KeyError) as exc:
        say(f"ОШИБКА: {run_dir / 'results.json'} не читается ({type(exc).__name__}: {exc})")
        return 2
    labels_path = labels_path_for(meta.get("dataset", {}).get("name", ""), args.labels)
    try:
        labels = scoring.load_labels(labels_path)
    except scoring.LabelError as exc:
        say(f"ОШИБКА: {exc}")
        return 2
    try:
        written = report.write_reports(run_dir, labels, force=args.force)
    except scoring.LabelError as exc:
        say(f"ОШИБКА: {exc}")
        return 2
    accuracy = written["metrics"]["accuracy"]
    say(f"отчёты пересобраны без обращения к модели: {run_dir / 'report.md'}")
    say(f"точность: {'н/д' if accuracy is None else f'{accuracy}%'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evaluation/run.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="прогнать набор сценариев через стенд")
    run.add_argument("--set", default=str(DEFAULT_SET), help="манифест набора (путь от корня репозитория)")
    run.add_argument("--labels", default=None, help="файл эталонных меток; по умолчанию evaluation/labels/<набор>.json")
    run.add_argument("--out", default=str(DEFAULT_OUT), help="каталог для результатов прогона")
    run.add_argument("--timeout", type=float, default=120.0, help="тайм-аут ожидания одного анализа, с")
    run.add_argument("--base", default=None, help="внешний режим: адрес запущенного приложения, без перезапусков")
    run.add_argument("--replay-path", default=None, help="внешний режим: путь нейтрального файла replay на хосте")
    run.add_argument("--ollama-url", default="http://127.0.0.1:11434", help="адрес Ollama для digest модели")
    run.add_argument("--only", default=None, help="запустить только перечисленные сценарии: id1,id2")
    run.add_argument("--dry-run", action="store_true", help="проверить набор, метки и данные без запуска стенда")
    run.set_defaults(func=cmd_run)

    rep = subparsers.add_parser("report", help="пересобрать отчёты из каталога прогона")
    rep.add_argument("run_dir", help="каталог прогона с results.json")
    rep.add_argument("--labels", default=None, help="файл меток; по умолчанию evaluation/labels/<набор>.json")
    rep.add_argument("--force", action="store_true",
                     help="пересчитать по изменившейся разметке (иначе отчёт не пересобирается)")
    rep.set_defaults(func=cmd_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
