FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8
# Return large, temporary catalog allocations to Linux between scans. Keep
# the dashboard and scanner from retaining a heap per worker thread.
ENV PYTHONMALLOC=malloc MALLOC_ARENA_MAX=2 MALLOC_TRIM_THRESHOLD_=262144
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY requirements-browser.txt ./
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/arb-browsers
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && \
    pip install --no-cache-dir -r requirements-browser.txt && \
    python -m playwright install --with-deps firefox && \
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin arb-browser
COPY arb ./arb
COPY config.yaml ./config.yaml
COPY tests ./tests
RUN python -m pytest -q
RUN python -c "from arb.sportland_browser import isolated_session; assert isolated_session({'probe':True})['ready']"
RUN setpriv --reuid=arb-browser --regid=arb-browser --clear-groups \
    env HOME=/tmp PICKUP_TEST_BROWSER=1 python -m pytest -p no:cacheprovider -q tests/test_pickup_browser.py
ENV ARB_HOSTED_PICKUP=1
CMD ["python", "-m", "arb.railway_runtime"]
