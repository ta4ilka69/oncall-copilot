# Стенд для On-call Copilot

Учебный стенд вокруг сервиса-копилота: синтетический сервис `payment` с метриками,
Prometheus, Alertmanager и имитация GitLab API. Сервис `copilot` входит в тот же compose
и поднимается вместе со стендом (`docker compose up -d --build`). Общий запуск и показы
описаны в [README репозитория](../README.md).

## Файлы

| Файл | Что это |
|---|---|
| `docker-compose.yml` | сервисы стенда: `db`, `prometheus`, `alertmanager`, `generator`, `gitlab-mock`, `copilot` |
| `.env.example` | шаблон настроек, скопируйте в `.env` (не коммитить) |
| `run.py` | запуск/пересоздание стенда с выбранным сценарием и воспроизводимой историей метрик |
| `prometheus/prometheus.yml` | конфиг Prometheus (скрейп `generator:8080` каждые 2с) |
| `prometheus/rules.yml` | алерты `HighHttp5xx` и `DeployFailed` (label `service: payment`) |
| `alertmanager/alertmanager.yml` | маршрутизация алертов в webhook `http://copilot:8000/webhooks/alertmanager` |
| `generator/generator.py` | генератор метрик синтетического сервиса `payment` (stdlib) |
| `gitlab-mock/mock.py` | **имитация** GitLab REST API (не настоящий GitLab, stdlib) |

## Запуск генератора

Команды ниже управляют источниками данных. Сам сервис Copilot запускайте отдельно
по [инструкции в корне](../README.md). Для сквозного прогона с автоматическим подбором
события GitLab используйте `dev/demo.py live`. Сам по себе `run.py` не меняет файл
`REPLAY_FILE`, который читает Copilot.

```bash
cd stand
python run.py --scenario memory --onset-min 20   # течёт память, авария 20 минут назад
python run.py --scenario runner --onset-min 10   # упал раннер на деплое
python run.py --scenario baseline                # чистое состояние
```

`run.py` останавливает `generator`/`prometheus`/`alertmanager`, удаляет их volume
(свежая воспроизводимая история за последний час; `oncall_pgdata` не трогается),
поднимает `db prometheus alertmanager generator gitlab-mock`, ждёт готовности
Prometheus и загрузки истории, печатает URLs и состояния алертов.
`--no-reset` — быстро сменить сценарий без сброса истории (перезапускает только
генератор; история повторно не отправляется).

- Prometheus: http://127.0.0.1:9090
- Alertmanager: http://127.0.0.1:9093
- Состояние генератора: http://127.0.0.1:8081/__control/state
- GitLab-имитация: http://127.0.0.1:8082/api/v4/projects/payment/pipelines
  (заголовок `PRIVATE-TOKEN` обязателен, подойдёт любое непустое значение)
- Postgres стенда: 127.0.0.1:5433 (oncall/oncall; база oncall)

## Изолированная копия стенда

Для проверки запуска с нуля поднимите вторую копию с другим именем проекта и портами:
тома и данные основного стенда не затрагиваются.

```sh
APP_COMMIT=$(git rev-parse --short HEAD) COMPOSE_PROJECT_NAME=oncall-check \
POSTGRES_PORT=55433 PROMETHEUS_PORT=19090 ALERTMANAGER_PORT=19093 \
GENERATOR_PORT=18081 GITLAB_MOCK_PORT=18082 COPILOT_PORT=18000 \
docker compose -f stand/docker-compose.yml --project-directory stand up -d --build
python dev/smoke.py --base http://127.0.0.1:18000 --expect READY
```

`APP_COMMIT` попадает в образ и виден в `/healthz` и отчётах оценки. С теми же переменными
окружения `stand/run.py` и `dev/demo.py` работают с копией: `run.py` берёт имя проекта, имена
томов и порты из итоговой конфигурации Compose и сбрасывает только тома своего проекта
(том с карточками не сбрасывается никогда), `demo.py` обращается к `COPILOT_PORT` (или
`COPILOT_BASE`). Без этих переменных оба скрипта работают с основным стендом.

