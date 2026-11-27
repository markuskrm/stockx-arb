FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY arb ./arb
COPY config.yaml ./config.yaml
COPY tests ./tests
RUN python -m pytest -q
CMD ["python", "-m", "arb.railway_runtime"]
