# Переобучение в Airflow (этап 7)

Три DAG'а на Airflow 3.4.1 (`airflow/dags/`) замыкают цикл «мониторинг → новые данные →
переобучение → проверка → продвижение». Вся логика ML остаётся в CLI из `src/`, DAG'и только
решают, когда и в каком порядке их вызывать.

```
credit_pd_drift_monitoring  (ежедневно 06:00 МСК)  ── Asset credit_pd/drift_detected ──┐
                                                                                       ├─► credit_pd_retrain
credit_pd_ingest            (по запросу)            ── Asset credit_pd/raw_data ───────┤   (пн 03:00 МСК
                                                                                       │    или любое событие)
```

| DAG | Расписание | Что делает | Asset'ы |
|---|---|---|---|
| `credit_pd_drift_monitoring` | `CronTriggerTimetable("0 6 * * *")` | отчёт Evidently по сценарию из `params.scenario` (по умолчанию `baseline`); при коде 2 — ветка с событием | публикует `credit_pd/drift_detected` только при дрифте |
| `credit_pd_ingest` | вручную или через REST API | новая выгрузка: Great Expectations → замена `data/raw/UCI_Credit_Card.csv` и `dvc add` | публикует `credit_pd/raw_data`, если данные действительно изменились |
| `credit_pd_retrain` | `AssetOrTimeSchedule`: еженедельный cron или любое из двух событий | проверка данных → `dvc repro train evaluate` → quality gate → MLflow → публикация (выключена) | потребляет оба |

У всех DAG'ов `max_active_runs=1`, `catchup=False`, ретраи (по умолчанию 1 через 5 мин) и
таймауты задач; описание каждого DAG'а и задачи (`doc_md`) видно в UI.

## credit_pd_retrain

| Задача | Что делает | Ретраи, таймаут |
|---|---|---|
| `describe_trigger` | причина запуска: `schedule`, `manual`, `raw_data`, `drift` (из `triggering_asset_events`) | 1, 30 мин |
| `prepare_workspace` | рабочая копия на месте, сырые данные есть, файлы прошлого запуска в `reports/retrain/` удалены | 2, 20 мин |
| `snapshot_champion` | какая версия сейчас `champion` и её ROC-AUC (`reports/retrain/baseline.json`) | 1, 5 мин |
| `validate_data` | Great Expectations по `data/raw/UCI_Credit_Card.csv` | 0, 10 мин |
| `retrain_model` | `dvc repro [--force] train evaluate` | 1, 2 ч |
| `quality_gate` | сравнение новой модели с champion (`reports/retrain/gate.json`) | 0, 10 мин |
| `promote_model` | alias `champion` → новая версия, `previous` → прежняя, теги версии | 1, 5 мин |
| `restore_champion` | только если упали `retrain_model` или `quality_gate` (`one_failed`): возврат `champion` | 1, 5 мин |
| `publication_enabled` | short-circuit: модель сменилась и `CREDIT_PD_PUBLISH=true` | 1, 30 мин |
| `publish_artifacts` | коммит `dvc.lock` и отчётов в ветку `retrain/<время>-v<версия>`, кэш DVC в `dvc-storage` | 1, 20 мин |
| `trigger_deploy` | `workflow_dispatch` CI/CD (`ci-cd.yml`) на этой ветке | 2, 30 мин |

Параметры запуска: `force` (переобучить, даже если DVC не видит изменений), `tolerance`
(0.005) и `min_roc_auc` (0.75).

**Почему DVC, а не просто `python -m src.models.train`.** `dvc repro` сам решает, нужно ли
обучение: если данные, код и параметры не менялись, стадии пропускаются, gate возвращает
`unchanged`, и еженедельный запуск занимает секунды. Новая выгрузка из `credit_pd_ingest` меняет
хэш сырых данных, и DVC перезапускает `validate → prepare → train → evaluate`.

Событие дрифта само по себе модель не улучшит: переобучение на тех же данных даст ту же модель.
Поэтому по дрифту DAG запускается, но реально обучает модель, только если к этому моменту
пришли новые данные (или задан `force`); иначе gate честно возвращает `unchanged`.

### Безопасность приёма данных

`credit_pd_ingest` принимает файл только из `data/incoming/`: шаблон параметра не пропускает
подкаталоги и `..`. Файл открывается один раз — относительно дескриптора каталога и с
`O_NOFOLLOW`, после `fstat` (только обычный файл) копируется в каталог запуска
`reports/ingest/<run_id>/`. Подставить символическую ссылку между проверкой и чтением нельзя.
Дальше работают только с копией: SHA-256 — отметка «проверено» — записывается лишь после
успешной проверки Great Expectations (иначе копия удаляется), и регистрация сверяет его перед
заменой сырых данных. Каталог свой у каждого запуска, поэтому чужая или устаревшая копия не
пройдёт. Проверено на сценариях: обычный приём, подмена копии после проверки, отсутствие отметки
(проверка упала), символическая ссылка вместо файла.