Адрес Prometheus для сервиса можно переопределить (`PROMETHEUS_URL`); инструмент оценки
пользуется этим для имитации отказа источника.

## Сценарии

| Сценарий | Ожидаемый алерт | Что происходит |
|---|---|---|
| `baseline` | нет | штатная работа: 5xx 0.2%, p95 ~135мс |
| `memory` | `HighHttp5xx` | утечка памяти: 5xx 13%, p95 ~1250мс, OOM-киллы, память 65→99% лимита за 10 минут |
| `cpu` | `HighHttp5xx` | CPU 25→97% за 5 минут, 5xx 8%, p95 ~900мс |
| `disk` | `HighHttp5xx` | диск 45→99% за 15 минут, 5xx 6%, p95 ~700мс |
| `bank` | `HighHttp5xx` | таймауты банка 0.5→42% за 5 минут, 5xx 13%, p95 ~1250мс |
| `bank_down` | `HighHttp5xx` | банк-зависимость недоступна: `payment_bank_api_up` 1→0, 5xx 20%, p95 ~1250мс |
| `bank_errors` | `HighHttp5xx` | банк отвечает ошибками на 0.5→30% вызовов за 5 минут, 5xx 14%, p95 ~700мс |
| `bank_slow` | `HighHttp5xx` | задержка банка 80→1800мс за 5 минут, таймауты до 2%, 5xx 9%, p95 ~1250мс |
| `readiness` | `HighHttp5xx` | readiness-проба периодически не проходит (счётчик отказов растёт раз в минуту), 5xx 11%, p95 ~900мс |
| `fds` | `HighHttp5xx` | файловые дескрипторы 30→100% лимита за 15 минут, 5xx 17%, p95 ~900мс |
| `runner` | `DeployFailed` | упал CI-раннер: пайплайн failed, job `build` c `runner_system_failure` |
| `helm` | `DeployFailed` | деплой failed: helm-ошибка в логе `deploy-prod` (`payment.port` — строка вместо числа) |
| `ci_yaml` | `DeployFailed` | ошибка в `.gitlab-ci.yml`: pipeline failed с `yaml_errors`, заданий нет |
| `env` | `DeployFailed` | деплой failed: `PAYMENT_PORT` — не число (ошибка переменной окружения) |
| `artifact` | `DeployFailed` | сборка failed: артефакт не получен (`failed to fetch artifact: 503`) |

Авария начинается `--onset-min` минут назад (или `FAULT_START_MIN_AGO`), история
метрик за последний час согласована со сценарием. Сценарий для новых измерений
можно переключить без пересоздания: `POST /__control/scenario?name=cpu&onset_min_ago=5`.

Нехватка ресурса определяется по среднему за 15 минут, поэтому для сценария `cpu` задавайте
`--onset-min 20`: при более позднем начале сбоя среднее ниже порога, и анализ корректно
завершается отказом с подсказкой, что проверить.

## Настройка источников

В Docker Compose используется [stand/.env.example](.env.example). Для запуска приложения
на хосте предусмотрен [другой шаблон](../.env.example).

| Настройка | В Docker Compose | При запуске приложения на хосте |
|---|---|---|
| Prometheus | `live` | `replay` |
| GitLab | `replay` | `replay` |
| Ollama | `http://host.docker.internal:11434` | `http://127.0.0.1:11434` |
| PostgreSQL | `db:5432` | `127.0.0.1:5433` |

Режим `replay` читает пример из `REPLAY_FILE`, `live` обращается к источнику по HTTP,
`off` отключает источник. В карточке сохраняется режим на момент анализа.

