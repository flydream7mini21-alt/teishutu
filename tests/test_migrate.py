import json
import tempfile
import unittest
from pathlib import Path

from migrate import normalize_customer, prepare_records, run_migration, seed_source


class NormalizeCustomerTests(unittest.TestCase):
    def test_normalizes_text_email_and_timezone(self) -> None:
        item, errors = normalize_customer(
            {
                "customer_id": " C001 ",
                "name": "  Aiko   Tanaka ",
                "email": " AIKO@Example.com ",
                "registered_at": "2024-04-01T10:00:00+09:00",
                "plan": " BASIC ",
            }
        )

        self.assertEqual(errors, [])
        self.assertEqual(
            item,
            {
                "id": "C001",
                "name": "Aiko Tanaka",
                "email": "aiko@example.com",
                "registered_at": "2024-04-01T01:00:00Z",
                "plan": "basic",
            },
        )

    def test_rejects_missing_required_fields_and_invalid_date(self) -> None:
        item, errors = normalize_customer(
            {
                "customer_id": "",
                "name": " ",
                "email": "not-an-email",
                "registered_at": "not-a-date",
                "plan": "",
            }
        )

        self.assertIsNone(item)
        self.assertEqual(len(errors), 5)

    def test_treats_timezone_naive_date_as_utc(self) -> None:
        item, errors = normalize_customer(
            {
                "customer_id": "C001",
                "name": "Aiko",
                "email": "aiko@example.com",
                "registered_at": "2024-04-01T01:00:00",
                "plan": "basic",
            }
        )

        self.assertEqual(errors, [])
        self.assertIsNotNone(item)
        self.assertEqual(item["registered_at"], "2024-04-01T01:00:00Z")


class PrepareRecordsTests(unittest.TestCase):
    def test_rejects_every_row_in_duplicate_id_group(self) -> None:
        base = {
            "name": "Aiko",
            "email": "aiko@example.com",
            "registered_at": "2024-04-01T10:00:00+09:00",
            "plan": "basic",
        }
        records = [
            {"customer_id": "DUP", **base},
            {"customer_id": "DUP", **base, "email": "other@example.com"},
            {"customer_id": "OK", **base},
        ]

        accepted, rejected = prepare_records(records)

        self.assertEqual([item["id"] for item in accepted], ["OK"])
        self.assertEqual([row["source_row"] for row in rejected], [1, 2])
        self.assertTrue(all("duplicate customer_id" in row["errors"][0] for row in rejected))


class MigrationProgressTests(unittest.TestCase):
    def test_dry_run_reports_progress_and_counts_without_connecting(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "source.sqlite"
            report_path = root / "report.json"
            seed_source(source)
            events: list[tuple[str, str, dict[str, int] | None]] = []

            succeeded = run_migration(
                source_path=source,
                table_name="UnusedTable",
                report_path=report_path,
                dry_run=True,
                progress=lambda step, message, counts: events.append(
                    (step, message, counts)
                ),
            )

            self.assertTrue(succeeded)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "DRY_RUN")
            self.assertEqual(
                [step for step, _, _ in events],
                ["read_source", "validate", "validate", "report"],
            )
            self.assertEqual(
                events[2][2],
                {"source_rows": 12, "valid_rows": 8, "rejected_rows": 4},
            )


if __name__ == "__main__":
    unittest.main()
