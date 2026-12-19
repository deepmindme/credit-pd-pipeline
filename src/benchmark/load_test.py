"""Нагрузочное тестирование API на разных «инстансах».

Тип инстанса эмулируется лимитами Docker: контейнер получает --cpus N и
--memory, внутри запускается N воркеров uvicorn (по одному на vCPU, у каждого
один поток ONNX Runtime). Так же ведут себя requests/limits в Kubernetes,
поэтому результаты напрямую переносятся на выбор ресурсов пода.

Для каждой пары (модель, число vCPU) контейнер поднимается заново, после
прогрева Locust в течение --duration секунд шлёт заявки на /predict.
Locust работает на хосте вне контейнера и в лимиты не входит.

Результат: reports/benchmark/load_test.csv.

Запуск (нужен собранный образ, см. scripts/docker_build_run.sh):
  python -m src.benchmark.load_test --image 'credit-pd-api:{backend}'
"""

import argparse
import itertools
import logging
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import pandas as pd

from src.config import resolve

logger = logging.getLogger(__name__)

CONTAINER = "credit-pd-load-test"
PORT = 8010


def start_api(image: str, backend: str, cpus: int, memory: str) -> None:
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
    subprocess.run(
        [
            "docker", "run", "-d", "--name", CONTAINER,
            "--cpus", str(cpus), "--memory", memory,
            "-p", f"{PORT}:8000",
            "-e", f"MODEL_BACKEND={backend}",
            # Метрики Prometheus в бенчмарке не нужны, а при нескольких
            # воркерах они спорили бы за один порт.
            "-e", "METRICS_PORT=",
            image.format(backend=backend),
            # 0.0.0.0 — адрес внутри контейнера, иначе не работает проброс порта.
            "uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000",  # nosec B104
            "--workers", str(cpus), "--no-access-log",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    for _ in range(60):
        try:
            # Адрес фиксированный (http://127.0.0.1), схемы file:// тут быть не может.
            url = f"http://127.0.0.1:{PORT}/health"
            with urllib.request.urlopen(url, timeout=1) as r:  # nosec B310
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(1)
    logs = subprocess.run(["docker", "logs", CONTAINER], capture_output=True, text=True)
    raise RuntimeError(f"API не поднялся:\n{logs.stdout}{logs.stderr}")


def run_locust(users: int, duration: int, warmup: int) -> dict:
    locustfile = resolve("src/benchmark/locustfile.py")
    base = [
        "locust", "-f", str(locustfile), "--headless", "--only-summary",
        "--host", f"http://127.0.0.1:{PORT}", "-u", str(users), "-r", str(users),
        "--processes", "4",
    ]  # fmt: skip
    # Прогрев отдельным коротким прогоном: в замер не попадает первый запуск
    # воркеров и установка соединений.
    subprocess.run([*base, "-t", f"{warmup}s"], check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as tmp:
        prefix = Path(tmp) / "run"
        subprocess.run(
            [*base, "-t", f"{duration}s", "--csv", str(prefix)], check=True, capture_output=True
        )
        stats = pd.read_csv(f"{prefix}_stats.csv")
    total = stats[stats["Name"] == "Aggregated"].iloc[0]
    return {
        "requests": int(total["Request Count"]),
        "failures": int(total["Failure Count"]),
        "rps": float(total["Requests/s"]),
        "p50_ms": float(total["50%"]),
        "p95_ms": float(total["95%"]),
        "p99_ms": float(total["99%"]),
        "max_ms": float(total["Max Response Time"]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--image",
        default="credit-pd-api:{backend}",
        help="образ; {backend} заменяется на sklearn или onnx (scripts/docker_build_run.sh)",
    )
    parser.add_argument("--backends", nargs="+", default=["sklearn", "onnx"])
    parser.add_argument("--cpus", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--users", type=int, default=32)
    parser.add_argument("--duration", type=int, default=40)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--memory", default="1g")
    parser.add_argument("--tag", default="docker_m4pro")
    args = parser.parse_args()

    rows = []
    try:
        for backend, cpus in itertools.product(args.backends, args.cpus):
            start_api(args.image, backend, cpus, args.memory)
            result = run_locust(args.users, args.duration, args.warmup)
            rows.append(
                {"tag": args.tag, "backend": backend, "cpus": cpus, "workers": cpus,
                 "users": args.users, "duration_s": args.duration, **result}
            )  # fmt: skip
            logger.info(
                "%-7s %d vCPU: %7.0f RPS, p50 %5.1f мс, p95 %5.1f мс, p99 %5.1f мс, ошибок %d",
                backend, cpus, result["rps"], result["p50_ms"], result["p95_ms"],
                result["p99_ms"], result["failures"],
            )  # fmt: skip
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)

    out = resolve("reports/benchmark/load_test.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).round(2).to_csv(out, index=False)
    logger.info("Сохранено: %s", out)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
