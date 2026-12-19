"""Веб-интерфейс кредитного специалиста для оценки PD.

Форма с данными клиента отправляется в API (POST /predict). Адрес API и
ключ берутся из окружения: в Kubernetes это имя Service бэкенда и Secret.

Локально:
  API_URL=http://127.0.0.1:8000 streamlit run frontend/app.py
"""

import os

import requests
import streamlit as st

API_URL = os.getenv("API_URL", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.getenv("API_KEY", "")
TIMEOUT = float(os.getenv("API_TIMEOUT", "5"))

MONTHS = ["сентябрь", "август", "июль", "июнь", "май", "апрель"]
PAY_COLUMNS = ["PAY_0", "PAY_2", "PAY_3", "PAY_4", "PAY_5", "PAY_6"]
PAY_STATUS = {
    -2: "-2 · не пользовался",
    -1: "-1 · оплатил полностью",
    0: "0 · минимальный платёж",
    **{k: f"{k} · просрочка {k} мес." for k in range(1, 9)},
}
EDUCATION = {1: "магистратура", 2: "университет", 3: "школа", 4: "другое"}
MARRIAGE = {1: "в браке", 2: "холост / не замужем", 3: "другое"}


def api_headers() -> dict:
    return {"X-API-Key": API_KEY} if API_KEY else {}


def api_health() -> dict | None:
    try:
        response = requests.get(f"{API_URL}/health", timeout=TIMEOUT)
        return response.json() if response.ok else None
    except requests.RequestException:
        return None


def client_form() -> dict | None:
    with st.form("client"):
        st.subheader("Клиент")
        c1, c2, c3 = st.columns(3)
        limit = c1.number_input("Кредитный лимит, NT$", 1_000, 5_000_000, 50_000, step=10_000)
        age = c2.number_input("Возраст", 18, 100, 34)
        sex = c3.radio("Пол", [1, 2], format_func={1: "мужской", 2: "женский"}.get, index=1)
        education = c1.selectbox("Образование", list(EDUCATION), 1, format_func=EDUCATION.get)
        marriage = c2.selectbox("Семейное положение", list(MARRIAGE), format_func=MARRIAGE.get)

        st.subheader("История платежей за полгода")
        status, bills, payments = {}, {}, {}
        for i, month in enumerate(MONTHS):
            m1, m2, m3 = st.columns(3)
            status[PAY_COLUMNS[i]] = m1.selectbox(
                f"Статус, {month}", list(PAY_STATUS), index=2, format_func=PAY_STATUS.get
            )
            bills[f"BILL_AMT{i + 1}"] = m2.number_input(
                f"Счёт, {month}", -1_000_000, 5_000_000, 30_000, step=1_000
            )
            payments[f"PAY_AMT{i + 1}"] = m3.number_input(
                f"Платёж, {month}", 0, 5_000_000, 1_500, step=500
            )
        if not st.form_submit_button("Оценить", type="primary"):
            return None
    return {
        "LIMIT_BAL": limit,
        "SEX": sex,
        "EDUCATION": education,
        "MARRIAGE": marriage,
        "AGE": age,
        **status,
        **bills,
        **payments,
    }


def show_result(result: dict) -> None:
    pd_value = result["default_probability"]
    default = result["default_prediction"] == 1
    c1, c2, c3 = st.columns(3)
    c1.metric("Вероятность дефолта", f"{pd_value:.1%}")
    c2.metric("Порог модели", f"{result['threshold']:.1%}")
    c3.metric("Решение", "высокий риск" if default else "одобрить")
    st.progress(min(pd_value, 1.0))
    st.caption(f"Ответила модель: {result['model_version']}")


def main() -> None:
    st.set_page_config(page_title="Оценка PD", layout="wide")
    st.title("Оценка вероятности дефолта по кредитной карте")

    health = api_health()
    with st.sidebar:
        st.markdown(f"**API:** `{API_URL}`")
        if health and health.get("model_loaded"):
            st.success(f"Модель: {health['model_version']}")
        else:
            st.error("API недоступен или модель не загружена")

    payload = client_form()
    if payload is None:
        return
    try:
        response = requests.post(
            f"{API_URL}/predict", json=payload, headers=api_headers(), timeout=TIMEOUT
        )
    except requests.RequestException as err:
        st.error(f"Не удалось обратиться к API: {err}")
        return
    if response.status_code == 422:
        st.error("API отклонил данные: проверьте поля формы.")
        st.json(response.json())
    elif not response.ok:
        st.error(f"API вернул {response.status_code}: {response.text[:300]}")
    else:
        show_result(response.json())


if __name__ == "__main__":
    main()
