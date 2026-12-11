"""Tests for uid_radar.risk using synthetic snapshots only (no network).

Test data is built from the models.py dataclasses when they are importable
and accept the contract fields; otherwise plain SimpleNamespace objects
with the same attributes stand in (risk.py is duck-typed by design).
"""

import unittest
from types import SimpleNamespace

from uid_radar.risk import (
    assess_uid,
    blocks_to_seconds,
    danger_zone,
    immunity_remaining_blocks,
    registration_window,
    subnet_pressure,
    what_if,
)

try:
    from uid_radar.models import BurnPoint, Hyperparams, Neuron, SubnetSnapshot
except Exception:  # models.py is built in parallel; may not exist yet
    BurnPoint = Hyperparams = Neuron = SubnetSnapshot = None


def _construct(cls, **kwargs):
    """Build a models dataclass if possible, else an equivalent namespace."""
    if cls is not None:
        try:
            return cls(**kwargs)
        except Exception:
            pass
    return SimpleNamespace(**kwargs)


def make_neuron(uid, incentive=0.0, registered_at_block=1000, **overrides):
    fields = dict(
        uid=uid,
        hotkey=f"hotkey-{uid}",
        coldkey=f"coldkey-{uid}",
        active=True,
        validator_permit=False,
        rank=0.0,
        trust=0.0,
        validator_trust=0.0,
        consensus=0.0,
        incentive=incentive,
        dividends=0.0,
        emission_tao=0.0,
        stake_tao=0.0,
        registered_at_block=registered_at_block,
        is_immunity_period=False,
        axon=None,
        is_burn_uid=False,
    )
    fields.update(overrides)
    return _construct(Neuron, **fields)


def make_snapshot(neurons, netuid=64, block_number=10_000, immunity_period=1000,
                  tempo=360, burn_tao=0.5):
    hyperparams = _construct(
        Hyperparams,
        immunity_period=immunity_period,
        tempo=tempo,
        max_validators=64,
        min_burn_tao=0.0005,
        max_burn_tao=100.0,
        burn_half_life=1000,
        burn_increase_mult=2.0,
        target_regs_per_interval=1,
        max_regs_per_block=1,
        registration_allowed=True,
        activity_cutoff=5000,
    )
    return _construct(
        SubnetSnapshot,
        netuid=netuid,
        block_number=block_number,
        captured_at="2026-12-11T00:00:00Z",
        neurons=list(neurons),
        hyperparams=hyperparams,
        burn_tao=burn_tao,
    )


def ladder_snapshot(n=64):
    """n eligible neurons; uid i has incentive i*0.001, so rank = uid + 1."""
    return make_snapshot([
        make_neuron(uid, incentive=uid * 0.001,
                    registered_at_block=1000 + uid)
        for uid in range(n)
    ])


def burn_point(day, value):
    return _construct(
        BurnPoint,
        observed_at=f"2026-12-{day:02d}T00:00:00Z",
        burn_tao=value,
    )


class TestPrimitives(unittest.TestCase):
    def test_blocks_to_seconds(self):
        self.assertEqual(blocks_to_seconds(1), 12.0)
        self.assertEqual(blocks_to_seconds(300), 3600.0)
        self.assertEqual(blocks_to_seconds(0), 0.0)

    def test_immunity_remaining(self):
        neuron = make_neuron(1, registered_at_block=9500)
        hyper = SimpleNamespace(immunity_period=1000)
        self.assertEqual(immunity_remaining_blocks(neuron, hyper, 10_000), 500)
        # Expired immunity clamps at zero, never negative.
        self.assertEqual(immunity_remaining_blocks(neuron, hyper, 99_000), 0)
        # Unknown inputs degrade to zero instead of raising.
        self.assertEqual(immunity_remaining_blocks(neuron, None, 10_000), 0)
        no_reg = make_neuron(2, registered_at_block=None)
        self.assertEqual(immunity_remaining_blocks(no_reg, hyper, 10_000), 0)


