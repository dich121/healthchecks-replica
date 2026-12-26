FROM python:3.12-slim AS wheels
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential default-libmysqlclient-dev pkg-config
COPY requirements.txt .
RUN pip wheel --wheel-dir /wheels -r requirements.txt gunicorn==23.0.0

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends libmariadb3 tzdata \
    && rm -rf /var/lib/apt/lists/* && useradd --create-home monitor
WORKDIR /app
COPY --from=wheels /wheels /wheels
RUN pip install --no-index /wheels/*.whl && rm -rf /wheels
COPY manage.py .
COPY monitor monitor
COPY checks checks
RUN HC_SECRET_KEY=collectstatic-only python manage.py collectstatic --noinput
USER monitor
ENV HC_DEBUG=0
EXPOSE 8000
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "monitor.wsgi:application"]
