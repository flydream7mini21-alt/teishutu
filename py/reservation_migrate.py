import json
import os
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from reservations import (
    RESOURCES,
    START_TIMES,
    TABLE_NAME,
    ReservationConflict,
    put_reservation,
)


ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("APP_DATA_DIR", ROOT / "data"))
DEFAULT_SOURCE = DATA_DIR / "reservation-source.sqlite"
DEFAULT_REPORT = DATA_DIR / "reservation-migration-report.json"
SOURCE_TABLE = "reservations"
ProgressCallback = Callable[[str, str, dict[str, int] | None], None]


def _sample_records() -> list[tuple[str, str, str, str, str, str]]:
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    return [
        ("R001", "room-a", tomorrow, "10:00", "11:00", "佐藤"),
        ("R002", "room-b", tomorrow, "10:00", "11:00", "鈴木"),
        ("R003", "vehicle-1", tomorrow, "11:00", "12:00", "田中"),
        ("R004", "room-a", tomorrow, "10:00", "11:00", "山田"),
        ("R005", "room-a", tomorrow, "14:00", "13:00", "伊藤"),
        ("R006", "projector-1", tomorrow, "13:00", "14:00", " "),
    ]


def seed_source(source_path: Path = DEFAULT_SOURCE) -> None:
    source_path.parent.mkdir(parents=True, exist_ok=True)
    if source_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing source database: {source_path}")
    with closing(sqlite3.connect(source_path)) as connection, connection:
        connection.execute(
            """
            CREATE TABLE reservations (
                reservation_id TEXT,
                resource_id TEXT,
                date TEXT,
                start_time TEXT,
                end_time TEXT,
                user_name TEXT
            )
            """
        )
        connection.executemany(
            "INSERT INTO reservations VALUES (?, ?, ?, ?, ?, ?)", _sample_records()
        )