class TestLevels(unittest.TestCase):
    def test_critical_danger_watch_safe_bands(self):
        snap = ladder_snapshot(64)
        self.assertEqual(assess_uid(snap, 0).level, "CRITICAL")   # rank 1
        self.assertEqual(assess_uid(snap, 2).level, "CRITICAL")   # rank 3
        self.assertEqual(assess_uid(snap, 3).level, "DANGER")     # rank 4
        self.assertEqual(assess_uid(snap, 15).level, "DANGER")    # rank 16
        self.assertEqual(assess_uid(snap, 16).level, "WATCH")     # rank 17
        self.assertEqual(assess_uid(snap, 31).level, "WATCH")     # rank 32
        self.assertEqual(assess_uid(snap, 32).level, "SAFE")      # rank 33
        self.assertEqual(assess_uid(snap, 63).level, "SAFE")

    def test_rank_percentile_and_margin(self):
        snap = ladder_snapshot(64)
        bottom = assess_uid(snap, 0)
        self.assertEqual(bottom.incentive_rank_from_bottom, 1)
        self.assertEqual(bottom.percentile, 0.0)
        self.assertEqual(bottom.eligible_count, 64)
        safe = assess_uid(snap, 32)
        self.assertEqual(safe.incentive_rank_from_bottom, 33)
        # Danger line is rank-16 incentive (0.015); margin = 0.032 - 0.015.
        self.assertAlmostEqual(safe.safety_margin, 0.017)
        self.assertAlmostEqual(safe.percentile, 32 / 64 * 100)
        self.assertTrue(all(r.reasons for r in (bottom, safe)))

    def test_zero_incentive_is_watch_even_when_young(self):
        # 50 eligible zeros: the youngest is rank 50 (> 2*16) but incentive
        # 0 keeps it on WATCH; the oldest is next to be pruned.
        snap = make_snapshot([
            make_neuron(uid, incentive=0.0, registered_at_block=1000 + uid)
            for uid in range(50)
        ])
        youngest = assess_uid(snap, 49)
        self.assertEqual(youngest.incentive_rank_from_bottom, 50)
        self.assertEqual(youngest.level, "WATCH")
        self.assertEqual(assess_uid(snap, 0).level, "CRITICAL")
        self.assertTrue(any("zero incentive" in r for r in youngest.reasons))

    def test_custom_danger_zone_size(self):
        snap = ladder_snapshot(64)
        report = assess_uid(snap, 10, danger_zone=8)  # rank 11 > 8, <= 16
        self.assertEqual(report.level, "WATCH")
        self.assertEqual(report.danger_zone_size, 8)

    def test_unknown_uid_raises(self):
        with self.assertRaises(ValueError):
            assess_uid(ladder_snapshot(8), 999)


class TestTieBreaking(unittest.TestCase):
    def test_zero_ties_oldest_first_then_uid(self):
        # Deliberately shuffled list order: ordering must come from
        # (incentive, registered_at_block, uid), not list position.
        neurons = [
            make_neuron(7, incentive=0.0, registered_at_block=2000),
            make_neuron(3, incentive=0.0, registered_at_block=1500),
            make_neuron(9, incentive=0.0, registered_at_block=1500),
            make_neuron(1, incentive=0.0, registered_at_block=3000),
            make_neuron(5, incentive=0.01, registered_at_block=100),
        ]
        snap = make_snapshot(neurons)
        zone = danger_zone(snap, size=5)
        self.assertEqual([r.uid for r in zone], [3, 9, 7, 1, 5])
        self.assertEqual(assess_uid(snap, 3).incentive_rank_from_bottom, 1)
        self.assertEqual(assess_uid(snap, 9).incentive_rank_from_bottom, 2)

    def test_missing_registration_block_sorts_last_among_ties(self):
        neurons = [
            make_neuron(1, incentive=0.0, registered_at_block=None),
            make_neuron(2, incentive=0.0, registered_at_block=8000),
        ]
        snap = make_snapshot(neurons)
        self.assertEqual(assess_uid(snap, 2).incentive_rank_from_bottom, 1)
        self.assertEqual(assess_uid(snap, 1).incentive_rank_from_bottom, 2)


