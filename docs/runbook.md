# Runbook: реагирование на инциденты

Порядок действий по каждому алерту сервиса скоринга. Общие команды:

```bash
NS=credit-pd                      # или credit-pd-staging
kubectl -n $NS get deploy,pods,hpa,httproute
kubectl -n $NS logs deploy/credit-pd-api --tail=100            # champion
kubectl -n $NS logs deploy/credit-pd-api-challenger --tail=100 # challenger
kubectl -n $NS rollout history deploy/credit-pd-api
kubectl -n $NS rollout undo deploy/credit-pd-api               # откат на предыдущую ревизию
scripts/canary.sh prod  # не запускать во время инцидента; для отключения challenger:
kubectl -n $NS patch httproute credit-pd-api --type=json \
  -p '[{"op":"replace","path":"/spec/rules/2/backendRefs/0/weight","value":100},
       {"op":"replace","path":"/spec/rules/2/backendRefs/1/weight","value":0}]'
```

Дашборды: «Credit PD — сервис и инфраструктура», «модель, A/B и дрифт», «логи» (Grafana,
папка Credit PD). Любую жалобу клиента можно найти в Loki по `X-Request-ID` из ответа:
`{app="credit-pd-api"} | json | request_id="<id>"`.

Общий принцип: сначала вернуть сервис (откат, перевод трафика на champion), потом разбираться.
Решение о деградации **модели** (дрифт, качество) не срочное в минутах — заявки продолжают
обрабатываться, — но требует решения владельца модели в течение рабочего дня.

## CreditPdApiDown

Нет ни одной готовой реплики Deployment. Заявки не оцениваются.

1. `kubectl -n $NS get pods -l app.kubernetes.io/name=credit-pd-api` — статус подов.
2. `ImagePullBackOff` — проверить тег образа и доступ к GHCR; откатить: `rollout undo`.
3. `CrashLoopBackOff` / not ready — смотреть логи (`level=ERROR`), чаще всего нет файла модели
   (см. CreditPdModelNotLoaded) или не хватает памяти (OOMKilled в `describe pod`).
4. `Pending` — нет ресурсов на узлах: `kubectl describe pod`, проверить автоскейлер групп узлов.
5. Если сломан только challenger — перевести трафик на champion (вес 0, команда выше).

## CreditPdModelNotLoaded

Процесс поднялся, но модель не загрузилась: `/health` → 503, под не становится ready.

1. Лог пода: «Файл модели не найден» и путь.
2. Сравнить `MODEL_PATH`/`ONNX_MODEL_PATH` в Deployment с содержимым образа
   (`kubectl exec ... -- ls /app/models`). Ошибка конфигурации — откатить ревизию.
3. Если образ собран без модели — проверить job сборки в CI (стадия `models`, `dvc pull`).
Старые реплики при этом продолжают работать (`maxUnavailable: 0`), трафик не теряется.

## CreditPdHighErrorRate

Больше 2 % ответов 5xx.

1. На дашборде сервиса — какой `job` (champion или challenger) и с какого времени.
2. Совпадает с выкаткой (`rollout history`)? Да — `rollout undo` или вес challenger 0.
3. Нет — логи ошибок в Loki (`level="ERROR"`, поле `exception`), нагрузка (HPA, CPU).

## CreditPdHighLatency

p95 `/predict` выше 100 мс (норма — единицы миллисекунд).

1. CPU подов на дашборде близок к лимиту → HPA на максимуме? См. CreditPdHpaAtMax.
2. Большие пакеты в `/predict/batch` — видны в логах по `n_clients`.
3. Проблемы узла (CPU узлов, перезапуски) — переселить поды (`kubectl drain` проблемного узла).

## CreditPdPodRestarts

Контейнер перезапускается: OOMKilled (`kubectl describe pod` → Last State) — поднять limit
памяти; проваленная liveness-проба — смотреть, не зависает ли процесс под нагрузкой.

## CreditPdHpaAtMax

HPA не может добавить реплики. Краткосрочно — поднять `maxReplicas` в overlay и проверить, что
группа узлов может вырасти (`auto_scale.max` в terraform); долгосрочно — пересчитать ёмкость по
нагрузочному тесту (`docs/benchmark.md`).

## CreditPdScoreShift

Средняя PD за час отличается от недельной больше чем на 25 %. Причины: сменился поток
заявок (маркетинговая кампания, новый канал), ошибка во входных данных у клиента API (например,
суммы в другой валюте), реальный сдвиг портфеля.

1. На дашборде модели — сдвиг у обеих версий или у одной? У одной — проблема версии модели.
2. Запустить внеплановую проверку дрифта: DAG `credit_pd_drift_monitoring` в Airflow.
3. Согласовать с бизнесом, ожидаем ли сдвиг.

## CreditPdDataDrift

Evidently обнаружил дрифт датасета (доля признаков с дрифтом выше порога). DAG дрифта
автоматически публикует событие, и запускается переобучение (`credit_pd_retrain`).

1. Открыть HTML-отчёт Evidently (артефакт задания): какие признаки сдвинулись.
2. Проверить, что новая модель прошла quality gate и стала champion; если gate не пройден —
   модель остаётся прежней, нужен разбор данных вручную.

## CreditPdPerformanceDecay

ROC-AUC на свежих размеченных данных ниже порога (ROC-AUC на test минус 0.03). Если дрифта
признаков при этом нет — это concept drift: изменилась связь признаков с дефолтом.

1. Сверить с `docs/drift_and_ab.md`: сколько окон ниже порога, есть ли тренд.
2. Переобучение на свежих данных (DAG `credit_pd_retrain`); при сильной деградации —
   пересмотреть порог отсечения вместе с риск-менеджментом.

## CreditPdErrorLogs

В логах API есть строки уровня ERROR. Открыть дашборд логов, панель «Ошибки», и найти
причину по полю `exception` и `request_id`.

## CreditPdUnauthorizedBurst

Много ответов 401: клиент с устаревшим ключом (после ротации) или подбор ключа. В Loki
`{app="credit-pd-api"} | json | status="401"` — источник по времени и объёму. При подборе —
ограничить доступ на уровне Traefik (ipAllowList) и сменить ключ (Secret, `scripts/deploy.sh`).
