"""Сценарий нагрузки для Locust: поток одиночных заявок на /predict.

Каждый виртуальный пользователь без пауз отправляет случайного клиента из
test, то есть нагрузка ограничена только скоростью сервиса (closed-loop).
Так проще всего найти предел пропускной способности конфигурации.

Ручной запуск:
  locust -f src/benchmark/locustfile.py --headless -u 32 -r 32 -t 60s \
      --host http://127.0.0.1:8000
Серия прогонов по конфигурациям — src/benchmark/load_test.py.
"""

import json
import random

import pandas as pd
from locust import FastHttpUser, constant, task

from src.config import RAW_FEATURES, load_params, resolve

_test = pd.read_csv(resolve(load_params()["data"]["processed_dir"]) / "test.csv")
# Через JSON, чтобы в теле запроса были обычные int/float, а не типы numpy.
CLIENTS = json.loads(_test[RAW_FEATURES].to_json(orient="records"))


class ScoringClient(FastHttpUser):
    wait_time = constant(0)

    @task
    def predict(self):
        self.client.post("/predict", json=random.choice(CLIENTS))