class TestImmuneBurnValidator(unittest.TestCase):
    def test_immune_countdown_and_projected_rank(self):
        neurons = [
            make_neuron(uid, incentive=0.01 + uid * 0.001,
                        registered_at_block=1000 + uid)
            for uid in range(10)
        ]
        # Registered 500 blocks ago, immunity 1000 -> 500 left.  Zero
        # incentive puts its projected rank at the very bottom.
        neurons.append(make_neuron(99, incentive=0.0,
                                   registered_at_block=9500,
                                   is_immunity_period=True))
        snap = make_snapshot(neurons)
        report = assess_uid(snap, 99)
        self.assertEqual(report.level, "IMMUNE")
        self.assertEqual(report.immunity_blocks_left, 500)
        self.assertAlmostEqual(report.immunity_eta_hours, 500 * 12 / 3600)
        self.assertEqual(report.incentive_rank_from_bottom, 1)
        self.assertEqual(report.eligible_count, 10)
        self.assertTrue(any("CRITICAL" in r for r in report.reasons))
        # Immune UIDs never appear in the danger zone.
        self.assertNotIn(99, [r.uid for r in danger_zone(snap, size=16)])

    def test_immune_flag_without_countdown(self):
        neurons = [make_neuron(1, incentive=0.0, registered_at_block=None,
                               is_immunity_period=True)]
        report = assess_uid(make_snapshot(neurons), 1)
        self.assertEqual(report.level, "IMMUNE")
        self.assertEqual(report.immunity_blocks_left, 0)

    def test_burn_uid_is_safe_and_unranked(self):
        neurons = [
            make_neuron(0, incentive=0.0, is_burn_uid=True),
            make_neuron(1, incentive=0.0, registered_at_block=1000),
        ]
        snap = make_snapshot(neurons)
        report = assess_uid(snap, 0)
        self.assertEqual(report.level, "SAFE")
        self.assertIsNone(report.incentive_rank_from_bottom)
        self.assertIsNone(report.percentile)
        self.assertEqual(report.eligible_count, 1)
        self.assertNotIn(0, [r.uid for r in danger_zone(snap, size=16)])

    def test_validator_permit_flagged(self):
        neurons = [
            make_neuron(1, incentive=0.0, validator_permit=True,
                        dividends=0.25),
            make_neuron(2, incentive=0.05),
        ]
        report = assess_uid(make_snapshot(neurons), 1)
        self.assertTrue(any("validator permit" in r and "dividends" in r
                            for r in report.reasons))


class TestDangerZone(unittest.TestCase):
    def test_sorted_worst_first_and_capped(self):
        snap = ladder_snapshot(64)
        zone = danger_zone(snap, size=16)
        self.assertEqual(len(zone), 16)
        self.assertEqual([r.uid for r in zone], list(range(16)))
        self.assertEqual(zone[0].level, "CRITICAL")
        self.assertEqual(zone[-1].level, "DANGER")

    def test_size_zero_and_oversize(self):
        snap = ladder_snapshot(5)
        self.assertEqual(danger_zone(snap, size=0), [])
        self.assertEqual(len(danger_zone(snap, size=16)), 5)


