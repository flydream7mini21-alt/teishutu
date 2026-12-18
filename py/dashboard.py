import copy
import base64
import binascii
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import uuid
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse, urlsplit

import boto3
from boto3.dynamodb.types import TypeSerializer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from migrate import (
    DEFAULT_REPORT,
    DEFAULT_SOURCE,
    DEFAULT_TABLE,
    read_source,
    run_migration,
    seed_source,
)
from reservation_migrate import (
    DEFAULT_REPORT as DEFAULT_RESERVATION_REPORT,
    DEFAULT_SOURCE as DEFAULT_RESERVATION_SOURCE,
    read_source as read_reservation_source,
    run_migration as run_reservation_migration,
    seed_source as seed_reservation_source,
)
from reservations import (
    END_TIMES,
    RESOURCES,
    RESOURCE_TYPES,
    START_TIMES,
    TABLE_NAME as RESERVATIONS_TABLE,
    ReservationConflict,
    available_start_times,
    ensure_reservations_table,
    delete_reservation,
    list_all_reservations,
    list_reservations,
    put_reservation,
    reservation_item,
    ReservationNotFound,
    update_reservation,
    validate_reservation_payload,
    validate_schedule_date,
)


ROOT = Path(__file__).resolve().parent.parent
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.html": ("index.html", "text/html; charset=utf-8"),
    "/connections.html": ("connections.html", "text/html; charset=utf-8"),
    "/reservations.html": ("reservations.html", "text/html; charset=utf-8"),
    "/migration.html": ("migration.html", "text/html; charset=utf-8"),
    "/experiments.html": ("experiments.html", "text/html; charset=utf-8"),
    "/static/dashboard.css": ("static/dashboard.css", "text/css; charset=utf-8"),
    "/static/experiment-navigation.js": (
        "static/experiment-navigation.js",
        "text/javascript; charset=utf-8",
    ),
    "/static/dashboard.js": ("static/dashboard.js", "text/javascript; charset=utf-8"),
}
HOST = os.environ.get("HOST", "127.0.0.1")
INTERNAL_HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "8765"))
DYNAMODB_ENDPOINT_URL = os.environ.get(
    "DYNAMODB_ENDPOINT_URL", "http://127.0.0.1:8000"
)
APP_DATA_DIR = Path(os.environ.get("APP_DATA_DIR", ROOT / "data"))
GO_LOADTEST_BINARY = os.environ.get("GO_LOADTEST_BINARY")
PRODUCTS_TABLE = "Products"
MAX_PRODUCT_NAME_LENGTH = 120
MAX_PRICE_YEN = 1_000_000_000
MAX_LOAD_TARGET_RPS = 10_000
MAX_LOAD_CONCURRENCY = 512
LOAD_TEST_PAGE_SIZE = 10
MAX_RESERVATION_RACE_ATTEMPTS = 500
RESERVATION_MIGRATION_STEPS = [
    {"id": "read_source", "title": "1. 旧予約台帳を読み込む", "description": "SQLiteから予約データを読み込みます。"},
    {"id": "validate", "title": "2. 予約データを確認", "description": "必須項目・時間・重複する予約枠を確認します。"},
    {"id": "connect", "title": "3. DynamoDB Localへ接続", "description": "PC内の予約テーブルへ接続します。"},
    {"id": "write", "title": "4. 予約データを登録", "description": "空いている予約枠だけを登録します。"},
    {"id": "verify", "title": "5. 登録結果を照合", "description": "移行元と移行先の内容を比べます。"},
    {"id": "report", "title": "6. 結果を保存", "description": "移行・除外・競合の結果をJSONレポートに保存します。"},
]
DATA_DIR = APP_DATA_DIR
LOAD_TEST_HISTORY_JSON = DATA_DIR / "load-test-results.json"
LOAD_TEST_REPORT = DATA_DIR / "load-test-results.md"
LOAD_TEST_DETAILS_DIR = DATA_DIR / "load-test-details"
EXPERIMENTS_JSON = DATA_DIR / "experiments.json"
DYNAMODB_LOCAL_FILE = DATA_DIR / "shared-local-instance.db"
STEPS = [
    {"id": "seed", "title": "1. 移行元データを準備", "description": "学習用SQLiteデータを作成します。既存データは上書きしません。"},
    {"id": "read_source", "title": "2. データを読み込む", "description": "SQLiteから顧客データを読み込みます。"},
    {"id": "validate", "title": "3. データを確認・整形", "description": "必須項目や形式、重複をチェックします。"},
    {"id": "connect", "title": "4. DynamoDB Localへ接続", "description": "PC内の学習用データベースへ接続します。"},
    {"id": "write", "title": "5. データを登録", "description": "問題のないデータだけを登録します。"},
    {"id": "verify", "title": "6. 登録結果を照合", "description": "移行元と移行先の件数・内容を比べます。"},
    {"id": "report", "title": "7. 結果を保存", "description": "成功・除外理由などをJSONレポートに保存します。"},
]

_lock = threading.Lock()
_state: dict[str, Any] = {
    "running": False,
    "action": None,
    "status": "idle",
    "current_step": None,
    "steps": [{**step, "status": "pending"} for step in STEPS],
    "logs": [],
    "summary": None,
    "load_test": None,
    "error": None,
}
_dynamodb_client = boto3.client(
    "dynamodb",
    endpoint_url=DYNAMODB_ENDPOINT_URL,
    region_name="us-east-1",
    aws_access_key_id="local",
    aws_secret_access_key="local",
    config=Config(
        connect_timeout=0.25,
        read_timeout=0.25,
        retries={"max_attempts": 0},
    ),
)
_products_client = boto3.client(
    "dynamodb",
    endpoint_url=DYNAMODB_ENDPOINT_URL,
    region_name="us-east-1",
    aws_access_key_id="local",
    aws_secret_access_key="local",
    config=Config(
        connect_timeout=2,
        read_timeout=10,
        retries={"max_attempts": 0},
        max_pool_connections=MAX_LOAD_CONCURRENCY,
    ),
)
_products_lock = threading.Lock()
_products_table_ready = False
_type_serializer = TypeSerializer()
_recent_products_lock = threading.Lock()
_recent_products: list[dict[str, Any]] = []
_history_lock = threading.Lock()
_experiments_lock = threading.Lock()
_reservations_lock = threading.Lock()
_reservations_table_ready = False
_reservations_resource = boto3.resource(
    "dynamodb",
    endpoint_url=DYNAMODB_ENDPOINT_URL,
    region_name="us-east-1",
    aws_access_key_id="local",
    aws_secret_access_key="local",
)


def _initial_steps(action: str) -> list[dict[str, str]]:
    if action == "seed":
        visible = STEPS[:1]
    elif action == "dry-run":
        visible = STEPS[1:3] + STEPS[-1:]
    elif action == "load-test":
        visible = [
            {
                "id": "load_test",
                "title": "Goで同時リクエストを実行",
                "description": "指定した同時実行数で商品登録APIへリクエストします。",
            }
        ]
    elif action.startswith("reservation-") and action != "reservation-race":
        visible = (
            [
                {
                    "id": "seed",
                    "title": "予約サンプル台帳を準備",
                    "description": "検証用のSQLite予約台帳を作成します。既存台帳は上書きしません。",
                }
            ]
            if action == "reservation-seed"
            else RESERVATION_MIGRATION_STEPS[:2] + RESERVATION_MIGRATION_STEPS[-1:]
            if action == "reservation-dry-run"
            else RESERVATION_MIGRATION_STEPS
        )
    elif action == "reservation-race":
        visible = [
            {
                "id": "reservation_race",
                "title": "Goで同じ予約枠へ同時アクセス",
                "description": "DynamoDBの条件付き書き込みで予約成功が1件だけになるか測定します。",
            }
        ]
    else:
        visible = STEPS
    return [{**step, "status": "pending"} for step in visible]


def _validate_product_payload(payload: Any) -> tuple[str, int]:
    if not isinstance(payload, dict) or set(payload) != {"product_name", "price_yen"}:
        raise ValueError("商品名と価格（円）だけを入力してください。")
    name = payload["product_name"]
    price = payload["price_yen"]
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name.strip()) > MAX_PRODUCT_NAME_LENGTH
    ):
        raise ValueError(f"商品名は1〜{MAX_PRODUCT_NAME_LENGTH}文字で入力してください。")
    if type(price) is not int or price < 0 or price > MAX_PRICE_YEN:
        raise ValueError(f"価格は0〜{MAX_PRICE_YEN:,}円の整数で入力してください。")
    return name.strip(), price


def _go_available() -> bool:
    if GO_LOADTEST_BINARY:
        return Path(GO_LOADTEST_BINARY).is_file()
    return shutil.which("go") is not None


