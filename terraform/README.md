# Инфраструктура в Yandex Cloud (Terraform)

Этап 2 итогового проекта: инфраструктура для сервиса скоринга, описанная кодом. В облаке
поднимается Managed Kubernetes, в котором потом будут работать FastAPI-бэкенд с двумя
моделями (champion на sklearn и challenger в ONNX), фронтенд на Streamlit, Prometheus,
Grafana, Loki и Airflow. Рядом с кластером создаются бакеты для DVC и MLflow, Container
Registry и дашборд.

Конфигурация проверена локально (форматирование, `validate` с реальной схемой провайдера,
trivy) и один раз применена в облаке: `bootstrap` и `envs/staging` подняты, на кластере прогнаны
приложение, мониторинг и нагрузка, затем всё удалено `destroy`. Отчёт —
[`docs/cloud_test.md`](../docs/cloud_test.md).

## Структура

```text
terraform/
├── bootstrap/            # отдельный корень с локальным state, применяется один раз
├── modules/
│   ├── vpc/              # сеть, подсети в трёх зонах, NAT, группы безопасности
│   ├── kubernetes/       # кластер, CPU- и GPU-группы узлов, SA, KMS-ключ
│   ├── storage/          # бакеты DVC и MLflow, SA приложения, Container Registry
│   └── monitoring/       # дашборд кластера в Monium
└── envs/
    ├── staging/          # маленький стенд: зональный мастер, 1–2 прерываемых узла
    └── prod/             # региональный мастер, 2–6 узлов, GPU по флагу
```

В каждом модуле файлы `main.tf`, `variables.tf`, `outputs.tf`, `versions.tf`. Окружения
отличаются только параметрами вызова модулей, код ресурсов общий.

Версии провайдеров закреплены: `yandex-cloud/yandex ~> 0.268.0` и, только в bootstrap,
`hashicorp/aws ~> 5.100`. Точные версии и хеши лежат в `.terraform.lock.hcl` каждого корня.

## Что создаётся

**bootstrap** — то, без чего нельзя хранить state удалённо:

- сервисный аккаунт `credit-pd-terraform` с ролями на каталог (список в
  `terraform_sa_roles`), от его имени применяются окружения;
- бакет для state: версионирование, шифрование KMS-ключом, анонимный доступ выключен,
  старые версии удаляются через 90 дней;
- serverless YDB и таблица `tfstate-lock` с ключом `LockID` для блокировок;
- статический ключ SA для backend `s3`.

**modules/vpc.** Сеть, подсети в `ru-central1-a`, `-b`, `-d` и NAT-шлюз с таблицей
маршрутов: у узлов нет публичных адресов, наружу (GHCR, Object Storage) они ходят через NAT.
Группа безопасности по умолчанию остаётся пустой, всё разрешается явно:

| Группа | Куда вешается | Что разрешено |
|---|---|---|
| `k8s-main` | мастер и узлы | трафик внутри группы, проверки балансировщика из 198.18.235.0/24 и 198.18.248.0/24, ICMP из частных сетей, мастер → поды |
| `k8s-master` | мастер | 443 и 6443 только из `allowed_cidrs`, мастер → metrics-server (4443), NTP |
| `k8s-nodes` | узлы | трафик подов и сервисов, NodePort из `nodeport_cidrs` (по умолчанию только VPC), NodePort Traefik 30080 и 30443 из `ingress_cidrs` и от проверок NLB, исходящий через NAT |

Вход в кластер снаружи — ingress-контроллер Traefik v3 (Ingress и Gateway API). Его Service
типа LoadBalancer в Yandex Cloud становится сетевым балансировщиком (NLB). NLB не
терминирует соединения и сохраняет IP клиента, поэтому трафик приходит прямо на NodePort
контроллера. Эти порты зафиксированы в helm values Traefik
(`ports.web.nodePort` и `ports.websecure.nodePort`) и в Terraform задаются переменными
`ingress_http_node_port` и `ingress_https_node_port` (30080 и 30443). Они открыты из
`ingress_cidrs`, по умолчанию `0.0.0.0/0`, потому что сервис публичный; остальной диапазон
NodePort доступен только из `nodeport_cidrs`. L7-балансировщик (ALB) не используется.

SSH на узлы не открыт, у групп узлов нет SSH-ключей в метаданных. `allowed_cidrs` не может
быть пустым или содержать `0.0.0.0/0`, это проверяется в `validation`.

**modules/kubernetes.** Два сервисных аккаунта: у мастера роли `k8s.clusters.agent`,
`vpc.publicAdmin`, `load-balancer.admin`, `logging.writer` и `kms.keys.encrypterDecrypter`
только на свой ключ; у узлов ролей на каталог нет, им выдаётся только pull из своего реестра.
Секреты Kubernetes шифруются отдельным KMS-ключом. Сетевая политика — Calico, чтобы работали
NetworkPolicy. Мастер зональный или региональный в зависимости от числа зон в `master_zones`.

