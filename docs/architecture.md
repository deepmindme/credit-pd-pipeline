# Архитектура системы

Сервис оценивает вероятность дефолта (PD) клиента кредитной карты. Две версии модели работают
одновременно: **champion** — пайплайн sklearn (GradientBoosting, ROC-AUC 0.779 на test) и
**challenger** — нейросеть в ONNX (ROC-AUC 0.774, задержка на порядок ниже). Трафик между ними
делится для A/B-теста, качество и дрифт отслеживаются автоматически, переобучение запускается
по расписанию, по новым данным и по дрифту.

## Компоненты

```mermaid
flowchart LR
    client([Клиент API]) -->|HTTPS| lb[Сетевой балансировщик<br/>Yandex Cloud NLB]
    officer([Кредитный специалист]) -->|basicAuth| lb
    lb --> traefik[Traefik<br/>Ingress + Gateway API]

    subgraph app[namespace credit-pd]
        traefik -->|Ingress| fe[Frontend<br/>Streamlit]
        traefik -->|HTTPRoute 90/10<br/>или X-Model| champ[API champion<br/>sklearn GB]
        traefik -->|HTTPRoute| chall[API challenger<br/>ONNX MLP]
        fe -->|Service| champ
    end

    subgraph mon[namespace monitoring]
        prom[Prometheus] -->|scrape :8001| champ
        prom -->|scrape :8001| chall
        prom --> am[Alertmanager] --> oncall([Дежурный])
        alloy[Alloy] -->|логи подов| loki[Loki + ruler]
        loki --> am
        graf[Grafana] --> prom
        graf --> loki
        pgw[Pushgateway] --> prom
    end

    subgraph af[namespace airflow]
        dmon[DAG drift_monitoring<br/>Evidently] -->|метрики дрифта| pgw
        dmon -->|Asset drift_detected| retr[DAG retrain]
        ingest[DAG ingest<br/>Great Expectations] -->|Asset raw_data| retr
    end

    retr -->|dvc repro, quality gate| mlflow[(MLflow Registry<br/>champion / challenger)]
    retr -->|dvc push| s3[(Object Storage<br/>DVC remote)]
    ci[GitHub Actions] -->|образы| ghcr[(GHCR)]
    ci -->|kubectl apply -k| app
    ghcr --> app
```

| Компонент | Технология | Где описан |
|---|---|---|
| Инфраструктура | Terraform, Yandex Cloud: VPC, Managed Kubernetes (CPU- и GPU-группы), Object Storage, KMS, Container Registry, Monium | [`terraform/`](../terraform/README.md) |
| Образы | многостадийный Dockerfile: `models` (DVC) → `api-onnx`, `api-sklearn`, `trainer`, `drift-monitor`; фронтенд отдельно | [`docs/kubernetes.md`](kubernetes.md) |
| Оркестрация | kustomize: base + компоненты `ab-test`, `monitoring` + overlays staging/prod; HPA, PDB, NetworkPolicy, PSA restricted | [`k8s/`](../k8s), [`docs/kubernetes.md`](kubernetes.md) |
| Вход | Traefik v3: Ingress (фронтенд), HTTPRoute с весами (API) | [`k8s/platform/traefik-values.yaml`](../k8s/platform/traefik-values.yaml) |
| CI/CD | GitHub Actions: проверки → сборка → staging → мониторинг → prod | [`docs/cicd.md`](cicd.md) |
| Метрики, логи, алерты | Prometheus, Grafana, Alertmanager, Loki, Alloy, Pushgateway | [`docs/monitoring.md`](monitoring.md), [`docs/runbook.md`](runbook.md) |
| Дрифт, A/B, версии | Evidently, bootstrap-анализ A/B, canary-скрипт, MLflow aliases | [`docs/drift_and_ab.md`](drift_and_ab.md) |
| Переобучение | Airflow 3: DAG'и мониторинга дрифта, приёма данных и переобучения | [`docs/airflow.md`](airflow.md) |

## Поток заявки

1. Запрос `POST /predict` приходит на балансировщик и в Traefik. Правило HTTPRoute по умолчанию
   отправляет его в champion или challenger по весам; заголовок `X-Model` выбирает модель явно.
2. API проверяет `X-API-Key`, валидирует поля (pydantic, те же границы, что в Great
   Expectations), считает PD и возвращает класс, вероятность, порог и `model_version`.
3. Метрики запроса и модели попадают в Prometheus, JSON-строка лога с `request_id` — в Loki.

## Жизненный цикл модели

```mermaid
flowchart LR
    data[Новая выгрузка] --> ge{Great<br/>Expectations}
    ge -->|ок| repro[dvc repro<br/>train, evaluate]
    sched[Расписание] --> repro
    drift[Evidently:<br/>дрифт] --> repro
    repro --> gate{Quality gate:<br/>не хуже champion}
    gate -->|да| reg[MLflow: alias champion,<br/>прежний — previous]
    gate -->|нет| stop[Модель не меняется]
    reg --> img[Сборка образа<br/>модель из dvc.lock]
    img --> stg[staging: smoke,<br/>A/B 50/50]
    stg --> canary[prod: canary<br/>10 → 100 %]
    canary -->|ошибки или задержка| rb[Автооткат]
```

Модель однозначно связана с коммитом: файлы версионирует DVC, хэши — в `dvc.lock`, образ
собирает модель по этим хэшам, тег образа — SHA коммита.

## Принятые решения

| Решение | Почему |
|---|---|
| Yandex Cloud | самый развитый Terraform-провайдер из предложенных облаков; блокировка state через YDB |
| Traefik вместо ingress-nginx | ingress-nginx выведен из поддержки в марте 2026; Traefik поддерживает и Ingress, и Gateway API |
| A/B и canary через Gateway API, без Istio | веса в HTTPRoute — стандарт Kubernetes, без sidecar-прокси в каждом поде |
| Два образа API вместо одного | образ ONNX без pandas/sklearn/torch: 100 МБ в сжатом виде против 184 у sklearn |
| Метрики на отдельном порту | порт 8000 открыт наружу, внутренние показатели публиковать незачем |
| Отдельное окружение для Evidently | Evidently 0.7 несовместим с pandas 3; скоры модели в обоих окружениях совпадают |
| Alloy вместо promtail | promtail больше не развивается |
| Мониторинг ставится helm-чартами, а не своими манифестами | чарты сопровождаются сообществом; своё — только values, дашборды и правила |

## Что проверено и как

Облачная инфраструктура не разворачивалась (это требовало бы оплаты ресурсов, в том числе GPU):
Terraform проверен `fmt`, `validate` и trivy. Всё, что работает внутри Kubernetes, проверено на
локальном кластере kind: деплой, A/B, HPA, rolling update без ошибок, NetworkPolicy, стек
мониторинга, срабатывание алертов, canary с откатом. Результаты с числами — в документах этапов.
