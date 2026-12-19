# Мониторинг и observability (этап 5)

## Состав

| Компонент | Что делает | Где настроен |
|---|---|---|
| Prometheus + Prometheus Operator | метрики приложения (`/metrics` на порту 8001) и инфраструктуры | `monitoring/helm/kube-prometheus-stack.yaml`, `k8s/components/monitoring/servicemonitor.yaml` |
| node-exporter, kube-state-metrics, cAdvisor (kubelet) | метрики узлов, объектов Kubernetes и контейнеров | входят в kube-prometheus-stack |
| Alertmanager | группировка, подавление и доставка алертов | там же, секция `alertmanager.config` |
| Grafana | дашборды из ConfigMap (дашборды как код) | `monitoring/dashboards/*.json`, `monitoring/kustomization.yaml` |
| Loki (SingleBinary) + ruler | централизованное хранение логов и алерты по логам | `monitoring/helm/loki.yaml`, `monitoring/loki-rules/credit-pd.yaml` |
| Grafana Alloy (DaemonSet) | сбор логов подов в Loki (promtail больше не развивается) | `monitoring/helm/alloy.yaml` |
| Pushgateway | метрики пакетных заданий (Evidently, оценка качества) | `monitoring/helm/pushgateway.yaml` |

Установка: `scripts/monitoring_up.sh`, затем `kubectl apply -k k8s/overlays/staging` (компонент
`monitoring` добавляет ServiceMonitor и PrometheusRule).

## Метрики приложения

API отдаёт метрики на отдельном порту 8001, который не публикуется через Traefik и доступен
только из namespace `monitoring` (NetworkPolicy). Набор (`src/api/metrics.py`):

- `http_requests_total{method, handler, status}`, `http_request_duration_seconds` (гистограмма),
  `http_requests_in_progress` — технические метрики для SLO;
- `pd_predictions_total{model_version, prediction}`, `pd_score{model_version}` (гистограмма PD),
  `pd_model_info{model_version, backend}`, `pd_model_loaded` — модельные: по ним видно сдвиг
  скоров и доли решений по каждой версии модели при A/B.

Метка `handler` — шаблон маршрута, а не сырой путь, чтобы случайные URL не плодили временные ряды.

## Логи

API пишет одну JSON-строку на запрос (`credit_pd.access`: request_id, путь, статус, задержка) и на
обращение к модели (`credit_pd.api`: версия модели, число клиентов, средняя PD). Alloy вешает
метки `namespace`, `pod`, `app`, `track` (stable/canary) и `level`; остальные поля Loki разбирает
при запросе через `| json`. Заголовок `X-Request-ID` возвращается клиенту и связывает жалобу
клиента с конкретной строкой лога.

## Дашборды

| Дашборд | Содержимое |
|---|---|
| Credit PD — сервис и инфраструктура | готовые реплики, загрузка модели, RPS по кодам ответа, p50/p95/p99, доля 5xx; CPU и память подов, реплики HPA, перезапуски, загрузка узлов |
| Credit PD — модель, A/B и дрифт | версии моделей, доля трафика по версиям, средняя PD и доля отказов по версиям, тепловая карта PD; дрифт и ROC-AUC из задания Evidently |
| Credit PD — логи | объём логов по уровню, обращения к модели и ответы 4xx/5xx из логов, поток ошибок, последние предсказания |

![Сервис](images/grafana-credit-pd-service.png)
![Модель](images/grafana-credit-pd-model.png)
![Логи](images/grafana-credit-pd-logs.png)

## Алерты

Правила по метрикам — `k8s/components/monitoring/prometheusrule.yaml`, по логам —
`monitoring/loki-rules/credit-pd.yaml`. Разбор каждого — в [runbook](runbook.md).

| Алерт | Источник | Уровень | Условие |
|---|---|---|---|
| CreditPdApiDown | kube-state-metrics | critical | 0 доступных реплик 2 мин |
| CreditPdModelNotLoaded | метрики API | critical | `pd_model_loaded == 0` 1 мин |
| CreditPdHighErrorRate | метрики API | critical | доля 5xx > 2 % 5 мин |
| CreditPdHighLatency | метрики API | warning | p95 /predict > 100 мс 10 мин |
| CreditPdPodRestarts | kube-state-metrics | warning | > 2 перезапусков за 15 мин |
| CreditPdHpaAtMax | kube-state-metrics | warning | HPA на максимуме 15 мин |
| CreditPdScoreShift | метрики API | warning | средняя PD за час отличается от недельной > 25 % |
| CreditPdDataDrift | Pushgateway (Evidently) | warning | дрифт датасета |
| CreditPdPerformanceDecay | Pushgateway (оценка качества) | critical | ROC-AUC окна ниже порога |
| CreditPdErrorLogs | логи (Loki) | warning | строки уровня ERROR за 5 мин |
| CreditPdUnauthorizedBurst | логи (Loki) | warning | > 50 ответов 401 за 5 мин |

Alertmanager группирует по `alertname, namespace, severity`, подавляет алерты о задержке и
ошибках, когда сервис лежит целиком (`inhibit_rules`), и отправляет уведомления дежурному
получателю `ml-oncall`. На стенде это webhook-приёмник `monitoring/alert-receiver.yaml`, который
пишет алерты в свой лог; в продакшене — `telegram_configs` с токеном из Secret.

## Проверка на kind (20.12.2026)

Стек поднят скриптом `scripts/monitoring_up.sh` в том же кластере, что и приложение (этап 3).
Трафик — 6 потоков по выборке test: обычные запросы, пакеты по 20 клиентов, 4 % невалидных
(422) и 3 % без ключа (401).

- Prometheus видит цели `credit-pd-api` и `credit-pd-api-challenger` на порту 8001 (через
  NetworkPolicy) и Pushgateway; загружены 3 группы правил (5 recording + 9 alerting).
- В Loki приходят строки API с метками `level` и `track`; за минуту трафика в логах 5418 ответов
  200, 213 — 422 и 192 — 401, Prometheus при этом считает ~117 и ~127 оценок в секунду для
  challenger и champion.
- Специально сломанный challenger (неверный `ONNX_MODEL_PATH`): новый под не стал ready,
  старые продолжили обслуживать трафик, сработали и пришли в приёмник `CreditPdModelNotLoaded`
  (critical), `CreditPdPodRestarts`, `CreditPdErrorLogs` (по логам). Поток запросов без ключа
  вызвал `CreditPdUnauthorizedBurst` (по логам).
- После публикации результатов Evidently в Pushgateway сработали `CreditPdDataDrift` (сценарий
  data_drift) и `CreditPdPerformanceDecay` по окнам m2–m6 (см. `docs/drift_and_ab.md`).
