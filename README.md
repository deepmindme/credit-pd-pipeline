# Кредитный скоринг: промышленное развёртывание PD-модели с полным MLOps-циклом

[![CI/CD](https://github.com/deepmindme/credit-pd-pipeline/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/deepmindme/credit-pd-pipeline/actions/workflows/ci-cd.yml)

Итоговый проект трека «Автоматизация процессов доставки и развертывания моделей машинного
обучения». Модель вероятности дефолта (PD) клиентов кредитной карты, построенная в предыдущем
проекте, доведена до промышленной эксплуатации: нейросеть в ONNX с оптимизацией и бенчмарками,
инфраструктура в Yandex Cloud на Terraform, контейнеры и Kubernetes, CI/CD с проверками
безопасности и деплоем staging/prod, мониторинг метрик и логов с алертами, отслеживание дрифта и
A/B-тест двух моделей, автоматическое переобучение в Airflow.

Датасет: [Default of Credit Card Clients](https://archive.ics.uci.edu/dataset/350/default+of+credit+card+clients)
(UCI, 30 000 клиентов тайваньского банка, 2005 год).

## Архитектура

Две версии модели работают одновременно: **champion** — пайплайн sklearn (GradientBoosting,
ROC-AUC 0.779 на test) и **challenger** — нейросеть в ONNX (ROC-AUC 0.774, одиночная заявка
0.46 мс против 15.9 мс). Traefik делит между ними трафик (HTTPRoute с весами), Prometheus,
Loki и Evidently следят за сервисом и моделью, Airflow переобучает модель по расписанию, по новым
данным и по дрифту. Схемы и обоснование решений — [`docs/architecture.md`](docs/architecture.md).

```mermaid
flowchart LR
    user([Клиент / специалист]) --> traefik[Traefik]
    traefik --> fe[Frontend<br/>Streamlit]
    traefik -->|веса A/B| champ[API champion<br/>sklearn]
    traefik -->|веса A/B| chall[API challenger<br/>ONNX]
    champ & chall --> prom[Prometheus / Loki<br/>Grafana, Alertmanager]
    drift[Airflow: Evidently] -->|дрифт| retrain[Airflow: переобучение] --> mlflow[(MLflow Registry)]
    gha[GitHub Actions] -->|образы, деплой| traefik
```

## Как требования итогового проекта закрыты

| Этап (баллы) | Что сделано | Где | Доказательство |
|---|---|---|---|
| 1. Подготовка модели (5) | MLP на PyTorch, ONNX с препроцессингом в графе, скрипт валидации конвертации, INT8-квантизация и pruning, бенчмарки CPU/GPU и нагрузочный тест | [`src/nn/`](src/nn), [`src/benchmark/`](src/benchmark) | [`docs/benchmark.md`](docs/benchmark.md), [`reports/nn/`](reports/nn) |
| 2. Cloud IaC (7) | Terraform для Yandex Cloud: модули VPC, Kubernetes, Storage, Monitoring; remote state в Object Storage с блокировкой в YDB; CPU- и GPU-группы узлов; security groups и Calico (NetworkPolicy) | [`terraform/`](terraform) | [`terraform/README.md`](terraform/README.md): fmt, validate, trivy; [`docs/cloud_test.md`](docs/cloud_test.md): apply и destroy в Yandex Cloud |
| 3. Контейнеризация и K8s (8) | многостадийные образы (api-onnx, api-sklearn, frontend, trainer, drift-monitor), DVC в образе; Deployment с rolling update, ConfigMap/Secret, Service, Ingress, HPA, PDB, NetworkPolicy | [`Dockerfile`](Dockerfile), [`frontend/`](frontend), [`k8s/`](k8s) | [`docs/kubernetes.md`](docs/kubernetes.md): проверка на kind; [`docs/cloud_test.md`](docs/cloud_test.md): HPA до 10 подов и второй узел от cluster-autoscaler в облаке |
| 4. CI/CD (5) | build → test → deploy → monitor; bandit, pip-audit, trivy; staging на kind с автооткатом, prod через ручное подтверждение; canary с автооткатом | [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml), [`scripts/`](scripts) | [`docs/cicd.md`](docs/cicd.md) |
| 5. Мониторинг (8) | Prometheus (приложение и инфраструктура), Grafana (3 дашборда), Loki + Alloy, 11 алертов по метрикам и логам, runbook | [`monitoring/`](monitoring), [`k8s/components/monitoring/`](k8s/components/monitoring) | [`docs/monitoring.md`](docs/monitoring.md), [`docs/runbook.md`](docs/runbook.md) |
| 6. Дрифт и версии (7) | Evidently: data drift, concept drift, деградация качества по окнам; A/B champion/challenger; версии в MLflow Registry | [`src/monitoring/`](src/monitoring) | [`docs/drift_and_ab.md`](docs/drift_and_ab.md) |
| 7. Автоматизация (5) | DAG'и Airflow: мониторинг дрифта, приём данных, переобучение по расписанию/данным/дрифту с quality gate; HPA и автоскейлинг групп узлов | [`airflow/`](airflow), [`src/models/registry.py`](src/models/registry.py) | [`docs/airflow.md`](docs/airflow.md) |
| Документация (5) | архитектура, инструкции по развёртыванию, отчёты этапов | [`docs/`](docs) | этот README |

Всё, что работает внутри Kubernetes, проверено на локальном кластере kind, а затем один раз в
Yandex Cloud: окружение `staging` поднято Terraform из этого репозитория, на нём прогнаны
приложение, мониторинг, нагрузка с автомасштабированием узлов, canary и задание Evidently, после
чего всё удалено ([`docs/cloud_test.md`](docs/cloud_test.md)). Реальный `apply` нашёл три ошибки
в Terraform и одну в настройке uvicorn, все исправлены. В документах этапов приведены команды и
реально измеренные результаты.

## Быстрый старт

Нужны Python 3.11, Docker; для стенда — kind, kubectl, helm.

```bash
git clone https://github.com/deepmindme/credit-pd-pipeline.git
cd credit-pd-pipeline
python3.11 -m venv .venv && source .venv/bin/activate
pip install --no-deps --index-url https://download.pytorch.org/whl/cpu torch==2.16.0
pip install -r requirements-dev.txt
dvc pull            # данные и модели
pytest              # тесты
```

Локальный стенд в Kubernetes (kind, 3 узла):

```bash
scripts/kind_up.sh          # кластер, Gateway API, Traefik, metrics-server, образы, деплой staging
scripts/monitoring_up.sh    # Prometheus, Grafana, Alertmanager, Loki, Alloy, Pushgateway
kubectl apply -k k8s/overlays/staging   # повторно — уже с ServiceMonitor и правилами

curl -H 'Host: api.staging.credit-pd.local' -H 'X-API-Key: local-dev-key' \
     -H 'Content-Type: application/json' -d @scripts/sample_request.json \
     http://127.0.0.1:8080/predict
kubectl -n monitoring port-forward svc/kps-grafana 3000:80      # Grafana
PAUSE=60 scripts/canary.sh staging                              # canary challenger
scripts/kind_up.sh --down                                       # удалить стенд
```

Мониторинг дрифта (своё окружение, Evidently несовместим с pandas 3):

```bash
python3.11 -m venv .venv-monitoring
.venv-monitoring/bin/pip install -r requirements-monitoring.txt
.venv-monitoring/bin/python -m src.monitoring.evidently_report \
    --scenarios baseline data_drift concept_drift --performance-windows
```

Развёртывание в облаке — [`terraform/README.md`](terraform/README.md) (bootstrap state, затем
`envs/staging` и `envs/prod`), после чего тот же `scripts/deploy.sh` с kubeconfig кластера.

## Документация

| Документ | Содержание |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | компоненты, потоки, жизненный цикл модели, принятые решения |
| [`docs/benchmark.md`](docs/benchmark.md) | нейросеть, ONNX, оптимизация, бенчмарки CPU/GPU, нагрузочный тест |
| [`terraform/README.md`](terraform/README.md) | инфраструктура Yandex Cloud, порядок развёртывания |
| [`docs/cloud_test.md`](docs/cloud_test.md) | проверка в Yandex Cloud: apply, нагрузка, автомасштабирование, алерты, destroy |
| [`docs/kubernetes.md`](docs/kubernetes.md) | образы, манифесты, проверка на kind |
| [`docs/cicd.md`](docs/cicd.md) | пайплайн, обработка ошибок, настройка репозитория |
| [`docs/monitoring.md`](docs/monitoring.md) | метрики, логи, дашборды, алерты |
| [`docs/runbook.md`](docs/runbook.md) | действия по каждому алерту |
| [`docs/drift_and_ab.md`](docs/drift_and_ab.md) | Evidently, A/B-тест, canary, версии моделей |
| [`docs/airflow.md`](docs/airflow.md) | DAG'и переобучения и мониторинга дрифта |

## Структура

```text
├── .github/workflows/ci-cd.yml   # проверки, безопасность, сборка, staging, мониторинг, prod
├── airflow/                      # DAG'и Airflow и values чарта
├── data/                         # raw (DVC), processed, expectations (Great Expectations)
├── docs/                         # отчёты этапов, runbook, архитектура, скриншоты
├── frontend/                     # Streamlit и его Dockerfile
├── k8s/
│   ├── base/                     # Deployment, Service, Ingress, HPA, PDB, NetworkPolicy
│   ├── components/               # ab-test (challenger + HTTPRoute), monitoring (ServiceMonitor, правила)
│   ├── overlays/                 # staging, prod
│   ├── platform/                 # values Traefik
│   └── kind/                     # конфигурация локального кластера
├── models/                       # модели (выходы DVC), nn/ — нейросеть и ONNX
├── monitoring/                   # values стека мониторинга, дашборды, правила Loki
├── notebooks/                    # EDA, анализ экспериментов
├── reports/                      # метрики, графики, бенчмарки, дрифт, A/B
├── scripts/                      # kind_up, deploy, canary, monitoring_up, publish_dvc_storage
├── src/
│   ├── api/                      # FastAPI, метрики Prometheus, JSON-логи
│   ├── benchmark/                # бенчмарк инференса, нагрузочный тест
│   ├── data/, features/, models/ # подготовка, признаки, обучение, реестр моделей
│   ├── monitoring/               # PSI, Evidently, сценарии дрифта, A/B-анализ
│   └── nn/                       # MLP, экспорт и проверка ONNX, оптимизация
├── terraform/                    # bootstrap, modules (vpc, kubernetes, storage, monitoring), envs
├── tests/
├── Dockerfile                    # models → api-onnx, api-sklearn, trainer, drift-monitor
├── dvc.yaml, dvc.lock, params.yaml
└── requirements*.txt             # serving, api, основное, dev, monitoring, airflow
```

---

## Основа: PD-модель

Разделы ниже описывают модель и пайплайн её обучения, построенные в предыдущем проекте и
используемые здесь без изменений: подготовка данных, признаки, эксперименты, DVC.

## Результат

Лучшая модель: `GradientBoostingClassifier` с feature engineering. Выбрана по ROC-AUC на
кросс-валидации, на отложенной выборке (20%, 5 993 клиента) она показывает:

| ROC-AUC | Gini | KS | Precision | Recall | F1 | Порог |
|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| **0.779** | 0.559 | 0.428 | 0.517 | 0.557 | 0.536 | 0.277 |

<p align="center">
  <img src="reports/figures/roc_curve.png" width="380">
  <img src="reports/figures/score_distribution.png" width="440">
</p>

- Порог 0.277 подобран на кросс-валидации по train (максимум F1), тестовую выборку при его
  выборе я не использовал. При стандартном пороге 0.5 модель нашла бы только 35% дефолтов
  (F1 0.46 вместо 0.54).
- Вероятности модели неплохо откалиброваны: по децилям средняя предсказанная PD отличается от
  фактической доли дефолтов не больше чем на 2 п.п. (`reports/score_deciles.csv`). Больше всего
  расхождение в нижнем дециле: 5.6% против 3.5%. Для PD-модели калибровка важна, потому что
  вероятность потом используют в расчёте резервов и ценообразовании.
- В 10% клиентов с самой высокой PD попадает 31% всех дефолтов, в 30% — 63%.

### Требования базового проекта (пайплайн модели)

| Требование | Где реализовано |
|---|---|
| Структура репозитория, модули | по мотивам cookiecutter-data-science: `src/`, `tests/`, `notebooks/`, `data/`, `models/`, `reports/` |
| Загрузка и очистка данных | [`src/data/make_dataset.py`](src/data/make_dataset.py), стадия `prepare` |
| EDA | [`notebooks/01_eda.ipynb`](notebooks/01_eda.ipynb) |
| Feature Engineering | [`src/features/build_features.py`](src/features/build_features.py): агрегаты истории платежей, загрузка лимита, биннинг возраста |
| Great Expectations + тест на аномалии | [`src/data/validation.py`](src/data/validation.py), [`tests/test_validation.py`](tests/test_validation.py), suite в [`data/expectations/`](data/expectations/credit_data_suite.json) |
| Sklearn Pipeline (Imputer, Scaler, OneHotEncoder) | [`src/models/pipeline.py`](src/models/pipeline.py) |
| GridSearchCV / RandomizedSearchCV | [`src/models/train.py`](src/models/train.py), пространства поиска в [`src/models/experiments.py`](src/models/experiments.py) |
| ROC-AUC, Precision, Recall, F1, ROC-кривая | [`reports/metrics.json`](reports/metrics.json), [`reports/figures/`](reports/figures) |
| MLflow Tracking, ≥ 5 экспериментов | 6 экспериментов + 86 вложенных runs поиска, Model Registry; анализ в [`notebooks/02_experiments_analysis.ipynb`](notebooks/02_experiments_analysis.ipynb) |
| DVC: данные, модели, пайплайн | [`dvc.yaml`](dvc.yaml): `validate → prepare → train → evaluate`, HTTP remote |
| pytest, GitHub Actions, flake8, black, GE в CI | [`tests/`](tests), [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml) |
| Dockerfile, FastAPI `/predict`, скрипт запуска | [`Dockerfile`](Dockerfile), [`src/api/`](src/api), [`scripts/docker_build_run.sh`](scripts/docker_build_run.sh) |
| Мониторинг дрифта (PSI) | [`src/monitoring/`](src/monitoring), отчёты в [`reports/monitoring/`](reports/monitoring) |
| Презентация результатов | [`docs/presentation.pdf`](docs/presentation.pdf) |

## Данные и их валидация

В EDA ([`notebooks/01_eda.ipynb`](notebooks/01_eda.ipynb)) нашлось несколько вещей, которые
повлияли на пайплайн:

- пропусков нет, но без учёта `ID` есть 35 полных дубликатов. Их я удаляю, чтобы одинаковые
  строки не оказались одновременно в train и test;
- в `EDUCATION` встречаются коды 0, 5, 6, а в `MARRIAGE` код 0, хотя в описании датасета их нет;
- дефолтов 22%, поэтому сплит стратифицированный, а порог классификации подбирается отдельно;
- самый сильный сигнал — история просрочек `PAY_x`, сырые суммы счетов почти бесполезны (IV ≈ 0.01).

**Great Expectations.** Suite `credit_data_suite` (78 правил) описан в коде, а его JSON-версия
лежит в [`data/expectations/`](data/expectations/credit_data_suite.json). Проверяется:

- состав колонок (ни одной лишней или пропавшей), непустая таблица, уникальность `ID`;
- отсутствие null и числовой тип у каждой колонки;
- допустимые коды: `SEX` ∈ {1, 2}, `EDUCATION` ∈ 0…6, `MARRIAGE` ∈ 0…3, `PAY_x` ∈ −2…8;
- диапазоны: возраст 18–100, лимит больше 0, платежи неотрицательны, суммы в разумных пределах;
- таргет ∈ {0, 1}, а доля дефолтов в выгрузке 5–50%. Если она вдруг 2% или 60%, скорее
  всего, сломалась выгрузка.

Недокументированные коды правила **разрешают**: они реально есть в источнике. Сработать
правило должно на код, которого раньше не было.

```bash
python -m src.data.validation data/raw/UCI_Credit_Card.csv   # код возврата 1 при аномалиях
```

В [`tests/test_validation.py`](tests/test_validation.py) на синтетических данных проверяется,
что suite ловит каждую аномалию: null, возраст 150, неизвестный код пола, отрицательный платёж,
строку вместо числа, дубликат ID, пропавшую или лишнюю колонку, сдвиг доли дефолтов. Отдельный
тест прогоняет suite на реальном `data/raw` и упадёт, если в новой выгрузке появятся аномалии.

## Признаки

Очистка категорий и все новые признаки реализованы как трансформер `FeatureBuilder` **внутри**
sklearn Pipeline. Поэтому API принимает те же 23 поля, что и исходный CSV, а при обучении и в
сервисе работает один и тот же код преобразований.

| Признак | Смысл |
|---|---|
| `PAY_DELAY_MAX`, `PAY_DELAY_COUNT` | максимальная просрочка и число месяцев с просрочкой из 6 |
| `PAY_NO_USE_COUNT`, `PAY_FULL_COUNT` | сколько месяцев картой не пользовались / гасили полностью |
| `UTIL_LAST`, `UTIL_MEAN`, `UTIL_MAX` | загрузка лимита: счёт / `LIMIT_BAL` |
| `BILL_TREND` | рост долга за полгода относительно лимита |
| `PAY_TO_BILL_RATIO` | доля погашения: платёж месяца t к счёту месяца t−1 |
| `AGE_BIN` | возрастная группа (зависимость риска от возраста U-образная) |

Новый `PAY_DELAY_COUNT` получился самым информативным признаком (IV 0.86, у `PAY_0` 0.83).

Предобработка: `SimpleImputer(median) + StandardScaler` для числовых признаков,
`SimpleImputer(most_frequent) + OneHotEncoder(handle_unknown="ignore")` для категориальных.
Пропусков в данных нет, но импьютеры нужны, чтобы сервис не падал на неполной записи.

## Эксперименты (MLflow)

Стадия `train` запускает 6 экспериментов. В каждом сначала идёт поиск гиперпараметров по
ROC-AUC на 5 стратифицированных фолдах, затем `TunedThresholdClassifierCV` подбирает порог по F1
(тоже на CV по train), и только после этого модель оценивается на test.

| Эксперимент | Поиск | CV ROC-AUC | Test ROC-AUC | F1 | Время |
|---|---|:-:|:-:|:-:|:-:|
| `logreg_raw` — бейзлайн, исходные признаки | Grid, 12 | 0.726 ± 0.011 | 0.719 | 0.495 | 2 с |
| `logreg_fe` — + feature engineering | Grid, 12 | 0.766 ± 0.011 | 0.758 | 0.529 | 1 с |
| `random_forest_fe` | Random, 12 | 0.788 ± 0.009 | 0.778 | 0.539 | 97 с |
| **`gradient_boosting_fe`** | Random, 10 | **0.789 ± 0.008** | 0.779 | 0.536 | 93 с |
| `hist_gb_raw` | Random, 20 | 0.786 ± 0.007 | 0.774 | 0.527 | 7 с |
| `hist_gb_fe` | Random, 20 | 0.789 ± 0.009 | 0.780 | 0.540 | 8 с |

Выводы:

- **Feature engineering сильнее всего помог линейной модели**: +0.040 ROC-AUC у логистической
  регрессии и только +0.002 у HistGradientBoosting. Деревья сами находят нелинейности вроде
  «просрочка ≥ 1 месяца» и взаимодействия с лимитом, а линейной модели их нужно подать готовыми.
- Три ансамбля различаются меньше, чем на одно стандартное отклонение CV. Все они упираются
  примерно в 0.78–0.79, это известный потолок для этого датасета. Модель я выбирал строго по
  CV ROC-AUC, без подглядывания в test: формально лучшим оказался `GradientBoostingClassifier`.
  `hist_gb_fe` практически не хуже и в 12 раз быстрее, так что при переобучении на больших
  данных я бы перешёл на него.
- У логистической регрессии с `class_weight="balanced"` вероятности смещены вверх (порог ≈ 0.59,
  Brier 0.19 против 0.135 у бустинга). Для ранжирования это не мешает, но как оценка PD такая
  модель не годится без перекалибровки.

Что логируется в MLflow для каждого эксперимента:
- **параметры**: лучшие гиперпараметры, тип поиска, число кандидатов, подобранный порог;
- **метрики**: CV ROC-AUC ± std, на test ROC-AUC/Gini/KS/PR-AUC/Brier/Precision/Recall/F1
  (при подобранном пороге и при 0.5), время обучения;
- **артефакты**: ROC- и PR-кривые, матрица ошибок, permutation importance, `cv_results.csv`;
- **модель**: `mlflow.sklearn.log_model` с сигнатурой, примером входа и кодом `src/`;
- **датасеты**: train/test через `mlflow.log_input`.

Каждый кандидат поиска гиперпараметров записан **вложенным run'ом**, поэтому в UI по ним
строится parallel coordinates. Лучшая модель регистрируется в Model Registry как
`credit-default-pd` с алиасом `champion`.

<p align="center">
  <img src="reports/mlflow/ui_runs.png" width="900">
</p>

Скриншоты UI (таблица runs, сравнение, parallel coordinates, артефакты, Model Registry) лежат
в [`reports/mlflow/`](reports/mlflow), подробный разбор — в
[`notebooks/02_experiments_analysis.ipynb`](notebooks/02_experiments_analysis.ipynb).
Сам `mlflow.db` в репозиторий не попадает: MLflow хранит в нём абсолютные пути к артефактам, и
на другом компьютере ссылки будут битыми. Итоги дублируются в `reports/experiments.csv`, а всю
историю экспериментов можно восстановить локально. После `dvc pull` DVC считает стадию `train`
актуальной и сам её не запустит, поэтому обучение нужно перезапустить принудительно:

```bash
dvc repro -f train    # ~4 минуты, результаты совпадут с закоммиченными (seed = 42)
mlflow ui --backend-store-uri sqlite:///mlflow.db --port 5000
```

## DVC

```text
data/raw/UCI_Credit_Card.csv.dvc
            │
   validate ─── Great Expectations, при нарушении правил пайплайн останавливается
            │
    prepare ─── чистка, дубликаты, стратифицированный сплит 80/20
            │
      train ─── 6 экспериментов, MLflow, выбор и регистрация лучшей модели
            │
   evaluate ─── metrics.json, графики, gains-таблица, эталонный профиль для PSI
```

- Под DVC лежат исходный датасет (`dvc add`), train/test, модель и эталонный профиль для
  мониторинга. Параметры (сид, доля test, границы возрастов, фолды, список экспериментов)
  собраны в [`params.yaml`](params.yaml).
- `dvc repro` пересобирает только то, что изменилось. `dvc metrics show` и `dvc plots show`
  показывают метрики и ROC-кривую.
- **Remote** — HTTP, ветка [`dvc-storage`](https://github.com/deepmindme/credit-pd-pipeline/tree/dvc-storage)
  этого же репозитория, которую DVC читает через `raw.githubusercontent.com`. Поэтому
  `dvc pull` работает сразу после клонирования, без ключей от облака. Публикация нового кэша:
  [`scripts/publish_dvc_storage.sh`](scripts/publish_dvc_storage.sh).

## API

FastAPI-сервис ([`src/api/app.py`](src/api/app.py)), Swagger UI на `/docs`. Модель выбирает
переменная `MODEL_BACKEND`: `sklearn` (champion) или `onnx` (challenger, нейросеть в ONNX Runtime
без pandas и sklearn).

| Метод | Путь | Что делает |
|---|---|---|
| GET | `/` | проверка, что сервис жив |
| GET | `/health` | загружена ли модель, её версия и порог (503 без модели) |
| POST | `/predict` | один клиент → класс, вероятность, порог, версия модели |
| POST | `/predict/batch` | до 1000 клиентов за запрос |

Входные поля описаны Pydantic-схемой с теми же допустимыми кодами и диапазонами, что и в GE
suite: запрос с возрастом 12 получит 422 ещё до модели. Если задан `API_KEY`, запросы к модели
требуют заголовок `X-API-Key`. Каждый ответ содержит `X-Request-ID`, тот же идентификатор есть в
JSON-логе. Метрики Prometheus отдаются на отдельном порту `METRICS_PORT` (в образе 8001).

```bash
uvicorn src.api.app:app --port 8000      # или: make api

curl -X POST http://127.0.0.1:8000/predict \
  -H "Content-Type: application/json" -d @scripts/sample_request.json
```

```json
{"default_prediction": 1, "default_probability": 0.621562, "threshold": 0.276678, "model_version": "gradient_boosting_fe-v1"}
```

## Docker

```bash
./scripts/docker_build_run.sh                     # champion: сборка, запуск, проверка /predict
TARGET=api-onnx ./scripts/docker_build_run.sh     # challenger
./scripts/docker_build_run.sh --stop
```

Многостадийный [`Dockerfile`](Dockerfile): стадия `models` скачивает модели через DVC по хэшам
из `dvc.lock`, отдельные стадии собирают виртуальные окружения, финальные образы получают только
venv, код и модель и работают от непривилегированного пользователя. Образ ONNX весит 100 МБ в
сжатом виде против 183 МБ у прежнего одностадийного образа. Подробности и замеры —
[`docs/kubernetes.md`](docs/kubernetes.md).

## Мониторинг дрифта (PSI)

Первая версия мониторинга из базового проекта: [`src/monitoring/simulate_traffic.py`](src/monitoring/simulate_traffic.py)
отправляет в API 2000 клиентов из отложенной выборки и считает **Population Stability Index** для
PD и 23 признаков относительно эталона из train (`models/reference_profile.json`). В итоговом
проекте он используется как проверка после деплоя в CI, а полноценный мониторинг дрифта и
качества сделан на Evidently ([`docs/drift_and_ab.md`](docs/drift_and_ab.md)).

| Сценарий | PSI скоров | Признаки с дрифтом | Средняя PD | ROC-AUC |
|---|:-:|---|:-:|:-:|
| `baseline` — данные как есть | 0.003 (stable) | — | 0.219 | 0.770 |
| `drift` — портфель «помолодел», лимиты урезаны на 40%, у 35% клиентов выросли просрочки | 0.348 (significant) | `AGE`, `LIMIT_BAL`, `PAY_0…PAY_6` | 0.341 | 0.689 |

## Тесты

115 тестов в основном окружении и ещё 25 в отдельных (21 тест DAG'ов Airflow, 4 теста задания Evidently), всё в [`tests/`](tests): данные и признаки, правила Great Expectations на 14 видах
аномалий, метрики, пайплайн, PSI, API (валидация, ключ API, метрики не на публичном порту,
отсутствие pandas в пути ONNX), нейросеть и ONNX, A/B-анализ, реестр моделей. В основном окружении тесты Airflow и Evidently пропускаются, в CI
они идут в отдельных задачах.

## Нейросеть и ONNX

Вторая часть проекта — подготовка модели к промышленной эксплуатации. Подробный отчёт с
методикой и всеми таблицами: [`docs/benchmark.md`](docs/benchmark.md).

- **Модель.** MLP на PyTorch (128 → 64, BatchNorm, Dropout 0.3) на тех же признаках, что и
  бустинг, плюс логарифм денежных сумм. CV ROC-AUC 0.784 ± 0.009, на test 0.774 — на 0.005
  ниже бустинга, поэтому champion остаётся прежним, а сеть зарегистрирована в MLflow как
  `challenger`.
- **ONNX.** В граф перенесена не только сеть, но и весь препроцессинг: модель принимает 23
  сырых поля и сразу отдаёт PD, в сервисе не нужны ни torch, ни pickle-файлы. Проверка
  [`src/nn/validate_onnx.py`](src/nn/validate_onnx.py) сравнивает ONNX с исходной моделью
  (sklearn + PyTorch): max |Δp| = 1.8·10⁻⁷, классы совпадают у всех 5 993 клиентов test.
- **Оптимизация.** Динамическая INT8-квантизация уменьшает файл с 73.8 до 29.9 КБ при ROC-AUC
  −0.0001; структурный pruning 50% нейронов ускоряет пакетный скоринг на x86 на 58%, но
  ухудшает калибровку (Brier 0.141 против 0.137).
- **Скорость.** Одиночная заявка: 0.46 мс у ONNX против 15.9 мс у бустинга на 2 vCPU в облаке.
  Под с 1 vCPU держит 1 176 RPS против 179 у бустинга. GPU (T4, L4) на одиночных заявках
  медленнее CPU и выигрывает только на батчах от тысяч клиентов.

```bash
dvc repro train_nn export_onnx optimize                     # сеть, ONNX, оптимизация
MODEL_BACKEND=onnx uvicorn src.api.app:app --port 8000      # API на нейросети
python -m src.benchmark.inference --tag my_pc --threads 1   # бенчмарк на своей машине
```

## Ограничения и что можно улучшить

- В облаке проверялось только окружение `staging` и без GPU: квота на GPU в новом облаке нулевая.
  `envs/prod` (региональный мастер, две зоны) прошёл `validate`, но не `apply`. Сетевой
  балансировщик Traefik из моей сети недоступен, хотя открывается из других стран, поэтому
  облачные проверки шли через `kubectl port-forward` (подробности в `docs/cloud_test.md`).
- Потока реальных заявок нет: дрифт, A/B и деградация качества показаны на сценариях,
  построенных из отложенной выборки (`src/monitoring/scenarios.py`).
- A/B на ~3000 заявках на ветку различает разницу ROC-AUC только порядка 0.03; для тонких
  сравнений нужно больше трафика (см. `docs/drift_and_ab.md`).
- **Пол клиента** в модели оставлен, потому что признак есть в данных; в реальном банке его,
  скорее всего, пришлось бы убрать из-за требований недискриминации (IV у `SEX` меньше 0.01).
- Порог выбран по F1; на практике его подбирают по стоимости ошибок вместе с риск-менеджментом.
- DVC remote в ветке git — компромисс ради `dvc pull` без ключей; в облаке remote переносится в
  бакет `dvc` из `terraform/modules/storage`.

## Источник данных

Yeh, I. C., & Lien, C. H. (2009). The comparisons of data mining techniques for the predictive
accuracy of probability of default of credit card clients. *Expert Systems with Applications*,
36(2), 2473–2480. Датасет распространяется UCI Machine Learning Repository по лицензии
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
