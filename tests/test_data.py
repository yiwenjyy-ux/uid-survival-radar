"""Tests for the data layer (models + client + fixtures).

No network: ``urllib.request.urlopen`` is mocked with payloads shaped like
the real metagraph.sh responses verified live on 2026-12-11.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib import error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from uid_radar.data import (  # noqa: E402
    MetagraphedClient,
    RadarDataError,
    TaoStatsClient,
    load_fixture,
    save_fixture,
)
from uid_radar.models import Hyperparams, Neuron, SubnetSnapshot  # noqa: E402


def envelope(data):
    return {"ok": True, "schema_version": 1, "data": data, "meta": {}}


METAGRAPH = envelope(
    {
        "netuid": 64,
        "neuron_count": 2,
        "captured_at": "2026-12-11T09:12:48.000Z",
        "block_number": 9698013,
        "neurons": [
            {
                "uid": 0,
                "hotkey": "5HBVJB4RVZVt7F18qUMmu9k7YXovJB9pHDgG7GQ6fEB6325q",
                "coldkey": "5Evd4GxbBbTWsKPkWDhyfgn8M15UV7eTVAipVipVLPXvAZU8",
                "active": False,
                "validator_permit": False,
                "rank": None,
                "trust": 0,
                "validator_trust": 0,
                "consensus": 0,
                "incentive": 0,
                "dividends": 0,
                "emission_tao": 0,
                "stake_tao": 0,
                "registered_at_block": 9491635,
                "is_immunity_period": False,
                "axon": None,
                "axon_routable": None,
                "take": None,
                "is_burn_uid": False,
            },
            {
                "uid": 7,
                "hotkey": "5HotkeySeven",
                "coldkey": "5ColdkeySeven",
                "active": True,
                "validator_permit": False,
                "rank": 0.5,
                "incentive": 0.0123,
                "registered_at_block": 9690000,
                "is_immunity_period": True,
                "axon": {"ip": "1.2.3.4", "port": 8091},
                "is_burn_uid": False,
                # trust/dividends/etc. deliberately missing -> defaults
            },
        ],
    }
)

HYPERPARAMS = envelope(
    {
        "netuid": 64,
        "block_number": 9698013,
        "hyperparameters": {
            "immunity_period": 5000,
            "tempo": 360,
            "max_validators": 64,
            "min_burn_tao": 0.0005,
            "max_burn_tao": 100,
            "burn_half_life": 360,
            "burn_increase_mult": 1.26,
            "target_regs_per_interval": 1,
            "max_regs_per_block": 1,
            "registration_allowed": True,
            "activity_cutoff": 5000,
            "some_future_field": "kept-in-extra",
        },
    }
)

# Real shape verified live: data.burn_tao / data.block_number.
BURN = envelope(
    {"netuid": 64, "burn_tao": 0.0005, "block_number": 9698042,
     "queried_at": "2026-12-11T09:19:13.678Z"}
)

BURN_HISTORY = envelope(
    {
        "netuid": 64,
        "window": "7d",
        "current_burn_tao": 0.0005,
        "points": [  # API order: newest first
            {"observed_at": "2026-12-11T09:12:48.000Z", "burn_tao": 0.0005},
            {"observed_at": "2026-12-11T08:32:48.000Z", "burn_tao": 0.0007},
            {"observed_at": "2026-12-11T07:06:12.000Z", "burn_tao": 0.001},
        ],
    }
)

DEREGISTRATIONS = envelope(
    {"netuid": 64, "deregistrations": 1, "events": [{"uid": 105}]}
)

ROUTES = {
    "/subnets/64/metagraph": METAGRAPH,
    "/subnets/64/hyperparameters": HYPERPARAMS,
    "/subnets/64/burn": BURN,
    "/subnets/64/burn/history": BURN_HISTORY,
    "/subnets/64/deregistrations": DEREGISTRATIONS,
}


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_urlopen(req, timeout=None):
    url = req.full_url
    for suffix, payload in ROUTES.items():
        if url.endswith(suffix):
            return FakeResponse(payload)
    raise AssertionError(f"unexpected URL in test: {url}")


class EnvelopeParsingTest(unittest.TestCase):
    def test_snapshot_assembles_three_endpoints(self):
        client = MetagraphedClient()
        with mock.patch("uid_radar.data.request.urlopen", fake_urlopen):
            snap = client.snapshot(64)
        self.assertEqual(snap.netuid, 64)
        self.assertEqual(snap.block_number, 9698013)
        self.assertEqual(snap.captured_at, "2026-12-11T09:12:48.000Z")
        self.assertEqual(snap.neuron_count, 2)
        self.assertEqual(snap.burn_tao, 0.0005)
        self.assertEqual(snap.hyperparams.immunity_period, 5000)
        self.assertEqual(snap.hyperparams.burn_increase_mult, 1.26)
        self.assertEqual(
            snap.hyperparams.extra["some_future_field"], "kept-in-extra"
        )

    def test_neuron_lookup_and_null_tolerance(self):
        client = MetagraphedClient()
        with mock.patch("uid_radar.data.request.urlopen", fake_urlopen):
            snap = client.snapshot(64)
        n0 = snap.neuron(0)
        self.assertIsNone(n0.rank)
        self.assertIsNone(n0.axon)
        self.assertEqual(n0.registered_at_block, 9491635)
        n7 = snap.by_hotkey("5HotkeySeven")
        self.assertEqual(n7.uid, 7)
        self.assertEqual(n7.incentive, 0.0123)
        self.assertEqual(n7.trust, 0.0)  # missing field -> default
        self.assertTrue(n7.is_immunity_period)
        self.assertIsNone(snap.neuron(999))
        self.assertIsNone(snap.by_hotkey("5Nope"))

    def test_burn_history_oldest_first(self):
        client = MetagraphedClient()
        with mock.patch("uid_radar.data.request.urlopen", fake_urlopen):
            points = client.burn_history(64)
        self.assertEqual([p.burn_tao for p in points], [0.001, 0.0007, 0.0005])
        self.assertEqual(points[0].observed_at, "2026-12-11T07:06:12.000Z")

    def test_deregistrations_raw_payload(self):
        client = MetagraphedClient()
        with mock.patch("uid_radar.data.request.urlopen", fake_urlopen):
            payload = client.deregistrations(64)
        self.assertEqual(payload["deregistrations"], 1)
        self.assertEqual(payload["events"][0]["uid"], 105)

    def test_user_agent_sent(self):
        seen = {}

        def capture(req, timeout=None):
            seen["ua"] = req.get_header("User-agent")
            return fake_urlopen(req, timeout)

        with mock.patch("uid_radar.data.request.urlopen", capture):
            MetagraphedClient().snapshot(64)
        self.assertIn("uid-survival-radar", seen["ua"])


class FixtureRoundTripTest(unittest.TestCase):
    def _sample_snapshot(self):
        return SubnetSnapshot(
            netuid=19,
            block_number=9699000,
            captured_at="2026-12-11T10:00:00.000Z",
            neurons=[
                Neuron(uid=1, hotkey="5A", incentive=0.25, rank=None,
                       registered_at_block=9600000),
                Neuron(uid=2, hotkey="5B", incentive=0.0, is_burn_uid=True,
                       axon={"ip": "5.6.7.8", "port": 1}, take=0.1),
            ],
            hyperparams=Hyperparams.from_dict(
                {"immunity_period": 4096, "min_burn_tao": 0.001,
                 "future_knob": 42}
            ),
            burn_tao=0.001,
        )

    def test_round_trip_is_lossless(self):
        snap = self._sample_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            path = save_fixture(snap, Path(tmp) / "sn19_snapshot.json")
            loaded = load_fixture(path)
        self.assertEqual(loaded.to_dict(), snap.to_dict())
        self.assertEqual(loaded.hyperparams.extra["future_knob"], 42)
        self.assertIsNone(loaded.neuron(1).rank)
        self.assertTrue(loaded.neuron(2).is_burn_uid)

    def test_load_tolerates_wrappings(self):
        snap = self._sample_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            for name, payload in [
                ("wrapped.json", {"snapshot": snap.to_dict()}),
                ("envelope.json", envelope(snap.to_dict())),
            ]:
                path = Path(tmp) / name
                path.write_text(json.dumps(payload), encoding="utf-8")
                self.assertEqual(load_fixture(path).netuid, 19)

    def test_load_missing_or_bad_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RadarDataError):
                load_fixture(Path(tmp) / "nope.json")
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaises(RadarDataError):
                load_fixture(bad)


class OfflineModeTest(unittest.TestCase):
    def test_offline_reads_fixtures_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = SubnetSnapshot(netuid=64, block_number=123, burn_tao=0.5,
                                  neurons=[Neuron(uid=3, hotkey="5C")])
            save_fixture(snap, Path(tmp) / "sn64_snapshot.json")
            Path(tmp, "sn64_burn_history.json").write_text(
                json.dumps(BURN_HISTORY["data"]), encoding="utf-8"
            )
            Path(tmp, "sn64_deregistrations.json").write_text(
                json.dumps(DEREGISTRATIONS["data"]), encoding="utf-8"
            )
            client = MetagraphedClient(offline_fixture_dir=tmp)
            with mock.patch(
                "uid_radar.data.request.urlopen",
                side_effect=AssertionError("network touched in offline mode"),
            ):
                loaded = client.snapshot(64)
                points = client.burn_history(64)
                dereg = client.deregistrations(64)
        self.assertEqual(loaded.block_number, 123)
        self.assertEqual(loaded.neuron(3).hotkey, "5C")
        self.assertEqual(len(points), 3)
        self.assertEqual(dereg["deregistrations"], 1)

    def test_offline_missing_fixture_is_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = MetagraphedClient(offline_fixture_dir=tmp)
            with self.assertRaises(RadarDataError) as ctx:
                client.snapshot(64)
        self.assertIn("sn64_snapshot.json", str(ctx.exception))


class ErrorPathTest(unittest.TestCase):
    def test_4xx_fails_immediately_without_retry(self):
        calls = []

        def not_found(req, timeout=None):
            calls.append(req.full_url)
            raise error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

        with mock.patch("uid_radar.data.request.urlopen", not_found):
            with self.assertRaises(RadarDataError) as ctx:
                MetagraphedClient().snapshot(9999)
        self.assertEqual(len(calls), 1)
        self.assertIn("404", str(ctx.exception))

    def test_5xx_retries_then_succeeds(self):
        attempts = {"n": 0}

        def flaky(req, timeout=None):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise error.HTTPError(req.full_url, 503, "Busy", {}, io.BytesIO(b""))
            return fake_urlopen(req, timeout)

        with mock.patch("uid_radar.data.request.urlopen", flaky), mock.patch(
            "uid_radar.data.time.sleep"
        ):
            snap = MetagraphedClient().snapshot(64)
        self.assertEqual(snap.netuid, 64)
        # 2 failures + metagraph + hyperparameters + burn
        self.assertEqual(attempts["n"], 5)

    def test_network_error_exhausts_retries(self):
        calls = []

        def down(req, timeout=None):
            calls.append(1)
            raise error.URLError("connection refused")

        with mock.patch("uid_radar.data.request.urlopen", down), mock.patch(
            "uid_radar.data.time.sleep"
        ):
            with self.assertRaises(RadarDataError) as ctx:
                MetagraphedClient().burn_history(64)
        self.assertEqual(len(calls), 3)  # first try + 2 retries
        self.assertIn("--offline", str(ctx.exception))

    def test_ok_false_envelope(self):
        def bad(req, timeout=None):
            return FakeResponse({"ok": False, "error": "subnet not found"})

        with mock.patch("uid_radar.data.request.urlopen", bad):
            with self.assertRaises(RadarDataError) as ctx:
                MetagraphedClient().snapshot(64)
        self.assertIn("subnet not found", str(ctx.exception))

    def test_non_json_body(self):
        class Garbage(FakeResponse):
            def __init__(self):
                self._body = b"<html>maintenance</html>"

        with mock.patch(
            "uid_radar.data.request.urlopen", lambda req, timeout=None: Garbage()
        ):
            with self.assertRaises(RadarDataError):
                MetagraphedClient().snapshot(64)


class CacheTest(unittest.TestCase):
    def test_cache_hit_skips_network_and_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = MetagraphedClient(cache_dir=tmp)
            with mock.patch("uid_radar.data.request.urlopen", fake_urlopen):
                first = client.snapshot(64)
            cache_file = Path(tmp) / "sn64_snapshot.json"
            self.assertTrue(cache_file.is_file())
            with mock.patch(
                "uid_radar.data.request.urlopen",
                side_effect=AssertionError("network touched on cache hit"),
            ):
                second = client.snapshot(64)
            self.assertEqual(second.to_dict(), first.to_dict())
            # Age the cache past the 120s TTL -> next call refetches.
            old = cache_file.stat().st_mtime - 3600
            os.utime(cache_file, (old, old))
            with mock.patch("uid_radar.data.request.urlopen", fake_urlopen):
                third = client.snapshot(64)
            self.assertEqual(third.block_number, 9698013)


class TaoStatsSkeletonTest(unittest.TestCase):
    def test_no_key_no_crash_just_clear_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            client = TaoStatsClient()
        self.assertFalse(client.available)
        with self.assertRaises(RadarDataError) as ctx:
            client.snapshot(64)
        self.assertIn("TAOSTATS_API_KEY", str(ctx.exception))


class ModelToleranceTest(unittest.TestCase):
    def test_garbage_inputs_default(self):
        self.assertEqual(Neuron.from_dict(None).uid, 0)
        self.assertEqual(Neuron.from_dict({"uid": "12", "incentive": "x"}).uid, 12)
        self.assertEqual(Neuron.from_dict({"incentive": "x"}).incentive, 0.0)
        self.assertEqual(Hyperparams.from_dict(None).immunity_period, 5000)
        self.assertEqual(SubnetSnapshot.from_dict("nope").neuron_count, 0)


if __name__ == "__main__":
    unittest.main()