class TestWhatIf(unittest.TestCase):
    def test_needed_incentive_actually_reaches_safe(self):
        snap = ladder_snapshot(64)
        result = what_if(snap, 0, target_level="SAFE")
        self.assertEqual(result["current_incentive"], 0.0)
        self.assertEqual(result["needed_rank_from_bottom"], 33)
        # Others are 0.001..0.063; exceeding the 32nd smallest (0.032)
        # puts 32 UIDs below -> rank 33 -> SAFE.
        self.assertAlmostEqual(result["needed_incentive"], 0.032)
        self.assertAlmostEqual(result["delta"], 0.032)
        boosted = ladder_snapshot(64)
        boosted.neurons[0].incentive = result["needed_incentive"] + 0.0005
        self.assertEqual(assess_uid(boosted, 0).level, "SAFE")

    def test_needed_incentive_reaches_watch(self):
        snap = ladder_snapshot(64)
        result = what_if(snap, 0, target_level="WATCH")
        self.assertEqual(result["needed_rank_from_bottom"], 17)
        self.assertAlmostEqual(result["needed_incentive"], 0.016)
        boosted = ladder_snapshot(64)
        boosted.neurons[0].incentive = result["needed_incentive"] + 0.0005
        self.assertEqual(assess_uid(boosted, 0).level, "WATCH")

    def test_already_safe_needs_nothing(self):
        result = what_if(ladder_snapshot(64), 63)
        self.assertEqual(result["delta"], 0.0)
        self.assertAlmostEqual(result["needed_incentive"], 0.063)
        self.assertIn("Already SAFE", result["explanation"])

    def test_zero_mass_any_positive_incentive_escapes(self):
        snap = make_snapshot([
            make_neuron(uid, incentive=0.0, registered_at_block=1000 + uid)
            for uid in range(40)
        ])
        result = what_if(snap, 0, target_level="SAFE")
        self.assertEqual(result["needed_incentive"], 0.0)
        self.assertEqual(result["delta"], 0.0)
        self.assertIn("any positive incentive", result["explanation"])
        boosted = make_snapshot([
            make_neuron(uid, incentive=0.0, registered_at_block=1000 + uid)
            for uid in range(40)
        ])
        boosted.neurons[0].incentive = 0.0001
        self.assertEqual(assess_uid(boosted, 0).level, "SAFE")

    def test_pool_too_small_is_explained(self):
        snap = ladder_snapshot(10)  # rank 33 cannot exist in a pool of 10
        result = what_if(snap, 0, target_level="SAFE")
        self.assertIn("cannot be reached", result["explanation"])

    def test_immune_what_if_targets_expiry(self):
        neurons = [
            make_neuron(uid, incentive=uid * 0.001,
                        registered_at_block=1000 + uid)
            for uid in range(64)
        ]
        neurons.append(make_neuron(99, incentive=0.0,
                                   registered_at_block=9500,
                                   is_immunity_period=True))
        result = what_if(make_snapshot(neurons), 99, target_level="SAFE")
        self.assertIn("immunity", result["explanation"])
        self.assertGreater(result["needed_incentive"], 0)

    def test_invalid_target_raises(self):
        with self.assertRaises(ValueError):
            what_if(ladder_snapshot(8), 0, target_level="IMMUNE")