def read_source(source_path: Path = DEFAULT_SOURCE) -> list[dict[str, Any]]:
    if not source_path.is_file():
        raise FileNotFoundError(
            f"予約移行元DBがありません: {source_path}。先にサンプル準備を実行してください。"
        )
    with closing(sqlite3.connect(source_path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        columns = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({SOURCE_TABLE})")
        }
        required = {
            "reservation_id",
            "resource_id",
            "date",
            "start_time",
            "end_time",
            "user_name",
        }
        missing = required - columns
        if missing:
            raise ValueError(f"予約テーブルに必要な列がありません: {', '.join(sorted(missing))}")
        rows = connection.execute(
            "SELECT reservation_id, resource_id, date, start_time, end_time, user_name "
            "FROM reservations ORDER BY rowid"
        ).fetchall()
    return [dict(row) for row in rows]


def _normalize_record(record: dict[str, Any]) -> tuple[dict[str, str] | None, list[str]]:
    reservation_id = str(record.get("reservation_id") or "").strip()
    resource_id = str(record.get("resource_id") or "").strip()
    raw_date = str(record.get("date") or "").strip()
    start_time = str(record.get("start_time") or "").strip()
    end_time = str(record.get("end_time") or "").strip()
    user_name = " ".join(str(record.get("user_name") or "").split())
    errors: list[str] = []

    if not reservation_id:
        errors.append("reservation_id is required")
    if resource_id not in RESOURCES:
        errors.append("resource_id is missing or invalid")
    try:
        normalized_date = date.fromisoformat(raw_date).isoformat()
    except ValueError:
        normalized_date = ""
        errors.append("date must be a valid ISO 8601 date")
    if start_time not in START_TIMES:
        errors.append("start_time must be between 09:00 and 16:00")
    if end_time not in tuple(f"{hour:02}:00" for hour in range(10, 18)):
        errors.append("end_time must be between 10:00 and 17:00")
    if start_time in START_TIMES and end_time in tuple(
        f"{hour:02}:00" for hour in range(10, 18)
    ):
        start = datetime.strptime(start_time, "%H:%M").time()
        end = datetime.strptime(end_time, "%H:%M").time()
        if end <= start:
            errors.append("end_time must be later than start_time")
        elif datetime.combine(date.today(), end) - datetime.combine(
            date.today(), start
        ) != timedelta(hours=1):
            errors.append("reservation duration must be one hour")
    if not user_name:
        errors.append("user_name is required")
    if len(user_name) > 80:
        errors.append("user_name must be at most 80 characters")

    if errors:
        return None, errors
    return {
        "reservation_id": reservation_id,
        "resource_id": resource_id,
        "date": normalized_date,
        "start_time": start_time,
        "end_time": end_time,
        "user_name": user_name,
    }, []


def prepare_records(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    candidates: list[tuple[int, dict[str, str]]] = []
    rejected: list[dict[str, Any]] = []
    for row_number, record in enumerate(records, start=1):
        item, errors = _normalize_record(record)
        if errors:
            rejected.append({"source_row": row_number, "errors": errors})
        elif item is not None:
            candidates.append((row_number, item))

    slot_counts = Counter(
        (item["resource_id"], item["date"], item["start_time"])
        for _, item in candidates
    )
    accepted: list[dict[str, str]] = []
    for row_number, item in candidates:
        if slot_counts[(item["resource_id"], item["date"], item["start_time"])] > 1:
            rejected.append(
                {
                    "source_row": row_number,
                    "errors": [
                        "duplicate reservation for resource, date, and start_time"
                    ],
                }
            )
        else:
            accepted.append(item)
    rejected.sort(key=lambda result: result["source_row"])
    return accepted, rejected


def _to_dynamodb_item(record: dict[str, str]) -> dict[str, str]:
    resource_type, resource_name = RESOURCES[record["resource_id"]]
    return {
        "resource_date": f"{record['resource_id']}#{record['date']}",
        "slot": record["start_time"],
        "reservation_id": record["reservation_id"],
        "resource_id": record["resource_id"],
        "resource_type": resource_type,
        "resource_name": resource_name,
        "date": record["date"],
        "start_time": record["start_time"],
        "end_time": record["end_time"],
        "user_name": record["user_name"],
    }


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_migration(
    source_path: Path,
    report_path: Path,
    dry_run: bool,
    client: Any,
    ensure_table: Callable[[], None],
    progress: ProgressCallback | None = None,
) -> bool:
    if progress:
        progress("read_source", "旧予約台帳を読み込んでいます", None)
    records = read_source(source_path)
    if progress:
        progress("validate", "必須項目・時間・重複枠を確認しています", {"source_rows": len(records)})
    accepted, rejected = prepare_records(records)
    if progress:
        progress(
            "validate",
            "予約データの事前確認が完了しました",
            {
                "source_rows": len(records),
                "valid_rows": len(accepted),
                "rejected_rows": len(rejected),
            },
        )
    report: dict[str, Any] = {
        "source": str(source_path),
        "destination": f"DynamoDB Local table {TABLE_NAME}",
        "dry_run": dry_run,
        "source_rows": len(records),
        "valid_rows": len(accepted),
        "rejected_rows": len(rejected),
        "rejected_records": rejected,
        "destination_rows": None,
        "row_count_matches": None,
        "content_matches": None,
    }
    if dry_run:
        report["status"] = "DRY_RUN"
        if progress:
            progress("report", "お試し確認レポートを保存しています", None)
        _write_report(report_path, report)
        return True

    if progress:
        progress("connect", "DynamoDB Localの予約テーブルを確認しています", None)
    ensure_table()
    if progress:
        progress("write", "問題のない予約データを登録しています", None)
    verified_items = 0
    conflicts: list[dict[str, Any]] = []
    for row_number, record in enumerate(records, start=1):
        normalized, errors = _normalize_record(record)
        if errors or normalized is None:
            continue
        if any(rejection["source_row"] == row_number for rejection in rejected):
            continue
        item = _to_dynamodb_item(normalized)
        try:
            put_reservation(client, item)
        except ReservationConflict:
            existing = client.get_item(
                Key={"resource_date": item["resource_date"], "slot": item["slot"]},
                ConsistentRead=True,
            ).get("Item")
            if existing is None or any(existing.get(key) != value for key, value in item.items()):
                conflicts.append(
                    {
                        "source_row": row_number,
                        "errors": ["移行先の予約枠がすでに使用されています"],
                    }
                )
                continue
        existing = client.get_item(
            Key={"resource_date": item["resource_date"], "slot": item["slot"]},
            ConsistentRead=True,
        ).get("Item")
        if existing and all(existing.get(key) == value for key, value in item.items()):
            verified_items += 1
    if progress:
        progress("verify", "移行元の予約と登録結果を照合しています", None)
    report["destination_rows"] = verified_items
    report["row_count_matches"] = verified_items == len(accepted)
    report["content_matches"] = verified_items == len(accepted) and not conflicts
    if conflicts:
        report["conflicts"] = conflicts
    success = report["row_count_matches"] and report["content_matches"]
    report["status"] = "VERIFIED" if success else "VERIFICATION_FAILED"
    if progress:
        progress("report", "移行結果レポートを保存しています", None)
    _write_report(report_path, report)
    return success
