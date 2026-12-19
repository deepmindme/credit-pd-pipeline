# CI/CD (этап 4)

Пайплайн — [`.github/workflows/ci-cd.yml`](../.github/workflows/ci-cd.yml). На pull request
выполняются проверки и сборка образов (без публикации), на push в `main` — весь путь до prod.

```mermaid
flowchart LR
    subgraph checks[Проверки]
        lint[lint<br/>black, flake8, shellcheck]
        test[test<br/>GE + pytest]
        dvc[dvc<br/>status, воспроизводимость]
        sec[security<br/>bandit, pip-audit, trivy]
        iac[iac<br/>terraform validate,<br/>kubeconform, promtool]
        drift[drift<br/>Evidently]
        af[airflow<br/>тесты и импорт DAG]
    end
    checks --> build[build<br/>5 образов, trivy image,<br/>push в GHCR]
    build --> stg[deploy-staging<br/>kind, smoke, автооткат,<br/>трафик + PSI + 5xx]
    stg --> mon[monitor<br/>отчёт Evidently]
    mon --> prod[deploy-prod<br/>ручное подтверждение]
```

## Задачи

| Задача | Что проверяет | Чем падает |
|---|---|---|
| lint | форматирование и стиль Python, shell-скрипты | любое замечание black, flake8, shellcheck |
| test | Great Expectations на сырых данных, pytest с покрытием | аномалия в данных, упавший тест |
| dvc | закоммиченный `dvc.lock` соответствует коду и данным; подготовка данных воспроизводится байт в байт | расхождение |
| security | bandit (medium+), pip-audit по всем файлам требований, trivy fs (уязвимости и секреты), trivy config (Dockerfile, Kubernetes, Terraform, Helm values) | любая находка HIGH/CRITICAL |
| iac | `terraform fmt` и `validate` трёх корней, сборка и kubeconform overlays и monitoring, `promtool check rules` | ошибка схемы или синтаксиса |
| drift | тесты задания мониторинга; на чистых данных код 0, на сдвинутых — 2 | неверная реакция на дрифт |
| airflow | тесты DAG'ов (расписания, Asset'ы, зависимости задач) и импорт без ошибок, своё окружение с constraints Airflow | ошибка импорта или структуры DAG |
| build | многостадийная сборка `api-onnx`, `api-sklearn`, `frontend`, `trainer`, `drift-monitor`, кэш слоёв в GitHub Actions, trivy image | HIGH/CRITICAL с доступным исправлением |
| deploy-staging | kind в раннере, Gateway API, Traefik, metrics-server, CRD Prometheus Operator; `scripts/deploy.sh staging <sha>`; тестовый трафик через Traefik: PSI скоров и отсутствие 5xx в логах | rollout или smoke-тест не прошли (тогда `rollout undo`), дрифт, ошибки 5xx |
| monitor | полный отчёт Evidently (три сценария, окна качества), артефакт | — (отчёт для разбора) |
| deploy-prod | environment `production` с ручным подтверждением; `scripts/deploy.sh prod <sha>` с автооткатом | как staging |

## Обработка ошибок

- **Откат при неудачном деплое.** `scripts/deploy.sh` ждёт rollout каждого Deployment и делает
  smoke-тест обеих моделей через Traefik; при любой ошибке выполняет `kubectl rollout undo` и
  завершается с кодом 1. Rolling update с `maxUnavailable: 0` не убирает старые поды, пока новые
  не прошли readiness, поэтому сломанная версия не получает трафик.
- **Canary с автооткатом.** `scripts/canary.sh` поднимает долю challenger 10 → 25 → 50 → 100 % и
  на каждом шаге сверяет с Prometheus долю 5xx и p95; при превышении возвращает вес 0
  (проверено на kind, `docs/drift_and_ab.md`).
- **Неполные секреты.** Если секреты окружения не заданы, staging получает случайные ключи на один
  прогон; prod без `KUBE_CONFIG_PROD` пропускается с пояснением, а не падает.
- **Образы с уязвимостями** в реестр не попадают: сканирование стоит до публикации, вход в
  реестр — после сканирования, непосредственно перед push.

## Защита самого пайплайна

- Все сторонние actions закреплены по SHA коммита: тег можно перевесить на вредоносный коммит,
  SHA — нет. Версия указана рядом в комментарии.
- Права минимальные: по умолчанию `contents: read`; `packages: write` есть только у сборки,
  `packages: read` — у staging.
- Секреты передаются через `env` конкретного шага, а не подстановкой в текст скрипта; ключи,
  сгенерированные на прогон, маскируются (`::add-mask::`).

## Что нужно настроить в репозитории

- Environments `staging` и `production`; у `production` — required reviewers.
- Секреты: `STAGING_API_KEY` (необязательно), `KUBE_CONFIG_PROD`, `PROD_API_KEY`,
  `PROD_FRONTEND_PASSWORD`; переменная `PROD_INGRESS_URL`.
- Ветка `dvc-storage` должна содержать кэш DVC текущих моделей (`scripts/publish_dvc_storage.sh`)
  до push в `main`: стадия `models` Dockerfile скачивает модели оттуда.

## Что проверено локально

Workflow целиком исполняется только в GitHub. Локально прогнаны все его составные части:
actionlint (синтаксис, выражения, встроенные скрипты), shellcheck, bandit (0 находок medium+ после
разметки двух ложных срабатываний в бенчмарке), pip-audit (найдена CVE-2026-53995 в mlflow 3.17.2 →
обновлено до 3.18.0), trivy config по репозиторию (0 находок HIGH/CRITICAL), trivy image по трём
образам (6 находок в pip/setuptools/wheel базового образа → удалены из рантайма, 0 находок),
`terraform validate`, kubeconform, promtool (14 правил), задание Evidently и сценарий деплоя на kind.
