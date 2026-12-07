FROM python:3.15-slim

ARG SOURCE_COMMIT=unknown
LABEL org.opencontainers.image.revision=${SOURCE_COMMIT}

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

COPY app/ ./app/

# Run as an unprivileged user with a fixed UID/GID, so compose and volume
# ownership can rely on it. /data is created owned by that user: a fresh
# named volume inherits the ownership.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /data \
 && chown app:app /data

VOLUME ["/data"]

# ADMIN_PASSWORD intentionally has no default — the app refuses to start
# without one (see Settings.validate in app/config.py). Pass it at runtime via env.
ENV DATABASE_URL=sqlite:////data/notify-proxy.db \
    LOG_LEVEL=INFO \
    ADMIN_USER=admin \
    PYTHONDONTWRITEBYTECODE=1

USER 10001:10001

EXPOSE 8000

# --no-access-log: the access log would record webhook tokens from the URL path.
# --no-proxy-headers: request.client stays the TCP peer; the app itself decides
# whose X-Forwarded-For counts (TRUSTED_PROXIES, app/client_address.py).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
