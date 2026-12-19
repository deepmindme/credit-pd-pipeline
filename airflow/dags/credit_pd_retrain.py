"""
### Переобучение PD-модели (champion, GradientBoosting)

**Когда запускается** (`AssetOrTimeSchedule`): по понедельникам в 03:00 по Москве
или по событию любого из Asset'ов:

- `credit_pd/raw_data` — новая выгрузка прошла проверку (`credit_pd_ingest`);
- `credit_pd/drift_detected` — мониторинг нашёл дрифт (`credit_pd_drift_monitoring`).

**Шаги.** Проверка данных → `dvc repro train evaluate` → quality gate → продвижение
в MLflow Model Registry → (если включено) публикация. DVC сам решает, нужно ли
обучение: если данные, код и параметры не менялись, `dvc repro` ничего не делает,
gate возвращает `unchanged`, и модель остаётся прежней. Параметр `force` заставляет
переобучить модель в любом случае.

**Quality gate** (`src/models/registry.py`): ROC-AUC новой модели на test не ниже
`min_roc_auc` и не ниже ROC-AUC текущего champion минус `tolerance`. Champion для
сравнения заново оценивается на том же test, что и кандидат. Gate не пройден —
задача падает, `restore_champion` возвращает alias `champion` на прежнюю версию,
публикации нет.

**Продвижение:** alias `champion` — новой версии, `previous` — прежней. Откат:
`python -m src.models.registry rollback`.

**Публикация** выключена по умолчанию (`CREDIT_PD_PUBLISH=true` включает): коммит
с `dvc.lock` и отчётами в ветку `retrain/...`, кэш DVC в ветку `dvc-storage`
(`scripts/publish_dvc_storage.sh`) и `workflow_dispatch` CI/CD на этой ветке.
Токен — Variable `CREDIT_PD_GITHUB_TOKEN` (в Kubernetes — Secret `credit-pd-github`).

Подробнее — `docs/airflow.md`.
"""

import json
import logging
import urllib.request
from datetime import timedelta

import pendulum
from airflow.sdk import (
    DAG,
    AssetOrTimeSchedule,
    CronTriggerTimetable,
    Param,
    TriggerRule,
    task,
)
from credit_pd.common import (
    DEFAULT_ARGS,
    DRIFT_DETECTED,
    RAW_CSV,
    RAW_DATA,
    TAGS,
    TIMEZONE,
    execution_mode,
    flag,
    json_line,
    setting,
    workspace_task,
)

logger = logging.getLogger(__name__)

STATE = "reports/retrain"
GITHUB_REPO = "deepmindme/credit-pd-pipeline"
GIT_URL = f"https://github.com/{GITHUB_REPO}.git"

# Результаты прошлого запуска удаляются: restore_champion не должен вернуть
# champion по чужому snapshot, если этот запуск упал раньше snapshot.
PREPARE_LOCAL = f"""\
test -f dvc.yaml
test -f {RAW_CSV} || dvc pull {RAW_CSV}
rm -f {STATE}/*.json
mkdir -p {STATE}
dvc status train evaluate"""

# В Kubernetes рабочая копия живёт на PVC: при первом запуске она клонируется,
# дальше только обновляется. Новые данные из credit_pd_ingest лежат в ней же.
PREPARE_KUBERNETES = f"""\
if [ ! -d repo/.git ]; then
  git clone "{{{{ var.value.get('CREDIT_PD_GIT_URL', '{GIT_URL}') }}}}" repo
fi
cd repo
git pull --ff-only || echo "git pull не прошёл, работаем с текущей версией кода" >&2
dvc pull
rm -f {STATE}/*.json
mkdir -p {STATE}
dvc status train evaluate"""

PUBLISH_COMMAND = f"""\
if [ -n "${{GITHUB_TOKEN:-}}" ]; then
  export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.https://github.com/.extraheader"
  export GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GITHUB_TOKEN" \
| base64 | tr -d '\\n')"
fi
version="{{{{ ti.xcom_pull(task_ids='promote_model')['champion'] }}}}"
branch="retrain/{{{{ ts_nodash }}}}-v$version"
# Коммит собирается во временном индексе: текущая ветка и индекс рабочей
# копии не трогаются, в коммит попадают только результаты пайплайна.
index_dir=$(mktemp -d)
export GIT_INDEX_FILE="$index_dir/index"
git read-tree HEAD
git add -u -- dvc.lock data reports
git add -- {STATE}/gate.json
tree=$(git write-tree)
commit=$(git commit-tree "$tree" -p HEAD -m "Переобучение: модель v$version прошла quality gate")
unset GIT_INDEX_FILE
git push origin "$commit:refs/heads/$branch"
scripts/publish_dvc_storage.sh
{json_line("branch", "commit")}"""


