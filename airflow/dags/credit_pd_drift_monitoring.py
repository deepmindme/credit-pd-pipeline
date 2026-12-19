"""
### Мониторинг дрифта PD-модели

Раз в день `src.monitoring.evidently_report` сравнивает «новые данные» с эталоном из
train (Evidently, тесты по каждому признаку). Реального потока заявок нет, поэтому
новые данные имитируются сценарием из `src/monitoring/scenarios.py`; он задаётся
параметром `scenario` при ручном запуске (`baseline` по умолчанию, `data_drift`,
`concept_drift`).

Код возврата отчёта: 0 — дрифта нет, 2 — дрифт датасета (или деградация качества по
окнам, если включён `performance_windows`), остальное — ошибка. При коде 2 срабатывает
ветка `emit_drift_event`: она публикует событие Asset `credit_pd/drift_detected`,
на которое подписан DAG `credit_pd_retrain`. Без дрифта ничего не публикуется.

Если задана переменная `CREDIT_PD_PUSHGATEWAY`, числа уходят и в Prometheus
(алерт `CreditPdDataDrift`), так что дрифт виден и без Airflow.
"""

import logging
from datetime import timedelta

import pendulum
from airflow.sdk import DAG, CronTriggerTimetable, Param, task
from credit_pd.common import (
    DEFAULT_ARGS,
    DRIFT_DETECTED,
    TAGS,
    TIMEZONE,
    execution_mode,
    workspace_task,
)

logger = logging.getLogger(__name__)

SCENARIOS = ["baseline", "data_drift", "concept_drift"]

# Код 2 от evidently_report — не ошибка, а результат: его нужно отличить от
# падения скрипта, поэтому проверка кода вынесена в саму команду. Итог —
# одна строка JSON из summary.json для XCom.
REPORT = (
    "python -m src.monitoring.evidently_report --scenarios {{ params.scenario }} --fail-on-drift"
    "{% if params.performance_windows %} --performance-windows{% endif %}"
    "{% if var.value.get('CREDIT_PD_PUSHGATEWAY', '') %}"
    " --pushgateway {{ var.value.get('CREDIT_PD_PUSHGATEWAY') }}{% endif %}"
)
DRIFT_COMMAND = "set +e\n" + REPORT + """
code=$?
set -e
case "$code" in
  0) status=ok ;;
  2) status=drift ;;
  *) echo "evidently_report завершился с кодом $code" >&2; exit "$code" ;;
esac
python - "$status" <<'PY'
import json, sys
summary = json.load(open("reports/drift/summary.json"))
print(json.dumps({
    "status": sys.argv[1],
    "timestamp": summary["timestamp"],
    "model": summary["model"],
    "scenarios": {
        s["scenario"]: {"drift_share": s["drift_share"], "dataset_drift": s["dataset_drift"]}
        for s in summary["scenarios"]
    },
    "performance_decay_windows": summary["performance_decay_windows"],
}))
PY"""


def choose_branch(result: dict) -> str:
    return "emit_drift_event" if result["status"] == "drift" else "no_drift"


with DAG(
    dag_id="credit_pd_drift_monitoring",
    description="Evidently: дрифт данных и качества, при дрифте — событие для переобучения",
    schedule=CronTriggerTimetable("0 6 * * *", timezone=TIMEZONE),
    start_date=pendulum.datetime(2026, 12, 1, tz=TIMEZONE),
    catchup=False,
    max_active_runs=1,
    dagrun_timeout=timedelta(hours=1),
    default_args=DEFAULT_ARGS,
    params={
        "scenario": Param(
            "baseline", type="string", enum=SCENARIOS, description="сценарий новых данных"
        ),
        "performance_windows": Param(
            False,
            type="boolean",
            description="считать качество по окнам с нарастающим concept drift",
        ),
    },
    tags=[*TAGS, "monitoring"],
    doc_md=__doc__,
) as dag:
    mode = execution_mode()

    check_drift = workspace_task(
        "check_drift",
        DRIFT_COMMAND,
        mode=mode,
        env="monitor",
        xcom=True,
        execution_timeout=timedelta(minutes=20),
        doc_md="Отчёт Evidently по сценарию; в XCom — итог и доли признаков с дрифтом.",
    )

    @task.branch(doc_md="Дрифт — в ветку с событием Asset, иначе в пустую ветку.")
    def route(result: dict) -> str:
        return choose_branch(result)

    @task(outlets=[DRIFT_DETECTED], doc_md="Событие `credit_pd/drift_detected` с итогами.")
    def emit_drift_event(result: dict, *, outlet_events=None) -> None:
        outlet_events[DRIFT_DETECTED].extra = result
        logger.warning("Обнаружен дрифт: %s", result["scenarios"])

    @task(doc_md="Дрифта нет — событие не публикуется.")
    def no_drift(result: dict) -> None:
        logger.info("Дрифта нет: %s", result["scenarios"])

    route(check_drift.output) >> [
        emit_drift_event(check_drift.output),
        no_drift(check_drift.output),
    ]