## Quality gate и продвижение

Логика — в `src/models/registry.py` (функции без зависимостей от Airflow, тесты —
`tests/test_registry.py`). Кандидат проходит gate, если ROC-AUC на test:

- не ниже `min_roc_auc` = 0.75 — уровень логистической регрессии (0.758), ниже которого бустинг
  опускается, только если что-то сломалось в данных или признаках;
- не ниже ROC-AUC champion минус `tolerance` = 0.005 — меньше стандартной ошибки ROC-AUC на
  нашем test (около 0.007 при 6000 строк), то есть допускается шум, но не заметное ухудшение.

Champion для сравнения **заново оценивается на текущем test** (`mlflow.sklearn.load_model` по
номеру версии). После новой выгрузки test другой, и ROC-AUC, записанный при обучении champion,
с кандидатом несравним.

Стадия `train` при обучении сама регистрирует версию и ставит ей alias `champion` (так было
удобно при ручных запусках, а менять её значит перестраивать `dvc.lock`). Поэтому до обучения
`snapshot_champion` запоминает прежнюю версию, а при провале gate или обучения
`restore_champion` возвращает alias на неё и помечает кандидата тегом `quality_gate=rejected`.
Задача gate при этом падает, весь запуск помечается failed, публикации нет.

После продвижения у версии теги `quality_gate=passed`, `gate_roc_auc`, `promoted_at`,
`retrain_trigger`. Ручной откат:

```bash
python -m src.models.registry rollback   # champion <- previous, версия получает тег rolled_back
```

Откаченная версия больше не пройдёт gate автоматически, даже если останется в `models/`.

## Режимы исполнения