CPU-узлы — автомасштабируемые группы. В Yandex Cloud такая группа живёт в одной зоне,
поэтому модуль создаёт по группе на каждую зону из `cpu_node_group.zones`. В prod две зоны по
1..3 узла, итого от 2 до 6.

GPU-группа создаётся только при `gpu_enabled = true`. По умолчанию платформа
`standard-v3-t4` (NVIDIA T4, 1 GPU, 4 vCPU, 16 ГБ RAM), образ узла с драйверами
(`gpu_environment = "runc_drivers_cuda"`), taint `nvidia.com/gpu=true:NoSchedule` и метка
`workload=gpu`. Квота на GPU в новом облаке нулевая, её нужно запросить заранее.

**modules/storage.** Бакеты `dvc` (данные и модели) и `mlflow` (артефакты экспериментов):
версионирование, шифрование KMS, без анонимного доступа, старые версии удаляются через
`noncurrent_version_days` дней. Сервисный аккаунт приложения получает `storage.editor`
только на эти два бакета. Его статический ключ для S3 API сразу пишется в Lockbox
(`output_to_lockbox`), поэтому секретной части ключа нет в state. Здесь же Container
Registry с правом pull для SA узлов.

**modules/monitoring.** Дашборд кластера в Monium (ресурс `yandex_monitoring_dashboard`):
загрузка мастера, память узлов, использование лимитов и перезапуски контейнеров в namespace
приложения. Прикладные метрики модели будут в Grafana, это следующий этап.

## Порядок развёртывания

Нужны `yc` CLI и Terraform 1.6.3 или новее (проверял на 1.16.6).

**1. bootstrap** — один раз, под своей учётной записью с ролью `admin` на каталог:

```bash
cd terraform/bootstrap
cp terraform.tfvars.example terraform.tfvars   # cloud_id, folder_id, свой userAccount
export YC_TOKEN=$(yc iam create-token)
terraform init

# Провайдер aws настраивается ключом и эндпоинтом, которых до первого apply нет,
# поэтому сначала создаю их, а потом всё остальное.
terraform apply \
  -target=yandex_iam_service_account_static_access_key.terraform \
  -target=yandex_ydb_database_iam_member.terraform_lock
terraform apply

terraform output -raw backend_config > ../envs/staging/backend.hcl
terraform output -raw backend_config > ../envs/prod/backend.hcl
```

State bootstrap остаётся локальным файлом и содержит секретную часть статического ключа.
Он в `.gitignore`; хранить его нужно отдельно от репозитория.

**2. Окружение** (staging, затем prod):

```bash
cd terraform/envs/staging
cp terraform.tfvars.example terraform.tfvars   # cloud_id, folder_id, allowed_cidrs
# allowed_cidrs — IPv4 с маской /32: curl -4 -s https://ifconfig.me

# Ключ для backend s3 (state и блокировки)
export AWS_ACCESS_KEY_ID=$(terraform -chdir=../../bootstrap output -raw state_access_key_id)
export AWS_SECRET_ACCESS_KEY=$(terraform -chdir=../../bootstrap output -raw state_secret_access_key)

# Короткоживущий токен от имени SA Terraform, без ключа SA на диске
export YC_TOKEN=$(yc iam create-token --impersonate-service-account-id \
  $(terraform -chdir=../../bootstrap output -raw terraform_service_account_id))

terraform init -backend-config=backend.hcl
terraform plan -out=plan.tfplan
terraform apply plan.tfplan

$(terraform output -raw kubeconfig_command)
```

## Решения и ограничения

- **Блокировка state.** Backend `s3` с `endpoints.s3` на Object Storage, `endpoints.dynamodb`
  на Document API базы YDB и `dynamodb_table`. Так блокировку описывает документация Yandex
  Cloud. Начиная с Terraform 1.11 `dynamodb_table` помечен устаревшим в пользу
  `use_lockfile`; в 1.16 он ещё работает (при `init` выводится предупреждение Deprecated
  Parameter, проверял на заглушке без обращения к облаку). Поддерживает ли Object Storage
  условную запись, нужную для `use_lockfile`, в документации я не нашёл, поэтому не
  переключался.
- **Таблица блокировок** создаётся через провайдер `aws` (`aws_dynamodb_table`), потому что у
  провайдера yandex нет ресурса для документных таблиц. Отсюда двухшаговый `apply` в bootstrap.
