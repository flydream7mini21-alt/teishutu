FROM golang:1.23-bookworm AS go-builder

WORKDIR /src
COPY go.mod .
COPY go ./go
WORKDIR /src/go
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/loadtest .

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=production \
    HOST=0.0.0.0 \
    APP_DATA_DIR=/var/data \
    DYNAMODB_ENDPOINT_URL=http://127.0.0.1:8000 \
    GO_LOADTEST_BINARY=/opt/dynamodb-lab/bin/loadtest

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl openjdk-17-jre-headless unzip \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /opt/dynamodb-local /opt/dynamodb-lab/bin /var/data \
    && curl --fail --location --silent --show-error \
        https://d1ni2b6xgvw0s0.cloudfront.net/v2.x/dynamodb_local_latest.zip \
        --output /tmp/dynamodb-local.zip \
    && unzip -q /tmp/dynamodb-local.zip -d /opt/dynamodb-local \
    && rm /tmp/dynamodb-local.zip

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
COPY --from=go-builder /out/loadtest /opt/dynamodb-lab/bin/loadtest

EXPOSE 10000
CMD ["sh", "scripts/render-entrypoint.sh"]
