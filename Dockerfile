# Strata inference dashboard — lightweight container.
# Multi-stage so psutil compiles (if no musl wheel exists) without leaving
# build tools in the final image. Final image ~75 MB.
FROM python:3.12-alpine AS build
RUN apk add --no-cache gcc musl-dev linux-headers \
 && pip install --no-cache-dir --prefix=/install psutil

FROM python:3.12-alpine
LABEL org.opencontainers.image.title="strata-dashboard" \
      org.opencontainers.image.description="Live monitoring dashboard for the Strata inference engine"

# psutil (installed in the build stage, copied in — no compiler in final image)
COPY --from=build /install /usr/local

WORKDIR /app
COPY collector/collector.py collector/
COPY server/server.py server/
COPY dashboard/ dashboard/
COPY run.py run.py

RUN adduser -D -u 10001 strata \
 && mkdir -p /data \
 && chown -R strata:strata /data /app
USER strata

VOLUME /data
EXPOSE 8090

ENV PYTHONUNBUFFERED=1 \
    DB_PATH=/data/collector.db \
    PORT=8090 \
    BIND_HOST=0.0.0.0 \
    ENGINE_URL=http://127.0.0.1:8080 \
    POLL_INTERVAL=2

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD wget -qO /dev/null http://127.0.0.1:8090/ || exit 1

CMD ["python3", "/app/run.py"]