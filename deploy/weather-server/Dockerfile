FROM python:3.12-slim-bookworm AS wind-builder
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev
WORKDIR /build
COPY forecast_fetch/wind_kernels.c forecast_fetch/
COPY deploy/weather-server/build_wind_kernels.sh .
RUN sh build_wind_kernels.sh

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        openssh-client \
        rsync \
        util-linux \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir -r /app/requirements.txt \
    && python -m eccodes selfcheck

COPY . /app
RUN chmod 0755 /app/deploy/weather-server/run_forecast.sh

CMD ["python", "scripts/poll_coding_server_pipeline.py", "--probe-only-json"]

COPY --from=wind-builder /build/forecast_fetch/_wind_kernels.so /app/forecast_fetch/
RUN python -c "from forecast_fetch.wind_kernels import LIB; assert LIB is not None"
