import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from botocore.exceptions import ClientError
from unittest.mock import patch

import dashboard
import reservation_migrate
from reservations import (
    ReservationConflict,
    put_reservation,
    reservation_item,
    validate_reservation_payload,
)


class AtomicTable:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, str]] = {}
        self.lock = threading.Lock()

    def put_item(self, Item, **_kwargs) -> None:
        key = (Item["resource_date"], Item["slot"])
        with self.lock:
            if key in self.items:
                condition = _kwargs.get("ConditionExpression", "")
                existing = self.items[key]
                if (
                    "reservation_id" in condition
                    and existing.get("reservation_id") == Item.get("reservation_id")
                ):
                    self.items[key] = dict(Item)
                    return
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException"}},
                    "PutItem",
                )
            self.items[key] = dict(Item)

    def get_item(self, Key, **_kwargs):
        return {"Item": self.items.get((Key["resource_date"], Key["slot"]))}

    def query(self, KeyConditionExpression):
        key = KeyConditionExpression.get_expression()["values"][1]
        return {
            "Items": [
                item for item in self.items.values() if item["resource_date"] == key
            ]
        }

    def scan(self, ExclusiveStartKey=None):
        with self.lock:
            items = list(self.items.values())
        start = 0
        if ExclusiveStartKey:
            start = next(
                index + 1
                for index, item in enumerate(items)
                if (item["resource_date"], item["slot"])
                == (ExclusiveStartKey["resource_date"], ExclusiveStartKey["slot"])
            )
        page = items[start : start + 1]
        response = {"Items": [dict(item) for item in page]}
        if start + 1 < len(items):
            response["LastEvaluatedKey"] = {
                "resource_date": page[-1]["resource_date"],
                "slot": page[-1]["slot"],
            }
        return response

    def delete_item(self, Key):
        self.items.pop((Key["resource_date"], Key["slot"]), None)


class ReservationValidationTests(unittest.TestCase):
    def payload(self):
        return {
            "resource_id": "room-a",
            "date": (date.today() + timedelta(days=1)).isoformat(),
            "start_time": "10:00",
            "end_time": "11:00",
            "user_name": "  予約者 ",
        }

    def test_normalizes_reservation_name_and_accepts_one_hour_slot(self) -> None:
        reservation = validate_reservation_payload(self.payload())

        self.assertEqual(reservation["user_name"], "予約者")
        self.assertEqual(reservation["start_time"], "10:00")
        self.assertEqual(reservation["end_time"], "11:00")

    def test_rejects_non_one_hour_or_unavailable_time_slots(self) -> None:
        payload = self.payload()
        payload["end_time"] = "12:00"
        with self.assertRaisesRegex(ValueError, "1時間後"):
            validate_reservation_payload(payload)

        payload = self.payload()
        payload["start_time"] = "08:00"
        with self.assertRaisesRegex(ValueError, "予約時間"):
            validate_reservation_payload(payload)

    def test_rejects_dates_outside_booking_window(self) -> None:
        payload = self.payload()
        payload["date"] = (date.today() - timedelta(days=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "30日以内"):
            validate_reservation_payload(payload)

        payload["date"] = (date.today() + timedelta(days=31)).isoformat()
        with self.assertRaisesRegex(ValueError, "30日以内"):
            validate_reservation_payload(payload)


class ReservationConcurrencyTests(unittest.TestCase):
    def test_only_one_concurrent_conditional_write_wins(self) -> None:
        table = AtomicTable()
        item = reservation_item(
            validate_reservation_payload(
                {
                    "resource_id": "room-a",
                    "date": (date.today() + timedelta(days=1)).isoformat(),
                    "start_time": "10:00",
                    "end_time": "11:00",
                    "user_name": "同時予約テスト",
                }
            )
        )

        def reserve(_):
            try:
                put_reservation(table, item)
                return "won"
            except ReservationConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=50) as executor:
            results = list(executor.map(reserve, range(50)))

        self.assertEqual(results.count("won"), 1)
        self.assertEqual(results.count("conflict"), 49)
        self.assertEqual(len(table.items), 1)