with DAG(
    dag_id="credit_pd_retrain",
    description="Переобучение по расписанию, новым данным или дрифту; quality gate; MLflow",
    schedule=AssetOrTimeSchedule(
        timetable=CronTriggerTimetable("0 3 * * 1", timezone=TIMEZONE),
        assets=(RAW_DATA | DRIFT_DETECTED),
    ),
    start_date=pendulum.datetime(2026, 12, 1, tz=TIMEZONE),
    catchup=False,
    # Шаги одного запуска делят рабочую копию и mlflow.db: два запуска
    # одновременно перепутали бы модели и alias'ы.
    max_active_runs=1,
    dagrun_timeout=timedelta(hours=3),
    default_args=DEFAULT_ARGS,
    params={
        "force": Param(
            False, type="boolean", description="переобучить, даже если DVC не видит изменений"
        ),
        "tolerance": Param(
            0.005,
            type="number",
            minimum=0,
            maximum=0.05,
            description="на сколько ROC-AUC новой модели может быть ниже champion",
        ),
        "min_roc_auc": Param(
            0.75, type="number", minimum=0.5, maximum=1, description="абсолютный минимум ROC-AUC"
        ),
    },
    tags=[*TAGS, "training"],
    doc_md=__doc__,
) as dag:
    mode = execution_mode()

    @task(doc_md="Что запустило переобучение: расписание, новые данные, дрифт или человек.")
    def describe_trigger(*, dag_run=None, triggering_asset_events=None) -> dict:
        events = {}
        for asset, asset_events in (triggering_asset_events or {}).items():
            events[getattr(asset, "name", str(asset))] = [e.extra for e in asset_events]
        reasons = [
            reason
            for reason, asset in (("raw_data", RAW_DATA), ("drift", DRIFT_DETECTED))
            if asset.name in events
        ]
        if not reasons:
            reasons = ["schedule" if str(dag_run.run_type).endswith("scheduled") else "manual"]
        result = {"reason": "+".join(reasons), "events": events}
        logger.info("Переобучение запущено: %s", result)
        return result

    prepare_workspace = workspace_task(
        "prepare_workspace",
        PREPARE_KUBERNETES if mode == "kubernetes" else PREPARE_LOCAL,
        mode=mode,
        in_workspace=False,
        retries=2,
        execution_timeout=timedelta(minutes=20),
        doc_md="Рабочая копия и данные на месте, состояние прошлого запуска очищено.",
    )

    snapshot_champion = workspace_task(
        "snapshot_champion",
        f"python -m src.models.registry snapshot --output {STATE}/baseline.json",
        mode=mode,
        xcom=True,
        execution_timeout=timedelta(minutes=5),
        doc_md="Какая версия была champion до обучения (стадия train переставит alias).",
    )
    validate_data = workspace_task(
        "validate_data",
        f"python -m src.data.validation {RAW_CSV} --report {STATE}/validation.json",
        mode=mode,
        retries=0,
        execution_timeout=timedelta(minutes=10),
        doc_md="Great Expectations по сырым данным до обучения.",
    )
    retrain_model = workspace_task(
        "retrain_model",
        "dvc repro{% if params.force %} --force{% endif %} train evaluate",
        mode=mode,
        execution_timeout=timedelta(hours=2),
        doc_md="Подготовка данных, шесть экспериментов с подбором гиперпараметров, оценка.",
    )
    quality_gate = workspace_task(
        "quality_gate",
        f"python -m src.models.registry gate --baseline {STATE}/baseline.json"
        " --tolerance {{ params.tolerance }} --min-roc-auc {{ params.min_roc_auc }}"
        f" --output {STATE}/gate.json",
        mode=mode,
        xcom=True,
        # Решение детерминировано: повтор даст тот же результат.
        retries=0,
        execution_timeout=timedelta(minutes=10),
        doc_md="Новая модель против champion на одном test; провал — задача падает.",
    )
    promote_model = workspace_task(
        "promote_model",
        f"python -m src.models.registry promote --gate {STATE}/gate.json"
        " --trigger \"{{ ti.xcom_pull(task_ids='describe_trigger')['reason'] }}\""
        f" --output {STATE}/promotion.json",
        mode=mode,
        xcom=True,
        execution_timeout=timedelta(minutes=5),
        doc_md="Alias champion — новой версии, previous — прежней.",
    )
    restore_champion = workspace_task(
        "restore_champion",
        f"python -m src.models.registry restore --baseline {STATE}/baseline.json"
        f" --output {STATE}/restore.json",
        mode=mode,
        xcom=True,
        trigger_rule=TriggerRule.ONE_FAILED,
        execution_timeout=timedelta(minutes=5),
        doc_md="Только при падении обучения или gate: champion возвращается на прежнюю версию.",
    )

    @task.short_circuit(doc_md="Публикуем, только если модель сменилась и CREDIT_PD_PUBLISH=true.")
    def publication_enabled(promotion: dict) -> bool:
        if promotion["action"] != "promoted":
            logger.info("Модель не менялась, публиковать нечего")
            return False
        if not flag("CREDIT_PD_PUBLISH"):
            logger.info("Публикация выключена (CREDIT_PD_PUBLISH)")
            return False
        return True

    publish_artifacts = workspace_task(
        "publish_artifacts",
        PUBLISH_COMMAND,
        mode=mode,
        xcom=True,
        github_token=True,
        execution_timeout=timedelta(minutes=20),
        doc_md="Коммит с dvc.lock в ветку retrain/..., кэш DVC в ветку dvc-storage.",
    )

    @task(retries=2, doc_md="workflow_dispatch CI/CD на ветке с новой моделью.")
    def trigger_deploy(published: dict) -> dict:
        repo = setting("CREDIT_PD_GITHUB_REPO", GITHUB_REPO)
        workflow = setting("CREDIT_PD_DEPLOY_WORKFLOW", "ci-cd.yml")
        token = setting("CREDIT_PD_GITHUB_TOKEN", "")
        if not token:
            raise ValueError("Не задан CREDIT_PD_GITHUB_TOKEN")
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches",
            data=json.dumps({"ref": published["branch"]}).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        # Адрес собирается из https://api.github.com, file:// и прочие схемы невозможны.
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            logger.info(
                "workflow_dispatch %s@%s: HTTP %s", workflow, published["branch"], response.status
            )
        return {"workflow": workflow, **published}

    trigger = describe_trigger()
    (
        trigger
        >> prepare_workspace
        >> snapshot_champion
        >> validate_data
        >> retrain_model
        >> quality_gate
        >> promote_model
    )
    [retrain_model, quality_gate] >> restore_champion
    publish = publication_enabled(promote_model.output)
    publish >> publish_artifacts
    trigger_deploy(publish_artifacts.output)
