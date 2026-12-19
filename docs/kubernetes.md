# Контейнеризация и Kubernetes (этап 3)

## Образы

Все Python-компоненты собираются из одного многостадийного [`Dockerfile`](../Dockerfile),
фронтенд — из своего [`frontend/Dockerfile`](../frontend/Dockerfile).

| Стадия | Назначение |
|---|---|
| `models` | `dvc pull` моделей по хэшам из `dvc.lock` (DVC внутри сборки, без `.git`) |
| `deps-onnx`, `deps-sklearn` | виртуальные окружения с зависимостями |
| `api-onnx` | challenger: нейросеть в ONNX Runtime, без pandas, sklearn и torch |
| `api-sklearn` | champion: пайплайн sklearn (GradientBoosting) |
| `trainer` | окружение для `dvc repro`, его запускает Airflow при переобучении |
| `frontend/` builder → runtime | Streamlit, в финальный образ копируется только venv |

Модели в контекст сборки не попадают (`models/` в `.dockerignore`): образ однозначно
соответствует версии моделей в `dvc.lock`, а не файлам на диске сборщика. Пока ветка
`dvc-storage` не обновлена, локальный кэш DVC можно передать отдельным контекстом:
`docker build --build-context dvc-cache=.dvc/cache --target api-onnx .`

Чтобы образ ONNX обходился без pandas, API собирает матрицу признаков прямо из
pydantic-моделей, а pandas и sklearn импортируются только в ветке sklearn
(`tests/test_api.py::test_onnx_path_does_not_import_pandas`).

Размеры (Docker 29.9, linux/arm64; «на диске» — распакованный образ, «сжатый» — то,
что скачивается из реестра):

| Образ | На диске | Сжатый |
|---|---:|---:|
| исходный одностадийный (sklearn + ONNX + все зависимости) | 839 MB | 183 MB |
| `api-onnx` | 435 MB | 100 MB |
| `api-sklearn` | 842 MB | 184 MB |
| `frontend` | 847 MB | 187 MB |

У `api-onnx` почти половина объёма — базовый `python:3.11-slim` и onnxruntime с numpy
(≈170 MB). Фронтенд тяжёлый из-за самого Streamlit (тянет pyarrow и pandas); для формы
из 23 полей это осознанная плата за скорость разработки.

## Манифесты

```
k8s/
├── base/                    # общее для всех окружений
│   ├── namespace.yaml       # Pod Security Admission: restricted
│   ├── api.yaml             # champion: Deployment, Service, HPA, PDB
│   ├── frontend.yaml        # Deployment, Service
│   ├── ingress.yaml         # Ingress для фронтенда и API (Traefik)
│   ├── networkpolicy.yaml   # default-deny + разрешённые потоки
│   └── kustomization.yaml   # ConfigMap генератором (хэш в имени)
├── components/
│   ├── ab-test/             # challenger (ONNX) + HTTPRoute с весами вместо Ingress API
│   └── monitoring/          # ServiceMonitor, PrometheusRule
├── overlays/
│   ├── staging/             # 1 реплика, HPA 1..3, A/B 50/50
│   └── prod/                # 3 реплики, HPA 3..10, A/B 90/10, мониторинг
├── platform/traefik-values.yaml
└── kind/cluster.yaml
```

Основные решения:

- **Rolling update без потери ёмкости:** `maxSurge: 1`, `maxUnavailable: 0`,
  `minReadySeconds: 5`, readiness-проба на `/health` (503, пока модель не загружена) и
  `preStop: sleep 5`, чтобы под успел пропасть из Endpoints до SIGTERM.
- **ConfigMap и Secret генерируются kustomize** с хэшем содержимого в имени: изменение
  конфигурации меняет шаблон пода и само запускает rolling update. `API_KEY` берётся из
  `secrets.env` overlay (в `.gitignore`), в CI — из секрета репозитория.
- **Безопасность пода:** `runAsNonRoot`, `readOnlyRootFilesystem`, `drop: ALL`, seccomp
  `RuntimeDefault`, без токена сервисного аккаунта. Namespace с PSA `restricted` не пустит
  под, который этим требованиям не соответствует.
- **NetworkPolicy:** по умолчанию запрещено всё; API принимает трафик на порт 8000 только
  от Traefik и фронтенда, метрики на порту 8001 — только из namespace `monitoring`, сам API
  никуда не ходит; фронтенду разрешены только API и DNS.
- **Метрики не публикуются наружу:** Prometheus-эндпоинт вынесен на отдельный порт 8001,
  Ingress и HTTPRoute ведут только на 8000.
- **Фронтенд за basicAuth** (Middleware Traefik): у фронтенда есть свой `API_KEY`, и без
  аутентификации он был бы открытым прокси к модели. Пользователи хранятся в Secret,
  который собирается из незакоммиченного htpasswd-файла или создаётся `scripts/deploy.sh`.
- **Масштабирование:** HPA по CPU (70 % от requests), вверх — сразу, вниз — с окном
  стабилизации 120 с. Requests и limits подобраны по нагрузочному тесту этапа 1
  (`docs/benchmark.md`). В облаке под новые поды добавляются узлы: CPU-группы с
  `auto_scale` в `terraform/modules/kubernetes`.
- **Ingress-контроллер — Traefik v3.** ingress-nginx выведен из поддержки в марте 2026 года.
  Traefik обслуживает и обычный Ingress, и Gateway API: `HTTPRoute` с весами используется
  для A/B-теста моделей и canary-выкатки (`scripts/canary.sh`).

## Проверка на kind

Кластер kind 0.33 (Kubernetes 1.37, 1 control-plane + 2 worker), Gateway API v1.7.1,
Traefik (чарт 43.3.1), metrics-server. Всё поднимается одной командой
`scripts/kind_up.sh`, деплой — `scripts/deploy.sh staging <tag>`.

Статическая проверка: `kubectl kustomize` обоих overlays и `kubeconform -strict`
(схемы Kubernetes 1.35 и CRD Gateway API / Prometheus Operator): staging — 17 ресурсов,
prod — 18, все валидны.

Результаты прогона 20.12.2026:

| Проверка | Результат |
|---|---|
| деплой overlay staging, rollout трёх Deployment | успешно; smoke-тест champion и challenger через Traefik прошёл |
| A/B 50/50, 400 запросов без заголовка `X-Model` | 200 ответов `gradient_boosting_fe-v1`, 200 — `mlp_fe-fp32` |
| запрос без `X-API-Key` | 401 |
| фронтенд через Ingress, фронтенд → API через Service | 200 / `model_loaded: true` |
| запрос к API из пода в namespace `default` | заблокирован NetworkPolicy (таймаут) |
| исходящий запрос фронтенда в интернет | заблокирован |
| HPA: 32 потока на champion в течение 150 с (46 907 запросов, ~313 RPS) | загрузка CPU 384–398 % от requests, масштабирование 1 → 3 реплики (максимум для staging) |
| `rollout restart` под нагрузкой 8 потоков, 75 с | 16 398 запросов, все 200, ошибок нет |
| `/metrics` через Traefik | 404 (метрики только на внутреннем порту 8001) |
| фронтенд без пароля / с неверным / с верным | 401 / 401 / 200 |
| `rollout restart` фронтенда под нагрузкой 4 потока, 45 с | 2 082 запроса, все 200 |

Деление трафика у Traefik — взвешенный round-robin, а не случайный выбор, поэтому при
50/50 получилось ровно 200/200. Для A/B это значит, что модель для конкретной заявки
определяется порядком поступления; поскольку порядок не связан с характеристиками
клиента, выборки сопоставимы (подробнее — `docs/drift_and_ab.md`).