def _validate_load_config(payload: Any) -> dict[str, Any]:
    required_fields = {
        "product_name",
        "price_yen",
        "target_rps",
        "concurrency",
    }
    if (
        not isinstance(payload, dict)
        or not required_fields.issubset(payload)
        or set(payload) - required_fields - {"experiment_id"}
    ):
        raise ValueError("商品名・価格・目標RPS・同時実行数を入力してください。")
    name, price = _validate_product_payload(
        {"product_name": payload["product_name"], "price_yen": payload["price_yen"]}
    )
    target_rps = payload["target_rps"]
    concurrency = payload["concurrency"]
    if type(target_rps) is not int or not 1 <= target_rps <= MAX_LOAD_TARGET_RPS:
        raise ValueError(f"目標RPSは1〜{MAX_LOAD_TARGET_RPS:,}で指定してください。")
    if (
        type(concurrency) is not int
        or not 1 <= concurrency <= MAX_LOAD_CONCURRENCY
    ):
        raise ValueError(
            f"同時実行数は1〜{MAX_LOAD_CONCURRENCY}で指定してください。"
        )
    if not _go_available():
        raise ValueError("Goが見つかりません。Goをインストールしてから再実行してください。")
    config = {
        "product_name": name,
        "price_yen": price,
        "target_rps": target_rps,
        "concurrency": concurrency,
    }
    if "experiment_id" in payload:
        config["experiment_id"] = payload["experiment_id"]
    return config


def _validate_reservation_race_config(payload: Any) -> dict[str, Any]:
    fields = {
        "resource_id",
        "date",
        "start_time",
        "end_time",
        "attempts",
        "concurrency",
    }
    if (
        not isinstance(payload, dict)
        or not fields.issubset(payload)
        or set(payload) - fields - {"experiment_id"}
    ):
        raise ValueError("予約設備・日付・時間・アクセス数を入力してください。")
    slot = validate_reservation_payload(
        {
            "resource_id": payload["resource_id"],
            "date": payload["date"],
            "start_time": payload["start_time"],
            "end_time": payload["end_time"],
            "user_name": "Go同時予約テスト",
        }
    )
    attempts = payload["attempts"]
    concurrency = payload["concurrency"]
    if type(attempts) is not int or not 2 <= attempts <= MAX_RESERVATION_RACE_ATTEMPTS:
        raise ValueError(f"同時アクセス数は2〜{MAX_RESERVATION_RACE_ATTEMPTS}で指定してください。")
    if type(concurrency) is not int or not 1 <= concurrency <= min(attempts, MAX_LOAD_CONCURRENCY):
        raise ValueError("同時実行数は1〜アクセス数の範囲で指定してください。")
    if not _go_available():
        raise ValueError("Goが見つかりません。Goをインストールしてから再実行してください。")
    slot["attempts"] = attempts
    slot["concurrency"] = concurrency
    if "experiment_id" in payload:
        slot["experiment_id"] = payload["experiment_id"]
    return slot


def _validate_experiment_payload(payload: Any) -> dict[str, str]:
    fields = {
        "title": ("タイトル", 120),
        "problem": ("解決したい課題", 1000),
        "hypothesis": ("仮説", 1000),
        "conditions": ("検証条件", 1000),
        "expected_result": ("期待する結果", 1000),
    }
    if not isinstance(payload, dict) or set(payload) != {*fields, "activity"}:
        raise ValueError("検証ノートの入力項目を確認してください。")
    values: dict[str, str] = {}
    for field, (label, max_length) in fields.items():
        value = payload[field]
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_length:
            raise ValueError(f"{label}は1〜{max_length}文字で入力してください。")
        values[field] = value.strip()
    activity = payload["activity"]
    if activity not in ("load-test", "migration", "reservation"):
        raise ValueError("検証対象を選択してください。")
    values["activity"] = activity
    return values


def _validate_reflection_payload(payload: Any) -> tuple[str, str]:
    if not isinstance(payload, dict) or set(payload) != {"observation", "next_action"}:
        raise ValueError("振り返りと次の一手を入力してください。")
    observation = payload["observation"]
    next_action = payload["next_action"]
    if not isinstance(observation, str) or not observation.strip() or len(observation.strip()) > 2000:
        raise ValueError("振り返りは1〜2,000文字で入力してください。")
    if not isinstance(next_action, str) or not next_action.strip() or len(next_action.strip()) > 1000:
        raise ValueError("次の一手は1〜1,000文字で入力してください。")
    return observation.strip(), next_action.strip()


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _storage_sizes() -> dict[str, int]:
    sizes = {
        "history_markdown_bytes": _file_size(LOAD_TEST_REPORT),
        "history_index_bytes": _file_size(LOAD_TEST_HISTORY_JSON),
        "detail_reports_bytes": _detail_report_storage_bytes(),
        "database_bytes": _database_storage_bytes(),
    }
    sizes["total_bytes"] = sum(sizes.values())
    return sizes


def _database_storage_bytes() -> int:
    try:
        database_files = DYNAMODB_LOCAL_FILE.parent.glob(
            f"{DYNAMODB_LOCAL_FILE.name}*"
        )
        return sum(
            path.stat().st_size for path in database_files if path.is_file()
        )
    except FileNotFoundError:
        return 0


def _detail_report_storage_bytes() -> int:
    try:
        return sum(
            path.stat().st_size
            for path in LOAD_TEST_DETAILS_DIR.glob("*.md")
            if path.is_file()
        )
    except FileNotFoundError:
        return 0


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary_path.open("w", encoding="utf-8", newline="\n") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _read_experiments() -> list[dict[str, Any]]:
    try:
        raw_experiments = EXPERIMENTS_JSON.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    try:
        experiments = json.loads(raw_experiments)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"検証ノートを読み取れません: {error}") from error
    required_fields = {
        "id",
        "created_at",
        "updated_at",
        "title",
        "problem",
        "activity",
        "hypothesis",
        "conditions",
        "expected_result",
        "runs",
        "observation",
        "next_action",
        "status",
    }
    if not isinstance(experiments, list) or any(
        not isinstance(experiment, dict)
        or not required_fields.issubset(experiment)
        or not isinstance(experiment["runs"], list)
        or experiment["activity"] not in ("load-test", "migration", "reservation")
        or experiment["status"] not in ("planned", "reviewed")
        for experiment in experiments
    ):
        raise RuntimeError("検証ノートの形式が正しくありません。")
    for experiment in experiments:
        experiment.setdefault("events", [])
        if not isinstance(experiment["events"], list):
            raise RuntimeError("検証ノートの実行タイムライン形式が正しくありません。")
    return experiments


def _list_experiments() -> list[dict[str, Any]]:
    with _experiments_lock:
        return copy.deepcopy(_read_experiments())


def _markdown_escape(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"([\\`*_{}\[\]()#+\-.!|~])", lambda match: "\\" + match.group(1), text)
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>\n")


def _experiment_markdown(experiment: dict[str, Any]) -> str:
    title = _markdown_escape(experiment.get("title") or "タイトル未入力")
    activity_labels = {
        "load-test": "商品登録APIの負荷テスト",
        "migration": "顧客データ移行",
        "reservation": "予約・Go予約競合・予約台帳移行",
    }
    activity = activity_labels.get(experiment.get("activity"), "未設定")
    status = "振り返り済み" if experiment.get("status") == "reviewed" else "計画中"
    lines = [
        f"# 検証ノート: {title}",
        "",
        f"- ID: `{experiment.get('id', '')}`",
        f"- 対象: {_markdown_escape(activity)}",
        f"- 状態: {status}",
        f"- 作成日時: {_markdown_escape(experiment.get('created_at') or '未記録')}",
        "",
        "## 検証内容",
        "",
        "### 解決したい課題",
        "",
        _markdown_escape(experiment.get("problem") or "未入力"),
        "",
        "### 仮説",
        "",
        _markdown_escape(experiment.get("hypothesis") or "未入力"),
        "",
        "### 検証条件",
        "",
        _markdown_escape(experiment.get("conditions") or "未入力"),
        "",
        "### 期待する結果・判断基準",
        "",
        _markdown_escape(experiment.get("expected_result") or "未入力"),
        "",
        "## 関連する実行結果",
        "",
    ]
    runs = experiment.get("runs")
    if not isinstance(runs, list) or not runs:
        lines.extend(["実行結果はまだありません。", ""])
    else:
        for index, run in enumerate(runs, start=1):
            run_json = json.dumps(run, ensure_ascii=False, indent=2, default=str)
            fence = "`" * max(
                3,
                max((len(match.group(0)) for match in re.finditer(r"`+", run_json)), default=0) + 1,
            )
            lines.extend(
                [
                    f"### 実行 {index}",
                    "",
                    f"{fence}json",
                    run_json,
                    fence,
                    "",
                ]
            )
    events = experiment.get("events")
    lines.extend(["## 実行タイムライン", ""])
    if not isinstance(events, list) or not events:
        lines.extend(["実行記録はありません。", ""])
    else:
        for event in events:
            if not isinstance(event, dict):
                continue
            timestamp = _markdown_escape(event.get("recorded_at") or "日時未記録")
            event_title = _markdown_escape(event.get("title") or "記録")
            detail = _markdown_escape(event.get("detail") or "詳細なし")
            lines.append(f"- **{event_title}** ({timestamp}): {detail}")
            counts = event.get("counts")
            if counts:
                lines.append(
                    "  - 件数: "
                    + _markdown_escape(json.dumps(counts, ensure_ascii=False, default=str))
                )
        lines.append("")
    lines.extend(
        [
            "## 振り返り",
            "",
            _markdown_escape(experiment.get("observation") or "未入力"),
            "",
            "## 次の一手",
            "",
            _markdown_escape(experiment.get("next_action") or "未入力"),
            "",
        ]
    )
    return "\n".join(lines)


