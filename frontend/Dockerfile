# syntax=docker/dockerfile:1.7
# Образ фронтенда (Streamlit). Контекст сборки — каталог frontend/:
#   docker build -t credit-pd-frontend frontend/
#
# builder ставит зависимости в venv, runtime получает только сам venv —
# без кэша pip, pip и setuptools.
ARG PYTHON_IMAGE=python:3.11-slim

FROM ${PYTHON_IMAGE} AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
COPY requirements.txt .
RUN /opt/venv/bin/pip install -r requirements.txt \
    && /opt/venv/bin/pip uninstall -y -q pip setuptools

FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    STREAMLIT_SERVER_HEADLESS=true \
    STREAMLIT_SERVER_PORT=8501 \
    STREAMLIT_SERVER_ADDRESS=0.0.0.0 \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    API_URL=http://credit-pd-api:8000
RUN useradd --create-home --uid 10001 appuser
# pip, setuptools и wheel базового образа в рантайме не нужны, а trivy
# находит в них уязвимости (wheel, вендоренный в setuptools jaraco.context).
RUN python -m pip uninstall -y -q pip setuptools wheel
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY app.py .
USER 10001
EXPOSE 8501
HEALTHCHECK --interval=15s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health')"
CMD ["streamlit", "run", "app.py"]
