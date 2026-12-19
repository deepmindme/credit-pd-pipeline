"""Quality gate и продвижение модели в MLflow Model Registry.

Используется DAG'ом переобучения (airflow/dags/credit_pd_retrain.py), но от
Airflow не зависит: каждый шаг — отдельная команда CLI.

Тонкость: стадия train сама регистрирует новую версию и сразу ставит ей alias
champion (так было удобно при ручных запусках). Поэтому порядок такой:

  snapshot — до обучения запоминаем, какая версия была champion;
  gate     — после dvc repro сравниваем новую модель со старым champion;
  promote  — gate пройден: champion остаётся на новой версии, старой — previous;
  restore  — gate не пройден или обучение упало: champion возвращается на
             версию из snapshot, кандидат помечается тегом quality_gate=rejected;
  rollback — ручной откат после неудачного продвижения: champion ← previous.

Для честного сравнения старый champion заново оценивается на текущем test:
после прихода новых данных test другой, и ROC-AUC, записанный при обучении
champion, с новой моделью несравним.

  python -m src.models.registry snapshot --output reports/retrain/baseline.json
  python -m src.models.registry gate --baseline reports/retrain/baseline.json \\
      --output reports/retrain/gate.json
  python -m src.models.registry promote --gate reports/retrain/gate.json
  python -m src.models.registry restore --baseline reports/retrain/baseline.json
  python -m src.models.registry rollback

Каждая команда печатает итог одной строкой JSON последней строкой stdout:
её Airflow забирает в XCom.
"""

import argparse
import json
import logging
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import mlflow
import pandas as pd
from mlflow.exceptions import MlflowException
from mlflow.tracking import MlflowClient
from sklearn.metrics import roc_auc_score

from src.config import RAW_FEATURES, TARGET, load_params, resolve

logger = logging.getLogger(__name__)

CHAMPION = "champion"
PREVIOUS = "previous"
GATE_TAG = "quality_gate"


@dataclass(frozen=True)
class GateConfig:
    # Допуск меньше стандартной ошибки ROC-AUC на нашем test (~0.007 при 6000
    # строк): новая модель может быть чуть хуже из-за шума, но не заметно хуже.
    tolerance: float = 0.005
    # Абсолютный минимум — уровень логистической регрессии (0.758 на test).
    # Ниже него бустинг опускается, только если что-то сломалось в данных.
    min_roc_auc: float = 0.75


def alias_version(client: MlflowClient, name: str, alias: str):
    """Версия модели под alias или None, если alias (или модели) ещё нет."""
    try:
        return client.get_model_version_by_alias(name, alias)
    except MlflowException:
        return None


def snapshot(client: MlflowClient, name: str) -> dict:
    """Текущий champion до обучения: версия и ROC-AUC на test из его run."""
    version = alias_version(client, name, CHAMPION)
    if version is None:
        return {"model_name": name, "version": None, "run_id": None, "roc_auc": None}
    metrics = client.get_run(version.run_id).data.metrics
    return {
        "model_name": name,
        "version": str(version.version),
        "run_id": version.run_id,
        "roc_auc": metrics.get("test_roc_auc"),
    }


def evaluate_gate(candidate: dict, champion: dict | None, cfg: GateConfig) -> dict:
    """Решение gate по уже посчитанным метрикам.

    candidate и champion — словари с ключами version и roc_auc; champion равен
    None при первом обучении, тогда проверяется только абсолютный минимум.
    """
    checks = [
        {
            "name": "min_roc_auc",
            "value": candidate["roc_auc"],
            "threshold": cfg.min_roc_auc,
            "passed": candidate["roc_auc"] >= cfg.min_roc_auc,
        }
    ]
    if champion is not None and champion.get("roc_auc") is not None:
        threshold = round(champion["roc_auc"] - cfg.tolerance, 6)
        checks.append(
            {
                "name": "not_worse_than_champion",
                "value": candidate["roc_auc"],
                "threshold": threshold,
                "passed": candidate["roc_auc"] >= threshold,
            }
        )
    passed = all(c["passed"] for c in checks)
    return {
        "decision": "promote" if passed else "reject",
        "candidate": candidate,
        "champion": champion,
        "config": asdict(cfg),
        "checks": checks,
    }


