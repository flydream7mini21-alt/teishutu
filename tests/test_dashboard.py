import json
import re
import sqlite3
import threading
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import Mock, patch
from uuid import UUID

import dashboard
from dashboard import _create_product, _validate_load_config, _validate_product_payload


class DashboardNavigationTests(unittest.TestCase):
    def test_function_pages_are_navigable_and_keep_data_flows_distinct(self) -> None:
        pages = {
            "home": "index.html",
            "connections": "connections.html",
            "reservations": "reservations.html",
            "migration": "migration.html",
            "experiments": "experiments.html",
        }
        rendered_pages = {
            key: (dashboard.ROOT / filename).read_text(encoding="utf-8")
            for key, filename in pages.items()
        }
        for key, html in rendered_pages.items():
            self.assertIn(f'<body data-page="{key}">', html)
            self.assertIn('href="/static/dashboard.css"', html)
            self.assertIn('src="/static/dashboard.js"', html)
            for target, filename in pages.items():
                self.assertIn(f'href="/{filename}" data-page="{target}"', html)
            nav = html.split('<nav class="section-nav"', 1)[1].split("</nav>", 1)[0]
            self.assertEqual(
                [
                    nav.index(f'data-page="{target}"')
                    for target in ("home", "reservations", "migration", "experiments", "connections")
                ],
                sorted(
                    nav.index(f'data-page="{target}"')
                    for target in ("home", "reservations", "migration", "experiments", "connections")
                ),
            )
            self.assertNotIn("DynamoDB Local 移行・負荷テストラボ", html)
            self.assertNotIn("SQLiteからDynamoDB Localへの安全なデータ移行", html)

        self.assertIn('id="reservation-list-body"', rendered_pages["reservations"])
        self.assertNotIn('id="home-reservation-list-body"', rendered_pages["home"])
        self.assertIn('id="home-week-schedule"', rendered_pages["home"])
        self.assertIn('id="home-week-message"', rendered_pages["home"])
        home_content = rendered_pages["home"].split('<div id="page-home"', 1)[1]
        first_card = home_content.split('<section class="card">', 1)[1].split("</section>", 1)[0]
        self.assertIn("<h1>今週のスケジュール</h1>", first_card)
        self.assertNotIn("<h1>予約状況</h1>", rendered_pages["home"])
        self.assertLess(
            rendered_pages["reservations"].index('id="reservation-booking"'),
            rendered_pages["reservations"].index('id="reservation-list"'),
        )
        self.assertNotIn('class="capabilities"', rendered_pages["home"])
        self.assertIn('id="reservation-race-test"', rendered_pages["reservations"])
        self.assertIn(
            'id="race-quick-button" type="button" class="secondary" data-attempts="50" data-concurrency="50"',
            rendered_pages["reservations"],
        )
        self.assertIn('id="race-attempts" type="number" min="2" max="500" value="100"', rendered_pages["reservations"])
        self.assertIn('id="race-concurrency" type="number" min="1" max="100" value="100"', rendered_pages["reservations"])
        self.assertIn('id="products-load-test"', rendered_pages["reservations"])
        self.assertIn('id="load-test-history"', rendered_pages["reservations"])
        self.assertIn('id="local-status"', rendered_pages["connections"])
        self.assertNotIn('id="local-status"', rendered_pages["home"])
        for status_id in ("local-status", "source-status", "go-status", "run-status"):
            self.assertIn(f'id="{status_id}"', rendered_pages["connections"])

        self.assertIn("attribute_not_exists(#slot)", (dashboard.ROOT / "py" / "reservations.py").read_text(encoding="utf-8"))
        self.assertIn("Goで同じ枠への同時アクセスを検証", rendered_pages["reservations"])
        self.assertIn("MigratedCustomers", rendered_pages["migration"])
        self.assertIn("loadExperiments", (dashboard.ROOT / "static" / "dashboard.js").read_text(encoding="utf-8"))
        self.assertIn("機能の詳細はこのREADMEにまとめています", (dashboard.ROOT / "README.md").read_text(encoding="utf-8"))
        migration_page = rendered_pages["migration"]
        self.assertIn('id="migration-experiment-empty"', migration_page)
        self.assertIn('id="reservation-migration-experiment-empty"', migration_page)
        self.assertEqual(migration_page.count("関連付けられるノートがありません。"), 2)
        self.assertIn(
            'href="/experiments.html?source=migration&amp;selector=migration-experiment#experiment-form"',
            migration_page,
        )
        self.assertIn(
            'href="/experiments.html?source=migration&amp;selector=reservation-migration-experiment#experiment-form"',
            migration_page,
        )
        reservations_page = rendered_pages["reservations"]
        for selector_id in (
            "reservation-booking-experiment",
            "reservation-experiment",
            "load-experiment",
        ):
            self.assertIn(
                f'&amp;selector={selector_id}#experiment-form"', reservations_page
            )
        experiment_page = rendered_pages["experiments"]
        self.assertIn('<option value="reservation">予約・Go予約競合・予約台帳移行</option>', experiment_page)
        self.assertIn('id="experiment-create-context"', experiment_page)
        dashboard_js = (dashboard.ROOT / "static" / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn(
            'addListener("race-quick-button", "click", startReservationRaceQuickTest)',
            dashboard_js,
        )
        self.assertIn(
            'document.getElementById("race-attempts").value = button.dataset.attempts',
            dashboard_js,
        )
        self.assertIn(
            'document.getElementById("race-concurrency").value = button.dataset.concurrency',
            dashboard_js,
        )
        self.assertIn("await startReservationRaceTest();", dashboard_js)
        self.assertIn('addListener("race-button", "click", startReservationRaceTest)', dashboard_js)
        self.assertIn('metric("期待値"', dashboard_js)
        self.assertIn('metric("実測値"', dashboard_js)
        self.assertIn("二重予約はありません（期待どおり）", dashboard_js)
        self.assertIn(
            "if (raceQuickButton) raceQuickButton.disabled = state.running || !state.go_available",
            dashboard_js,
        )
        for selector_id, activity in (
            ("migration-experiment", "migration"),
            ("reservation-migration-experiment", "reservation"),
        ):
            self.assertIn(f'["{selector_id}", "{activity}"', dashboard_js)
        self.assertIn("experiment.status === \"planned\"", dashboard_js)
        self.assertIn("検証ノートをMarkdownでダウンロード（.md）", dashboard_js)

    def test_home_day_schedule_scrolls_at_five_reservations(self) -> None:
        dashboard_js = (dashboard.ROOT / "static" / "dashboard.js").read_text(encoding="utf-8")
        dashboard_css = (dashboard.ROOT / "static" / "dashboard.css").read_text(encoding="utf-8")

        threshold = re.search(r"const isScrollable = entries\.length >= (\d+)", dashboard_js)
        self.assertIsNotNone(threshold)
        self.assertFalse(4 >= int(threshold.group(1)))
        self.assertTrue(5 >= int(threshold.group(1)))
        self.assertIn('const listClass = isScrollable ? \' class="is-scrollable"\' : ""', dashboard_js)
        self.assertIn('const listTabIndex = isScrollable ? \' tabindex="0"\' : ""', dashboard_js)
        self.assertRegex(
            dashboard_css,
            r"\.week-day ul\.is-scrollable\s*\{[^}]*max-height:\s*220px;[^}]*overflow-y:\s*auto;",
        )

    def test_reservation_status_legend_and_overlap_warning_are_present(self) -> None:
        reservation_html = (dashboard.ROOT / "reservations.html").read_text(encoding="utf-8")
        dashboard_js = (dashboard.ROOT / "static" / "dashboard.js").read_text(encoding="utf-8")
        dashboard_css = (dashboard.ROOT / "static" / "dashboard.css").read_text(encoding="utf-8")

        self.assertIn('class="reservation-legend"', reservation_html)
        self.assertIn("空き：選択できます", reservation_html)
        self.assertIn("予約済み：グレーで選択できません", reservation_html)
        self.assertIn("予約時間の重なり", reservation_html)
        self.assertIn('reservation || overlapping || isPast || appRunning ? " disabled" : ""', dashboard_js)
        self.assertIn('if (response.status === 409)', dashboard_js)
        self.assertIn("別の空き時間を選んでください", dashboard_js)
        self.assertIn("function findOverlappingReservationIndexes", dashboard_js)
        self.assertIn("if (left.resource_id !== right.resource_id || left.date !== right.date)", dashboard_js)
        self.assertIn("if (leftStart < rightEnd && rightStart < leftEnd)", dashboard_js)
        self.assertIn("reservation-warning-badge", dashboard_js)
        self.assertIn("overlap-warning", dashboard_js)
        self.assertIn(".reservation-legend", dashboard_css)
        self.assertIn(".slot-option.warning", dashboard_css)

    def test_dashboard_pages_and_shared_assets_are_served(self) -> None:
        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        try:
            with patch.object(dashboard, "PORT", port):
                for route, page in (
                    ("/", "home"),
                    ("/index.html", "home"),
                    ("/dashboard.html", "home"),
                    ("/connections.html", "connections"),
                    ("/reservations.html", "reservations"),
                    ("/migration.html", "migration"),
                    ("/experiments.html", "experiments"),
                ):
                    with urlopen(f"http://{dashboard.HOST}:{port}{route}") as response:
                        body = response.read().decode("utf-8")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers["Content-Type"], "text/html; charset=utf-8")
                        self.assertIn(f'<body data-page="{page}">', body)

                for route, content_type in (
                    ("/static/dashboard.css", "text/css; charset=utf-8"),
                    ("/static/experiment-navigation.js", "text/javascript; charset=utf-8"),
                    ("/static/dashboard.js", "text/javascript; charset=utf-8"),
                ):
                    with urlopen(f"http://{dashboard.HOST}:{port}{route}") as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers["Content-Type"], content_type)
                        self.assertGreater(int(response.headers["Content-Length"]), 0)

                with self.assertRaises(HTTPError) as error:
                    urlopen(f"http://{dashboard.HOST}:{port}/static/not-found.js")
                self.assertEqual(error.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()


class RenderEntrypointTests(unittest.TestCase):
    def test_dynamodb_local_uses_supported_persistent_storage_options(self) -> None:
        entrypoint = (dashboard.ROOT / "scripts" / "render-entrypoint.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn("-sharedDb", entrypoint)
        self.assertIn('-dbPath "$APP_DATA_DIR"', entrypoint)
        self.assertNotRegex(entrypoint, r"(?m)^\s*-host(?:\s|$)")


class DashboardPublicAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self._close_server)
        self.port_patch = patch.object(dashboard, "PORT", self.port)
        self.port_patch.start()
        self.addCleanup(self.port_patch.stop)

    def _close_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_production_pages_and_status_api_are_available_without_login(self) -> None:
        environment = {"APP_ENV": "production"}
        with patch.dict("os.environ", environment, clear=False):
            with patch.dict("os.environ", {"RENDER_EXTERNAL_HOSTNAME": "demo.onrender.com"}):
                with urlopen(
                    Request(
                        f"http://{dashboard.HOST}:{self.port}/",
                        headers={"Host": "demo.onrender.com"},
                    )
                ) as response:
                    self.assertEqual(response.status, 200)
                with urlopen(
                    Request(
                        f"http://{dashboard.HOST}:{self.port}/api/status",
                        headers={"Host": "demo.onrender.com"},
                    )
                ) as response:
                    self.assertEqual(response.status, 200)
                with urlopen(f"http://{dashboard.HOST}:{self.port}/healthz") as response:
                    self.assertEqual(json.loads(response.read()), {"status": "ok"})

    def test_render_host_and_origin_are_checked_for_public_mutations(self) -> None:
        environment = {
            "RENDER": "true",
            "APP_ENV": "production",
            "RENDER_EXTERNAL_HOSTNAME": "demo.onrender.com",
        }
        with TemporaryDirectory() as temporary_directory, patch.dict(
            "os.environ", environment, clear=False
        ), patch.object(
            dashboard, "EXPERIMENTS_JSON", Path(temporary_directory) / "experiments.json"
        ):
            payload = {
                "title": "公開デモの確認",
                "activity": "reservation",
                "problem": "予約の動作を確認する",
                "hypothesis": "ログインなしでアクセスできる",
                "conditions": "Render上の公開デモ",
                "expected_result": "同一Originから操作できる",
            }
            request = Request(
                f"http://{dashboard.HOST}:{self.port}/api/experiments",
                data=json.dumps(payload).encode(),
                headers={
                    "Host": "demo.onrender.com",
                    "Origin": "https://demo.onrender.com",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urlopen(request) as response:
                self.assertEqual(response.status, 201)

            request_without_origin = Request(
                f"http://{dashboard.HOST}:{self.port}/api/experiments",
                data=json.dumps(payload).encode(),
                headers={
                    "Host": "demo.onrender.com",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with self.assertRaises(HTTPError) as denied:
                urlopen(request_without_origin)
            self.assertEqual(denied.exception.code, 403)

            untrusted_host = Request(
                f"http://{dashboard.HOST}:{self.port}/",
                headers={"Host": "attacker.example"},
            )
            with self.assertRaises(HTTPError) as denied:
                urlopen(untrusted_host)
            self.assertEqual(denied.exception.code, 403)

    def test_expensive_tests_are_disabled_for_public_demo(self) -> None:
        environment = {
            "RENDER": "true",
            "APP_ENV": "production",
            "RENDER_EXTERNAL_HOSTNAME": "demo.onrender.com",
        }
        with patch.dict("os.environ", environment, clear=False):
            for route in (
                "/api/actions/load-test",
                "/api/actions/reservation-race",
                "/api/reservation-race/00000000-0000-0000-0000-000000000001/attempt",
            ):
                request = Request(
                    f"http://{dashboard.HOST}:{self.port}{route}",
                    data=b"{}",
                    headers={
                        "Host": "demo.onrender.com",
                        "Origin": "https://demo.onrender.com",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with self.subTest(route=route), self.assertRaises(HTTPError) as denied:
                    urlopen(request)
                self.assertEqual(denied.exception.code, 403)

    def test_public_deployment_does_not_require_demo_credentials(self) -> None:
        with patch.dict(
            "os.environ",
            {"RENDER": "true", "RENDER_EXTERNAL_HOSTNAME": "demo.onrender.com"},
            clear=True,
        ):
            dashboard._validate_runtime_configuration()

    def test_public_deployment_still_requires_a_configured_hostname(self) -> None:
        with patch.dict("os.environ", {"RENDER": "true"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "RENDER_EXTERNAL_HOSTNAME"):
                dashboard._validate_runtime_configuration()


class ExperimentNotesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        patcher = patch.object(
            dashboard, "EXPERIMENTS_JSON", Path(self.temp_dir.name) / "experiments.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def payload() -> dict[str, str]:
        return {
            "title": "同時実行数を比較",
            "activity": "load-test",
            "problem": "目標RPSに届かず、条件ごとの差が分からない",
            "hypothesis": "同時実行数を下げると成功率が上がる",
            "conditions": "目標100 RPS、同じ商品データ",
            "expected_result": "成功率とP95の差を確認できる",
        }

    def test_records_runs_and_closes_reviewed_note(self) -> None:
        experiment = dashboard._create_experiment(self.payload())
        dashboard._record_experiment_activity(
            experiment["id"],
            "load-test",
            "テストを開始",
            "条件を確認しました。",
            {"completed": 0, "total": 10},
        )

        self.assertEqual(experiment["status"], "planned")
        self.assertEqual(
            dashboard._validate_experiment_for_action(
                experiment["id"], "load-test"
            ),
            experiment["id"],
        )
        with self.assertRaisesRegex(ValueError, "一致しません"):
            dashboard._validate_experiment_for_action(
                experiment["id"], "migrate"
            )

        dashboard._record_experiment_run(
            experiment["id"],
            "load-test",
            {
                "status": "succeeded",
                "history_id": "history-1",
                "successful_requests_per_second": 80.0,
            },
        )
        reviewed = dashboard._update_experiment_reflection(
            experiment["id"],
            {
                "observation": "同時実行数を下げると成功率が改善した。",
                "next_action": "同じ条件でP95も比較する。",
            },
        )

        self.assertEqual(reviewed["status"], "reviewed")
        self.assertEqual(reviewed["runs"][0]["history_id"], "history-1")
        self.assertEqual(reviewed["events"][0]["title"], "テストを開始")
        self.assertEqual(reviewed["events"][0]["counts"]["total"], 10)
        with self.assertRaisesRegex(ValueError, "振り返り済み"):
            dashboard._validate_experiment_for_action(
                experiment["id"], "load-test"
            )

    def test_records_reservation_and_conflict_details_in_note(self) -> None:
        payload = self.payload()
        payload["activity"] = "reservation"
        experiment = dashboard._create_experiment(payload)

        warning = dashboard._record_reservation_note(
            experiment["id"],
            "conflict",
            "予約枠の競合を拒否",
            "直前に同じ枠が予約されました。",
            {
                "resource_id": "room-a",
                "date": "2026-12-18",
                "start_time": "10:00",
                "end_time": "11:00",
            },
        )

        updated = dashboard._list_experiments()[0]
        self.assertIsNone(warning)
        self.assertEqual(updated["events"][0]["title"], "予約枠の競合を拒否")
        self.assertEqual(updated["runs"][0]["status"], "conflict")
        self.assertEqual(updated["runs"][0]["resource_id"], "room-a")

    def test_activity_notes_are_accepted_by_their_matching_actions(self) -> None:
        reservation_payload = self.payload()
        reservation_payload["activity"] = "reservation"
        reservation_note = dashboard._create_experiment(reservation_payload)
        for action in (
            "reservation-booking",
            "reservation-race",
            "reservation-dry-run",
            "reservation-migrate",
        ):
            self.assertEqual(
                dashboard._validate_experiment_for_action(
                    reservation_note["id"], action
                ),
                reservation_note["id"],
            )

        migration_note = dashboard._create_experiment(self.payload() | {"activity": "migration"})
        for action in ("dry-run", "migrate"):
            self.assertEqual(
                dashboard._validate_experiment_for_action(
                    migration_note["id"], action
                ),
                migration_note["id"],
            )
        with self.assertRaisesRegex(ValueError, "一致しません"):
            dashboard._validate_experiment_for_action(
                migration_note["id"], "reservation-migrate"
            )

    def test_experiment_markdown_export_includes_notes_results_and_safe_filename(self) -> None:
        payload = self.payload()
        payload["title"] = "../計測ノート\r\nX-Injected: true"
        experiment = dashboard._create_experiment(payload)
        empty_markdown = dashboard._experiment_markdown(experiment)
        self.assertIn("実行結果はまだありません。", empty_markdown)
        self.assertIn("実行記録はありません。", empty_markdown)
        self.assertIn("未入力", empty_markdown)
        dashboard._record_experiment_activity(
            experiment["id"],
            "migration",
            "検証 <script>",
            "進捗 | 続行",
            {"processed": 2},
        )
        dashboard._record_experiment_run(
            experiment["id"],
            "migrate",
            {
                "status": "succeeded",
                "details": ["移行済み `値`", "```"],
                "row_count_matches": True,
            },
        )

        markdown = dashboard._experiment_markdown(dashboard._list_experiments()[0])
        filename = dashboard._experiment_report_filename(experiment)
        self.assertIn("解決したい課題", markdown)
        self.assertIn("関連する実行結果", markdown)
        self.assertIn("row_count_matches", markdown)
        self.assertIn("振り返り", markdown)
        self.assertIn("未入力", markdown)
        self.assertIn("````json", markdown)
        self.assertIn(r"\.\./計測ノート", markdown)
        self.assertIn("&lt;script&gt;", markdown)
        self.assertIn(r"\|", markdown)
        self.assertNotIn("\r", filename)
        self.assertNotIn("/", filename)
        self.assertNotIn("\\", filename)
        self.assertRegex(filename, r"^experiment-.*-[0-9a-f-]{36}\.md$")

    def test_experiment_report_api_downloads_markdown_without_mutating_json(self) -> None:
        payload = self.payload()
        payload["title"] = "検証ノート"
        experiment = dashboard._create_experiment(payload)
        dashboard._record_experiment_run(
            experiment["id"],
            "migrate",
            {"status": "succeeded", "source_rows": 3},
        )
        stored_before = dashboard.EXPERIMENTS_JSON.read_bytes()
        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        try:
            with patch.object(dashboard, "PORT", port):
                with urlopen(
                    f"http://{dashboard.HOST}:{port}/api/experiments/"
                    f"{experiment['id']}/report"
                ) as response:
                    report = response.read().decode("utf-8")
                    self.assertEqual(response.headers["Content-Type"], "text/markdown; charset=utf-8")
                    self.assertIn("attachment;", response.headers["Content-Disposition"])
                    self.assertIn("filename=", response.headers["Content-Disposition"])
                    self.assertIn("source_rows", report)
                    self.assertIn("3", report)

                with self.assertRaises(HTTPError) as error:
                    urlopen(
                        f"http://{dashboard.HOST}:{port}/api/experiments/"
                        "not-a-uuid/report"
                    )
                self.assertEqual(error.exception.code, 404)
            self.assertEqual(dashboard.EXPERIMENTS_JSON.read_bytes(), stored_before)
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()

    def test_experiment_api_creates_lists_and_updates_reflection(self) -> None:
        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        try:
            with patch.object(dashboard, "PORT", port):
                request = urlopen(
                    Request(
                        f"http://{dashboard.HOST}:{port}/api/experiments",
                        data=json.dumps(self.payload()).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                )
                created = json.loads(request.read())
                self.assertEqual(request.status, 201)
                experiment_id = created["experiment"]["id"]

                with urlopen(
                    f"http://{dashboard.HOST}:{port}/api/experiments"
                ) as response:
                    listing = json.loads(response.read())
                self.assertEqual(listing["experiments"][0]["id"], experiment_id)

                reflection = Request(
                    f"http://{dashboard.HOST}:{port}/api/experiments/"
                    f"{experiment_id}/reflection",
                    data=json.dumps(
                        {
                            "observation": "計画条件を確認した。",
                            "next_action": "ドライランを実行する。",
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(reflection) as response:
                    updated = json.loads(response.read())
                self.assertEqual(updated["experiment"]["status"], "planned")
                self.assertEqual(updated["experiment"]["next_action"], "ドライランを実行する。")

                worker_started = threading.Event()
                run_action = Mock(side_effect=lambda *args: worker_started.set())
                load_test_request = Request(
                    f"http://{dashboard.HOST}:{port}/api/actions/load-test",
                    data=json.dumps(
                        {
                            "product_name": "ノート",
                            "price_yen": 300,
                            "target_rps": 10,
                            "concurrency": 2,
                            "experiment_id": experiment_id,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with (
                    patch.object(dashboard, "PORT", port),
                    patch.object(dashboard, "_state", {"running": False}),
                    patch.object(dashboard.shutil, "which", return_value="go.exe"),
                    patch.object(dashboard, "_get_products_table"),
                    patch.object(dashboard, "_run_action", run_action),
                ):
                    with urlopen(load_test_request) as response:
                        self.assertEqual(response.status, 202)
                    self.assertTrue(worker_started.wait(timeout=2))
                self.assertEqual(run_action.call_args.args[0], "load-test")
                self.assertEqual(run_action.call_args.args[2], experiment_id)
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()


class SourcePreparationTests(unittest.TestCase):
    def test_existing_source_is_reused_without_overwriting(self) -> None:
        with TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "source.sqlite"
            dashboard.seed_source(source_path)
            original_contents = source_path.read_bytes()

            message = dashboard._prepare_source(source_path)

            self.assertIn("12件", message)
            self.assertIn("上書きはしていません", message)
            self.assertEqual(source_path.read_bytes(), original_contents)

    def test_invalid_existing_source_is_not_reported_as_ready(self) -> None:
        with TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "source.sqlite"
            source_path.write_text("not a SQLite database", encoding="utf-8")

            with self.assertRaises(sqlite3.DatabaseError):
                dashboard._prepare_source(source_path)


class ProductPayloadTests(unittest.TestCase):
    def test_accepts_trimmed_name_and_integer_yen(self) -> None:
        self.assertEqual(
            _validate_product_payload({"product_name": "  ノート ", "price_yen": 300}),
            ("ノート", 300),
        )

    def test_rejects_extra_system_generated_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "商品名と価格"):
            _validate_product_payload(
                {"product_name": "ノート", "price_yen": 300, "id": "user-set"}
            )

    def test_rejects_fractional_yen(self) -> None:
        with self.assertRaisesRegex(ValueError, "整数"):
            _validate_product_payload({"product_name": "ノート", "price_yen": 300.5})

    @patch("dashboard._recent_products", [])
    @patch("dashboard._products_client.put_item")
    @patch("dashboard._get_products_table")
    def test_create_product_generates_id_and_utc_timestamp(
        self, _ensure_table, put_item
    ) -> None:
        product = _create_product("ノート", 300)

        self.assertEqual(product["product_name"], "ノート")
        self.assertEqual(product["price_yen"], 300)
        UUID(product["id"])
        self.assertTrue(product["created_at"].endswith("Z"))
        datetime.fromisoformat(product["created_at"].replace("Z", "+00:00"))
        put_item.assert_called_once()


class LoadConfigTests(unittest.TestCase):
    @patch("dashboard.shutil.which", return_value="go.exe")
    def test_accepts_ten_thousand_rps_profile(self, _which) -> None:
        config = _validate_load_config(
            {
                "product_name": "ノート",
                "price_yen": 300,
                "target_rps": 10_000,
                "concurrency": 512,
            }
        )
        self.assertEqual(config["target_rps"], 10_000)
        self.assertEqual(config["concurrency"], 512)

    def test_prebuilt_go_runner_is_available_without_go_toolchain(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            binary = Path(temporary_directory) / "loadtest"
            binary.write_bytes(b"test runner")
            with patch.object(dashboard, "GO_LOADTEST_BINARY", str(binary)):
                self.assertTrue(dashboard._go_available())
                self.assertEqual(dashboard._go_command_prefix(), [str(binary)])

    @patch("dashboard.shutil.which", return_value="go.exe")
    def test_rejects_concurrency_above_safe_limit(self, _which) -> None:
        with self.assertRaisesRegex(ValueError, "同時実行数"):
            _validate_load_config(
                {
                    "product_name": "ノート",
                    "price_yen": 300,
                    "target_rps": 10_000,
                    "concurrency": 513,
                }
            )


class LoadHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        for name, value in (
            ("LOAD_TEST_HISTORY_JSON", root / "history.json"),
            ("LOAD_TEST_REPORT", root / "history.md"),
            ("LOAD_TEST_DETAILS_DIR", root / "details"),
            ("DYNAMODB_LOCAL_FILE", root / "local.db"),
        ):
            patcher = patch.object(dashboard, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def make_record(run_id: int) -> dict[str, object]:
        return {
            "id": f"run-{run_id}",
            "recorded_at": f"2026-12-14T13:{run_id:02}:00Z",
            "product_name": "ノート",
            "target_rps": 10_000,
            "concurrency": 512,
            "total": 10_000,
            "completed": 10_000,
            "succeeded": 9_999,
            "failed": 1,
            "elapsed_seconds": 2.0,
            "requests_per_second": 5_000.0,
            "successful_requests_per_second": 4_999.5,
            "average_latency_ms": 50.0,
            "p95_latency_ms": 90.0,
            "target_reached": False,
            "database_size_before_bytes": 100,
            "database_size_after_bytes": 200,
            "database_size_delta_bytes": 100,
        }

    @staticmethod
    def make_request_results() -> list[dict[str, object]]:
        return [
            {
                "number": 1,
                "product_name": "ノート",
                "price_yen": 300,
                "succeeded": True,
                "status_code": 201,
                "latency_ms": 8.5,
                "product_id": "created-id",
                "created_at": "2026-12-14T13:00:00Z",
            },
            {
                "number": 2,
                "product_name": "ノート",
                "price_yen": 300,
                "succeeded": False,
                "status_code": 400,
                "latency_ms": 2.0,
                "error": "invalid product",
            },
        ]

    def test_paginates_newest_results_in_groups_of_ten(self) -> None:
        for run_id in range(12):
            dashboard._save_load_test_result(
                self.make_record(run_id), self.make_request_results()
            )

        first_page = dashboard._load_test_history_page(10, 0)
        second_page = dashboard._load_test_history_page(10, 10)

        self.assertEqual(first_page["total"], 12)
        self.assertEqual(
            [record["id"] for record in first_page["results"]],
            [f"run-{run_id}" for run_id in range(11, 1, -1)],
        )
        self.assertTrue(first_page["has_next"])
        self.assertEqual(
            [record["id"] for record in second_page["results"]],
            ["run-1", "run-0"],
        )
        self.assertTrue(second_page["has_previous"])
        report = dashboard.LOAD_TEST_REPORT.read_text(encoding="utf-8")
        self.assertLess(report.index("run-11"), report.index("run-10"))

    def test_reports_markdown_and_local_database_storage_sizes(self) -> None:
        dashboard._save_load_test_result(
            self.make_record(1), self.make_request_results()
        )
        dashboard.DYNAMODB_LOCAL_FILE.write_bytes(b"local-db")
        dashboard.DYNAMODB_LOCAL_FILE.with_name("local.db-wal").write_bytes(b"wal")

        storage = dashboard._storage_sizes()

        self.assertEqual(storage["database_bytes"], len(b"local-db") + len(b"wal"))
        self.assertGreater(storage["history_markdown_bytes"], 0)
        self.assertGreater(storage["history_index_bytes"], 0)
        self.assertGreater(storage["detail_reports_bytes"], 0)
        self.assertEqual(
            storage["total_bytes"],
            storage["database_bytes"]
            + storage["history_markdown_bytes"]
            + storage["history_index_bytes"]
            + storage["detail_reports_bytes"],
        )

    def test_details_report_contains_success_and_failure_request_data(self) -> None:
        record = self.make_record(1)
        dashboard._save_load_test_result(record, self.make_request_results())

        report_path = dashboard.LOAD_TEST_DETAILS_DIR / "run-1.md"
        report = report_path.read_text(encoding="utf-8")

        self.assertIn("成功", report)
        self.assertIn("失敗", report)
        self.assertIn('"product_name":"ノート","price_yen":300', report)
        self.assertIn("created-id", report)
        self.assertIn("invalid product", report)

    def test_rejects_invalid_page_size(self) -> None:
        with self.assertRaisesRegex(ValueError, "表示件数"):
            dashboard._load_test_history_page(11, 0)

    def test_history_endpoint_returns_pages_and_rejects_oversized_page(self) -> None:
        record = self.make_record(1)
        record["id"] = str(UUID("00000000-0000-0000-0000-000000000001"))
        dashboard._save_load_test_result(record, self.make_request_results())
        server = dashboard.DashboardHTTPServer(
            (dashboard.HOST, 0), dashboard.DashboardHandler
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        try:
            with patch.object(dashboard, "PORT", port):
                with urlopen(
                    f"http://{dashboard.HOST}:{port}/api/load-tests?limit=10&offset=0"
                ) as response:
                    page = json.loads(response.read())
                    self.assertEqual(response.status, 200)
                self.assertEqual(page["total"], 1)
                self.assertEqual(page["results"][0]["id"], record["id"])
                with self.assertRaises(HTTPError) as error:
                    urlopen(
                        f"http://{dashboard.HOST}:{port}/api/load-tests?limit=11&offset=0"
                    )
                self.assertEqual(error.exception.code, 400)
                report_url = (
                    f"http://{dashboard.HOST}:{port}/api/load-tests/"
                    f"{record['id']}/report"
                )
                with urlopen(report_url) as response:
                    self.assertIn("inline", response.headers["Content-Disposition"])
                    self.assertIn("負荷テスト詳細レポート", response.read().decode("utf-8"))
                with urlopen(report_url + "?download=1") as response:
                    self.assertIn("attachment", response.headers["Content-Disposition"])
                with self.assertRaises(HTTPError) as error:
                    urlopen(
                        f"http://{dashboard.HOST}:{port}/api/load-tests/"
                        "not-a-uuid/report"
                    )
                self.assertEqual(error.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()


if __name__ == "__main__":
    unittest.main()
