"""
### Приём новой выгрузки данных

Запускается вручную или через REST API, когда источник положил новую выгрузку
(параметр `source` — CSV в каталоге data/incoming/):

```
airflow dags trigger credit_pd_ingest -c '{"source": "data/incoming/UCI_Credit_Card.csv"}'
```

1. `validate_upload` — правила Great Expectations из `src/data/validation.py`. Выгрузка
   с нарушениями дальше не идёт: обучаться на сломанных данных хуже, чем не обучаться.
2. `register_raw_data` — файл заменяет `data/raw/UCI_Credit_Card.csv` и версионируется
   `dvc add`, так что прежнюю версию данных всегда можно вернуть.
3. `emit_raw_data_event` — событие Asset `credit_pd/raw_data`, по нему запускается
   `credit_pd_retrain` («триггер по данным»). Если выгрузка совпала с текущими данными,
   событие не публикуется: переобучать нечего.
"""

import logging
from datetime import timedelta

import pendulum
from airflow.sdk import DAG, Param, task
from airflow.sdk.exceptions import AirflowSkipException
from credit_pd.common import DEFAULT_ARGS, RAW_CSV, RAW_DATA, TAGS, execution_mode, workspace_task

logger = logging.getLogger(__name__)

# Новая выгрузка берётся только из data/incoming/: шаблон параметра не
# пропускает подкаталоги и "..", символические ссылки отклоняются, а realpath
# подтверждает, что файл действительно внутри каталога. Исходный файл
# читается ровно один раз — копируется в staging, и дальше (валидация,
# регистрация) используется только эта копия и её SHA-256. Так файл нельзя
# подменить между проверкой и регистрацией: это разные задачи.
STAGED = "reports/ingest/staged.csv"
VALIDATE_COMMAND = f"""\
src="{{{{ params.source }}}}"
test -f "$src" || {{ echo "Нет файла $src" >&2; exit 1; }}
test ! -L "$src" || {{ echo "Символические ссылки не принимаются: $src" >&2; exit 1; }}
case "$(realpath "$src")" in
  "$(realpath data/incoming)"/*) ;;
  *) echo "Файл должен лежать в data/incoming/" >&2; exit 1 ;;
esac
mkdir -p reports/ingest
cp -- "$src" {STAGED}
python -c 'import hashlib; print(hashlib.sha256(open("{STAGED}", "rb").read()).hexdigest())' \
  > {STAGED}.sha256
python -m src.data.validation {STAGED} --report reports/ingest/validation.json"""

# cmp вместо сравнения хэшей: dvc add на неизменённом файле ничего не меняет,
# но так в XCom честно видно, были ли данные новыми.
REGISTER_COMMAND = f"""\
python - <<'PY'
import hashlib, sys
expected = open("{STAGED}.sha256").read().strip()
actual = hashlib.sha256(open("{STAGED}", "rb").read()).hexdigest()
if actual != expected:
    sys.exit("staging-копия изменилась после валидации, регистрация отменена")
PY
before=$(python -c 'import yaml; print(yaml.safe_load(open("{RAW_CSV}.dvc"))["outs"][0]["md5"])')
if cmp -s {STAGED} {RAW_CSV}; then
  changed=false
else
  cp {STAGED} {RAW_CSV}
  dvc add {RAW_CSV}
  changed=true
fi
python - "$before" "$changed" <<'PY'
import json, sys, yaml
out = yaml.safe_load(open("{RAW_CSV}.dvc"))["outs"][0]
print(json.dumps({{
    "changed": sys.argv[2] == "true",
    "md5": out["md5"],
    "previous_md5": sys.argv[1],
    "size": out["size"],
}}))
PY"""


with DAG(
    dag_id="credit_pd_ingest",
    description="Новая выгрузка: проверка Great Expectations, dvc add, событие для переобучения",
    schedule=None,
    start_date=pendulum.datetime(2026, 12, 1, tz="UTC"),
    catchup=False,
    max_active_runs=1,
    dagrun_timeout=timedelta(minutes=30),
    default_args=DEFAULT_ARGS,
    params={
        # Шаблон не даёт протащить в команду кавычки и ; через conf и не
        # выпускает путь за пределы data/incoming/ (ни подкаталогов, ни "..").
        "source": Param(
            "data/incoming/UCI_Credit_Card.csv",
            type="string",
            pattern=r"^data/incoming/[A-Za-z0-9_-]+\.csv$",
            description="CSV с новой выгрузкой в data/incoming/",
        ),
    },
    tags=[*TAGS, "data"],
    doc_md=__doc__,
) as dag:
    mode = execution_mode()

    validate_upload = workspace_task(
        "validate_upload",
        VALIDATE_COMMAND,
        mode=mode,
        # Нарушенные правила от повтора не исправятся.
        retries=0,
        execution_timeout=timedelta(minutes=10),
        doc_md="Great Expectations; отчёт — reports/ingest/validation.json.",
    )
    register_raw_data = workspace_task(
        "register_raw_data",
        REGISTER_COMMAND,
        mode=mode,
        xcom=True,
        execution_timeout=timedelta(minutes=10),
        doc_md="Замена data/raw/UCI_Credit_Card.csv и dvc add; в XCom — md5 старой и новой версии.",
    )

    @task(outlets=[RAW_DATA], doc_md="Событие `credit_pd/raw_data`, если данные изменились.")
    def emit_raw_data_event(result: dict, *, outlet_events=None) -> None:
        if not result["changed"]:
            raise AirflowSkipException("Выгрузка совпадает с текущими данными")
        outlet_events[RAW_DATA].extra = result
        logger.info("Новая версия данных: %s", result["md5"])

    validate_upload >> register_raw_data
    emit_raw_data_event(register_raw_data.output)