def _experiment_report_filename(experiment: dict[str, Any]) -> str:
    safe_title = re.sub(
        r"[^A-Za-z0-9._-]+", "-", str(experiment.get("title") or "")
    ).strip(".-_")[:48]
    safe_title = safe_title or "note"
    try:
        experiment_id = str(uuid.UUID(str(experiment.get("id", ""))))
    except ValueError:
        experiment_id = "unknown"
    return f"experiment-{safe_title}-{experiment_id}.md"


def _create_experiment(payload: Any) -> dict[str, Any]:
    values = _validate_experiment_payload(payload)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )
    experiment = {
        "id": str(uuid.uuid4()),
        "created_at": now,
        "updated_at": now,
        **values,
        "runs": [],
        "events": [],
        "observation": "",
        "next_action": "",
        "status": "planned",
    }
    with _experiments_lock:
        experiments = _read_experiments()
        experiments.insert(0, experiment)
        _atomic_write_text(
            EXPERIMENTS_JSON,
            json.dumps(experiments, ensure_ascii=False, indent=2) + "\n",
        )
    return copy.deepcopy(experiment)


def _validate_experiment_for_action(
    experiment_id: Any, action: str
) -> str | None:
    if experiment_id is None or experiment_id == "":
        return None
    if not isinstance(experiment_id, str):
        raise ValueError("検証ノートのIDが正しくありません。")
    try:
        canonical_id = str(uuid.UUID(experiment_id))
    except ValueError as error:
        raise ValueError("検証ノートのIDが正しくありません。") from error

    if action in ("load-test",):
        activity = "load-test"
    elif action in (
        "reservation-booking",
        "reservation-race",
        "reservation-seed",
        "reservation-dry-run",
        "reservation-migrate",
    ):
        activity = "reservation"
    else:
        activity = "migration"
    with _experiments_lock:
        experiment = next(
            (
                item
                for item in _read_experiments()
                if item["id"] == canonical_id
            ),
            None,
        )
    if experiment is None:
        raise ValueError("選択した検証ノートが見つかりません。")
    if experiment["status"] != "planned":
        raise ValueError("振り返り済みの検証ノートには実行結果を追加できません。")
    if experiment["activity"] != activity:
        raise ValueError("検証ノートの対象と実行する機能が一致しません。")
    return canonical_id


def _record_experiment_run(
    experiment_id: str | None, action: str, result: dict[str, Any]
) -> None:
    if experiment_id is None:
        return
    run = {
        "action": action,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        ),
        **result,
    }
    with _experiments_lock:
        experiments = _read_experiments()
        experiment = next(
            (item for item in experiments if item["id"] == experiment_id),
            None,
        )
        if experiment is None:
            raise RuntimeError("実行結果を記録する検証ノートが見つかりません。")
        experiment["runs"].append(run)
        experiment["updated_at"] = run["recorded_at"]
        _atomic_write_text(
            EXPERIMENTS_JSON,
            json.dumps(experiments, ensure_ascii=False, indent=2) + "\n",
        )


def _record_experiment_activity(
    experiment_id: str | None,
    action: str,
    title: str,
    detail: str,
    counts: dict[str, int] | None = None,
) -> None:
    if experiment_id is None:
        return
    event = {
        "action": action,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        ),
        "title": title,
        "detail": detail,
    }
    if counts:
        event["counts"] = counts
    with _experiments_lock:
        experiments = _read_experiments()
        experiment = next(
            (item for item in experiments if item["id"] == experiment_id),
            None,
        )
        if experiment is None:
            raise RuntimeError("実行状況を記録する検証ノートが見つかりません。")
        experiment["events"].append(event)
        experiment["events"] = experiment["events"][-500:]
        experiment["updated_at"] = event["recorded_at"]
        _atomic_write_text(
            EXPERIMENTS_JSON,
            json.dumps(experiments, ensure_ascii=False, indent=2) + "\n",
        )


def _record_reservation_note(
    experiment_id: str | None,
    status: str,
    title: str,
    detail: str,
    payload: dict[str, Any],
    reservation: dict[str, Any] | None = None,
) -> str | None:
    if experiment_id is None:
        return None
    try:
        _record_experiment_activity(
            experiment_id, "reservation-booking", title, detail
        )
        _record_experiment_run(
            experiment_id,
            "reservation-booking",
            {
                "status": status,
                "resource_id": payload.get("resource_id"),
                "date": payload.get("date"),
                "start_time": payload.get("start_time"),
                "end_time": payload.get("end_time"),
                "reservation_id": reservation.get("reservation_id")
                if reservation
                else None,
                "error": detail if status == "conflict" else None,
            },
        )
    except (OSError, RuntimeError) as error:
        return f"予約結果は保存されましたが、検証ノートへの記録に失敗しました: {error}"
    return None


def _update_experiment_reflection(
    experiment_id: str, payload: Any
) -> dict[str, Any]:
    observation, next_action = _validate_reflection_payload(payload)
    with _experiments_lock:
        experiments = _read_experiments()
        experiment = next(
            (item for item in experiments if item["id"] == experiment_id),
            None,
        )
        if experiment is None:
            raise KeyError("検証ノートが見つかりません。")
        experiment["observation"] = observation
        experiment["next_action"] = next_action
        experiment["status"] = "reviewed" if experiment["runs"] else "planned"
        experiment["updated_at"] = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")
        _atomic_write_text(
            EXPERIMENTS_JSON,
            json.dumps(experiments, ensure_ascii=False, indent=2) + "\n",
        )
    return copy.deepcopy(experiment)


def _read_load_test_history() -> list[dict[str, Any]]:
    try:
        raw_history = LOAD_TEST_HISTORY_JSON.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    try:
        history = json.loads(raw_history)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"負荷テスト履歴を読み取れません: {error}") from error
    if not isinstance(history, list) or any(
        not isinstance(record, dict) for record in history
    ):
        raise RuntimeError("負荷テスト履歴の形式が正しくありません。")
    required_fields = {
        "id",
        "recorded_at",
        "product_name",
        "target_rps",
        "concurrency",
        "total",
        "completed",
        "succeeded",
        "failed",
        "elapsed_seconds",
        "successful_requests_per_second",
        "average_latency_ms",
        "p95_latency_ms",
        "target_reached",
        "database_size_before_bytes",
        "database_size_after_bytes",
        "database_size_delta_bytes",
    }
    if any(not required_fields.issubset(record) for record in history):
        raise RuntimeError("負荷テスト履歴に必要な項目がありません。")
    return history


def _markdown_history(history: list[dict[str, Any]]) -> str:
    lines = [
        "# 負荷テスト結果履歴",
        "",
        "新しい結果が先頭です。実測RPSは、このPCのAPIからDynamoDB Localへの登録完了数を基に算出しています。",
        "",
    ]
    for record in history:
        product_name = (
            str(record["product_name"])
            .replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("`", "\\`")
            .replace("\r", " ")
            .replace("\n", " ")
        )
        detail_report_id = record.get("detail_report_id")
        lines.extend(
            [
                f"## {record['recorded_at']} — {record['id']}",
                "",
                f"- 判定: {'目標達成' if record['target_reached'] else '目標未達'}",
                f"- 商品: {product_name}",
                f"- 目標: {record['target_rps']:,} 件/秒（1秒分、{record['total']:,}件）",
                f"- 同時実行数: {record['concurrency']}",
                f"- 実測: {record['successful_requests_per_second']:,.1f} 成功件/秒",
                f"- 完了 / 成功 / 失敗: {record['completed']:,} / {record['succeeded']:,} / {record['failed']:,}",
                f"- 経過時間: {record['elapsed_seconds']:.3f} 秒",
                f"- 平均 / P95応答時間: {record['average_latency_ms']:.2f} / {record['p95_latency_ms']:.2f} ms",
                f"- DynamoDB Local容量（前→後）: {record['database_size_before_bytes']:,} → {record['database_size_after_bytes']:,} bytes",
                f"- DynamoDB Local容量増減: {record['database_size_delta_bytes']:+,} bytes",
                f"- 詳細レポート: `load-test-details/{detail_report_id}.md`"
                if detail_report_id
                else "- 詳細レポート: なし",
                "",
            ]
        )
    return "\n".join(lines)