def score_version(name: str, version: str, test: pd.DataFrame) -> float:
    model = mlflow.sklearn.load_model(f"models:/{name}/{version}")
    proba = model.predict_proba(test[RAW_FEATURES])[:, 1]
    return float(roc_auc_score(test[TARGET], proba))


def run_gate(
    client: MlflowClient,
    name: str,
    baseline: dict,
    metrics: dict,
    meta: dict,
    test: pd.DataFrame,
    cfg: GateConfig,
) -> dict:
    """Gate для модели, которую только что обучил dvc repro.

    metrics — reports/metrics.json (кандидат на текущем test), meta —
    models/model_meta.json (какую версию зарегистрировала стадия train).
    """
    candidate = {
        "version": str(meta["registered_version"]),
        "run_id": meta.get("mlflow_run_id"),
        "experiment": metrics.get("model"),
        "roc_auc": float(metrics["roc_auc"]),
    }
    if candidate["version"] == baseline["version"]:
        # dvc repro ничего не переобучил: данные, код и параметры не менялись.
        return {"decision": "unchanged", "candidate": candidate, "champion": baseline}

    tags = client.get_model_version(name, candidate["version"]).tags
    if tags.get("rolled_back") == "true":
        # Версию уже откатывали вручную: повторно сама она продвигаться не должна.
        result = evaluate_gate(candidate, None, cfg)
        result["decision"] = "reject"
        result["checks"].append({"name": "not_rolled_back", "passed": False})
        return result

    champion = None
    if baseline["version"] is not None:
        champion = {
            "version": baseline["version"],
            "roc_auc": round(score_version(name, baseline["version"], test), 4),
            "roc_auc_at_training": baseline["roc_auc"],
        }
    return evaluate_gate(candidate, champion, cfg)


def promote(client: MlflowClient, name: str, gate: dict) -> dict:
    """Champion — на кандидата, прежнему champion — alias previous."""
    candidate = gate["candidate"]["version"]
    if gate["decision"] == "unchanged":
        return {"action": "none", "champion": candidate}
    if gate["decision"] != "promote":
        raise ValueError(f"Gate не пройден (decision={gate['decision']}), продвигать нельзя")

    old = (gate.get("champion") or {}).get("version")
    client.set_registered_model_alias(name, CHAMPION, candidate)
    if old is not None and old != candidate:
        client.set_registered_model_alias(name, PREVIOUS, old)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    client.set_model_version_tag(name, candidate, GATE_TAG, "passed")
    client.set_model_version_tag(name, candidate, "promoted_at", stamp)
    client.set_model_version_tag(name, candidate, "gate_roc_auc", str(gate["candidate"]["roc_auc"]))
    logger.info("%s: champion -> v%s, previous -> v%s", name, candidate, old)
    return {"action": "promoted", "champion": candidate, "previous": old}


def restore(client: MlflowClient, name: str, baseline: dict) -> dict:
    """Возврат champion на версию из snapshot после провала gate или обучения.

    Стадия train ставит alias сама, поэтому кандидат — та версия, на которую
    champion указывает сейчас, если это не версия из snapshot.
    """
    current = alias_version(client, name, CHAMPION)
    current_version = str(current.version) if current is not None else None
    if current_version == baseline["version"]:
        return {"action": "none", "champion": current_version}

    if current_version is not None:
        client.set_model_version_tag(name, current_version, GATE_TAG, "rejected")
    if baseline["version"] is None:
        client.delete_registered_model_alias(name, CHAMPION)
    else:
        client.set_registered_model_alias(name, CHAMPION, baseline["version"])
    logger.warning(
        "%s: кандидат v%s отклонён, champion возвращён на v%s",
        name,
        current_version,
        baseline["version"],
    )
    return {"action": "restored", "champion": baseline["version"], "rejected": current_version}


