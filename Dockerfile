FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8
# Return large, temporary catalog allocations to Linux between scans. Keep
# the dashboard and scanner from retaining a heap per worker thread.
ENV PYTHONMALLOC=malloc MALLOC_ARENA_MAX=2 MALLOC_TRIM_THRESHOLD_=262144
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY arb ./arb
COPY config.yaml ./config.yaml
COPY tests ./tests
RUN python -m pytest -q
CMD ["python", "-m", "arb.railway_runtime"]