class ReservationAPITests(unittest.TestCase):
    def test_all_reservations_returns_empty_list_and_japanese_error_state(self) -> None:
        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        try:
            with patch.object(dashboard, "PORT", port):
                with patch.object(dashboard, "_list_reservations_all", return_value=[]):
                    with urlopen(
                        f"http://{dashboard.HOST}:{port}/api/reservations/all"
                    ) as response:
                        self.assertEqual(
                            json.loads(response.read()), {"reservations": []}
                        )

                with patch.object(
                    dashboard,
                    "_list_reservations_all",
                    side_effect=ClientError(
                        {"Error": {"Code": "ServiceUnavailable", "Message": "offline"}},
                        "Scan",
                    ),
                ):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(
                            f"http://{dashboard.HOST}:{port}/api/reservations/all"
                        )
                    self.assertEqual(error.exception.code, 503)
                    self.assertIn(
                        "予約を取得できません",
                        json.loads(error.exception.read())["error"],
                    )
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()

    def test_booking_appears_in_all_reservations_after_first_scan_page(self) -> None:
        table = AtomicTable()
        selected_date = (date.today() + timedelta(days=1)).isoformat()
        existing_payload = {
            "resource_id": "room-b",
            "date": selected_date,
            "start_time": "10:00",
            "end_time": "11:00",
            "user_name": "既存予約",
        }
        put_reservation(
            table,
            reservation_item(validate_reservation_payload(existing_payload)),
        )
        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        payload = {
            "resource_id": "room-a",
            "date": selected_date,
            "start_time": "11:00",
            "end_time": "12:00",
            "user_name": "新規予約",
        }
        booking_request = Request(
            f"http://{dashboard.HOST}:{port}/api/reservations",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with (
                patch.object(dashboard, "PORT", port),
                patch.object(dashboard, "_get_reservations_table", return_value=table),
                urlopen(booking_request) as response,
            ):
                created = json.loads(response.read())
                with urlopen(
                    f"http://{dashboard.HOST}:{port}/api/reservations/all"
                ) as response:
                    listed = json.loads(response.read())
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()

        self.assertEqual(created["reservation"]["user_name"], "新規予約")
        self.assertEqual(
            {item["user_name"] for item in listed["reservations"]},
            {"既存予約", "新規予約"},
        )

    def test_schedule_api_returns_slot_availability(self) -> None:
        table = AtomicTable()
        selected_date = (date.today() + timedelta(days=1)).isoformat()
        payload = {
            "resource_id": "room-a",
            "date": selected_date,
            "start_time": "10:00",
            "end_time": "11:00",
            "user_name": "既存予約",
        }
        put_reservation(
            table,
            reservation_item(validate_reservation_payload(payload)),
        )
        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        try:
            with (
                patch.object(dashboard, "PORT", port),
                patch.object(dashboard, "_get_reservations_table", return_value=table),
                urlopen(
                    f"http://{dashboard.HOST}:{port}/api/reservations"
                    f"?resource_id=room-a&date={selected_date}"
                ) as response,
            ):
                schedule = json.loads(response.read())
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()

        self.assertIn("10:00", schedule["start_times"])
        self.assertIn("10:00", schedule["available_start_times"])
        self.assertEqual(schedule["reservations"][0]["user_name"], "既存予約")

    def test_update_move_conflict_missing_and_confirmed_delete_api(self) -> None:
        table = AtomicTable()
        selected_date = (date.today() + timedelta(days=1)).isoformat()
        original_payload = {
            "resource_id": "room-a",
            "date": selected_date,
            "start_time": "10:00",
            "end_time": "11:00",
            "user_name": "移動前",
        }
        original = reservation_item(validate_reservation_payload(original_payload))
        table.items[(original["resource_date"], original["slot"])] = original
        occupied_payload = {
            "resource_id": "room-a",
            "date": selected_date,
            "start_time": "12:00",
            "end_time": "13:00",
            "user_name": "既存枠",
        }
        occupied = reservation_item(validate_reservation_payload(occupied_payload))
        table.items[(occupied["resource_date"], occupied["slot"])] = occupied

        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        try:
            with (
                patch.object(dashboard, "PORT", port),
                patch.object(dashboard, "_get_reservations_table", return_value=table),
            ):
                conflict_payload = dict(original_payload)
                conflict_payload["start_time"] = "12:00"
                conflict_payload["end_time"] = "13:00"
                conflict_payload["user_name"] = "上書き禁止"
                conflict_request = Request(
                    f"http://{dashboard.HOST}:{port}/api/reservations/{original['reservation_id']}",
                    data=json.dumps(conflict_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="PUT",
                )
                with self.assertRaises(HTTPError) as conflict_error:
                    urlopen(conflict_request)
                self.assertEqual(conflict_error.exception.code, 409)
                self.assertIn("移動先", json.loads(conflict_error.exception.read())["error"])

                move_payload = dict(original_payload)
                move_payload["start_time"] = "11:00"
                move_payload["end_time"] = "12:00"
                move_payload["user_name"] = "移動後"
                move_request = Request(
                    f"http://{dashboard.HOST}:{port}/api/reservations/{original['reservation_id']}",
                    data=json.dumps(move_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="PUT",
                )
                with urlopen(move_request) as response:
                    updated = json.loads(response.read())["reservation"]
                self.assertNotIn(
                    (original["resource_date"], "10:00"),
                    table.items,
                )
                self.assertIn(
                    (original["resource_date"], "11:00"),
                    table.items,
                )

                missing_request = Request(
                    f"http://{dashboard.HOST}:{port}/api/reservations/00000000-0000-0000-0000-000000000000",
                    method="DELETE",
                )
                with self.assertRaises(HTTPError) as missing_error:
                    urlopen(missing_request)
                self.assertEqual(missing_error.exception.code, 404)

                delete_request = Request(
                    f"http://{dashboard.HOST}:{port}/api/reservations/{updated['reservation_id']}",
                    method="DELETE",
                )
                with urlopen(delete_request) as response:
                    deleted = json.loads(response.read())["deleted"]
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()

        self.assertEqual(updated["start_time"], "11:00")
        self.assertEqual(updated["user_name"], "移動後")
        self.assertEqual(deleted["reservation_id"], original["reservation_id"])
        self.assertNotIn(
            (original["resource_date"], "11:00"),
            table.items,
        )

    def test_simultaneous_booking_requests_return_one_success_and_friendly_conflicts(self) -> None:
        table = AtomicTable()
        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        payload = {
            "resource_id": "room-a",
            "date": (date.today() + timedelta(days=1)).isoformat(),
            "start_time": "10:00",
            "end_time": "11:00",
            "user_name": "同時予約テスト",
        }

        def reserve(_):
            request = Request(
                f"http://{dashboard.HOST}:{port}/api/reservations",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urlopen(request) as response:
                    return response.status, response.read().decode("utf-8")
            except HTTPError as error:
                return error.code, error.read().decode("utf-8")

        try:
            with (
                patch.object(dashboard, "PORT", port),
                patch.object(dashboard, "_get_reservations_table", return_value=table),
                ThreadPoolExecutor(max_workers=20) as executor,
            ):
                responses = list(executor.map(reserve, range(20)))
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()

        statuses = [status for status, _ in responses]
        self.assertEqual(statuses.count(201), 1)
        self.assertEqual(statuses.count(409), 19)
        self.assertTrue(
            all(
                "直前に別の方が予約されました" in body
                for status, body in responses
                if status == 409
            )
        )
        self.assertEqual(len(table.items), 1)


class ReservationMigrationTests(unittest.TestCase):
    def test_dry_run_and_migration_reconcile_valid_rows(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "reservations.sqlite"
            report_path = root / "report.json"
            reservation_migrate.seed_source(source)
            table = AtomicTable()
            progress = []

            dry_run_ok = reservation_migrate.run_migration(
                source,
                report_path,
                True,
                table,
                lambda: self.fail("dry-run must not connect to DynamoDB"),
                lambda *event: progress.append(event),
            )
            self.assertTrue(dry_run_ok)
            self.assertEqual(len(table.items), 0)
            self.assertEqual(progress[-1][0], "report")

            progress.clear()
            migration_ok = reservation_migrate.run_migration(
                source,
                report_path,
                False,
                table,
                lambda: None,
                lambda *event: progress.append(event),
            )
            self.assertTrue(migration_ok)
            self.assertEqual(len(table.items), 2)
            self.assertEqual(progress[-1][0], "report")

            rerun_ok = reservation_migrate.run_migration(
                source, report_path, False, table, lambda: None
            )
            self.assertTrue(rerun_ok)
            self.assertEqual(len(table.items), 2)

    def test_conflict_with_existing_different_reservation_fails_verification(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "reservations.sqlite"
            report_path = root / "report.json"
            reservation_migrate.seed_source(source)
            table = AtomicTable()
            first, _ = reservation_migrate.prepare_records(
                reservation_migrate.read_source(source)
            )
            conflicting = reservation_migrate._to_dynamodb_item(first[0])
            conflicting["reservation_id"] = "someone-else"
            table.items[(conflicting["resource_date"], conflicting["slot"])] = conflicting

            migrated = reservation_migrate.run_migration(
                source, report_path, False, table, lambda: None
            )

            self.assertFalse(migrated)
            self.assertEqual(len(table.items), 2)


if __name__ == "__main__":
    unittest.main()
