"""Известные причины сбоя: связь с классом (R-02), признаки и условия, фразы из проверенных значений.

Причину называет модель. Сервер проверяет, что процитированные факты действительно её подтверждают,
и для подтверждённой причины собирает краткий текст из проверенных значений (модуль grounding).

Это общая таксономия из analysis.md §11 и уточнения В3, а не эталонные метки: эталонный класс
сценария сервису недоступен. Список расширяем: новая причина — одна запись здесь.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

RuleKind = Literal["ratio", "count", "level", "growth", "down"]

# Общие пороги: доля лимита ресурса, доля неудачных вызовов зависимости, рост задержки зависимости.
LIMIT_PCT = 85.0
FAILS_PCT = 5.0
LATENCY_FLOOR_MS = 500.0
LATENCY_FACTOR = 2.0


@dataclass(frozen=True)
class MetricRule:
    """Условие на метрику причины.

    Метрика узнаётся по ключевым словам в имени (любое из keywords, а при непустом also — ещё любое из also),
    а не по одному точному ключу: правило работает и для других названий той же смысловой метрики.

    kind задаёт, что и в каких единицах сравнивается с порогом:
    - ratio  — доля в процентах не ниже threshold. Годится только для метрик-долей (unit «%» или имя вроде
               *_pct / *_percent): байты и миллисекунды с процентным порогом не сравниваются.
    - count  — положительный прирост счётчика (число событий), threshold не используется.
    - level  — уровень в собственных единицах метрики не ниже threshold; unit должен совпасть.
    - growth — рост за короткое окно: не ниже threshold и не меньше чем в factor раз выше, чем за час.
               Факт за час — база сравнения, сам причину не подтверждает.
    - down   — значение не выше threshold (доступность 0): зависимый компонент недоступен.
    """

    example: str  # ключевая метрика стенда — для справки, тестов и текста гипотезы
    keywords: tuple[str, ...]
    kind: RuleKind = "ratio"
    threshold: float = 0.0
    also: tuple[str, ...] = ()
    unit: str = ""
    factor: float = 1.0
    exclude: tuple[str, ...] = ()

    def matches(self, key: str | None) -> bool:
        if key is None:
            return False
        name = key.casefold()
        if not any(word in name for word in self.keywords):
            return False
        if any(word in name for word in self.exclude):
            return False
        return not self.also or any(word in name for word in self.also)


@dataclass(frozen=True)
class EventRule:
    """Условие на событие GitLab: упавшее, завершённое незадолго до срабатывания, с ключевыми словами описания."""

    keywords: tuple[str, ...] = ()  # пусто — любое свежее упавшее событие


@dataclass(frozen=True)
class Cause:
    code: str
    hypothesis_class: str  # класс карточки из R-02, к которому относится причина
    title: str
    # Главный признак: факт этой метрики подтверждает причину только при выполнении условия.
    # Несколько правил — разные метрики одного признака (например, счётчик неудач и нулевой флаг готовности).
    primary: tuple[MetricRule, ...] = ()
    # Сопутствующие метрики: подтверждают при выполнении условия, иначе просто не относятся к причине.
    corroborating: tuple[MetricRule, ...] = ()
    event: EventRule | None = None
    # Кого касается метрическая причина — для текста гипотезы из проверенных значений.
    subject: str = ""
    # Как построить фразу гипотезы: пик у лимита, среднее, доля, счётчик событий, доступность, задержка.
    style: str = ""


# Имена метрик, означающие внешний или внутренний компонент, от которого зависит сервис.
DEPENDENCY_WORDS = ("bank", "db_", "database", "dependenc", "upstream", "external", "downstream",
                    "partner", "vendor", "third_party", "provider")
# События, меняющие работающий сервис: деплой и его задания. Упавшая сборка его не меняет.
DEPLOY_WORDS = ("deploy", "helm", "upgrade", "rollout", "release", "деплой", "выкат")
# Алерт о сбое самой доставки: упавшее событие в окне — предмет этого алерта.
DELIVERY_ALERTS = ("DeployFailed",)

CONFIG_WORDS = ("helm", "values", "переменн", "env var", "env_var", "environment variable", "настрой", "конфигур",
                "не преобразуется", "invalid type", "invalid value", "cannot convert", "is not set", "secret",
                "секрет", "credential", "манифест", "manifest", "schema", "схем", "порт", "port=", "template",
                "readiness", "liveness", "probe", "crashloop")
CI_WORDS = ("gitlab-ci", "ci yaml", "ci config", "pipeline config", "синтаксис")
RUNNER_WORDS = ("runner", "раннер", "координатор", "executor")
ARTIFACT_WORDS = ("artifact", "артефакт", "failed to fetch", "failed to pull", "pull access denied",
                  "imagepullbackoff", "errimagepull", "manifest unknown", "no such image", "registry")

CAUSES: dict[str, Cause] = {
    cause.code: cause
    for cause in (
        Cause("memory_pressure", "ресурсы", "Давление памяти",
              primary=(MetricRule("memory_limit_used_pct", ("memory", "mem_"), "ratio", LIMIT_PCT),),
              corroborating=(MetricRule("oom_kills", ("oom",), "count"),),
              subject="Память payment",
              style="limit"),
        Cause("memory_oom", "ресурсы", "Завершения по OOM",
              primary=(MetricRule("oom_kills", ("oom",), "count"),),
              subject="Завершения payment по OOM",
              style="events"),
        Cause("disk_pressure", "ресурсы", "Давление на диск",
              primary=(MetricRule("disk_limit_used_pct", ("disk",), "ratio", LIMIT_PCT),),
              subject="Диск payment",
              style="limit"),
        Cause("cpu_pressure", "ресурсы", "Исчерпание CPU",
              primary=(MetricRule("cpu_pct", ("cpu",), "ratio", LIMIT_PCT),),
              subject="Загрузка CPU payment",
              style="average"),
        Cause("file_descriptor_exhaustion", "ресурсы", "Исчерпание файловых дескрипторов",
              primary=(MetricRule("file_descriptors_used_pct", ("file_descriptor", "fd_used", "descriptors"),
                                  "ratio", LIMIT_PCT),),
              subject="Файловые дескрипторы payment",
              style="limit"),
        Cause("dependency_timeout", "зависимость", "Таймауты внешнего компонента",
              primary=(MetricRule("bank_api_timeout_pct", ("timeout", "timed_out"), "ratio", FAILS_PCT,
                                  also=DEPENDENCY_WORDS),),
              subject="Доля таймаутов вызовов bank_api",
              style="share"),
        Cause("dependency_errors", "зависимость", "Ошибки внешнего компонента",
              primary=(MetricRule("bank_api_error_pct", ("error", "failure", "failed"), "ratio", FAILS_PCT,
                                  also=DEPENDENCY_WORDS),),
              subject="Доля ошибок вызовов bank_api",
              style="share"),
        Cause("dependency_unavailable", "зависимость", "Недоступность внешнего компонента",
              primary=(MetricRule("bank_api_up", ("availab", "_up", "reachab", "health"), "down", 0.0,
                                  also=DEPENDENCY_WORDS),),
              subject="Доступность bank_api",
              style="down"),
        Cause("dependency_latency", "зависимость", "Рост задержки внешнего компонента",
              primary=(MetricRule("bank_api_latency_ms", ("latency", "duration", "response_time", "p95", "rtt"),
                                  "growth", LATENCY_FLOOR_MS, also=DEPENDENCY_WORDS, unit="мс",
                                  factor=LATENCY_FACTOR),),
              subject="Задержка bank_api",
              style="latency"),
        Cause("pipeline_failure", "pipeline", "Сбой pipeline или deploy", event=EventRule()),
        Cause("runner_failure", "pipeline", "Отказ runner", event=EventRule(RUNNER_WORDS)),
        Cause("ci_config_error", "pipeline", "Ошибка в .gitlab-ci.yml", event=EventRule(CI_WORDS)),
        Cause("artifact_fetch_error", "pipeline", "Не получены артефакты сборки", event=EventRule(ARTIFACT_WORDS)),
        Cause("deploy_config_error", "конфиг", "Ошибка настройки deploy", event=EventRule(CONFIG_WORDS)),
        # Два признака одного: счётчик неудачных проверок растёт либо флаг готовности опущен.
        Cause("readiness_check_failing", "конфиг", "Не проходят проверки готовности",
              primary=(MetricRule("readiness_probe_failures", ("probe_fail", "probe_failure", "unhealthy",
                                                              "health_check_fail", "readiness_fail",
                                                              "liveness_fail", "not_ready"), "count"),
                       MetricRule("readiness_up", ("readiness_up", "readiness_status", "_ready", "_healthy"),
                                  "down", 0.0, exclude=("not_ready",))),
              subject="Неудачные проверки готовности payment",
              style="events"),
    )
}
