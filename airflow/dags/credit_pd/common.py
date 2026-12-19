"""Общее для DAG'ов credit_pd_*: Asset'ы, настройки и запуск команд проекта.

Все тяжёлые шаги (dvc repro, Great Expectations, Evidently, MLflow) — это
команды CLI из src/, которые выполняются в рабочей копии репозитория. Где
именно, решает режим исполнения CREDIT_PD_EXECUTION:

  local      — BashOperator в каталоге CREDIT_PD_REPO, с окружениями .venv
               (обучение) и .venv-monitoring (Evidently) этого репозитория;
  kubernetes — KubernetesPodOperator с образами trainer и drift-monitor.
               Рабочая копия (git clone, кэш DVC, mlflow.db) лежит на PVC и
               переживает поды, поэтому шаги одного запуска видят результаты
               друг друга так же, как в локальном режиме.

Сам Airflow-воркер ни pandas, ни sklearn не импортирует: результаты шагов
приходят в XCom как одна строка JSON (последняя строка stdout команды).

Настройки читаются из переменной окружения, затем из Airflow Variable
с тем же именем. Режим нужен уже при разборе DAG'а (от него зависит тип
операторов), остальное подставляется шаблонами во время запуска.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import Asset, Variable

try:
    from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
    from airflow.providers.cncf.kubernetes.secret import Secret
    from kubernetes.client import models as k8s
except ImportError:  # в local-режиме провайдер не нужен
    KubernetesPodOperator = Secret = k8s = None

# События, на которые подписан DAG переобучения.
RAW_DATA = Asset("credit_pd/raw_data")
DRIFT_DETECTED = Asset("credit_pd/drift_detected")

TIMEZONE = "Europe/Moscow"
TAGS = ["credit-pd", "mlops"]
DEFAULT_ARGS = {
    "owner": "credit-pd",
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
    "execution_timeout": timedelta(minutes=30),
}

# airflow/dags/credit_pd/common.py -> корень репозитория.
DEFAULT_REPO = str(Path(__file__).resolve().parents[3])
RAW_CSV = "data/raw/UCI_Credit_Card.csv"

# Kubernetes: образы из стадий Dockerfile, публикуются CI в GHCR.
IMAGE_REPO = "ghcr.io/deepmindme/credit-pd-pipeline"
IMAGES = {"trainer": "trainer", "monitor": "drift-monitor"}
NAMESPACE = "airflow"
WORKSPACE_PVC = "credit-pd-workspace"
WORKSPACE_MOUNT = "/workspace"
WORKSPACE = f"{WORKSPACE_MOUNT}/repo"
GITHUB_SECRET = "credit-pd-github"
# (requests, limits). Обучение — шесть поисков по сетке с n_jobs=-1, ему
# нужно несколько ядер; Evidently считает отчёт на 9 тыс. строк, хватает одного.
RESOURCES = {
    "trainer": ({"cpu": "2", "memory": "4Gi"}, {"cpu": "4", "memory": "8Gi"}),
    "monitor": ({"cpu": "500m", "memory": "1Gi"}, {"cpu": "1", "memory": "2Gi"}),
}
UID = 10001  # пользователь в образах trainer и drift-monitor

MODES = ("local", "kubernetes")


def setting(name: str, default: str) -> str:
    return os.environ.get(name) or Variable.get(name, default=default)


def execution_mode() -> str:
    mode = setting("CREDIT_PD_EXECUTION", "local")
    if mode not in MODES:
        raise ValueError(f"CREDIT_PD_EXECUTION={mode!r}, ожидается одно из {MODES}")
    if mode == "kubernetes" and KubernetesPodOperator is None:
        raise ImportError(
            "Для CREDIT_PD_EXECUTION=kubernetes нужен apache-airflow-providers-cncf-kubernetes"
        )
    return mode


def flag(name: str) -> bool:
    return setting(name, "false").strip().lower() in ("1", "true", "yes")


def json_line(*pairs: str) -> str:
    """Команда python, печатающая JSON из пар key=$VAR для XCom."""
    items = ", ".join(f'"{key}": sys.argv[{i}]' for i, key in enumerate(pairs, 1))
    args = " ".join(f'"${key}"' for key in pairs)
    return f"python -c 'import json, sys; print(json.dumps({{{items}}}))' {args}"


def workspace_task(
    task_id: str,
    command: str,
    *,
    mode: str,
    env: str = "trainer",
    xcom: bool = False,
    in_workspace: bool = True,
    github_token: bool = False,
    **kwargs,
):
    """Задача, выполняющая команду в рабочей копии репозитория.

    env — окружение: trainer (dvc, sklearn, MLflow) или monitor (Evidently).
    xcom — последняя строка stdout команды — JSON, он уходит в XCom.
    in_workspace=False — команда стартует в корне PVC: так работает шаг, который
    сам создаёт рабочую копию.
    """
    if mode == "kubernetes":
        return _pod_task(task_id, command, env, xcom, in_workspace, github_token, **kwargs)
    return _bash_task(task_id, command, env, xcom, github_token, **kwargs)


def _bash_task(task_id, command, env, xcom, github_token, **kwargs) -> BashOperator:
    repo = setting("CREDIT_PD_REPO", DEFAULT_REPO)
    if env == "monitor":
        venv = setting("CREDIT_PD_MONITORING_VENV", f"{repo}/.venv-monitoring")
    else:
        venv = setting("CREDIT_PD_VENV", f"{repo}/.venv")
    variables = {"MLFLOW_DISABLE_AGENT_HINT": "1", "PYTHONUNBUFFERED": "1"}
    if github_token:
        # Имя переменной содержит TOKEN, поэтому Airflow маскирует её в логах и UI.
        variables["GITHUB_TOKEN"] = "{{ var.value.get('CREDIT_PD_GITHUB_TOKEN', '') }}"
    # PATH дописывается в самой команде, а не через env: так сохраняется PATH
    # воркера, а не процесса, который разбирал DAG.
    script = f'set -euo pipefail\nexport PATH="{venv}/bin:$PATH"\n{command}\n'
    return BashOperator(
        task_id=task_id,
        bash_command=script,
        cwd=repo,
        env=variables,
        append_env=True,
        do_xcom_push=xcom,
        output_processor=json.loads if xcom else (lambda output: output),
        **kwargs,
    )


def _pod_task(task_id, command, env, xcom, in_workspace, github_token, **kwargs):
    tag = setting("CREDIT_PD_IMAGE_TAG", "latest")
    script = f"set -euo pipefail\ncd {WORKSPACE if in_workspace else WORKSPACE_MOUNT}\n"
    if xcom:
        # Провайдер забирает XCom из файла /airflow/xcom/return.json.
        script += (
            'task_out="$(mktemp)"\n'
            f'{{\n{command}\n}} | tee "$task_out"\n'
            'tail -n 1 "$task_out" > /airflow/xcom/return.json\n'
        )
    else:
        script += f"{command}\n"
    requests, limits = RESOURCES[env]
    secrets = []
    if github_token:
        secrets.append(Secret("env", "GITHUB_TOKEN", GITHUB_SECRET, "token"))
    return KubernetesPodOperator(
        task_id=task_id,
        name=f"credit-pd-{task_id.replace('_', '-')}",
        namespace=NAMESPACE,
        image=f"{IMAGE_REPO}/{IMAGES[env]}:{tag}",
        image_pull_policy="IfNotPresent",
        cmds=["bash", "-c"],
        arguments=[script],
        env_vars={"MLFLOW_DISABLE_AGENT_HINT": "1", "PYTHONUNBUFFERED": "1"},
        secrets=secrets,
        volumes=[
            k8s.V1Volume(
                name="workspace",
                persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(
                    claim_name=WORKSPACE_PVC
                ),
            )
        ],
        volume_mounts=[k8s.V1VolumeMount(name="workspace", mount_path=WORKSPACE_MOUNT)],
        container_resources=k8s.V1ResourceRequirements(requests=requests, limits=limits),
        security_context=k8s.V1PodSecurityContext(
            run_as_non_root=True, run_as_user=UID, run_as_group=UID, fs_group=UID
        ),
        do_xcom_push=xcom,
        get_logs=True,
        # Образ trainer весит больше гигабайта: первый pull бывает долгим.
        startup_timeout_seconds=600,
        on_finish_action="delete_succeeded_pod",
        **kwargs,
    )
