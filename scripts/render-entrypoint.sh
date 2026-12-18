#!/bin/sh
set -eu

mkdir -p "$APP_DATA_DIR"

java \
  -Djava.library.path=/opt/dynamodb-local/DynamoDBLocal_lib \
  -jar /opt/dynamodb-local/DynamoDBLocal.jar \
  -sharedDb \
  -host 127.0.0.1 \
  -dbPath "$APP_DATA_DIR" &
dynamodb_pid=$!
dashboard_pid=

stop_services() {
  trap - TERM INT
  if [ -n "$dashboard_pid" ] && kill -0 "$dashboard_pid" 2>/dev/null; then
    kill -TERM "$dashboard_pid"
    wait "$dashboard_pid" || true
  fi
  if kill -0 "$dynamodb_pid" 2>/dev/null; then
    kill -TERM "$dynamodb_pid"
    wait "$dynamodb_pid" || true
  fi
}

trap stop_services TERM INT

python -c 'import socket, time
for _ in range(60):
    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=1):
            break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit("DynamoDB Local did not start listening on port 8000.")'

python py/dashboard.py &
dashboard_pid=$!

while kill -0 "$dashboard_pid" 2>/dev/null; do
  if ! kill -0 "$dynamodb_pid" 2>/dev/null; then
    echo "DynamoDB Local stopped unexpectedly." >&2
    kill -TERM "$dashboard_pid" 2>/dev/null || true
    wait "$dashboard_pid" || true
    exit 1
  fi
  sleep 2
done

wait "$dashboard_pid"