- **Логи мастера.** Изначально планировал отдельную лог-группу Cloud Logging со своим сроком
  хранения. Оказалось, что Cloud Logging выводится из эксплуатации в пользу Monium: в
  провайдере 0.248.0 `master_logging.log_group_id` объявлен устаревшим без замены, а новым
  клиентам Cloud Logging не подключают с 22.10.2026. Поэтому логи мастера (API-сервер,
  аудит, события, автоскейлер) отправляются через `master_logging.folder_id` в каталог,
  а срок хранения задаёт Monium (31 день), Terraform им не управляет.
- **Публичный адрес мастера** включён по умолчанию (`master_public_ip = true`): у учебного
  стенда нет VPN или бастиона, а деплой будет идти из GitHub Actions. Доступ к API при этом
  ограничен группой `k8s-master` и `allowed_cidrs`.
- **Права SA Terraform** широкие: в списке есть `resource-manager.admin`, без него нельзя
  выдавать роли другим SA. Фактически этот SA может повысить себе права в каталоге, поэтому
  токены от его имени выпускаются только через impersonation для перечисленных операторов.
- В staging включены `force_destroy` у бакетов и отключена защита ключей от удаления, чтобы
  стенд можно было снести целиком. В prod наоборот.

## Что проверено

`terraform fmt -recursive -check terraform/` — без замечаний.

Для `bootstrap`, `envs/staging` и `envs/prod`: `terraform init -backend=false -input=false`
и `terraform validate` — `Success! The configuration is valid.` без предупреждений.
Атрибуты ресурсов сверял со схемой провайдера (`terraform providers schema -json`).

`trivy config --severity HIGH,CRITICAL` — 0 находок во всех корнях. Правил для ресурсов
Yandex Cloud у trivy практически нет, так что чистый отчёт мало что доказывает; группы
безопасности, IAM и шифрование я дополнительно проверил вручную по документации Managed
Kubernetes. Без фильтра по уровню trivy находит две проверки DynamoDB у таблицы блокировок
(PITR и ключ KMS). Для YDB они неприменимы, у ресурса стоят `trivy:ignore` с объяснением.

**Применение в облаке** (20.12.2026, подробно в [`docs/cloud_test.md`](../docs/cloud_test.md)):
`bootstrap` — 19 ресурсов, `envs/staging` — 32 ресурса, `apply` около 12 минут (мастер 9 мин 20 с,
группа узлов 2 мин 9 с). После нагрузки, автомасштабирования и всех проверок `plan` показал
`No changes`. Реальный `apply` нашёл три ошибки, которые `validate` пропускает:

- бакетам нужен явный `folder_id`: при работе по IAM-токену провайдер не берёт каталог из своих
  настроек, и Object Storage отвечает `400 BadRequest`;
- SA Terraform нужна роль `vpc.gateways.user`, без неё таблица маршрутов не может ссылаться на
  NAT-шлюз (`Permission denied to use gateway`);
- пустой `filter {}` в `lifecycle_rule` API не сохраняет, и каждый `plan` предлагал изменить бакет.

Перед применением квоты Compute Cloud в `ru-central1-a` пришлось поднять (у нового облака было
2 vCPU и 20 ГБ HDD на зону); запрос через `yc quota-manager quota-request create` одобрился сразу.

## Удаление

`destroy` не знает о ресурсах, которые создаёт сам Kubernetes: сетевой балансировщик Service
Traefik и диски PVC (Prometheus, Loki). Их нужно убрать до `destroy`, иначе они останутся в
каталоге и будут тарифицироваться:

```bash
kubectl delete ns credit-pd-staging
helm -n monitoring uninstall kps loki alloy pushgateway
kubectl -n monitoring delete pvc --all
helm -n traefik uninstall traefik
yc load-balancer network-load-balancer list   # должно быть пусто
yc compute disk list                          # не должно быть дисков k8s-csi-*

cd terraform/envs/staging && terraform destroy
```

Bootstrap защищён от случайного удаления, поэтому перед его `destroy` нужно:

- удалить из бакета state все объекты вместе со старыми версиями (`force_destroy = false`,
  включено версионирование);
- снять защиту с KMS-ключа state и базы YDB:
  `yc kms symmetric-key update --id <id> --no-deletion-protection`,
  `yc ydb database update --id <id> --deletion-protection=false`.

Если запустить `destroy` до снятия защиты, он успеет удалить статический ключ SA, которым
настроен провайдер `aws`, и повторный запуск упадёт на настройке провайдера; оставшиеся ресурсы
тогда удаляются через `terraform destroy -target=…`.

## Что не делалось

- `envs/prod` (региональный мастер, узлы в двух зонах) и GPU-группа в облаке не применялись:
  квота на GPU в новом облаке нулевая.
- Запросы на дашборде Monium написаны по справочнику метрик Managed Kubernetes, но в интерфейсе
  Monium я их не открывал.
