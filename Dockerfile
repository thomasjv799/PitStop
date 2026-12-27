# One image, three commands. The default starts the bots, as it always has;
# the other two are set by whatever runs the container:
#   web    uvicorn web.app:app --host 0.0.0.0 --port 8000 --proxy-headers
#   sweep  python -m cron.reminder_sweep
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

WORKDIR /app

# requirements.txt also lists the test tools, which have no business in here.
COPY requirements.txt .
RUN grep -vE '^(pytest|pytest-mock|requests-mock)$' requirements.txt > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

# Named one by one rather than `COPY . .`, so a stray file in the checkout (a
# database dump, another .env) cannot end up in a published image. A new
# top-level package has to be added here; CI imports every entrypoint to check.
COPY ai ./ai
COPY bot ./bot
COPY cron ./cron
COPY db ./db
COPY scripts ./scripts
COPY utils ./utils
COPY web ./web
COPY main.py .

# The code stays owned by root, so the running process cannot rewrite it. The
# id is a number because Kubernetes and friends cannot verify a name.
RUN useradd --system --uid 10001 --user-group --no-create-home pitstop
USER 10001:10001

EXPOSE 8000

# Only the web process listens. For the other two the check does nothing.
HEALTHCHECK --interval=30s --timeout=6s --start-period=30s --retries=3 \
    CMD ["python", "-m", "scripts.healthcheck"]

CMD ["python", "main.py"]