Тяжёлые шаги — команды CLI в рабочей копии репозитория. Где она и чем исполняются команды,
задаёт `CREDIT_PD_EXECUTION` (переменная окружения или Airflow Variable; нужна уже при разборе
DAG'а, поэтому удобнее `AIRFLOW_VAR_CREDIT_PD_EXECUTION`):

| | `local` (по умолчанию) | `kubernetes` |
|---|---|---|
| оператор | `BashOperator` | `KubernetesPodOperator` |
| где | каталог `CREDIT_PD_REPO` (по умолчанию — репозиторий, в котором лежат DAG'и) | PVC `credit-pd-workspace` (`airflow/workspace-pvc.yaml`): git clone, кэш DVC, `mlflow.db` |
| окружение | `.venv` (обучение), `.venv-monitoring` (Evidently) | образы `ghcr.io/deepmindme/credit-pd-pipeline/trainer` и `.../drift-monitor` |
| ресурсы | — | trainer: 2 CPU / 4 Gi (limit 4 / 8 Gi), drift-monitor: 0.5 CPU / 1 Gi (limit 1 / 2 Gi) |

Результаты шагов приходят в XCom одной строкой JSON (последняя строка stdout; в Kubernetes —
через `/airflow/xcom/return.json`), так что сам Airflow не импортирует ни pandas, ни sklearn.
Провайдер `cncf.kubernetes` импортируется в `try`: в local-режиме DAG'и разбираются и без него
(это проверяет `test_local_mode_does_not_need_kubernetes_provider`).

Остальные настройки (Variable или переменная окружения с тем же именем):

| Имя | По умолчанию | Зачем |
|---|---|---|
| `CREDIT_PD_REPO` | корень репозитория | рабочая копия в local-режиме |
| `CREDIT_PD_VENV`, `CREDIT_PD_MONITORING_VENV` | `<repo>/.venv`, `<repo>/.venv-monitoring` | окружения в local-режиме |
| `CREDIT_PD_IMAGE_TAG` | `latest` | тег образов trainer и drift-monitor |
| `CREDIT_PD_PUSHGATEWAY` | не задан | адрес Pushgateway для отчёта Evidently |
| `CREDIT_PD_PUBLISH` | `false` | публикация после продвижения |
| `CREDIT_PD_GITHUB_TOKEN` | — | токен для `git push` и `workflow_dispatch` (маскируется в логах) |
| `CREDIT_PD_GITHUB_REPO`, `CREDIT_PD_DEPLOY_WORKFLOW` | `deepmindme/credit-pd-pipeline`, `ci-cd.yml` | куда отправлять `workflow_dispatch` |

Публикация собирает коммит во временном индексе (`GIT_INDEX_FILE`): текущая ветка и индекс
рабочей копии не трогаются, в коммит попадают только `dvc.lock`, `data/`, `reports/`.

## Запуск локально

```bash
python3.11 -m venv .venv-airflow
.venv-airflow/bin/pip install -r requirements-airflow.txt \
    -c https://raw.githubusercontent.com/apache/airflow/constraints-3.4.1/constraints-3.11.txt

export AIRFLOW_HOME=$HOME/airflow-credit-pd            # вне репозитория
export AIRFLOW__CORE__DAGS_FOLDER=$PWD/airflow/dags
export AIRFLOW__CORE__LOAD_EXAMPLES=False
.venv-airflow/bin/airflow db migrate
.venv-airflow/bin/airflow dags list-import-errors

# один запуск без планировщика
.venv-airflow/bin/airflow dags test credit_pd_drift_monitoring -c '{"scenario": "data_drift"}'
.venv-airflow/bin/airflow dags test credit_pd_ingest -c '{"source": "data/incoming/UCI_Credit_Card.csv"}'
.venv-airflow/bin/airflow dags test credit_pd_retrain -c '{"force": true}'

# планировщик, API и UI с триггерами по событиям
.venv-airflow/bin/airflow standalone
```

Airflow ставится в отдельный venv: у него сотни зависимостей с собственными пинами, и с
основным окружением (pandas 3, MLflow, torch) они не совместимы. Задачи этот venv не
использует. В local-режиме DAG'и меняют рабочую копию (`dvc.lock`, `models/`, `mlflow.db`),
поэтому для регулярной работы лучше отдельный клон, указанный в `CREDIT_PD_REPO`.

Тесты DAG'ов: `.venv-airflow/bin/pytest --noconftest tests/test_dags.py` (`--noconftest` —
потому что `tests/conftest.py` импортирует sklearn, которого в этом venv нет; в основном
окружении тест пропускается).

## Kubernetes

Values официального чарта — `airflow/helm-values.yaml`: `KubernetesExecutor` (под на задачу,
постоянных воркеров и Redis нет), DAG'и через git-sync из `airflow/dags` ветки `main`,
namespace `airflow`, `allowPodLaunching` для `KubernetesPodOperator`, режим
`AIRFLOW_VAR_CREDIT_PD_EXECUTION=kubernetes`. Секретов в файле нет: пароль PostgreSQL,
строка подключения к метаданным, ключ Fernet, ключи API-сервера и JWT берутся из Secret,
созданных до установки, а `createUserJob` выключен, чтобы чарт не завёл пользователя с паролем
по умолчанию.

```bash
helm repo add apache-airflow https://airflow.apache.org
kubectl create namespace airflow
kubectl apply -f airflow/workspace-pvc.yaml

PG_PASSWORD=$(openssl rand -hex 24)
kubectl -n airflow create secret generic credit-pd-airflow-postgresql \
    --from-literal=postgres-password="$PG_PASSWORD"
kubectl -n airflow create secret generic credit-pd-airflow-metadata \
    --from-literal=connection="postgresql://postgres:${PG_PASSWORD}@airflow-postgresql.airflow:5432/postgres?sslmode=disable"
kubectl -n airflow create secret generic credit-pd-airflow-fernet-key \
    --from-literal=fernet-key="$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
kubectl -n airflow create secret generic credit-pd-airflow-api-secret-key \
    --from-literal=api-secret-key="$(openssl rand -hex 32)"
kubectl -n airflow create secret generic credit-pd-airflow-jwt-secret \
    --from-literal=jwt-secret="$(openssl rand -hex 64)"
unset PG_PASSWORD
# только если включается публикация:
kubectl -n airflow create secret generic credit-pd-github --from-literal=token=<PAT>

helm upgrade --install airflow apache-airflow/airflow --version 1.22.0 -n airflow \
    -f airflow/helm-values.yaml --wait

# пользователь UI со случайным паролем; пароль хранится только в Secret
ADMIN_PASSWORD=$(openssl rand -hex 16)
kubectl -n airflow create secret generic credit-pd-airflow-admin \
    --from-literal=password="$ADMIN_PASSWORD"
kubectl -n airflow exec deploy/airflow-api-server -- airflow users create --role Admin \
    --username admin --firstname Admin --lastname Airflow --email admin@example.org \
    --password "$ADMIN_PASSWORD"
unset ADMIN_PASSWORD
# прочитать пароль позже:
kubectl -n airflow get secret credit-pd-airflow-admin -o jsonpath='{.data.password}' | base64 -d
```

Ключ Fernet фиксирован не случайно: им зашифрованы Connections и Variables в базе, и если чарт
сгенерирует новый при `helm upgrade`, сохранённые секреты станет нечем расшифровать.

Масштабирование: компоненты Airflow только планируют (requests 100–250m CPU), тяжёлая работа —
в подах задач с явными requests/limits, которые планировщик Kubernetes размещает на свободных
узлах (в облаке — CPU-группа из `terraform/`). Пока DAG'и не работают, ресурсы кластера не
заняты; параллельные запуски одного DAG'а запрещены `max_active_runs=1`, потому что шаги делят
рабочую копию и `mlflow.db`.

Чарт проверен `helm template` (1.22.0, 27 объектов, Secret'ы с паролями не генерируются, `createUserJob`
не рендерится). В кластере режим `kubernetes` не запускался: DAG'и в нём разбираются,
операторы и их параметры (образы, PVC, ресурсы, securityContext, XCom) проверяются в
`tests/test_dags.py`.

## Результаты прогонов

Прогоны — `airflow dags test` в local-режиме на отдельной копии репозитория (`git worktree` от
`HEAD`, своя копия кэша DVC и `mlflow.db`), чтобы не менять основную рабочую копию. Машина —
Apple M4 Pro (12 ядер, 24 ГБ), macOS; параллельно шли другие процессы, так что время
ориентировочное. Длительность — `run_duration` из Airflow.

| # | DAG и conf | Длительность | Итог |
|---|---|---:|---|
| 1 | `credit_pd_drift_monitoring`, `scenario=baseline` | 5.4 с | доля признаков с дрифтом 0.0, ветка `no_drift`, событий нет |
| 2 | `credit_pd_drift_monitoring`, `scenario=data_drift` | 5.1 с | доля 0.348 (порог 0.3), код 2, `emit_drift_event` → событие `credit_pd/drift_detected` с итогами отчёта в `extra` |
| 3 | `credit_pd_ingest`, выгрузка с ошибками | 5.2 с | `validate_upload` упала: 2 из 78 правил (`LIMIT_BAL < 0` и `EDUCATION = 9`, по 10 строк); дальше `upstream_failed`, событий нет |
| 4 | `credit_pd_ingest`, корректная выгрузка (у 5 % клиентов изменён `PAY_AMT1`) | 5.2 с | проверка пройдена, `dvc add` (md5 `940b416b…` → `68ee9509…`), событие `credit_pd/raw_data` |
| 5 | `credit_pd_retrain` после прогона 4 | 288.6 с | DVC перезапустил validate, prepare, train, evaluate (`retrain_model` 276.7 с); gate: кандидат v2 0.7795, champion v1 на том же test 0.7793, порог 0.7743 → `promote`; `champion` → v2, `previous` → v1; публикация пропущена (выключена) |
| 6 | `credit_pd_retrain` без изменений | 10.8 с | `dvc repro` ничего не делал, gate `unchanged`, alias'ы без изменений |
| 7 | `credit_pd_retrain`, `force=true`, `min_roc_auc=0.8` | 269.8 с | обучение 257.1 с, кандидат v3 0.7795 < 0.8 → gate упал; `restore_champion` вернул `champion` на v2, v3 помечена `rejected`; запуск failed, публикации нет |

После прогона 2 при включённом `credit_pd_retrain` событие поставило DAG в очередь запуска
(`asset_dag_run_queue`) — дальше запуск создаёт планировщик; сам `airflow dags test` планировщик
не запускает, поэтому прогоны 5–7 стартовали вручную. Ручной откат
`python -m src.models.registry rollback` после прогона 7 вернул `champion` на v1 и пометил v2
тегом `rolled_back`.

Проверки: `airflow dags list-import-errors` — пусто; `tests/test_dags.py` — 17 тестов в
`.venv-airflow`; `tests/test_registry.py` — 10 тестов (MLflow на временном sqlite).

## Ограничения

- `dvc repro train evaluate` не трогает стадии нейросети: после переобучения на новых данных
  ONNX-challenger остаётся прежним, пока его не переобучат отдельно (`dvc repro`).
- После отклонённого кандидата его файлы остаются в `models/` рабочей копии (для разбора);
  `champion` в реестре при этом прежний, а повторный запуск снова отклонит ту же версию.
  Вернуть файлы: `git checkout dvc.lock && dvc checkout`.
- PVC с `ReadWriteOnce` подходит для одного узла; в многоузловом кластере нужен `ReadWriteMany`
  или affinity, чтобы поды DAG'ов попадали на узел с томом.
