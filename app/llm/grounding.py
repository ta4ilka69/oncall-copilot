"""Проверка обоснования: подтверждают ли процитированные факты причину, которую назвала модель.

Это отдельная проверка, не проверка схемы (validate) и не оценка качества. Схема отвечает
«ответ корректно устроен», обоснование — «указанные факты действительно говорят о названной причине».

Логика публикации:
- supported — есть хотя бы один подтверждающий факт и ни одного противоречащего. Публикуется
  гипотеза с классом модели и текстом, собранным из проверенных значений. Исходная формулировка
  модели сохраняется отдельно (analysis.model_text) и не переписывается.
- contradicted — процитированный факт относится к причине, но не выполняет её условие
  (например, диск 45% назван переполнением). Объяснение не публикуется: итог ERROR с причиной
  отклонения, исходные данные сохранены. Повторных запросов к модели нет.
- unsupported — ни один из процитированных фактов не относится к причине. Итог ERROR.

Текст собирается только из фактов, прошедших проверку. Значения ниже порога в него не попадают:
для диска 45% нельзя сказать о переполнении, одного высокого значения памяти мало для «утечки».

Одни и те же правила (`signs` и `check`) отбирают кандидатов для модели и проверяют её выбор.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..collectors.types import SOURCE_GITLAB
from ..facts import METRIC_META, FactDraft, format_number, minutes_before, moment_phrase, window_phrase
from .causes import CAUSES, DELIVERY_ALERTS, DEPLOY_WORDS, Cause, EventRule, MetricRule

SUPPORTED = "supported"
CONTRADICTED = "contradicted"
UNSUPPORTED = "unsupported"

FAILED_STATUSES = ("failed", "canceled")
# Свежесть события: упавшее (failed) относится к сбою, если завершилось в пределах часа до срабатывания;
# отменённое (canceled) — только если отмена свежая, старая отмена к сбою не относится.
FRESH_FAILED = timedelta(minutes=60)
FRESH_CANCELED = timedelta(minutes=15)

SHORT_WINDOW, LONG_WINDOW = "15m", "60m"
# Суффиксы имён метрик-долей: только их можно сравнивать с процентным порогом.
SHARE_SUFFIXES = ("_pct", "_percent", "_utilization", "_utilisation", "_usage", "pct")
# Окончания имён метрик в единицах правила, когда источник не указал единицу.
UNIT_SUFFIXES = {"мс": ("_ms", "_millis", "_milliseconds"), "s": ("_s", "_seconds"), "B": ("_bytes",)}


@dataclass(slots=True)
class Grounding:
    status: str
    cause: str
    supports: list[str] = field(default_factory=list)
    contradictions: list[dict] = field(default_factory=list)
    unrelated: list[str] = field(default_factory=list)
    # Текст гипотезы, собранный из проверенных значений; только при supported.
    text: str | None = None
    # Причина отклонения целиком, когда она не сводится к отдельному факту (причина вне списка кандидатов).
    reason: str | None = None

    @property
    def title(self) -> str:
        return CAUSES[self.cause].title

    def summary(self) -> str:
        """Причина отклонения для карточки."""
        if self.reason:
            return self.reason
        parts = [f"{item['id']} — {item['reason']}" for item in self.contradictions]
        if self.status == UNSUPPORTED:
            return f"ни один из процитированных фактов ({', '.join(self.unrelated) or 'нет'}) не относится к причине «{self.title}»"
        head = f"причина «{self.title}» не подтверждается: "
        return head + "; ".join(parts)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "cause": self.cause,
            "title": self.title,
            "supports": self.supports,
            "contradictions": self.contradictions,
            "unrelated": self.unrelated,
            "reason": self.reason,
        }


def event_relevant(draft: FactDraft, alertname: str) -> bool:
    """Относится ли событие GitLab к инциденту этого алерта.

    Для алерта о сбое доставки упавшее событие — сам предмет алерта. Для сбоя работающего сервиса
    событие может быть причиной, только если оно меняет сервис: это deploy (или его задание),
    а не упавшая сборка — она не доходит до работающей версии.
    """
    if alertname in DELIVERY_ALERTS:
        return True
    return draft.kind == "deploy" or any(word in (draft.detail or "").casefold() for word in DEPLOY_WORDS)


def check(
    cause_code: str,
    fact_ids: list[str],
    drafts: dict[str, FactDraft],
    reference: datetime,
    alertname: str | None = None,
) -> Grounding:
    """Сопоставляет причину с каждым процитированным фактом этого анализа."""
    cause = CAUSES[cause_code]
    grounding = Grounding(UNSUPPORTED, cause_code)
    siblings = {(d.metric, d.window): d for d in drafts.values() if d.source != SOURCE_GITLAB}
    for key in fact_ids:
        draft = drafts[key]
        verdict, reason = _verdict(cause, draft, reference, siblings, alertname)
        if verdict == SUPPORTED:
            grounding.supports.append(key)
        elif verdict == CONTRADICTED:
            grounding.contradictions.append({"id": key, "reason": reason})
        else:
            grounding.unrelated.append(key)
    if grounding.contradictions:
        grounding.status = CONTRADICTED
    elif grounding.supports:
        grounding.status = SUPPORTED
        grounding.text = phrase(cause, [drafts[key] for key in grounding.supports], reference, siblings)
    return grounding


# Ресурс «у самого лимита» — прямой признак, как OOM или отказ зависимости.
AT_LIMIT_PCT = 90.0
# Свежее упавшее событие (deploy) — не старше стольких минут.
FRESH_EVENT_MINUTES = 15


def evidence_rank(cause_code: str, draft: FactDraft, reference: datetime) -> float:
    """Насколько прямо факт доказывает причину — для порядка кандидатов в запросе к модели.

    Те же приоритеты, что перечислены в промпте: отказ зависимости, OOM, счётчик событий и свежий упавший
    deploy; затем ресурс у самого лимита, рост задержки и более старое событие; затем превышение порога доли.
    Меньшая модель чаще выбирает первого кандидата, поэтому список начинается с более прямых доказательств.
    """
    cause = CAUSES[cause_code]
    if cause.event is not None:
        fresh = draft.finished_at and minutes_before(draft.finished_at, reference) <= FRESH_EVENT_MINUTES
        return 4.0 if fresh else 3.0
    # Признак может входить через сопутствующую метрику (OOM для давления памяти).
    rule = next(rule for rule in (*cause.primary, *cause.corroborating) if rule.matches(draft.metric))
    if rule.kind in ("down", "count"):
        return 4.0
    if rule.kind == "growth":
        return 3.0
    if rule.style in ("limit", "average"):
        return 4.0 if draft.value >= AT_LIMIT_PCT else 2.5
    return 2.0 + min(draft.value / rule.threshold - 1.0, 1.0)


def signs(
    draft: FactDraft,
    reference: datetime,
    siblings: dict[tuple[str, str], FactDraft] | None = None,
    alertname: str | None = None,
) -> list[str]:
    """Причины, чьё условие факт выполняет, — по тем же правилам, что при проверке обоснования.

    Поле signs у факта в запросе к модели избавляет её от сравнения многих чисел с порогами:
    результат перестаёт зависеть от того, какая метрика попалась первой в списке.

    siblings — факты той же метрики за другое окно (нужны для причин-роста), alertname — алерт
    анализа (по нему решается, относится ли событие GitLab к инциденту).
    """
    found = []
    specific = _specific_event_cause(draft, reference, siblings, alertname)
    for code, cause in CAUSES.items():
        if code == "pipeline_failure" and specific is not None:
            continue  # событие точнее описывается конкретной причиной; общий сбой не дублирует кандидата
        if _verdict(cause, draft, reference, siblings, alertname)[0] == SUPPORTED:
            found.append(code)
    return found


def _specific_event_cause(
    draft: FactDraft, reference: datetime, siblings, alertname: str | None
) -> str | None:
    """Конкретная событийная причина (runner, .gitlab-ci.yml, артефакты, настройка deploy), которой отвечает факт."""
    if draft.source != SOURCE_GITLAB:
        return None
    for code, cause in CAUSES.items():
        if cause.event is not None and cause.event.keywords:
            if _verdict(cause, draft, reference, siblings, alertname)[0] == SUPPORTED:
                return code
    return None


def _verdict(
    cause: Cause,
    draft: FactDraft,
    reference: datetime,
    siblings: dict[tuple[str, str], FactDraft] | None,
    alertname: str | None,
) -> tuple[str, str | None]:
    if cause.event is not None:
        if draft.source != SOURCE_GITLAB:
            return UNSUPPORTED, None
        # Событие с конкретной причиной (ошибка настройки, runner, .gitlab-ci.yml) не обосновывает
        # общий сбой: для него такой кандидат не предлагался, и подтверждением он не становится.
        specific = _specific_event_cause(draft, reference, siblings, alertname) if cause.code == "pipeline_failure" else None
        if specific is not None:
            return CONTRADICTED, (f"событие точнее описывается причиной «{CAUSES[specific].title}»"
                                  " и общий сбой pipeline не обосновывает")
        return _event_verdict(cause.event, draft, reference, alertname)
    if draft.source == SOURCE_GITLAB or draft.metric is None or draft.value is None:
        return UNSUPPORTED, None
    # Несколько правил одного признака: достаточно выполнения любого; если ни одно не выполнено,
    # противоречием считается первое подходящее по смыслу метрики.
    matched = [rule for rule in cause.primary if rule.matches(draft.metric) and _comparable(rule, draft)]
    if any(_holds(rule, draft, siblings) for rule in matched):
        return SUPPORTED, None
    if matched:
        return CONTRADICTED, _fails(matched[0], draft, siblings)
    for rule in cause.corroborating:
        if rule.matches(draft.metric) and _comparable(rule, draft):
            # Сопутствующий признак не выполняется — он просто не относится к причине.
            return (SUPPORTED, None) if _holds(rule, draft, siblings) else (UNSUPPORTED, None)
    return UNSUPPORTED, None


def _comparable(rule: MetricRule, draft: FactDraft) -> bool:
    """Единицы и смысл метрики позволяют сравнить её с порогом правила.

    Долю сравниваем с процентным порогом только у метрик-долей: байты или миллисекунды не могут
    «достигать 85%». Уровень и рост — только в единицах правила. Факт за час для причины-роста —
    база сравнения, а не признак.
    """
    if rule.kind == "growth" and draft.window != SHORT_WINDOW:
        return False
    name = (draft.metric or "").casefold()
    if rule.kind == "ratio":
        return draft.unit == "%" if draft.unit else name.endswith(SHARE_SUFFIXES)
    if rule.kind in ("level", "growth"):
        if draft.unit:
            return draft.unit == rule.unit
        return name.endswith(UNIT_SUFFIXES.get(rule.unit, ("_" + rule.unit,)))
    return True


def _holds(rule: MetricRule, draft: FactDraft, siblings) -> bool:
    value = draft.value
    if rule.kind == "count":
        return value > 0
    if rule.kind == "down":
        return value <= rule.threshold
    if rule.kind == "growth":
        # Рост считается за короткое окно против часа: не ниже порога и не меньше чем в factor раз выше базы.
        base = (siblings or {}).get((draft.metric, LONG_WINDOW))
        return (
            base is not None and base.value is not None
            and value >= rule.threshold and value >= rule.factor * base.value
        )
    return value >= rule.threshold


def _title(draft: FactDraft) -> str:
    return METRIC_META.get(draft.metric or "", (draft.metric or "", ""))[0]


def _fails(rule: MetricRule, draft: FactDraft, siblings) -> str:
    shown = format_number(draft.value) + (f" {draft.unit}" if draft.unit else "")
    when = window_phrase(draft.window or SHORT_WINDOW)
    title = _title(draft)
    if rule.kind == "down":
        return f"{title} {when} — {shown}: компонент был доступен"
    if rule.kind == "count":
        return f"{title} {when} — {shown}, прирост не положителен"
    if rule.kind == "growth":
        base = (siblings or {}).get((draft.metric, LONG_WINDOW))
        if base is None or base.value is None:
            return f"нет значения {title} за час до срабатывания для сравнения"
        base_shown = format_number(base.value) + (f" {base.unit}" if base.unit else "")
        return (f"{title} {when} — {shown}: меньше порога {format_number(rule.threshold)}"
                f" либо менее чем в {format_number(rule.factor)} раза выше значения за час ({base_shown})")
    threshold = format_number(rule.threshold) + (f" {rule.unit}" if rule.unit else "")
    return f"{title} {when} — {shown}, ниже порога {threshold}"


def _event_verdict(rule: EventRule, draft: FactDraft, reference: datetime, alertname: str | None) -> tuple[str, str | None]:
    if draft.status not in FAILED_STATUSES:
        return CONTRADICTED, f"событие {draft.kind} завершилось со статусом «{draft.status}», а не сбоем"
    if draft.finished_at is None:
        return CONTRADICTED, f"на момент срабатывания событие {draft.kind} ещё не завершено"
    fresh = FRESH_CANCELED if draft.status == "canceled" else FRESH_FAILED
    if reference - draft.finished_at > fresh:
        limit = fresh // timedelta(minutes=1)
        return CONTRADICTED, (f"событие завершено за {minutes_before(draft.finished_at, reference)} минут до срабатывания"
                              f" — раньше {limit} минут, к сбою не относится")
    if alertname is not None and not event_relevant(draft, alertname):
        return CONTRADICTED, "упавшая сборка не меняет работающий сервис: к его сбою относятся только события deploy"
    if rule.keywords and not any(word in (draft.detail or "").casefold() for word in rule.keywords):
        return CONTRADICTED, "в описании события нет признака этой причины"
    return SUPPORTED, None


def limit_word(value: float) -> str:
    """Близость к лимиту, достижение и превышение — разные утверждения."""
    if value > 100:
        return "превышает лимит"
    if value >= 100:
        return "достигает лимита"
    if value >= 95:
        return "почти достигает лимита"
    return "близка к лимиту"


def _windows(drafts: list[FactDraft]) -> list[FactDraft]:
    return sorted(drafts, key=lambda d: (d.window or ""))


def _by_metric(drafts: list[FactDraft]) -> list[list[FactDraft]]:
    """Группы фактов по метрике в порядке появления; внутри группы короткое окно первым.

    Разные метрики не склеиваются: сравнение двух окон имеет смысл только для одной метрики.
    """
    groups: dict[str, list[FactDraft]] = {}
    for draft in _windows(drafts):
        groups.setdefault(draft.metric or "", []).append(draft)
    return list(groups.values())


def _value(draft: FactDraft) -> str:
    return format_number(draft.value) + (f" {draft.unit}" if draft.unit else "")


def _estimate(draft: FactDraft) -> str:
    return "оценка прироста ≈" + format_number(draft.value) if draft.estimate else format_number(draft.value)


def _events_phrase(subject: str, own: list[FactDraft]) -> str:
    """Счётчик событий одной метрики: окно берётся у каждого факта, остальные окна добавляются через запятую."""
    first, rest = own[0], own[1:]
    named = subject[0].lower() + subject[1:]
    text = f"{window_phrase(first.window or SHORT_WINDOW).capitalize()} зафиксированы {named} — {_estimate(first)}"
    for draft in rest:
        text += f", {window_phrase(draft.window or SHORT_WINDOW)} — {_estimate(draft)}"
    return text + "."


def phrase(cause: Cause, supporting: list[FactDraft], reference: datetime, siblings=None) -> str:
    """Краткая фраза из проверенных значений; никаких утверждений сверх фактов.

    Период берётся из окна каждого факта: значение за час не выдаётся за последние 15 минут.
    Подтверждённые факты группируются по метрике, каждая группа описывается отдельно.
    siblings — та же метрика за другое окно: для причины-роста в фразу попадает база за час.
    """
    if cause.event is not None:
        return _event_phrase(cause, supporting[0], reference)
    own = [d for d in supporting if any(rule.matches(d.metric) for rule in cause.primary)]
    extra = [d for d in supporting if d not in own]
    sentences = [_metric_sentence(cause, group, siblings) for group in _by_metric(own)]
    sentences.extend(_count_sentence(cause, group) for group in _by_metric(extra))
    return " ".join(sentences)


def _subject(rule: MetricRule, draft: FactDraft) -> str:
    """Кого касается метрика: subject правила — про стендовую метрику, для другой берём её название."""
    return rule.subject if rule.example == draft.metric and rule.subject else _title(draft)


def _metric_sentence(cause: Cause, group: list[FactDraft], siblings) -> str:
    """Фраза по подтверждённым фактам одной метрики; вид фразы задаёт правило, период — окно факта."""
    rule = next(rule for rule in cause.primary if rule.matches(group[0].metric))
    if rule.kind == "count":
        return _events_phrase(_subject(rule, group[0]), group)
    if rule.kind == "down":
        return _down_phrase(cause, rule, group)
    if rule.kind == "growth":
        return _latency_phrase(rule, group, siblings)
    return _level_phrase(rule, group)


def _count_sentence(cause: Cause, group: list[FactDraft]) -> str:
    """Сопутствующий признак (завершения по OOM при давлении памяти): только сами наблюдения.

    Главный уровень (процент памяти) не додумывается — его в подтвердившихся фактах может не быть.
    """
    rule = next(rule for rule in cause.corroborating if rule.matches(group[0].metric))
    return _events_phrase(_subject(rule, group[0]), group)


def _down_phrase(cause: Cause, rule: MetricRule, group: list[FactDraft]) -> str:
    """Нулевое значение за окно — хотя бы один неуспешный замер, а не непрерывный простой."""
    values = ", ".join(f"{window_phrase(d.window or SHORT_WINDOW)} — {_value(d)}" for d in group)
    consequence = ("зависимый компонент не отвечал" if cause.hypothesis_class == "зависимость"
                   else "сервис не был готов принимать запросы")
    return f"{_subject(rule, group[0])}: {values}. Был хотя бы один неуспешный замер: {consequence}."


def _latency_phrase(rule: MetricRule, group: list[FactDraft], siblings) -> str:
    """Рост задержки: короткое окно против часа — той же метрики, взятым из базы сравнения."""
    text = f"{_subject(rule, group[0])} выросла: {_value(group[0])} {window_phrase(group[0].window or SHORT_WINDOW)}"
    base = (siblings or {}).get((group[0].metric, LONG_WINDOW))
    if base is not None and base is not group[0]:
        text += f" против {_value(base)} {window_phrase(base.window or LONG_WINDOW)}"
    return text + "."


def _level_phrase(rule: MetricRule, group: list[FactDraft]) -> str:
    """Уровень одной метрики по окнам: каждое окно названо своим периодом, час идёт сравнением."""
    subject = _subject(rule, group[0])
    first, rest = group[0], group[1:]
    if rule.style == "share":
        text = f"{subject} достигает {_value(first)} {window_phrase(first.window or SHORT_WINDOW)}"
    else:
        measure = "пик" if rule.style == "limit" else "в среднем"
        text = f"{subject} {limit_word(first.value)}: {measure} {_value(first)} {window_phrase(first.window or SHORT_WINDOW)}"
    for draft in rest:
        if rule.style == "share":
            text += f" против {_value(draft)} {window_phrase(draft.window or SHORT_WINDOW)}"
        else:
            text += f", {window_phrase(draft.window or SHORT_WINDOW)} — {_value(draft)}"
    return text + "."


def _event_phrase(cause: Cause, draft: FactDraft, reference: datetime) -> str:
    assert draft.finished_at is not None
    when = moment_phrase(draft.finished_at, reference)
    detail = draft.detail or ""
    if cause.code == "runner_failure":
        return f"Сборка не выполнена из-за runner ({when}): {detail}."
    if cause.code == "ci_config_error":
        return f"Ошибка в .gitlab-ci.yml ({when}): {detail}."
    if cause.code == "artifact_fetch_error":
        return f"Артефакты сборки не получены ({when}): {detail}."
    if cause.code == "deploy_config_error":
        return f"Deploy упал из-за настройки ({when}): {detail}."
    return f"Упавший {draft.kind}, завершённый {when}: {detail}."
