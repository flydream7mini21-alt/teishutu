import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import boto3
from botocore.exceptions import BotoCoreError, ClientError


ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("APP_DATA_DIR", ROOT / "data"))
DEFAULT_SOURCE = DATA_DIR / "source.sqlite"
DEFAULT_REPORT = DATA_DIR / "migration-report.json"
ENDPOINT_URL = os.environ.get("DYNAMODB_ENDPOINT_URL", "http://localhost:8000")
DEFAULT_TABLE = "MigratedCustomers"
SOURCE_TABLE = "customers"
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ProgressCallback = Callable[[str, str, dict[str, int] | None], None]

SAMPLE_CUSTOMERS = [
    ("C001", "  Aiko   Tanaka ", "AIKO@example.com ", "2024-04-01T10:00:00+09:00", "basic"),
    ("C002", "Ken Suzuki", "ken@example.jp", "2024-04-02T09:30:00+09:00", "premium"),
    ("C003", "Mina Sato", "mina@example.com", "2024-04-03T12:15:00+09:00", "basic"),
    ("C004", "Riku Ito", "riku@example.jp", "2024-04-04T08:00:00+09:00", "premium"),
    ("C005", "Yui Kato", "yui@example.com", "2024-04-05T16:45:00+09:00", "basic"),
    ("C006", "Sora Watanabe", "sora@example.jp", "2024-04-06T11:20:00+09:00", "basic"),
    ("C007", "Hana Yamamoto", "hana@example.com", "2024-04-07T14:10:00+09:00", "premium"),
    ("C008", "Ren Nakamura", "ren@example.jp", "2024-04-08T07:50:00+09:00", "basic"),
    ("C009", "Duplicate One", "one@example.com", "2024-04-09T10:00:00+09:00", "basic"),
    ("C009", "Duplicate Two", "two@example.com", "2024-04-10T10:00:00+09:00", "premium"),
    ("C010", " ", "missing-name@example.com", "2024-04-11T10:00:00+09:00", "basic"),
    ("C011", "Bad Date", "bad-date@example.com", "not-a-date", "basic"),
]


def normalize_customer(record: dict[str, Any]) -> tuple[dict[str, str] | None, list[str]]:
    errors: list[str] = []
    customer_id = str(record.get("customer_id") or "").strip()
    name = " ".join(str(record.get("name") or "").split())
    email = str(record.get("email") or "").strip().lower()
    registered_at = str(record.get("registered_at") or "").strip()
    plan = str(record.get("plan") or "").strip().lower()

    if not customer_id:
        errors.append("customer_id is required")
    if not name:
        errors.append("name is required")
    if not EMAIL_PATTERN.fullmatch(email):
        errors.append("email is missing or invalid")
    if not plan:
        errors.append("plan is required")

    normalized_date = ""
    try:
        parsed_date = datetime.fromisoformat(registered_at.replace("Z", "+00:00"))
        if parsed_date.tzinfo is None:
            parsed_date = parsed_date.replace(tzinfo=timezone.utc)
        normalized_date = parsed_date.astimezone(timezone.utc).isoformat().replace(
            "+00:00", "Z"
        )
    except ValueError:
        errors.append("registered_at must be a valid ISO 8601 date")

    if errors:
        return None, errors

    return {
        "id": customer_id,
        "name": name,
        "email": email,
        "registered_at": normalized_date,
        "plan": plan,
    }, []