Для обращения к имитации GitLab по HTTP задайте в `stand/.env` непустой тестовый
`GITLAB_TOKEN` и добавьте `--gitlab live` к команде `python dev/demo.py live`.
Для подключения учебного GitLab укажите `GITLAB_MODE=live`, `GITLAB_URL`, `GITLAB_PROJECT`
и токен с правами `read_api`. Храните токен вне Git. Проверка на реальном GitLab ещё не проводилась.

## Дополнительные проверки

Запускайте команды по одной из корня репозитория. Демо-скрипт временно меняет режимы
источников и перезапускает контейнер приложения для выбранного сценария.

| Команда | Что проверить |
|---|---|
| `python dev/demo.py ready` | Карточка с гипотезой на примере d01 |
| `python dev/demo.py insufficient` | При одном лишь росте 5xx видны пробелы в данных и следующий шаг |
| `python dev/demo.py error` | При недоступной модели в карточке остаются факты |
| `python dev/demo.py repeat` | Десять одинаковых уведомлений приводят к одной обработке |
| `python dev/demo.py source-failure` | При недоступном GitLab сохраняются метрики Prometheus |
| `python dev/demo.py decision` | Подтверждение и отклонение сохраняются отдельно от ответа модели |
| `python dev/demo.py restart` | Карточки доступны по прежним адресам после перезапуска |

Живой прогон (`live`) проходит цепочку генератор → Prometheus → Alertmanager → webhook → модель.
С флагами `--accept --accept-grounding` скрипт проверяет класс и подтверждение обоснования.

```sh
python dev/demo.py live --scenario memory --onset-min 20 --accept --accept-grounding   # ресурсы
python dev/demo.py live --scenario bank --onset-min 10 --accept --accept-grounding     # зависимость
python dev/demo.py live --scenario runner --onset-min 10 --accept --accept-grounding   # pipeline
python dev/demo.py live --scenario helm --onset-min 10 --accept --accept-grounding     # конфиг
python dev/demo.py live --scenario env --onset-min 10 --gitlab live --accept --accept-grounding
```

Остальные сценарии таблицы запускаются так же; для сбоев доставки (`ci_yaml`, `env`, `artifact`)
укажите `--gitlab live`, чтобы событие пришло из имитации GitLab.

## API

| Метод и путь | Назначение |
|---|---|
| `POST /webhooks/alertmanager` | Приём уведомления. Если подходящий алерт не сохранился, возвращается HTTP 503 |
| `GET /alerts/{id}` | Карточка для дежурного |
| `GET /api/alerts` | Последние 50 карточек |
| `GET /api/alerts/{id}` | Результат анализа в JSON |
| `POST /api/alerts/{id}/decision` | Поле `decision` со значением `confirmed` или `rejected`. Без опубликованной гипотезы возвращается HTTP 409 |
| `GET /healthz` | Состояние базы, источников, модели и обработчика; версия приложения и коммит сборки |

## Локальная разработка

Для standalone-версии Ollama под Windows переменная `OLLAMA_HOME` задаёт каталог
с файлом `bin/ollama.exe`. Из корня репозитория выполните

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 start
powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 pull -Model qwen2.5:3b-instruct
```

Для запуска приложения на хосте задайте `DATABASE_URL` в переменной окружения: миграции читают
только её, а приложение берёт ту же переменную из окружения или из корневого `.env`.
Установите зависимости из `requirements.txt`, затем выполните `alembic upgrade head`
и `python -m app`. Освободите порт 8000, если его занимает контейнер Copilot.

Для тестов на PostgreSQL используйте выделенный тестовый сервер и роль с правом
`CREATEDB`. Укажите адрес подключения в `TEST_DATABASE_URL` и выполните
`python -m pytest tests -q`. С такой ролью тесты создают и удаляют временную базу.

## Остановка

В каталоге `stand` выполните `docker compose stop`. Карточки сохраняются в томе
`oncall_pgdata` (префикс — имя проекта). Команда `docker compose down -v` удаляет том вместе с данными.
