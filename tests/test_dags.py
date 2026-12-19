"""Проверка DAG'ов Airflow: импорт без ошибок, расписания, Asset'ы и порядок задач.

Airflow ставится в отдельное окружение (requirements-airflow.txt), в основном
тест пропускается. Запуск:

    .venv-airflow/bin/pytest --noconftest tests/test_dags.py

--noconftest нужен потому, что tests/conftest.py импортирует sklearn и pandas,
которых в окружении Airflow нет и которые этим тестам не нужны.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

# Не просто "airflow": так называется и каталог airflow/ в корне репозитория,
# и без установленного Airflow он импортировался бы как пустой пакет.
pytest.importorskip("airflow.sdk")

from airflow.dag_processing.dagbag import DagBag  # noqa: E402
from airflow.sdk import AssetOrTimeSchedule, CronTriggerTimetable, TriggerRule  # noqa: E402
from jinja2 import Template  # noqa: E402

DAGS_DIR = Path(__file__).resolve().parents[1] / "airflow" / "dags"
DAG_IDS = {"credit_pd_drift_monitoring", "credit_pd_ingest", "credit_pd_retrain"}
RAW_DATA = "credit_pd/raw_data"
DRIFT = "credit_pd/drift_detected"


def load_dags(monkeypatch, mode: str) -> dict:
    monkeypatch.setenv("CREDIT_PD_EXECUTION", mode)
    # Так же делает dag-processor: каталог DAG'ов в sys.path, чтобы работал
    # импорт общего пакета credit_pd.
    monkeypatch.syspath_prepend(str(DAGS_DIR))
    bag = DagBag(dag_folder=DAGS_DIR)
    assert bag.import_errors == {}
    return bag.dags


@pytest.fixture(params=["local", "kubernetes"])
def mode(request):
    return request.param


@pytest.fixture
def dags(mode, monkeypatch) -> dict:
    return load_dags(monkeypatch, mode)


def upstream(dag, task_id: str) -> set[str]:
    return dag.get_task(task_id).upstream_task_ids


def test_all_dags_import(dags):
    assert set(dags) == DAG_IDS
    for dag in dags.values():
        assert dag.max_active_runs == 1
        assert dag.doc_md and dag.catchup is False


def test_retrain_schedule_is_cron_or_assets(dags):
    timetable = dags["credit_pd_retrain"].timetable
    assert isinstance(timetable, AssetOrTimeSchedule)
    assert isinstance(timetable.timetable, CronTriggerTimetable)
    assert timetable.timetable.expression == "0 3 * * 1"
    assert {a.name for a in timetable.asset_condition.objects} == {RAW_DATA, DRIFT}


def test_assets_are_produced_only_by_event_tasks(dags):
    producers = {
        (dag_id, task.task_id): {a.name for a in task.outlets}
        for dag_id, dag in dags.items()
        for task in dag.tasks
        if task.outlets
    }
    assert producers == {
        ("credit_pd_drift_monitoring", "emit_drift_event"): {DRIFT},
        ("credit_pd_ingest", "emit_raw_data_event"): {RAW_DATA},
    }


def test_drift_branching(dags):
    dag = dags["credit_pd_drift_monitoring"]
    assert dag.timetable.expression == "0 6 * * *"
    assert dag.get_task("route").downstream_task_ids == {"emit_drift_event", "no_drift"}
    choose = dag.get_task("route").python_callable
    assert choose({"status": "drift"}) == "emit_drift_event"
    assert choose({"status": "ok"}) == "no_drift"
    assert dag.params["scenario"] == "baseline"


def test_ingest_order(dags):
    dag = dags["credit_pd_ingest"]
    assert type(dag.timetable).__name__ == "NullTimetable"  # только по запросу
    assert upstream(dag, "register_raw_data") == {"validate_upload"}
    assert upstream(dag, "emit_raw_data_event") == {"register_raw_data"}
    assert dag.get_task("validate_upload").retries == 0


def test_retrain_order_and_gate(dags):
    dag = dags["credit_pd_retrain"]
    chain = [
        "describe_trigger",
        "prepare_workspace",
        "snapshot_champion",
        "validate_data",
        "retrain_model",
        "quality_gate",
        "promote_model",
        "publication_enabled",
        "publish_artifacts",
        "trigger_deploy",
    ]
    for before, after in zip(chain, chain[1:]):
        assert before in upstream(dag, after), (before, after)

    restore = dag.get_task("restore_champion")
    assert restore.upstream_task_ids == {"retrain_model", "quality_gate"}
    assert restore.trigger_rule == TriggerRule.ONE_FAILED
    # Провал gate детерминирован, повторять его бессмысленно.
    assert dag.get_task("quality_gate").retries == 0
    assert dag.get_task("validate_data").retries == 0
    assert dag.params["force"] is False


def test_operators_match_execution_mode(dags, mode):
    tasks = {t.task_id: t for dag in dags.values() for t in dag.tasks}
    if mode == "local":
        for task_id in ("check_drift", "retrain_model", "quality_gate"):
            task = tasks[task_id]
            assert type(task).__name__ == "BashOperator"
            assert Path(task.cwd) == DAGS_DIR.parents[1]
        assert ".venv-monitoring/bin" in tasks["check_drift"].bash_command
        return

    images = {t.task_id: t.image for t in tasks.values() if hasattr(t, "image")}
    assert images["check_drift"].startswith("ghcr.io/deepmindme/credit-pd-pipeline/drift-monitor:")
    assert images["retrain_model"].startswith("ghcr.io/deepmindme/credit-pd-pipeline/trainer:")
    gate = tasks["quality_gate"]
    assert gate.namespace == "airflow"
    assert gate.do_xcom_push
    assert "/airflow/xcom/return.json" in gate.arguments[0]
    assert gate.volumes[0].persistent_volume_claim.claim_name == "credit-pd-workspace"
    assert gate.container_resources.requests["cpu"]
    assert gate.security_context.run_as_non_root


def test_command_templates(monkeypatch):
    dags = load_dags(monkeypatch, "local")
    retrain = dags["credit_pd_retrain"].get_task("retrain_model").bash_command
    assert "dvc repro --force train evaluate" in Template(retrain).render(params={"force": True})
    assert "dvc repro train evaluate" in Template(retrain).render(params={"force": False})

    class Var:
        def __init__(self, values):
            self.value = type("Values", (), {"get": lambda _, k, d=None: values.get(k, d)})()

    drift = dags["credit_pd_drift_monitoring"].get_task("check_drift").bash_command
    params = {"scenario": "data_drift", "performance_windows": False}
    plain = Template(drift).render(params=params, var=Var({}))
    assert "--scenarios data_drift --fail-on-drift\n" in plain
    pushed = Template(drift).render(
        params=params, var=Var({"CREDIT_PD_PUSHGATEWAY": "http://pushgateway:9091"})
    )
    assert "--pushgateway http://pushgateway:9091" in pushed


def test_local_mode_does_not_need_kubernetes_provider(monkeypatch):
    """В local-режиме DAG'и разбираются и без провайдера cncf.kubernetes."""
    monkeypatch.setenv("CREDIT_PD_EXECUTION", "local")
    monkeypatch.syspath_prepend(str(DAGS_DIR))
    for name in list(sys.modules):
        if name.startswith(("airflow.providers.cncf", "credit_pd")):
            monkeypatch.delitem(sys.modules, name)
    # None в sys.modules делает импорт модуля невозможным.
    monkeypatch.setitem(sys.modules, "airflow.providers.cncf.kubernetes.operators.pod", None)
    bag = DagBag(dag_folder=DAGS_DIR)
    assert bag.import_errors == {}
    assert set(bag.dags) == DAG_IDS