def rollback(client: MlflowClient, name: str) -> dict:
    """Ручной откат: champion ← previous, откатываемая версия помечается тегом."""
    previous = alias_version(client, name, PREVIOUS)
    if previous is None:
        raise ValueError(f"У модели {name} нет alias {PREVIOUS}, откатываться не на что")
    current = alias_version(client, name, CHAMPION)
    if current is not None:
        client.set_model_version_tag(name, current.version, "rolled_back", "true")
    client.set_registered_model_alias(name, CHAMPION, previous.version)
    client.delete_registered_model_alias(name, PREVIOUS)
    demoted = str(current.version) if current is not None else None
    logger.warning("%s: откат champion v%s -> v%s", name, demoted, previous.version)
    return {"action": "rolled_back", "champion": str(previous.version), "demoted": demoted}


def read_json(path: Path) -> dict:
    return json.loads(Path(path).read_text())


def emit(result: dict, output: Path | None) -> None:
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2, ensure_ascii=False))
    print(json.dumps(result, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("snapshot", help="запомнить текущего champion")
    p.add_argument("--output", type=Path)

    p = sub.add_parser("gate", help="сравнить новую модель с champion")
    p.add_argument("--baseline", type=Path, required=True)
    p.add_argument("--metrics", type=Path, default=resolve("reports/metrics.json"))
    p.add_argument("--meta", type=Path, default=resolve("models/model_meta.json"))
    p.add_argument("--test", type=Path)
    p.add_argument("--tolerance", type=float, default=GateConfig.tolerance)
    p.add_argument("--min-roc-auc", type=float, default=GateConfig.min_roc_auc)
    p.add_argument("--output", type=Path)

    p = sub.add_parser("promote", help="продвинуть кандидата после gate")
    p.add_argument("--gate", type=Path, required=True)
    p.add_argument("--trigger", help="что запустило переобучение (тег версии)")
    p.add_argument("--output", type=Path)

    p = sub.add_parser("restore", help="вернуть champion после провала gate")
    p.add_argument("--baseline", type=Path, required=True)
    p.add_argument("--output", type=Path)

    p = sub.add_parser("rollback", help="champion <- previous")
    p.add_argument("--output", type=Path)

    args = parser.parse_args(argv)
    params = load_params()
    mlflow.set_tracking_uri(params["mlflow"]["tracking_uri"])
    name = params["mlflow"]["registered_model_name"]
    client = MlflowClient()

    if args.command == "snapshot":
        result = snapshot(client, name)
    elif args.command == "gate":
        test_path = args.test or resolve(params["data"]["processed_dir"]) / "test.csv"
        result = run_gate(
            client,
            name,
            read_json(args.baseline),
            read_json(args.metrics),
            read_json(args.meta),
            pd.read_csv(test_path),
            GateConfig(tolerance=args.tolerance, min_roc_auc=args.min_roc_auc),
        )
        for check in result.get("checks", []):
            logger.info("Проверка %s: %s", check["name"], "OK" if check["passed"] else "FAIL")
    elif args.command == "promote":
        result = promote(client, name, read_json(args.gate))
        if args.trigger and result["action"] == "promoted":
            client.set_model_version_tag(name, result["champion"], "retrain_trigger", args.trigger)
    elif args.command == "restore":
        result = restore(client, name, read_json(args.baseline))
    else:
        result = rollback(client, name)

    emit(result, args.output)
    if result.get("decision") == "reject":
        logger.error("Quality gate не пройден, модель не продвигается")
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("mlflow").setLevel(logging.WARNING)
    sys.exit(main())
