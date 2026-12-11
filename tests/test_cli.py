"""CLI + alerts tests with the data layer and risk engine mocked out.

The CLI imports ``MetagraphedClient`` / ``assess_uid`` / ... by name, so
patching those names on ``uid_radar.cli`` isolates this module completely:
no network, no fixtures on disk, no dependence on sibling modules.
"""

import contextlib
import io
import json
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from uid_radar import alerts, cli


@dataclass
class FakeReport:
    netuid: int = 64
    uid: int = 123
    hotkey: str = "5FakeHotkeyAddressForTests1111111111111111111"
    level: str = "DANGER"
    incentive: float = 0.000266
    incentive_rank_from_bottom: int = 12
    eligible_count: int = 238
    danger_zone_size: int = 16
    safety_margin: float = -0.000146
    immunity_blocks_left: int = 0
    immunity_eta_hours: float = 0.0
    percentile: float = 5.0
    reasons: list = field(default_factory=lambda: [
        "rank #12 from bottom is inside the danger zone (bottom 16)",
    ])


def fake_snapshot():
    neurons = [
        SimpleNamespace(uid=123, hotkey=FakeReport.hotkey, incentive=0.000266,
                        registered_at_block=1000, is_burn_uid=False,
                        is_immunity_period=False),
        SimpleNamespace(uid=17, hotkey="5ImmuneHotkeyForTests111111111111111111111",
                        incentive=0.0, registered_at_block=6123000,
                        is_burn_uid=False, is_immunity_period=True),
    ]
    by_uid = {n.uid: n for n in neurons}
    by_hotkey = {n.hotkey: n for n in neurons}
    return SimpleNamespace(
        netuid=64,
        block_number=6123456,
        captured_at="2026-12-11T09:00:00Z",
        neurons=neurons,
        hyperparams=SimpleNamespace(
            immunity_period=7200, tempo=360, min_burn_tao=0.05,
            max_burn_tao=100.0, activity_cutoff=5000,
            registration_allowed=True,
        ),
        burn_tao=0.4123,
        neuron=lambda uid: by_uid.get(uid),
        by_hotkey=lambda hotkey: by_hotkey.get(hotkey),
    )


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.snapshot = fake_snapshot()
        self.client = mock.Mock()
        self.client.snapshot.return_value = self.snapshot
        self.client.burn_history.return_value = [
            SimpleNamespace(observed_at="2026-12-10T00:00:00Z", burn_tao=0.9),
            SimpleNamespace(observed_at="2026-12-11T00:00:00Z", burn_tao=0.4123),
        ]
        patchers = [
            mock.patch.object(cli, "MetagraphedClient", return_value=self.client),
            mock.patch.object(cli, "assess_uid",
                              return_value=FakeReport()),
            mock.patch.object(cli, "danger_zone",
                              return_value=[FakeReport(uid=201, level="CRITICAL",
                                                       incentive_rank_from_bottom=1),
                                            FakeReport()]),
            mock.patch.object(cli, "what_if", return_value={
                "current_incentive": 0.000266,
                "needed_incentive": 0.00083,
                "delta": 0.000564,
                "needed_rank_from_bottom": 33,
                "explanation": "Reach incentive 0.00083 to exit the watch band.",
            }),
            mock.patch.object(cli, "registration_window", return_value={
                "current": 0.4123, "min_7d": 0.31, "max_7d": 0.92,
                "median_7d": 0.45, "percentile_of_current": 38.0,
                "trend": "falling", "advice": "Below the 7d median; ok to register.",
            }),
            mock.patch.object(cli, "subnet_pressure", return_value={
                "neuron_count": 256, "max_uids": 256, "is_full": True,
                "zero_incentive_eligible": 41, "immune_count": 9,
                "recent_deregistrations": None,
                "churn_note": "Subnet is full.",
            }),
            mock.patch.object(cli, "immunity_remaining_blocks",
                              side_effect=lambda n, hp, blk: max(
                                  0, n.registered_at_block
                                  + hp.immunity_period - blk)),
        ]
        self.mocks = {}
        for patcher in patchers:
            started = patcher.start()
            self.addCleanup(patcher.stop)
            self.mocks[patcher.attribute] = started

    def run_cli(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()


class TestParsing(CliTestCase):
    def test_help_exits_zero(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)

    def test_no_command_is_error_3(self):
        code, _, stderr = self.run_cli([])
        self.assertEqual(code, 3)
        self.assertIn("check", stderr)

    def test_check_requires_uid_or_hotkey(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["check", "--netuid", "64"])
        self.assertEqual(ctx.exception.code, 3)  # not argparse's default 2

    def test_uid_and_hotkey_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["check", "--netuid", "64", "--uid", "1",
                          "--hotkey", "5abc"])
        self.assertEqual(ctx.exception.code, 3)

    def test_negative_netuid_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["danger", "--netuid", "-1"])
        self.assertEqual(ctx.exception.code, 3)

    def test_global_flags_work_before_subcommand(self):
        code, out, _ = self.run_cli(
            ["--json", "check", "--netuid", "64", "--uid", "123"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["level"], "DANGER")


class TestCheck(CliTestCase):
    def test_exit_codes_by_level(self):
        expected = {"CRITICAL": 2, "DANGER": 2, "WATCH": 1,
                    "SAFE": 0, "IMMUNE": 0}
        for level, code_expected in expected.items():
            with self.subTest(level=level):
                self.mocks["assess_uid"].return_value = FakeReport(level=level)
                code, out, _ = self.run_cli(
                    ["check", "--netuid", "64", "--uid", "123"])
                self.assertEqual(code, code_expected)
                self.assertIn(f"[{level}]", out)
                self.assertNotIn("\033[", out)  # no colour by default

    def test_human_card_contents(self):
        code, out, _ = self.run_cli(["check", "--netuid", "64", "--uid", "123"])
        self.assertEqual(code, 2)
        for fragment in ("SN64 UID 123", "#12 from bottom of 238 eligible",
                         "danger zone: bottom 16", "Immunity      expired",
                         "whatif --netuid 64 --uid 123"):
            self.assertIn(fragment, out)

    def test_color_flag_adds_ansi(self):
        _, out, _ = self.run_cli(
            ["check", "--netuid", "64", "--uid", "123", "--color"])
        self.assertIn("\033[", out)

    def test_json_structure(self):
        code, out, _ = self.run_cli(
            ["check", "--netuid", "64", "--uid", "123", "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(out)
        for key in ("netuid", "uid", "hotkey", "level", "incentive",
                    "incentive_rank_from_bottom", "eligible_count",
                    "danger_zone_size", "safety_margin",
                    "immunity_blocks_left", "percentile", "reasons",
                    "block_number"):
            self.assertIn(key, payload)
        self.assertEqual(payload["block_number"], 6123456)

    def test_hotkey_resolution(self):
        code, _, _ = self.run_cli(
            ["check", "--netuid", "64", "--hotkey", FakeReport.hotkey])
        self.assertEqual(code, 2)
        self.mocks["assess_uid"].assert_called_once_with(
            self.snapshot, 123, danger_zone=16)

    def test_unknown_hotkey_is_error_3(self):
        code, out, stderr = self.run_cli(
            ["check", "--netuid", "64", "--hotkey", "5Nope"])
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("not found", stderr)

    def test_offline_flag_reaches_client(self):
        self.run_cli(["check", "--netuid", "64", "--uid", "123",
                      "--offline", "fixtures/"])
        self.mocks["MetagraphedClient"].assert_called_once_with(
            offline_fixture_dir="fixtures/")

    def test_data_error_is_exit_3(self):
        self.client.snapshot.side_effect = cli.RadarDataError("api down")
        code, out, stderr = self.run_cli(
            ["check", "--netuid", "64", "--uid", "123", "--json"])
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertEqual(json.loads(stderr)["error"], "api down")


class TestDangerCostWhatif(CliTestCase):
    def test_danger_table(self):
        code, out, _ = self.run_cli(["danger", "--netuid", "64", "--top", "2"])
        self.assertEqual(code, 0)
        self.assertIn("Danger zone - SN64", out)
        self.assertIn("[CRITICAL]", out)
        self.assertIn("UID", out)
        self.mocks["danger_zone"].assert_called_once_with(self.snapshot, size=2)

    def test_danger_json(self):
        code, out, _ = self.run_cli(["danger", "--netuid", "64", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(len(payload["danger_zone"]), 2)
        self.assertEqual(payload["pressure"]["neuron_count"], 256)

    def test_cost_human_and_json(self):
        code, out, _ = self.run_cli(["cost", "--netuid", "64"])
        self.assertEqual(code, 0)
        self.assertIn("0.4123 TAO", out)
        self.assertIn("falling", out)
        self.assertIn("Below the 7d median", out)

        code, out, _ = self.run_cli(["cost", "--netuid", "64", "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["burn_tao"], 0.4123)
        self.assertEqual(payload["window"]["trend"], "falling")
        self.assertEqual(payload["history_points"], 2)

    def test_cost_survives_history_failure(self):
        self.client.burn_history.side_effect = cli.RadarDataError("no history")
        code, out, _ = self.run_cli(["cost", "--netuid", "64"])
        self.assertEqual(code, 0)
        self.assertIn("0.4123 TAO", out)
        self.assertIn("unavailable", out)

    def test_whatif(self):
        code, out, _ = self.run_cli(
            ["whatif", "--netuid", "64", "--uid", "123", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["needed_incentive"], 0.00083)
        self.assertEqual(payload["target_level"], "SAFE")
        self.mocks["what_if"].assert_called_once_with(
            self.snapshot, 123, target_level="SAFE")


class TestWatch(CliTestCase):
    def write_watchlist(self, entries):
        tmp = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(entries, tmp)
        tmp.close()
        self.addCleanup(Path(tmp.name).unlink, missing_ok=True)
        return tmp.name

    def test_watch_summary_and_worst_exit(self):
        path = self.write_watchlist([
            {"netuid": 64, "uid": 123, "label": "miner-a"},
            {"netuid": 64, "uid": 17, "label": "miner-b"},
            {"netuid": 1, "uid": 5, "label": "miner-c"},
        ])
        self.mocks["assess_uid"].side_effect = [
            FakeReport(level="SAFE", uid=123),
            FakeReport(level="WATCH", uid=17),
            FakeReport(level="CRITICAL", uid=5, netuid=1),
        ]
        code, out, _ = self.run_cli(["watch", "--file", path])
        self.assertEqual(code, 2)  # worst level wins
        self.assertIn("miner-a", out)
        self.assertIn("worst = CRITICAL", out)
        # One snapshot fetch per subnet, not per entry.
        self.assertEqual(self.client.snapshot.call_count, 2)

    def test_watch_json_and_alert_file(self):
        path = self.write_watchlist([
            {"netuid": 64, "uid": 123, "label": "miner-a"},
            {"netuid": 64, "uid": 17, "label": "miner-b"},
        ])
        self.mocks["assess_uid"].side_effect = [
            FakeReport(level="DANGER", uid=123),
            FakeReport(level="SAFE", uid=17),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            alert_path = str(Path(tmp) / "alerts.json")
            code, out, _ = self.run_cli(
                ["watch", "--file", path, "--json",
                 "--alert-file", alert_path, "--alert-channel", "telegram"])
            self.assertEqual(code, 2)
            payload = json.loads(out)
            self.assertEqual(payload["summary"]["worst_level"], "DANGER")
            self.assertEqual(payload["summary"]["by_level"],
                             {"DANGER": 1, "SAFE": 1})
            self.assertEqual(payload["alerts_written"], 1)
            written = json.loads(Path(alert_path).read_text())
            self.assertEqual(len(written), 1)  # SAFE entry excluded
            self.assertEqual(written[0]["method"], "sendMessage")

    def test_watch_entry_error_is_exit_3_but_others_still_report(self):
        path = self.write_watchlist([
            {"netuid": 64, "uid": 123, "label": "miner-a"},
            {"netuid": 64, "hotkey": "5Missing", "label": "ghost"},
        ])
        code, out, stderr = self.run_cli(["watch", "--file", path])
        self.assertEqual(code, 3)
        self.assertIn("miner-a", out)
        self.assertIn("ghost", stderr)

    def test_watch_rejects_malformed_file(self):
        path = self.write_watchlist([{"label": "no-netuid"}])
        code, _, stderr = self.run_cli(["watch", "--file", path])
        self.assertEqual(code, 3)
        self.assertIn("netuid", stderr)


class TestExport(CliTestCase):
    def test_export_writes_dashboard_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "web" / "data.json"
            code, out, _ = self.run_cli(
                ["export", "--netuid", "64", "--out", str(out_path)])
            self.assertEqual(code, 0)
            self.assertIn("danger_zone=2", out)
            payload = json.loads(out_path.read_text())
            self.assertEqual(payload["netuid"], 64)
            self.assertEqual(payload["burn_tao"], 0.4123)
            self.assertEqual(payload["burn_window"]["trend"], "falling")
            self.assertEqual(len(payload["danger_zone"]), 2)
            self.assertEqual(len(payload["burn_points"]), 2)
            # UID 17 registered 456 blocks ago, immunity 7200 -> still immune.
            self.assertEqual(len(payload["immunity_watch"]), 1)
            self.assertEqual(payload["immunity_watch"][0]["uid"], 17)
            self.assertGreater(
                payload["immunity_watch"][0]["immunity_blocks_left"], 0)
            self.assertIn("assumptions", payload)

    def test_export_json_mode_prints_summary_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "data.json"
            code, out, _ = self.run_cli(
                ["export", "--netuid", "64", "--out", str(out_path), "--json"])
            self.assertEqual(code, 0)
            summary = json.loads(out)
            self.assertEqual(summary["danger_zone_count"], 2)
            self.assertTrue(out_path.exists())


class TestAlerts(unittest.TestCase):
    def test_generic_shape(self):
        payload = alerts.build_alert(FakeReport(), channel="generic")
        self.assertEqual(payload["type"], "uid_survival_radar.alert")
        self.assertEqual(payload["level"], "DANGER")
        self.assertEqual(payload["uid"], 123)
        self.assertIn("SN64 UID 123", payload["message"])
        self.assertEqual(payload["report"]["incentive_rank_from_bottom"], 12)
        json.dumps(payload)  # must be serialisable

    def test_webhook_shape(self):
        payload = alerts.build_alert(FakeReport(level="CRITICAL"),
                                     channel="webhook")
        self.assertEqual(payload["username"], "UID Survival Radar")
        self.assertIn("[CRITICAL]", payload["text"])
        embed = payload["embeds"][0]
        self.assertIn("CRITICAL", embed["title"])
        self.assertIsInstance(embed["color"], int)
        self.assertTrue(embed["fields"])

    def test_telegram_shape(self):
        payload = alerts.build_alert(FakeReport(), channel="telegram")
        self.assertEqual(payload["method"], "sendMessage")
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("[DANGER] SN64 UID 123", payload["text"])

    def test_dict_report_accepted(self):
        payload = alerts.build_alert(
            {"netuid": 1, "uid": 2, "level": "WATCH", "reasons": ["x"]})
        self.assertEqual(payload["netuid"], 1)

    def test_unknown_channel_rejected(self):
        with self.assertRaises(ValueError):
            alerts.build_alert(FakeReport(), channel="carrier-pigeon")


if __name__ == "__main__":
    unittest.main()