def test_trigger_reason(monkeypatch):
    dags = load_dags(monkeypatch, "local")
    describe = dags["credit_pd_retrain"].get_task("describe_trigger").python_callable
    raw, drift = dags["credit_pd_retrain"].timetable.asset_condition.objects
    event = SimpleNamespace(extra={"md5": "abc"})

    by_drift = describe(
        dag_run=SimpleNamespace(run_type="asset_triggered"),
        triggering_asset_events={drift: [event]},
    )
    assert by_drift == {"reason": "drift", "events": {DRIFT: [{"md5": "abc"}]}}
    both = describe(dag_run=None, triggering_asset_events={raw: [event], drift: [event]})
    assert both["reason"] == "raw_data+drift"
    by_cron = describe(dag_run=SimpleNamespace(run_type="scheduled"), triggering_asset_events={})
    assert by_cron["reason"] == "schedule"
    assert describe(dag_run=SimpleNamespace(run_type="manual"))["reason"] == "manual"


@pytest.mark.parametrize(
    "path",
    [
        "../secrets.csv",
        "/etc/passwd.csv",
        "data/incoming/../../x.csv",
        "data/raw/UCI_Credit_Card.csv",
    ],
)
def test_ingest_source_is_restricted_to_incoming(path, monkeypatch):
    from airflow.sdk.definitions.param import ParamValidationError

    param = load_dags(monkeypatch, "local")["credit_pd_ingest"].params.get_param("source")
    with pytest.raises(ParamValidationError):
        param.resolve(path)
    assert param.resolve("data/incoming/new_batch.csv") == "data/incoming/new_batch.csv"