def prepare_records(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    candidates: list[tuple[int, dict[str, str]]] = []
    rejected: list[dict[str, Any]] = []

    for row_number, record in enumerate(records, start=1):
        item, errors = normalize_customer(record)
        if errors:
            rejected.append({"source_row": row_number, "errors": errors})
        elif item is not None:
            candidates.append((row_number, item))

    id_counts = Counter(item["id"] for _, item in candidates)
    accepted: list[dict[str, str]] = []
    for row_number, item in candidates:
        if id_counts[item["id"]] > 1:
            rejected.append(
                {
                    "source_row": row_number,
                    "errors": [f"duplicate customer_id: {item['id']}"],
                }
            )
        else:
            accepted.append(item)

    rejected.sort(key=lambda result: result["source_row"])
    return accepted, rejected


def read_source(source_path: Path) -> list[dict[str, Any]]:
    if not source_path.is_file():
        raise FileNotFoundError(
            f"Source database not found: {source_path}. "
            "Run `python py/migrate.py seed` first."
        )

    with closing(sqlite3.connect(source_path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        columns = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({SOURCE_TABLE})")
        }
        required_columns = {"customer_id", "name", "email", "registered_at", "plan"}
        missing_columns = required_columns - columns
        if missing_columns:
            raise ValueError(
                f"Source table {SOURCE_TABLE!r} is missing columns: "
                f"{', '.join(sorted(missing_columns))}"
            )
        rows = connection.execute(
            "SELECT customer_id, name, email, registered_at, plan "
            "FROM customers ORDER BY rowid"
        ).fetchall()
    return [dict(row) for row in rows]


def seed_source(source_path: Path) -> None:
    source_path.parent.mkdir(parents=True, exist_ok=True)
    if source_path.exists():
        raise FileExistsError(
            f"Refusing to overwrite existing source database: {source_path}"
        )

    with closing(sqlite3.connect(source_path)) as connection, connection:
        connection.execute(
            """
            CREATE TABLE customers (
                customer_id TEXT,
                name TEXT,
                email TEXT,
                registered_at TEXT,
                plan TEXT
            )
            """
        )
        connection.executemany(
            "INSERT INTO customers VALUES (?, ?, ?, ?, ?)", SAMPLE_CUSTOMERS
        )
    print(f"Created sample SQLite source: {source_path}")
    print("Sample rows: 8 valid, 2 duplicate IDs, 1 missing name, 1 invalid date.")


def get_dynamodb_table(table_name: str) -> Any:
    dynamodb = boto3.resource(
        "dynamodb",
        endpoint_url=ENDPOINT_URL,
        region_name="us-east-1",
        aws_access_key_id="local",
        aws_secret_access_key="local",
    )
    existing_tables = dynamodb.meta.client.list_tables()["TableNames"]
    if table_name in existing_tables:
        return dynamodb.Table(table_name)

    table = dynamodb.create_table(
        TableName=table_name,
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    table.wait_until_exists()
    return table


def scan_all_items(table: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    scan_args: dict[str, Any] = {}
    while True:
        response = table.scan(**scan_args)
        items.extend(response["Items"])
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            return items
        scan_args["ExclusiveStartKey"] = last_key


def run_migration(
    source_path: Path,
    table_name: str,
    report_path: Path,
    dry_run: bool,
    progress: ProgressCallback | None = None,
) -> bool:
    if progress:
        progress("read_source", "SQLiteのデータを読み込んでいます", None)
    source_records = read_source(source_path)
    if progress:
        progress(
            "validate",
            "必須項目・メールアドレス・日付・重複IDを確認しています",
            {"source_rows": len(source_records)},
        )
    accepted, rejected = prepare_records(source_records)
    if progress:
        progress(
            "validate",
            "入力データの確認が完了しました",
            {
                "source_rows": len(source_records),
                "valid_rows": len(accepted),
                "rejected_rows": len(rejected),
            },
        )
    report: dict[str, Any] = {
        "source": str(source_path),
        "destination": f"DynamoDB Local table {table_name}",
        "dry_run": dry_run,
        "source_rows": len(source_records),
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
            progress("report", "結果レポートを保存しています", None)
        write_report(report_path, report)
        print_report(report, report_path)
        return True

    if progress:
        progress("connect", "DynamoDB Localに接続しています", None)
    table = get_dynamodb_table(table_name)
    if progress:
        progress("write", "確認済みデータをDynamoDB Localへ登録しています", None)
    with table.batch_writer() as batch:
        for item in accepted:
            batch.put_item(Item=item)

    if progress:
        progress("verify", "移行先の件数とデータ内容を照合しています", None)
    destination_items = scan_all_items(table)
    destination_by_id = {item["id"]: item for item in destination_items}
    expected_by_id = {item["id"]: item for item in accepted}
    content_matches = all(
        destination_by_id.get(customer_id) == expected
        for customer_id, expected in expected_by_id.items()
    )
    row_count_matches = len(destination_items) == len(accepted)
    success = row_count_matches and content_matches

    report.update(
        {
            "destination_rows": len(destination_items),
            "row_count_matches": row_count_matches,
            "content_matches": content_matches,
            "status": "VERIFIED" if success else "VERIFICATION_FAILED",
        }
    )
    if progress:
        progress("report", "結果レポートを保存しています", None)
    write_report(report_path, report)
    print_report(report, report_path)
    return success


def write_report(report_path: Path, report: dict[str, Any]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def print_report(report: dict[str, Any], report_path: Path) -> None:
    print(f"Status: {report['status']}")
    print(f"Source rows: {report['source_rows']}")
    print(f"Valid rows: {report['valid_rows']}")
    print(f"Rejected rows: {report['rejected_rows']}")
    if not report["dry_run"]:
        print(f"Destination rows: {report['destination_rows']}")
        print(f"Row count matches: {report['row_count_matches']}")
        print(f"Content matches: {report['content_matches']}")
    if report["rejected_records"]:
        print("Rejected source rows:")
        for rejected in report["rejected_records"]:
            print(
                f"  row {rejected['source_row']}: "
                f"{'; '.join(rejected['errors'])}"
            )
    print(f"Report: {report_path}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate and validate SQLite customer records in DynamoDB Local."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    seed_parser = subparsers.add_parser("seed", help="Create a sample SQLite source DB.")
    seed_parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)

    run_parser = subparsers.add_parser("run", help="Run the ETL migration.")
    run_parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    run_parser.add_argument("--table", default=DEFAULT_TABLE)
    run_parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and transform source rows without connecting to DynamoDB.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.command == "seed":
            seed_source(args.source)
            return 0
        if args.command == "run":
            success = run_migration(
                source_path=args.source,
                table_name=args.table,
                report_path=args.report,
                dry_run=args.dry_run,
            )
            return 0 if success else 1
    except (OSError, ValueError, sqlite3.Error, BotoCoreError, ClientError) as error:
        print(f"Migration failed: {error}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