class TestRegistrationWindow(unittest.TestCase):
    def test_flat_pinned_series(self):
        points = [burn_point(day, 0.0005) for day in range(5, 12)]
        result = registration_window(points, 0.0005)
        self.assertEqual(result["trend"], "flat")
        self.assertEqual(result["min_7d"], result["max_7d"])
        self.assertEqual(result["median_7d"], 0.0005)
        self.assertEqual(result["percentile_of_current"], 50.0)
        self.assertIn("flat", result["advice"])

    def test_rising_series_current_at_top(self):
        points = [burn_point(day, value) for day, value in
                  zip(range(5, 12), [0.1, 0.12, 0.15, 0.2, 0.3, 0.45, 0.6])]
        result = registration_window(points, 0.6)
        self.assertEqual(result["trend"], "rising")
        self.assertEqual(result["min_7d"], 0.1)
        self.assertEqual(result["max_7d"], 0.6)
        self.assertGreater(result["percentile_of_current"], 90)
        self.assertIn("expensive", result["advice"])

    def test_falling_series_current_cheap(self):
        points = [burn_point(day, value) for day, value in
                  zip(range(5, 12), [0.6, 0.45, 0.3, 0.2, 0.15, 0.12, 0.1])]
        result = registration_window(points, 0.1)
        self.assertEqual(result["trend"], "falling")
        self.assertLess(result["percentile_of_current"], 10)
        self.assertIn("cheap", result["advice"])

    def test_old_points_outside_7d_excluded(self):
        points = [burn_point(1, 99.0)] + [
            burn_point(day, 0.2) for day in range(9, 12)
        ]
        # Anchor is the newest point (Dec 11); Dec 1 is outside the window.
        result = registration_window(points, 0.2)
        self.assertEqual(result["max_7d"], 0.2)

    def test_short_and_empty_series(self):
        empty = registration_window([], 0.5)
        self.assertEqual(empty["current"], 0.5)
        self.assertEqual(empty["trend"], "flat")
        self.assertIn("no history", empty["advice"])
        single = registration_window([burn_point(11, 0.5)], None)
        self.assertEqual(single["current"], 0.5)  # falls back to last point
        self.assertEqual(single["median_7d"], 0.5)
        no_data = registration_window([], None)
        self.assertIsNone(no_data["current"])
        self.assertIsNone(no_data["percentile_of_current"])

    def test_tiny_move_is_flat_and_bare_numbers_accepted(self):
        result = registration_window([1.0, 1.001, 1.002, 1.003], 1.003)
        self.assertEqual(result["trend"], "flat")


class TestSubnetPressure(unittest.TestCase):
    def test_full_subnet_with_zero_mass(self):
        neurons = [
            make_neuron(uid, incentive=0.0 if uid < 241 else 0.01,
                        registered_at_block=1000 + uid)
            for uid in range(256)
        ]
        neurons.append(make_neuron(300, incentive=0.0,
                                   registered_at_block=9900,
                                   is_immunity_period=True))
        pressure = subnet_pressure(make_snapshot(neurons))
        self.assertEqual(pressure["neuron_count"], 257)
        self.assertEqual(pressure["max_uids"], 256)
        self.assertTrue(pressure["is_full"])
        self.assertEqual(pressure["zero_incentive_eligible"], 241)
        self.assertEqual(pressure["immune_count"], 1)
        self.assertIsNone(pressure["recent_deregistrations"])
        self.assertIn("full", pressure["churn_note"])
        self.assertIn("oldest", pressure["churn_note"])

    def test_not_full_and_deregistration_payloads(self):
        snap = ladder_snapshot(10)
        pressure = subnet_pressure(snap, [{"uid": 1}, {"uid": 2}])
        self.assertFalse(pressure["is_full"])
        self.assertEqual(pressure["recent_deregistrations"], 2)
        self.assertIn("open slot", pressure["churn_note"])
        nested = subnet_pressure(snap, {"data": {"events": [{"uid": 1}]}})
        self.assertEqual(nested["recent_deregistrations"], 1)
        counted = subnet_pressure(snap, {"count": 7})
        self.assertEqual(counted["recent_deregistrations"], 7)
        unknown = subnet_pressure(snap, {"something_else": True})
        self.assertIsNone(unknown["recent_deregistrations"])


class TestDuckTyping(unittest.TestCase):
    def test_plain_dict_snapshot(self):
        snap = {
            "netuid": 1,
            "block_number": 10_000,
            "neurons": [
                {"uid": 1, "hotkey": "a", "incentive": 0.0,
                 "registered_at_block": 1000},
                {"uid": 2, "hotkey": "b", "incentive": 0.5,
                 "registered_at_block": 1000},
            ],
            "hyperparams": {"immunity_period": 1000},
        }
        report = assess_uid(snap, 1)
        self.assertEqual(report.level, "CRITICAL")
        self.assertEqual(report.hotkey, "a")
        self.assertEqual(report.to_dict()["uid"], 1)


if __name__ == "__main__":
    unittest.main()
