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

# Новая выгрузка берётся только из data/incoming/ (шаблон параметра не
# пропускает подкаталоги и ".."). Файл открывается один раз: относительно
# дескриптора каталога и с O_NOFOLLOW, так что подставить символическую ссылку
# между проверкой и чтением нельзя; копия пишется в каталог этого запуска.
# Дальше работают только с копией: хэш — отметка «проверено» — появляется
# лишь после успешной проверки Great Expectations, и регистрация сверяет его
# перед заменой сырых данных (проверка и регистрация — разные задачи).
RUN_DIR = "reports/ingest/{{ run_id | replace(':', '-') | replace('+', '_') }}"
VALIDATE_COMMAND = f"""\
run_dir="{RUN_DIR}"
mkdir -p "$run_dir"
python - "{{{{ params.source }}}}" "$run_dir/staged.csv" <<'PY'
import os, shutil, stat, sys
source, staged = sys.argv[1], sys.argv[2]
name = os.path.basename(source)
if source != f"data/incoming/{{name}}":
    sys.exit(f"Файл должен лежать прямо в data/incoming/: {{source}}")
dir_fd = os.open("data/incoming", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
except OSError as err:
    sys.exit(f"Не удалось открыть {{source}} (символические ссылки не принимаются): {{err}}")
finally:
    os.close(dir_fd)
with os.fdopen(fd, "rb") as src:
    if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
        sys.exit(f"{{source}} — не обычный файл")
    with open(staged, "wb") as dst:
        shutil.copyfileobj(src, dst)
PY
python -m src.data.validation "$run_dir/staged.csv" --report "$run_dir/validation.json" \
  || {{ rm -f "$run_dir/staged.csv"; exit 1; }}
python -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' \
  "$run_dir/staged.csv" > "$run_dir/validated.sha256"
"""

# cmp вместо сравнения хэшей: dvc add на неизменённом файле ничего не меняет,
# но так в XCom честно видно, были ли данные новыми.
REGISTER_COMMAND = f"""\
run_dir="{RUN_DIR}"
python - "$run_dir" <<'PY'
import hashlib, os, sys
run_dir = sys.argv[1]
marker = os.path.join(run_dir, "validated.sha256")
if not os.path.exists(marker):
    sys.exit("Нет отметки о проверке в этом запуске, регистрация отменена")
expected = open(marker).read().strip()
actual = hashlib.sha256(open(os.path.join(run_dir, "staged.csv"), "rb").read()).hexdigest()
if actual != expected:
    sys.exit("staging-копия изменилась после проверки, регистрация отменена")
PY
before=$(python -c 'import yaml; print(yaml.safe_load(open("{RAW_CSV}.dvc"))["outs"][0]["md5"])')
if cmp -s "$run_dir/staged.csv" {RAW_CSV}; then
  changed=false
else
  cp "$run_dir/staged.csv" {RAW_CSV}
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
        doc_md="Great Expectations по копии выгрузки; отчёт — reports/ingest/<run_id>/.",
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