def _markdown_cell(value: Any) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("`", "\\`")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _markdown_request_report(
    record: dict[str, Any], request_results: list[dict[str, Any]]
) -> str:
    lines = [
        "# 負荷テスト詳細レポート",
        "",
        f"- 実行ID: `{record['id']}`",
        f"- 実施日時: {record['recorded_at']}",
        f"- 商品: {_markdown_cell(record['product_name'])}",
        f"- 目標: {record['target_rps']:,} 件/秒",
        f"- 実測成功RPS: {record['successful_requests_per_second']:,.1f}",
        f"- 成功 / 失敗: {record['succeeded']:,} / {record['failed']:,}",
        "",
        "## リクエスト明細",
        "",
        "| No. | 結果 | 送信内容 | HTTP | 応答時間 | 登録ID | 登録日時 (UTC) | エラー |",
        "| ---: | :--- | :--- | ---: | ---: | :--- | :--- | :--- |",
    ]
    for result in request_results:
        payload = json.dumps(
            {
                "product_name": result["product_name"],
                "price_yen": result["price_yen"],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        lines.append(
            "| {number} | {outcome} | `{payload}` | {status} | {latency:.2f} ms | "
            "{product_id} | {created_at} | {error} |".format(
                number=result["number"],
                outcome="成功" if result["succeeded"] else "失敗",
                payload=_markdown_cell(payload),
                status=result["status_code"] or "—",
                latency=result["latency_ms"],
                product_id=_markdown_cell(result.get("product_id", "") or "—"),
                created_at=_markdown_cell(result.get("created_at", "") or "—"),
                error=_markdown_cell(result.get("error", "") or "—"),
            )
        )
    return "\n".join(lines) + "\n"


def _save_load_test_result(
    record: dict[str, Any], request_results: list[dict[str, Any]]
) -> None:
    with _history_lock:
        history = _read_load_test_history()
        record["detail_report_id"] = record["id"]
        details_path = LOAD_TEST_DETAILS_DIR / f"{record['detail_report_id']}.md"
        _atomic_write_text(
            details_path, _markdown_request_report(record, request_results)
        )
        history.insert(0, record)
        _atomic_write_text(
            LOAD_TEST_HISTORY_JSON,
            json.dumps(history, ensure_ascii=False, indent=2) + "\n",
        )
        _atomic_write_text(LOAD_TEST_REPORT, _markdown_history(history))


def _load_test_history_page(limit: int, offset: int) -> dict[str, Any]:
    if type(limit) is not int or not 1 <= limit <= LOAD_TEST_PAGE_SIZE:
        raise ValueError(f"表示件数は1〜{LOAD_TEST_PAGE_SIZE}件で指定してください。")
    if type(offset) is not int or offset < 0:
        raise ValueError("表示開始位置が正しくありません。")
    with _history_lock:
        history = _read_load_test_history()
        total = len(history)
        results = copy.deepcopy(history[offset : offset + limit])
    return {
        "results": results,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_previous": offset > 0,
        "has_next": offset + len(results) < total,
        "storage": _storage_sizes(),
        "report_path": str(LOAD_TEST_REPORT),
    }


def _load_test_detail_path(report_id: str) -> Path | None:
    try:
        canonical_id = str(uuid.UUID(report_id))
    except ValueError:
        return None
    path = LOAD_TEST_DETAILS_DIR / f"{canonical_id}.md"
    return path if path.is_file() else None


def _get_products_table() -> None:
    global _products_table_ready
    with _products_lock:
        if _products_table_ready:
            return
        try:
            _products_client.describe_table(TableName=PRODUCTS_TABLE)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
                raise
            try:
                _products_client.create_table(
                    TableName=PRODUCTS_TABLE,
                    KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                    AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                    BillingMode="PAY_PER_REQUEST",
                )
            except ClientError as create_error:
                if (
                    create_error.response.get("Error", {}).get("Code")
                    != "ResourceInUseException"
                ):
                    raise
            _products_client.get_waiter("table_exists").wait(
                TableName=PRODUCTS_TABLE,
                WaiterConfig={"Delay": 1, "MaxAttempts": 10},
            )
        _products_table_ready = True


def _get_reservations_table() -> Any:
    global _reservations_table_ready
    with _reservations_lock:
        if not _reservations_table_ready:
            ensure_reservations_table(_dynamodb_client)
            _reservations_table_ready = True
    return _reservations_resource.Table(RESERVATIONS_TABLE)


def _create_reservation(payload: Any) -> dict[str, Any]:
    validated = validate_reservation_payload(payload)
    item = reservation_item(validated)
    put_reservation(_get_reservations_table(), item)
    return item


def _update_reservation(reservation_id: str, payload: Any) -> dict[str, Any]:
    try:
        canonical_id = str(uuid.UUID(reservation_id))
    except ValueError as error:
        raise ReservationNotFound from error
    return update_reservation(_get_reservations_table(), canonical_id, payload)


def _delete_reservation(reservation_id: str) -> dict[str, Any]:
    try:
        canonical_id = str(uuid.UUID(reservation_id))
    except ValueError as error:
        raise ReservationNotFound from error
    return delete_reservation(_get_reservations_table(), canonical_id)


def _list_reservations(resource_id: str, selected_date: str) -> list[dict[str, Any]]:
    if resource_id not in RESOURCES:
        raise ValueError("設備を選択してください。")
    normalized_date = validate_schedule_date(selected_date)
    reservations = list_reservations(
        _get_reservations_table(), resource_id, normalized_date
    )
    return sorted(reservations, key=lambda item: item["slot"])


def _list_reservations_all() -> list[dict[str, Any]]:
    table = _get_reservations_table()
    return list_all_reservations(table)


def _create_reservation_race_attempt(run_id: str) -> None:
    try:
        canonical_id = str(uuid.UUID(run_id))
    except ValueError as error:
        raise ValueError("競合テストIDが正しくありません。") from error
    table = _get_reservations_table()
    item = {
        "resource_date": f"race#{canonical_id}",
        "slot": "same-slot",
        "reservation_id": f"race#{canonical_id}",
        "resource_id": "race-test",
        "resource_type": "test",
        "resource_name": "隔離された競合テスト枠",
        "date": canonical_id,
        "start_time": "00:00",
        "end_time": "00:00",
        "user_name": "Go同時予約テスト",
    }
    put_reservation(table, item)


def _cleanup_reservation_race(run_id: str) -> None:
    _get_reservations_table().delete_item(
        Key={"resource_date": f"race#{run_id}", "slot": "same-slot"}
    )


def _create_product(product_name: str, price_yen: int) -> dict[str, Any]:
    item = {
        "id": str(uuid.uuid4()),
        "product_name": product_name,
        "price_yen": price_yen,
        "created_at": datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
    }
    _products_client.put_item(
        TableName=PRODUCTS_TABLE,
        Item={key: _type_serializer.serialize(value) for key, value in item.items()},
    )
    with _recent_products_lock:
        _recent_products.insert(0, item)
        del _recent_products[20:]
    return item


def _log(message: str) -> None:
    with _lock:
        _state["logs"].append(message)
        _state["logs"] = _state["logs"][-100:]


def _prepare_source(source_path: Path) -> str:
    try:
        seed_source(source_path)
    except FileExistsError:
        existing_rows = read_source(source_path)
        return (
            f"既存のSQLiteデータ（{len(existing_rows)}件）をそのまま利用します。"
            "上書きはしていません。"
        )
    return "SQLiteのサンプルデータを準備しました。"


def _go_command_prefix() -> list[str]:
    if GO_LOADTEST_BINARY:
        return [GO_LOADTEST_BINARY]
    return ["go", "run", "."]


def _on_progress(step_id: str, message: str, counts: dict[str, int] | None) -> None:
    with _lock:
        for step in _state["steps"]:
            if step["id"] == step_id:
                step["status"] = "active"
            elif step["status"] == "active":
                step["status"] = "complete"
        _state["current_step"] = step_id
        if counts:
            _state["summary"] = {**(_state["summary"] or {}), **counts}
        _state["logs"].append(message)
        _state["logs"] = _state["logs"][-100:]


def _run_go_load_test(
    config: dict[str, Any], experiment_id: str | None = None
) -> dict[str, Any]:
    _get_products_table()
    database_size_before = _database_storage_bytes()
    with _lock:
        _state["current_step"] = "load_test"
        _state["steps"][0]["status"] = "active"
        _state["logs"].append("Goの負荷テストを開始します")

    command = _go_command_prefix() + [
        "-endpoint",
        f"http://{INTERNAL_HOST}:{PORT}/api/products",
        "-target-rps",
        str(config["target_rps"]),
        "-concurrency",
        str(config["concurrency"]),
        "-product-name",
        config["product_name"],
        "-price-yen",
        str(config["price_yen"]),
    ]
    process = subprocess.Popen(
        command,
        cwd=ROOT / "go",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    if process.stdout is None:
        raise RuntimeError("Goの実行ログを取得できませんでした。")

    go_error = None
    request_results: list[dict[str, Any]] | None = None
    log_interval = max(1, config["target_rps"] // 20)
    last_experiment_progress = 0
    for line in process.stdout:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            _log(f"Go: {line.rstrip()}")
            continue
        if event.get("type") == "error":
            go_error = event.get("message", "Goの負荷テストに失敗しました。")
            continue
        if event.get("type") == "details":
            details = event.get("results")
            if not isinstance(details, list) or any(
                not isinstance(result, dict) for result in details
            ):
                raise RuntimeError("負荷テストの明細データが正しくありません。")
            request_results = details
            continue
        if event.get("type") != "progress":
            continue
        with _lock:
            _state["load_test"] = {
                **event,
                "target_rps": config["target_rps"],
                "concurrency": config["concurrency"],
            }
            if (
                event["completed"] == 1
                or event["completed"] % log_interval == 0
                or event["completed"] == event["total"]
            ):
                _state["logs"].append(event["message"])
                _state["logs"] = _state["logs"][-100:]
        if experiment_id is not None and (
            event["completed"] == 1
            or event["completed"] - last_experiment_progress >= log_interval
            or event["completed"] == event["total"]
        ):
            _record_experiment_activity(
                experiment_id,
                "load-test",
                "Go負荷テスト進行中",
                event["message"],
                {
                    "completed": int(event["completed"]),
                    "total": int(event["total"]),
                    "succeeded": int(event["succeeded"]),
                    "failed": int(event["failed"]),
                },
            )
            last_experiment_progress = event["completed"]

    return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(go_error or f"Goの負荷テストが終了コード{return_code}で失敗しました。")
    if go_error:
        raise RuntimeError(go_error)
    if request_results is None or len(request_results) != config["target_rps"]:
        raise RuntimeError("負荷テストの全リクエスト明細を受信できませんでした。")
    with _lock:
        if (
            not _state["load_test"]
            or _state["load_test"]["completed"] != _state["load_test"]["total"]
        ):
            raise RuntimeError("負荷テストから結果を受信できませんでした。")
        final_result = copy.deepcopy(_state["load_test"])

    database_size_after = _database_storage_bytes()
    record = {
        "id": str(uuid.uuid4()),
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        ),
        "product_name": config["product_name"],
        "target_rps": config["target_rps"],
        "concurrency": config["concurrency"],
        "total": final_result["total"],
        "completed": final_result["completed"],
        "succeeded": final_result["succeeded"],
        "failed": final_result["failed"],
        "elapsed_seconds": final_result["elapsed_seconds"],
        "requests_per_second": final_result["requests_per_second"],
        "successful_requests_per_second": final_result[
            "successful_requests_per_second"
        ],
        "average_latency_ms": final_result["average_latency_ms"],
        "p95_latency_ms": final_result["p95_latency_ms"],
        "target_reached": final_result["target_reached"],
        "database_size_before_bytes": database_size_before,
        "database_size_after_bytes": database_size_after,
        "database_size_delta_bytes": database_size_after - database_size_before,
    }
    _save_load_test_result(record, request_results)
    with _lock:
        _state["load_test"]["history_id"] = record["id"]
        _state["logs"].append(f"負荷テスト結果を {LOAD_TEST_REPORT} に保存しました")
    return record


def _run_go_reservation_race(
    config: dict[str, Any], experiment_id: str | None = None
) -> dict[str, Any]:
    table = _get_reservations_table()
    run_id = str(uuid.uuid4())
    with _lock:
        _state["current_step"] = "reservation_race"
        _state["steps"][0]["status"] = "active"
        _state["logs"].append(
            f"予約競合テストを開始します（{config['attempts']}件を同じ隔離枠へ送信）"
        )
    command = _go_command_prefix() + [
        "-mode",
        "reservation-race",
        "-endpoint",
        f"http://{INTERNAL_HOST}:{PORT}/api/reservation-race/{run_id}/attempt",
        "-target-rps",
        str(config["attempts"]),
        "-concurrency",
        str(config["concurrency"]),
        "-race-id",
        run_id,
    ]
    process = subprocess.Popen(
        command,
        cwd=ROOT / "go",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    if process.stdout is None:
        raise RuntimeError("Goの予約競合テストログを取得できませんでした。")

    go_error = None
    results: list[dict[str, Any]] | None = None
    log_interval = max(1, config["attempts"] // 20)
    last_experiment_progress = 0
    try:
        for line in process.stdout:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                _log(f"Go: {line.rstrip()}")
                continue
            if event.get("type") == "error":
                go_error = event.get("message", "予約競合テストに失敗しました。")
                continue
            if event.get("type") == "details":
                details = event.get("results")
                if not isinstance(details, list) or any(
                    not isinstance(result, dict) for result in details
                ):
                    raise RuntimeError("予約競合テストの明細データが正しくありません。")
                results = details
                continue
            if event.get("type") != "progress":
                continue
            with _lock:
                _state["load_test"] = {
                    **event,
                    "target_rps": config["attempts"],
                    "concurrency": config["concurrency"],
                }
                if (
                    event["completed"] == 1
                    or event["completed"] % log_interval == 0
                    or event["completed"] == event["total"]
                ):
                    _state["logs"].append(event["message"])
                    _state["logs"] = _state["logs"][-100:]
            if experiment_id is not None and (
                event["completed"] == 1
                or event["completed"] - last_experiment_progress >= log_interval
                or event["completed"] == event["total"]
            ):
                _record_experiment_activity(
                    experiment_id,
                    "reservation-race",
                    "同一予約枠への同時アクセス中",
                    event["message"],
                    {
                        "completed": int(event["completed"]),
                        "total": int(event["total"]),
                        "winners": int(event["succeeded"]),
                        "conflicts": int(event.get("conflicts", 0)),
                        "failed": int(event["failed"]),
                    },
                )
                last_experiment_progress = event["completed"]
        return_code = process.wait()
        if return_code != 0:
            raise RuntimeError(
                go_error
                or f"Goの予約競合テストが終了コード{return_code}で失敗しました。"
            )
        if go_error:
            raise RuntimeError(go_error)
        if results is None or len(results) != config["attempts"]:
            raise RuntimeError("予約競合テストの全アクセス明細を受信できませんでした。")
        winners = sum(1 for result in results if result.get("won") is True)
        conflicts = sum(1 for result in results if result.get("conflict") is True)
        failed = len(results) - winners - conflicts
        if winners != 1 or conflicts != config["attempts"] - 1 or failed:
            raise RuntimeError(
                "競合テスト結果が想定と異なります。予約成功・競合拒否・エラーの詳細を確認してください。"
            )
        record = {
            "attempts": len(results),
            "concurrency": config["concurrency"],
            "winners": winners,
            "conflicts": conflicts,
            "failed": failed,
            "duplicate_prevented": True,
            "details": results,
        }
        with _lock:
            _state["load_test"]["history_id"] = run_id
        return record
    finally:
        if process.poll() is None:
            process.wait()
        _cleanup_reservation_race(run_id)


def _run_reservation_migration_action(
    action: str, experiment_id: str | None
) -> dict[str, Any]:
    if action == "reservation-seed":
        with _lock:
            _state["current_step"] = "seed"
            _state["steps"][0]["status"] = "active"
        try:
            seed_reservation_source(DEFAULT_RESERVATION_SOURCE)
            message = "予約台帳のサンプルSQLiteデータを準備しました。"
        except FileExistsError:
            existing = read_reservation_source(DEFAULT_RESERVATION_SOURCE)
            message = (
                f"既存の予約台帳（{len(existing)}件）をそのまま利用します。"
                "上書きはしていません。"
            )
        _log(message)
        if experiment_id:
            _record_experiment_activity(
                experiment_id, action, "予約台帳を準備", message
            )
        return {"source_rows": len(read_reservation_source(DEFAULT_RESERVATION_SOURCE))}

    def on_progress(step_id: str, message: str, counts: dict[str, int] | None) -> None:
        _on_progress(step_id, message, counts)
        _record_experiment_activity(
            experiment_id, action, message, message, counts
        )

    succeeded = run_reservation_migration(
        source_path=DEFAULT_RESERVATION_SOURCE,
        report_path=DEFAULT_RESERVATION_REPORT,
        dry_run=action == "reservation-dry-run",
        client=_reservations_resource.Table(RESERVATIONS_TABLE),
        ensure_table=_get_reservations_table,
        progress=on_progress,
    )
    report = json.loads(DEFAULT_RESERVATION_REPORT.read_text(encoding="utf-8"))
    with _lock:
        _state["summary"] = {
            "status": report["status"],
            "source_rows": report["source_rows"],
            "valid_rows": report["valid_rows"],
            "rejected_rows": report["rejected_rows"],
            "destination_rows": report["destination_rows"],
            "row_count_matches": report["row_count_matches"],
            "content_matches": report["content_matches"],
            "rejected_records": report["rejected_records"],
            "report_path": str(DEFAULT_RESERVATION_REPORT),
            "conflicts": report.get("conflicts", []),
        }
    if not succeeded:
        raise RuntimeError("予約データ移行の照合に失敗しました。レポートを確認してください。")
    return report


def _run_action(
    action: str,
    load_config: dict[str, Any] | None = None,
    experiment_id: str | None = None,
) -> None:
    try:
        if experiment_id:
            _record_experiment_activity(
                experiment_id,
                action,
                "処理を開始",
                "設定を確認し、処理を開始しました。",
            )

        if action == "load-test":
            if load_config is None:
                raise ValueError("負荷テストの設定がありません。")
            record = _run_go_load_test(load_config, experiment_id)
            _record_experiment_run(
                experiment_id,
                action,
                {
                    "status": "succeeded",
                    "history_id": record["id"],
                    "target_rps": record["target_rps"],
                    "concurrency": record["concurrency"],
                    "succeeded": record["succeeded"],
                    "failed": record["failed"],
                    "successful_requests_per_second": record[
                        "successful_requests_per_second"
                    ],
                    "average_latency_ms": record["average_latency_ms"],
                    "p95_latency_ms": record["p95_latency_ms"],
                },
            )
            with _lock:
                _state["steps"][0]["status"] = "complete"
                _state["status"] = (
                    "partial" if _state["load_test"]["failed"] else "succeeded"
                )
                _state["current_step"] = None
                _state["logs"].append(
                    "負荷テストが完了しました"
                    if _state["status"] == "succeeded"
                    else "負荷テストは完了しましたが、失敗したリクエストがあります"
                )
            return

        if action == "reservation-race":
            if load_config is None:
                raise ValueError("予約競合テストの設定がありません。")
            record = _run_go_reservation_race(load_config, experiment_id)
            _record_experiment_run(
                experiment_id,
                action,
                {"status": "succeeded", **record},
            )
            with _lock:
                _state["steps"][0]["status"] = "complete"
                _state["status"] = "succeeded"
                _state["current_step"] = None
                _state["logs"].append(
                    f"競合テスト完了: {record['winners']}件予約成功・"
                    f"{record['conflicts']}件を重複予約として拒否"
                )
            return

        if action == "seed":
            with _lock:
                _state["current_step"] = "seed"
                _state["steps"][0]["status"] = "active"
            message = _prepare_source(DEFAULT_SOURCE)
            _log(message)
            if experiment_id:
                _record_experiment_activity(
                    experiment_id, action, "顧客サンプルを準備", message
                )
            with _lock:
                _state["steps"][0]["status"] = "complete"
                _state["status"] = "succeeded"
                _state["current_step"] = None
                _state["logs"].append("処理が完了しました")
            return

        if action.startswith("reservation-"):
            result = _run_reservation_migration_action(action, experiment_id)
            if action != "reservation-seed":
                _record_experiment_run(
                    experiment_id,
                    action,
                    {
                        "status": "succeeded",
                        "report_status": result["status"],
                        "source_rows": result["source_rows"],
                        "valid_rows": result["valid_rows"],
                        "rejected_rows": result["rejected_rows"],
                        "destination_rows": result["destination_rows"],
                        "row_count_matches": result["row_count_matches"],
                        "content_matches": result["content_matches"],
                        "report_path": str(DEFAULT_RESERVATION_REPORT),
                    },
                )
            else:
                _record_experiment_run(
                    experiment_id,
                    action,
                    {"status": "succeeded", **result},
                )
            return

        def on_progress(step_id: str, message: str, counts: dict[str, int] | None) -> None:
            _on_progress(step_id, message, counts)
            _record_experiment_activity(
                experiment_id, action, message, message, counts
            )

        succeeded = run_migration(
            source_path=DEFAULT_SOURCE,
            table_name=DEFAULT_TABLE,
            report_path=DEFAULT_REPORT,
            dry_run=action == "dry-run",
            progress=on_progress,
        )
        report = json.loads(DEFAULT_REPORT.read_text(encoding="utf-8"))
        with _lock:
            _state["summary"] = {
                "status": report["status"],
                "source_rows": report["source_rows"],
                "valid_rows": report["valid_rows"],
                "rejected_rows": report["rejected_rows"],
                "destination_rows": report["destination_rows"],
                "row_count_matches": report["row_count_matches"],
                "content_matches": report["content_matches"],
                "rejected_records": report["rejected_records"],
            }
        if not succeeded:
            raise RuntimeError("移行先の件数または内容が一致しませんでした。レポートを確認してください。")
        _record_experiment_run(
            experiment_id,
            action,
            {
                "status": "succeeded",
                "report_status": report["status"],
                "source_rows": report["source_rows"],
                "valid_rows": report["valid_rows"],
                "rejected_rows": report["rejected_rows"],
                "destination_rows": report["destination_rows"],
                "row_count_matches": report["row_count_matches"],
                "content_matches": report["content_matches"],
            },
        )
    except (
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        BotoCoreError,
        ClientError,
        subprocess.SubprocessError,
    ) as error:
        error_message = str(error)
        if experiment_id is not None:
            try:
                _record_experiment_activity(
                    experiment_id, action, "処理に失敗", error_message
                )
                _record_experiment_run(
                    experiment_id,
                    action,
                    {"status": "failed", "error": error_message},
                )
            except (OSError, RuntimeError) as record_error:
                error_message += f"（検証ノートへの記録にも失敗: {record_error}）"
        with _lock:
            _state["status"] = "failed"
            _state["error"] = error_message
            if _state["current_step"]:
                for step in _state["steps"]:
                    if step["id"] == _state["current_step"]:
                        step["status"] = "failed"
            _state["logs"].append(f"エラー: {error_message}")
    else:
        with _lock:
            for step in _state["steps"]:
                if step["status"] in ("pending", "active"):
                    step["status"] = "complete"
            _state["status"] = "succeeded"
            _state["current_step"] = None
            _state["logs"].append("処理が完了しました")
    finally:
        with _lock:
            _state["running"] = False


def _snapshot() -> dict[str, Any]:
    with _lock:
        result = copy.deepcopy(_state)
    with _recent_products_lock:
        result["recent_products"] = copy.deepcopy(_recent_products)
    try:
        _dynamodb_client.list_tables()
        result["dynamodb_local"] = "online"
    except (BotoCoreError, ClientError):
        result["dynamodb_local"] = "offline"
    result["report_path"] = str(DEFAULT_REPORT)
    result["source_exists"] = DEFAULT_SOURCE.is_file()
    result["reservation_source_exists"] = DEFAULT_RESERVATION_SOURCE.is_file()
    result["go_available"] = _go_available()
    return result


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        route = urlparse(self.path).path
        if route == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        if not self._require_authentication():
            return
        if not self._is_local_host():
            self._send_json(403, {"error": "このPCからのみ利用できます。"})
            return
        parsed_url = urlparse(self.path)
        route = parsed_url.path
        if route in STATIC_FILES:
            relative_path, content_type = STATIC_FILES[route]
            page = (ROOT / relative_path).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif route == "/api/status":
            self._send_json(200, _snapshot())
        elif route == "/api/experiments":
            try:
                self._send_json(200, {"experiments": _list_experiments()})
            except (OSError, RuntimeError) as error:
                self._send_json(500, {"error": f"検証ノートを取得できません: {error}"})
        elif self._is_experiment_report_route(route):
            report_id = route.strip("/").split("/")[2]
            try:
                canonical_id = str(uuid.UUID(report_id))
            except ValueError:
                self._send_json(404, {"error": "検証ノートが見つかりません。"})
                return
            try:
                experiment = next(
                    (
                        item
                        for item in _list_experiments()
                        if item["id"] == canonical_id
                    ),
                    None,
                )
                if experiment is None:
                    self._send_json(404, {"error": "検証ノートが見つかりません。"})
                    return
                report = _experiment_markdown(experiment).encode("utf-8")
                filename = _experiment_report_filename(experiment)
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{filename}"'
                )
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(report)))
                self.end_headers()
                self.wfile.write(report)
            except (OSError, RuntimeError) as error:
                self._send_json(500, {"error": f"検証ノートを出力できません: {error}"})
        elif route == "/api/reservations":
            try:
                query = parse_qs(parsed_url.query, keep_blank_values=True)
                resource_values = query.get("resource_id", [])
                date_values = query.get("date", [])
                if len(resource_values) != 1 or len(date_values) != 1:
                    raise ValueError("設備と日付を指定してください。")
                reservations = _list_reservations(
                    resource_values[0], date_values[0]
                )
                self._send_json(
                    200,
                    {
                        "resources": [
                            {
                                "id": resource_id,
                                "type": resource_type,
                                "name": resource_name,
                            }
                            for resource_id, (resource_type, resource_name) in RESOURCES.items()
                        ],
                        "resource_types": {
                            key: value for key, value in RESOURCE_TYPES.items()
                        },
                        "start_times": START_TIMES,
                        "end_times": END_TIMES,
                        "available_start_times": available_start_times(date_values[0]),
                        "reservations": reservations,
                    },
                )
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
            except (BotoCoreError, ClientError) as error:
                self._send_json(503, {"error": f"予約状況を取得できません: {error}"})
        elif route == "/api/reservations/all":
            try:
                reservations = _list_reservations_all()
                self._send_json(200, {"reservations": reservations})
            except (BotoCoreError, ClientError) as error:
                self._send_json(503, {"error": f"予約を取得できません: {error}"})
        elif route == "/api/reservation-race/start":
            self._send_json(405, {"error": "予約競合テストは画面から開始してください。"})
        elif route == "/api/load-tests":
            try:
                query = parse_qs(parsed_url.query, keep_blank_values=True)
                limit = self._query_integer(query, "limit", LOAD_TEST_PAGE_SIZE)
                offset = self._query_integer(query, "offset", 0)
                self._send_json(200, _load_test_history_page(limit, offset))
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
            except (OSError, RuntimeError) as error:
                self._send_json(500, {"error": f"負荷テスト履歴を取得できません: {error}"})
        elif self._is_load_test_report_route(route):
            report_id = route.strip("/").split("/")[2]
            try:
                query = parse_qs(parsed_url.query, keep_blank_values=True)
                download_values = query.get("download", ["0"])
                if len(download_values) != 1 or download_values[0] not in ("0", "1"):
                    raise ValueError("downloadは0または1で指定してください。")
                report_path = _load_test_detail_path(report_id)
                if report_path is None:
                    self._send_json(404, {"error": "詳細レポートが見つかりません。"})
                    return
                report = report_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header(
                    "Content-Disposition",
                    f'{"attachment" if download_values[0] == "1" else "inline"}; '
                    f'filename="load-test-{uuid.UUID(report_id)}.md"',
                )
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(report)))
                self.end_headers()
                self.wfile.write(report)
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
            except OSError as error:
                self._send_json(500, {"error": f"詳細レポートを読み取れません: {error}"})
        else:
            self._send_json(404, {"error": "Not found"})

    @staticmethod
    def _is_load_test_report_route(route: str) -> bool:
        parts = route.strip("/").split("/")
        return (
            len(parts) == 4
            and parts[0:2] == ["api", "load-tests"]
            and parts[3] == "report"
        )

    @staticmethod
    def _is_experiment_reflection_route(route: str) -> bool:
        parts = route.strip("/").split("/")
        return (
            len(parts) == 4
            and parts[0:2] == ["api", "experiments"]
            and parts[3] == "reflection"
        )

    @staticmethod
    def _is_experiment_report_route(route: str) -> bool:
        parts = route.strip("/").split("/")
        return (
            len(parts) == 4
            and parts[0:2] == ["api", "experiments"]
            and parts[3] == "report"
        )

    @staticmethod
    def _query_integer(
        query: dict[str, list[str]], name: str, default: int
    ) -> int:
        values = query.get(name)
        if values is None:
            return default
        if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal():
            raise ValueError(f"{name}は0以上の整数で指定してください。")
        return int(values[0])

    def do_PUT(self) -> None:
        if not self._require_authentication():
            return
        if not self._is_local_host():
            self._send_json(403, {"error": "このPCからのみ操作できます。"})
            return
        if not self._is_allowed_origin():
            self._send_json(403, {"error": "この画面からのみ操作できます。"})
            return
        route = urlparse(self.path).path
        parts = route.strip("/").split("/")
        if len(parts) != 3 or parts[:2] != ["api", "reservations"]:
            self._send_json(404, {"error": "Not found"})
            return
        try:
            payload = self._read_json(4096)
            reservation = _update_reservation(parts[2], payload)
        except ReservationNotFound:
            self._send_json(404, {"error": "予約が見つからないか、すでに更新または削除されています。"})
        except ReservationConflict:
            self._send_json(409, {"error": "移動先の時間枠は直前に予約されました。予約を移動できませんでした。"})
        except ValueError as error:
            self._send_json(400, {"error": str(error)})
        except (BotoCoreError, ClientError) as error:
            self._send_json(409 if "Conditional" in str(error) else 503,
                            {"error": "予約の更新中に競合が発生したか、データを更新できませんでした。"})
        else:
            self._send_json(200, {"reservation": reservation})

    def do_DELETE(self) -> None:
        if not self._require_authentication():
            return
        if not self._is_local_host():
            self._send_json(403, {"error": "このPCからのみ操作できます。"})
            return
        if not self._is_allowed_origin():
            self._send_json(403, {"error": "この画面からのみ操作できます。"})
            return
        route = urlparse(self.path).path
        parts = route.strip("/").split("/")
        if len(parts) != 3 or parts[:2] != ["api", "reservations"]:
            self._send_json(404, {"error": "Not found"})
            return
        try:
            deleted = _delete_reservation(parts[2])
        except ReservationNotFound:
            self._send_json(404, {"error": "予約が見つからないか、すでに削除されています。"})
        except (BotoCoreError, ClientError) as error:
            self._send_json(409, {"error": "予約の削除中に競合が発生しました。予約一覧を更新して再確認してください。"})
        else:
            self._send_json(200, {"deleted": deleted})

    def do_POST(self) -> None:
        if not self._require_authentication():
            return
        if not self._is_local_host():
            self._send_json(403, {"error": "このPCからのみ操作できます。"})
            return
        if not self._is_allowed_origin():
            self._send_json(403, {"error": "この画面からのみ操作できます。"})
            return
        route = urlparse(self.path).path
        if route == "/api/experiments":
            try:
                experiment = _create_experiment(self._read_json(16_384))
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
            except (OSError, RuntimeError) as error:
                self._send_json(500, {"error": f"検証ノートを保存できません: {error}"})
            else:
                self._send_json(201, {"experiment": experiment})
            return

        if route == "/api/reservations":
            try:
                payload = self._read_json(4096)
                if not isinstance(payload, dict):
                    raise ValueError("予約データの形式を確認してください。")
                experiment_id = _validate_experiment_for_action(
                    payload.pop("experiment_id", None), "reservation-booking"
                )
                reservation = _create_reservation(payload)
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
            except ReservationConflict:
                note_warning = _record_reservation_note(
                    experiment_id,
                    "conflict",
                    "予約枠の競合を拒否",
                    "直前に同じ枠が予約されたため、二重予約を防いで登録を拒否しました。",
                    payload,
                )
                self._send_json(
                    409,
                    {
                        "error": "直前に別の方が予約されました。別の空き時間を選んでください。",
                        "note_warning": note_warning,
                    },
                )
            except (BotoCoreError, ClientError) as error:
                self._send_json(503, {"error": f"予約を保存できませんでした: {error}"})
            else:
                note_warning = _record_reservation_note(
                    experiment_id,
                    "succeeded",
                    "予約を登録",
                    f"{reservation['resource_name']} {reservation['date']} "
                    f"{reservation['start_time']}〜{reservation['end_time']} を予約しました。",
                    payload,
                    reservation,
                )
                self._send_json(
                    201,
                    {"reservation": reservation, "note_warning": note_warning},
                )
            return

        race_parts = route.strip("/").split("/")
        if (
            len(race_parts) == 4
            and race_parts[:2] == ["api", "reservation-race"]
            and race_parts[3] == "attempt"
        ):
            try:
                path_run_id = str(uuid.UUID(race_parts[2]))
                payload = self._read_json(1024)
                if (
                    not isinstance(payload, dict)
                    or set(payload) != {"race_id", "attempt"}
                    or payload["race_id"] != path_run_id
                    or type(payload["attempt"]) is not int
                    or not 1 <= payload["attempt"] <= MAX_RESERVATION_RACE_ATTEMPTS
                ):
                    raise ValueError("予約競合テストの入力が正しくありません。")
                _create_reservation_race_attempt(path_run_id)
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
            except ReservationConflict:
                self._send_json(409, {"error": "この隔離テスト枠はすでに予約されています。"})
            except (BotoCoreError, ClientError) as error:
                self._send_json(503, {"error": f"予約テストを実行できませんでした: {error}"})
            else:
                self._send_json(201, {"accepted": True})
            return

        if self._is_experiment_reflection_route(route):
            experiment_id = route.strip("/").split("/")[2]
            try:
                experiment_id = str(uuid.UUID(experiment_id))
            except ValueError:
                self._send_json(404, {"error": "検証ノートが見つかりません。"})
                return
            try:
                experiment = _update_experiment_reflection(
                    experiment_id, self._read_json(16_384)
                )
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
            except KeyError as error:
                self._send_json(404, {"error": str(error).strip("'")})
            except (OSError, RuntimeError) as error:
                self._send_json(500, {"error": f"振り返りを保存できません: {error}"})
            else:
                self._send_json(200, {"experiment": experiment})
            return

        if route == "/api/products":
            try:
                product_name, price_yen = _validate_product_payload(self._read_json())
                item = _create_product(product_name, price_yen)
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
            except (BotoCoreError, ClientError) as error:
                self._send_json(
                    503,
                    {"error": f"DynamoDB Localへの登録に失敗しました: {error}"},
                )
            else:
                self._send_json(201, {"product": item})
            return

        action = route.removeprefix("/api/actions/")
        if action not in (
            "seed",
            "dry-run",
            "migrate",
            "load-test",
            "reservation-race",
            "reservation-seed",
            "reservation-dry-run",
            "reservation-migrate",
        ):
            self._send_json(404, {"error": "Unknown action"})
            return
        load_config = None
        experiment_id = None
        if action == "load-test":
            try:
                load_config = _validate_load_config(self._read_json())
                experiment_id = _validate_experiment_for_action(
                    load_config.pop("experiment_id", None), action
                )
                _get_products_table()
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
                return
            except (BotoCoreError, ClientError) as error:
                self._send_json(
                    503,
                    {"error": f"DynamoDB Localを準備できませんでした: {error}"},
                )
                return
        elif action == "reservation-race":
            try:
                load_config = _validate_reservation_race_config(
                    self._read_json(4096)
                )
                experiment_id = _validate_experiment_for_action(
                    load_config.pop("experiment_id", None), action
                )
                _get_reservations_table()
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
                return
            except (BotoCoreError, ClientError) as error:
                self._send_json(
                    503,
                    {"error": f"DynamoDB Localの予約テーブルを準備できませんでした: {error}"},
                )
                return
        elif self.headers.get("Content-Length", "0") != "0":
            try:
                payload = self._read_json()
                if (
                    not isinstance(payload, dict)
                    or set(payload) != {"experiment_id"}
                ):
                    raise ValueError("検証ノートのIDが正しくありません。")
                if action == "seed" and payload["experiment_id"] is not None:
                    raise ValueError("サンプル準備には検証ノートを指定できません。")
                experiment_id = _validate_experiment_for_action(
                    payload["experiment_id"], action
                )
            except ValueError as error:
                self._send_json(400, {"error": str(error)})
                return
            except (OSError, RuntimeError) as error:
                self._send_json(500, {"error": f"検証ノートを確認できません: {error}"})
                return
        with _lock:
            if _state["running"]:
                self._send_json(409, {"error": "別の処理が実行中です。完了してから再度お試しください。"})
                return
            _state.update(
                running=True,
                action=action,
                status="running",
                current_step=None,
                steps=_initial_steps(action),
                logs=[],
                summary=None,
                load_test=(
                    {
                        "target_rps": load_config.get(
                            "target_rps", load_config.get("attempts", 0)
                        ),
                        "concurrency": load_config["concurrency"],
                        "total": load_config.get(
                            "target_rps", load_config.get("attempts", 0)
                        ),
                        "completed": 0,
                        "succeeded": 0,
                        "failed": 0,
                        "conflicts": 0,
                        "average_latency_ms": 0,
                        "p95_latency_ms": 0,
                        "requests_per_second": 0,
                        "successful_requests_per_second": 0,
                        "target_reached": False,
                        "elapsed_seconds": 0,
                    }
                    if load_config
                    else None
                ),
                error=None,
            )
        threading.Thread(
            target=_run_action,
            args=(action, load_config, experiment_id),
            daemon=True,
        ).start()
        self._send_json(202, {"accepted": True})

    def _read_json(self, max_bytes: int = 4096) -> Any:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip()
        if content_type != "application/json":
            raise ValueError("JSON形式で送信してください。")
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ValueError("リクエストサイズを確認できません。") from error
        if content_length < 1 or content_length > max_bytes:
            raise ValueError("入力サイズが正しくありません。")
        return json.loads(self.rfile.read(content_length))

    def _require_authentication(self) -> bool:
        username = os.environ.get("DEMO_USERNAME")
        password = os.environ.get("DEMO_PASSWORD")
        if not username and not password and not _authentication_required():
            return True

        authorization = self.headers.get("Authorization", "")
        scheme, _, encoded = authorization.partition(" ")
        if scheme.lower() == "basic" and encoded:
            try:
                decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                decoded = ""
            supplied_username, separator, supplied_password = decoded.partition(":")
            if (
                separator
                and username
                and password
                and hmac.compare_digest(
                    supplied_username.encode("utf-8"), username.encode("utf-8")
                )
                and hmac.compare_digest(
                    supplied_password.encode("utf-8"), password.encode("utf-8")
                )
            ):
                return True

        self._send_json(
            401,
            {"error": "デモのユーザー名とパスワードを入力してください。"},
            {"WWW-Authenticate": 'Basic realm="DynamoDB Local Lab", charset="UTF-8"'},
        )
        return False

    def _is_local_host(self) -> bool:
        request_host = self.headers.get("Host", "").lower()
        configured_hosts = set()
        render_hostname = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
        if render_hostname:
            configured_hosts.add(render_hostname.lower())
            configured_hosts.add(f"{render_hostname.lower()}:443")
            configured_hosts.add(f"{INTERNAL_HOST}:{PORT}")
            configured_hosts.add(f"localhost:{PORT}")
        public_origin = os.environ.get("PUBLIC_ORIGIN")
        if public_origin:
            parsed_origin = urlsplit(public_origin)
            if parsed_origin.hostname:
                configured_hosts.add(parsed_origin.netloc.lower())
        if configured_hosts:
            return request_host in configured_hosts
        return request_host in (f"{HOST}:{PORT}".lower(), f"localhost:{PORT}".lower())

    def _is_allowed_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return not _authentication_required()

        allowed_origins = set()
        render_hostname = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
        if render_hostname:
            allowed_origins.add(f"https://{render_hostname.lower()}")
        public_origin = os.environ.get("PUBLIC_ORIGIN")
        if public_origin:
            allowed_origins.add(public_origin.rstrip("/").lower())
        if allowed_origins:
            return origin.rstrip("/").lower() in allowed_origins
        return origin in (f"http://{HOST}:{PORT}", f"http://localhost:{PORT}")

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    _validate_runtime_configuration()
    server = DashboardHTTPServer((HOST, PORT), DashboardHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"移行進捗画面を起動しました: {url}")
    print("終了するにはこの画面で Ctrl+C を押してください。")
    if not _authentication_required():
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n進捗画面を終了します。")
    finally:
        server.server_close()


def _authentication_required() -> bool:
    return os.environ.get("APP_ENV", "").lower() == "production" or (
        os.environ.get("RENDER", "").lower() == "true"
    )


def _validate_runtime_configuration() -> None:
    username = os.environ.get("DEMO_USERNAME")
    password = os.environ.get("DEMO_PASSWORD")
    if bool(username) != bool(password):
        raise RuntimeError("DEMO_USERNAME と DEMO_PASSWORD の両方を設定してください。")
    if _authentication_required() and not username:
        raise RuntimeError(
            "外部公開には DEMO_USERNAME と DEMO_PASSWORD の設定が必要です。"
        )
    if _authentication_required() and len(password or "") < 16:
        raise RuntimeError("DEMO_PASSWORD は16文字以上にしてください。")
    if _authentication_required() and not os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
        raise RuntimeError("外部公開には RENDER_EXTERNAL_HOSTNAME が必要です。")


class DashboardHTTPServer(ThreadingHTTPServer):
    request_queue_size = MAX_LOAD_CONCURRENCY
    daemon_threads = True


if __name__ == "__main__":
    main()
