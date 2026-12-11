"""UID deregistration-risk engine for Bittensor subnets (pure functions, no I/O).

Mechanism model and honest assumptions
--------------------------------------
A subnet holds at most ``max_uids`` neurons (256 unless the snapshot's
hyperparameters say otherwise).  While the subnet is full, every new burned
registration must recycle an existing slot: the chain prunes one neuron to
make room.  This engine models that victim selection as follows:

* **Eligible pool** = neurons that are past their immunity period and are
  not the burn UID.  Immune neurons are skipped (the chain has a fallback
  that can prune immune UIDs when almost no non-immune UIDs remain; that
  edge case is flagged in the reasons but not modelled in the levels).
* **Prune order** = ascending incentive.  Incentive is used as the ranking
  proxy for a miner's emission share, which is what ultimately decides
  survival; the exact on-chain score is emission-based, so treat the rank
  as a close approximation, not a chain-exact prediction.
* **Ties** (very common: on many subnets most eligible neurons sit at
  incentive exactly 0) are broken by ``registered_at_block`` ascending --
  the oldest registration is pruned first -- then by UID ascending.  With a
  large zero-incentive mass, *age* is therefore the real survival variable,
  and the reasons say so explicitly instead of pretending a tiny incentive
  difference matters.
* **Validators** earn dividends, not miner incentive.  A neuron holding a
  validator permit stays in the eligible pool (that is the contract's
  eligibility definition), but its report is flagged: for a validator the
  incentive rank is only a rough proxy and dividends/stake are the numbers
  that actually keep it alive.
* **Levels** are positional, per contract: rank-from-bottom 1-3 CRITICAL,
  up to ``danger_zone`` DANGER, up to ``2 * danger_zone`` (or incentive
  exactly 0 at any rank) WATCH, otherwise SAFE; IMMUNE while immunity
  remains.  Levels do not change just because the subnet currently has a
  free slot -- a free slot only delays pruning until the subnet fills --
  but the reasons state the fill state so the reader can judge urgency.
* **Time conversion** assumes 12 seconds per block wherever blocks are
  turned into hours.

Everything here is duck-typed: neurons/snapshots may be the dataclasses
from ``models.py``, plain dicts mirroring the API payload, or any object
with the same attributes.  No network, no files, no clock -- the same
snapshot always produces the same report.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

__all__ = [
    "BLOCK_SECONDS",
    "DEFAULT_MAX_UIDS",
    "DEFAULT_DANGER_ZONE",
    "RiskReport",
    "immunity_remaining_blocks",
    "blocks_to_seconds",
    "assess_uid",
    "danger_zone",
    "what_if",
    "registration_window",
    "subnet_pressure",
]

BLOCK_SECONDS = 12.0
DEFAULT_MAX_UIDS = 256
DEFAULT_DANGER_ZONE = 16

_LEVELS_BY_SAFETY = {"CRITICAL": 0, "DANGER": 1, "WATCH": 2, "SAFE": 3}
# Minimum rank-from-bottom needed to *reach* each target level at the
# default danger-zone size: CRITICAL is ranks 1-3, DANGER up to 16,
# WATCH up to 32, so escaping each band starts one rank above it.
_TARGET_MIN_RANK = {"DANGER": 4, "WATCH": DEFAULT_DANGER_ZONE + 1,
                    "SAFE": 2 * DEFAULT_DANGER_ZONE + 1}


# --------------------------------------------------------------------------
# Small duck-typing helpers
# --------------------------------------------------------------------------

def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a dict or an object, returning ``default`` if absent."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _as_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _neurons(snapshot: Any) -> list:
    neurons = _get(snapshot, "neurons") or []
    return list(neurons)


def _hyperparams(snapshot: Any) -> Any:
    return _get(snapshot, "hyperparams") or _get(snapshot, "hyperparameters")


def _current_block(snapshot: Any) -> int:
    block = _as_int(_get(snapshot, "block_number"))
    if block is None:
        block = _as_int(_get(snapshot, "current_block"), 0)
    return block or 0


def _max_uids(snapshot: Any) -> int:
    """Subnet capacity: explicit snapshot/hyperparameter value, else 256.

    The hyperparameters payload may carry the capacity under a name the
    data layer preserves in ``Hyperparams.extra`` rather than as a field,
    so that dict is checked too.
    """
    hyperparams = _hyperparams(snapshot)
    sources = [snapshot, hyperparams, _get(hyperparams, "extra")]
    for source in sources:
        for name in ("max_uids", "max_allowed_uids", "max_allowed_uid"):
            value = _as_int(_get(source, name))
            if value and value > 0:
                return value
    return DEFAULT_MAX_UIDS


def _neuron_count(snapshot: Any, neurons: list) -> int:
    if neurons:
        return len(neurons)
    return _as_int(_get(snapshot, "neuron_count"), 0) or 0


def _incentive(neuron: Any) -> float:
    return _as_float(_get(neuron, "incentive"), 0.0)


def _registered_at(neuron: Any) -> Optional[int]:
    return _as_int(_get(neuron, "registered_at_block"))


def _uid_of(neuron: Any) -> int:
    return _as_int(_get(neuron, "uid"), -1)


def _is_burn(neuron: Any) -> bool:
    return bool(_get(neuron, "is_burn_uid", False))


def _prune_key(neuron: Any) -> tuple:
    """Sort key for prune order: lowest incentive, then oldest, then low UID.

    A missing registration block sorts *last* among ties: unknown age must
    not be treated as "registered at block 0" (i.e. oldest, pruned first).
    """
    registered = _registered_at(neuron)
    return (
        _incentive(neuron),
        registered if registered is not None else math.inf,
        _uid_of(neuron),
    )


# --------------------------------------------------------------------------
# Immunity / time primitives
# --------------------------------------------------------------------------

def immunity_remaining_blocks(neuron: Any, hyperparams: Any,
                              current_block: int) -> int:
    """Blocks of immunity left: ``registered + immunity_period - current``.

    Clamped at 0.  Returns 0 when the registration block or the immunity
    period is unknown -- callers that also have the API's
    ``is_immunity_period`` flag should treat the flag as a fallback signal
    (see :func:`_is_immune`).
    """
    registered = _registered_at(neuron)
    period = _as_int(_get(hyperparams, "immunity_period"))
    if registered is None or period is None:
        return 0
    return max(0, registered + period - int(current_block))


def blocks_to_seconds(blocks: float) -> float:
    """Convert blocks to seconds at the assumed 12 s/block."""
    return float(blocks) * BLOCK_SECONDS


def _is_immune(neuron: Any, hyperparams: Any, current_block: int) -> bool:
    """Immune if the block maths says so, or the API flag says so.

    The two can disagree when the snapshot block lags the captured flag, or
    when the registration block is missing.  In a disagreement we believe
    "immune": telling a miner they are CRITICAL while the chain still
    protects them is the worse error.
    """
    if immunity_remaining_blocks(neuron, hyperparams, current_block) > 0:
        return True
    return bool(_get(neuron, "is_immunity_period", False))


def _eligible_sorted(snapshot: Any) -> list:
    """Eligible neurons (past immunity, not burn UID) in prune order."""
    hyperparams = _hyperparams(snapshot)
    block = _current_block(snapshot)
    eligible = [
        n for n in _neurons(snapshot)
        if not _is_burn(n) and not _is_immune(n, hyperparams, block)
    ]
    eligible.sort(key=_prune_key)
    return eligible


def _find_neuron(snapshot: Any, uid: int) -> Any:
    for neuron in _neurons(snapshot):
        if _uid_of(neuron) == uid:
            return neuron
    # Fall back to the snapshot's own lookup if it provides one (models.py
    # SubnetSnapshot.neuron) -- covers snapshots whose neuron list is lazy.
    lookup = _get(snapshot, "neuron")
    if callable(lookup):
        try:
            found = lookup(uid)
        except Exception:
            found = None
        if found is not None:
            return found
    netuid = _get(snapshot, "netuid", "?")
    raise ValueError(f"UID {uid} not found on subnet {netuid}")


def _level_for_rank(rank: int, incentive: float, danger_zone_size: int) -> str:
    if rank <= 3:
        return "CRITICAL"
    if rank <= danger_zone_size:
        return "DANGER"
    if rank <= 2 * danger_zone_size or incentive <= 0:
        return "WATCH"
    return "SAFE"


def _fmt_incentive(value: float) -> str:
    return f"{value:.6g}"


# --------------------------------------------------------------------------
# Risk report
# --------------------------------------------------------------------------

@dataclass
class RiskReport:
    """Risk assessment for one UID.  See module docstring for the model.

    ``incentive_rank_from_bottom`` is 1 for the next UID to be pruned among
    eligible neurons.  For an immune UID it is the *projected* rank if its
    immunity expired right now with everyone else unchanged; for the burn
    UID it is ``None`` (the burn UID is never in the prune pool).
    ``percentile`` is the share of eligible neurons ranked strictly below
    this UID (0 = bottom of the pool), ``None`` for the burn UID.
    ``safety_margin`` is incentive minus the danger-line incentive (the
    incentive of the last UID inside the danger zone); a margin of 0 with a
    mass of zero-incentive ties means survival is decided by age, not by
    incentive.
    """

    netuid: int
    uid: int
    hotkey: str
    level: str  # SAFE | WATCH | DANGER | CRITICAL | IMMUNE
    incentive: float
    incentive_rank_from_bottom: Optional[int]
    eligible_count: int
    danger_zone_size: int
    safety_margin: float
    immunity_blocks_left: int
    immunity_eta_hours: float
    percentile: Optional[float]
    reasons: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def assess_uid(snapshot: Any, uid: int, danger_zone: int = DEFAULT_DANGER_ZONE) -> RiskReport:
    """Assess one UID's deregistration risk from a subnet snapshot.

    Raises ``ValueError`` if the UID is not present in the snapshot.
    """
    uid = int(uid)
    dz = max(1, int(danger_zone))
    neuron = _find_neuron(snapshot, uid)
    hyperparams = _hyperparams(snapshot)
    block = _current_block(snapshot)
    neurons = _neurons(snapshot)
    eligible = _eligible_sorted(snapshot)
    eligible_count = len(eligible)
    incentive = _incentive(neuron)
    burn = _is_burn(neuron)
    blocks_left = immunity_remaining_blocks(neuron, hyperparams, block)
    immune = (not burn) and _is_immune(neuron, hyperparams, block)

    # Danger line: incentive of the last neuron inside the danger zone
    # (or of the safest eligible neuron when the whole pool is inside it).
    if eligible:
        danger_line = _incentive(eligible[min(dz, eligible_count) - 1])
    else:
        danger_line = 0.0
    safety_margin = incentive - danger_line

    zero_eligible = sum(1 for n in eligible if _incentive(n) <= 0)
    max_uids = _max_uids(snapshot)
    count = _neuron_count(snapshot, neurons)
    is_full = count >= max_uids

    reasons: list = []
    rank: Optional[int]
    percentile: Optional[float]

    if burn:
        level = "SAFE"
        rank = None
        percentile = None
        reasons.append(
            "This is the subnet's burn UID, which is excluded from the "
            "prune pool, so registration pressure cannot deregister it."
        )
    elif immune:
        level = "IMMUNE"
        # Projected rank: where this UID would sit if immunity expired now,
        # counting only currently-eligible neurons ahead of it in prune
        # order.  Other immune UIDs expiring earlier would also join the
        # pool, so this is a best-case projection.
        key = _prune_key(neuron)
        rank = 1 + sum(1 for n in eligible if _prune_key(n) < key)
        percentile = ((rank - 1) / eligible_count * 100.0) if eligible_count else 100.0
        if blocks_left > 0:
            eta_h = blocks_to_seconds(blocks_left) / 3600.0
            reasons.append(
                f"Immunity protects this UID for {blocks_left} more blocks "
                f"(~{eta_h:.1f} hours at 12s/block); it cannot be pruned "
                f"for a new registration until then."
            )
            tempo = _as_int(_get(hyperparams, "tempo"))
            if tempo and blocks_left <= tempo:
                reasons.append(
                    f"Less than one tempo ({tempo} blocks) of immunity "
                    f"remains, so there may be no full emission epoch left "
                    f"to earn incentive before protection ends."
                )
        else:
            reasons.append(
                "The snapshot flags this UID as inside its immunity period, "
                "but the exact countdown cannot be derived from the "
                "registration block and hyperparameters provided."
            )
        projected = _level_for_rank(rank, incentive, dz)
        reasons.append(
            f"If immunity expired today at the current incentive "
            f"({_fmt_incentive(incentive)}), this UID would rank "
            f"#{rank} from the bottom of {eligible_count} eligible UIDs "
            f"({projected}); use the immunity window to start earning "
            f"before that rank becomes real."
        )
        if eligible_count <= 10:
            reasons.append(
                f"Only {eligible_count} UIDs are currently eligible; when "
                f"the non-immune pool gets very small the chain can fall "
                f"back to pruning immune UIDs, so immunity is not an "
                f"absolute shield on a nearly-empty subnet."
            )
    else:
        rank = next(i + 1 for i, n in enumerate(eligible) if _uid_of(n) == uid)
        percentile = (rank - 1) / eligible_count * 100.0 if eligible_count else 0.0
        level = _level_for_rank(rank, incentive, dz)
        if rank == 1:
            reasons.append(
                f"Rank #1 from the bottom of {eligible_count} eligible "
                f"UIDs: this is the next UID pruned when a new registration "
                f"needs a slot on the full subnet."
            )
        else:
            reasons.append(
                f"Rank #{rank} from the bottom of {eligible_count} "
                f"eligible UIDs: {rank - 1} eligible UID(s) would be "
                f"pruned before this one at the current ordering."
            )
        if level == "CRITICAL":
            reasons.append(
                "Within 3 registrations of deregistration if incentives "
                "do not change; treat this as urgent."
            )
        elif level == "DANGER":
            reasons.append(
                f"Inside the danger zone (bottom {dz} eligible UIDs)."
            )
        elif level == "WATCH" and incentive <= 0:
            reasons.append(
                "Outside the danger zone only by age: incentive is 0, so "
                "this UID stays on watch until it earns something."
            )
        elif level == "WATCH":
            reasons.append(
                f"Within twice the danger zone (bottom {2 * dz} eligible "
                f"UIDs); a few bad epochs could push it into danger."
            )
        else:
            reasons.append(
                f"Comfortably above the danger line: incentive "
                f"{_fmt_incentive(incentive)} vs danger-line incentive "
                f"{_fmt_incentive(danger_line)}."
            )

    # Zero-incentive mass: the dominant real-world shape.  Explain that age,
    # not incentive, separates the tied UIDs.
    if not burn and zero_eligible:
        if incentive <= 0:
            reasons.append(
                f"{zero_eligible} of {eligible_count} eligible UIDs earn "
                f"zero incentive. Among zero-incentive ties the oldest "
                f"registration is pruned first, so survival here is "
                f"decided by registration age until this UID earns a "
                f"positive incentive."
            )
        elif zero_eligible >= dz:
            reasons.append(
                f"{zero_eligible} eligible UIDs sit at zero incentive "
                f"below this one, forming a buffer that must be pruned "
                f"through (oldest first) before this UID is reached."
            )

    if not burn:
        if is_full:
            reasons.append(
                f"Subnet is full ({count}/{max_uids} UIDs), so each new "
                f"registration prunes the bottom eligible UID."
            )
        else:
            reasons.append(
                f"Subnet is not full ({count}/{max_uids} UIDs): new "
                f"registrations append instead of pruning until it fills, "
                f"so the level above is this UID's position once pruning "
                f"pressure arrives, not an immediate eviction."
            )

    if _get(neuron, "validator_permit", False):
        dividends = _as_float(_get(neuron, "dividends"), 0.0)
        reasons.append(
            f"This UID holds a validator permit (dividends "
            f"{_fmt_incentive(dividends)}). Validators are kept alive by "
            f"dividends and stake, not miner incentive, so the incentive "
            f"rank above is only a rough proxy for a validator -- judge it "
            f"by dividends and stake weight instead."
        )
    if _get(neuron, "active", True) is False:
        reasons.append(
            "The snapshot marks this neuron inactive; an inactive miner "
            "typically earns no incentive, so check that it is serving."
        )
    if not burn and not immune:
        reasons.append(
            "Snapshot ranking only: incentives are recomputed every tempo "
            "and newly registered UIDs join the eligible pool after their "
            "immunity, so re-check after each epoch."
        )

    return RiskReport(
        netuid=_as_int(_get(snapshot, "netuid"), 0) or 0,
        uid=uid,
        hotkey=str(_get(neuron, "hotkey", "") or ""),
        level=level,
        incentive=incentive,
        incentive_rank_from_bottom=rank,
        eligible_count=eligible_count,
        danger_zone_size=dz,
        safety_margin=safety_margin,
        immunity_blocks_left=blocks_left,
        immunity_eta_hours=blocks_to_seconds(blocks_left) / 3600.0,
        percentile=percentile,
        reasons=reasons,
    )


def danger_zone(snapshot: Any, size: int = DEFAULT_DANGER_ZONE) -> list:
    """Reports for the ``size`` most-at-risk eligible UIDs, worst first.

    Immune and burn UIDs never appear: they cannot be pruned next.  If the
    eligible pool is smaller than ``size``, the whole pool is returned.
    """
    size = max(0, int(size))
    if size == 0:
        return []
    eligible = _eligible_sorted(snapshot)
    return [
        assess_uid(snapshot, _uid_of(n), danger_zone=size)
        for n in eligible[:size]
    ]


# --------------------------------------------------------------------------
# What-if: incentive needed to reach a safer level
# --------------------------------------------------------------------------

def what_if(snapshot: Any, uid: int, target_level: str = "SAFE") -> dict:
    """Incentive this UID needs to reach ``target_level`` (default SAFE).

    Returns ``{current_incentive, needed_incentive, delta,
    needed_rank_from_bottom, explanation}``.

    ``needed_incentive`` is a threshold that must be *strictly exceeded*,
    not merely matched: matching it leaves the UID tied with the neuron at
    the boundary, and ties are settled by registration age.  That is why
    ``delta`` can be 0 while an increase is still required (the classic
    case is a zero-incentive UID that needs *any* positive incentive).
    Ranks are computed against the other eligible neurons at their current
    incentives; if the eligible pool is too small to even contain the
    required rank, the explanation says so instead of inventing a number.
    """
    uid = int(uid)
    target = str(target_level).upper()
    if target not in _TARGET_MIN_RANK:
        raise ValueError(
            f"target_level must be one of {sorted(_TARGET_MIN_RANK)}, "
            f"got {target_level!r}"
        )
    neuron = _find_neuron(snapshot, uid)
    report = assess_uid(snapshot, uid)
    current = report.incentive
    needed_rank = _TARGET_MIN_RANK[target]

    if _is_burn(neuron):
        return {
            "current_incentive": current,
            "needed_incentive": current,
            "delta": 0.0,
            "needed_rank_from_bottom": None,
            "explanation": (
                "This is the burn UID and is excluded from the prune pool; "
                "no incentive is needed to stay registered."
            ),
        }

    already = (
        report.level != "IMMUNE"
        and _LEVELS_BY_SAFETY[report.level] >= _LEVELS_BY_SAFETY[target]
    )
    if already:
        return {
            "current_incentive": current,
            "needed_incentive": current,
            "delta": 0.0,
            "needed_rank_from_bottom": needed_rank,
            "explanation": (
                f"Already {report.level} at rank "
                f"#{report.incentive_rank_from_bottom} from the bottom "
                f"(incentive {_fmt_incentive(current)}), which meets the "
                f"{target} target (rank #{needed_rank} or safer"
                + (", with positive incentive" if target == "SAFE" else "")
                + "). No increase needed at the current ordering."
            ),
        }

    # Others in prune order; to sit at rank >= needed_rank, at least
    # needed_rank - 1 of them must rank strictly below this UID, which
    # requires incentive strictly above the (needed_rank - 1)-th smallest
    # other incentive.
    others = [n for n in _eligible_sorted(snapshot) if _uid_of(n) != uid]
    others_incentives = sorted(_incentive(n) for n in others)
    below_needed = needed_rank - 1
    pool_too_small = below_needed > len(others_incentives)
    if pool_too_small:
        threshold = others_incentives[-1] if others_incentives else 0.0
    else:
        threshold = others_incentives[below_needed - 1]
    needed = max(threshold, 0.0)
    delta = max(0.0, needed - current)

    where = (
        f"projected rank #{report.incentive_rank_from_bottom} after immunity"
        if report.level == "IMMUNE"
        else f"rank #{report.incentive_rank_from_bottom} ({report.level})"
    )
    parts = [
        f"Currently {where} of {report.eligible_count} eligible UIDs at "
        f"incentive {_fmt_incentive(current)}. Reaching {target} needs "
        f"rank #{needed_rank} or safer"
        + (" and a positive incentive" if target == "SAFE" else "")
        + f", i.e. incentive strictly above {_fmt_incentive(needed)} "
        f"(at least +{_fmt_incentive(delta)}"
        + (", and any positive amount above the threshold counts"
           if delta == 0 else "")
        + "), assuming every other UID's incentive stays as it is."
    ]
    if needed == 0.0:
        parts.append(
            "The boundary sits inside the zero-incentive mass, so earning "
            "any positive incentive at all jumps this UID above every "
            "zero-incentive eligible neuron."
        )
    if pool_too_small:
        parts.append(
            f"Note: only {len(others_incentives)} other eligible UIDs "
            f"exist, so rank #{needed_rank} cannot be reached in the "
            f"current pool even by out-earning everyone; the level would "
            f"stay capped until more UIDs become eligible. The threshold "
            f"above is the incentive needed to top the current pool."
        )
    if report.level == "IMMUNE":
        parts.append(
            "This UID is still immune; the target applies to the moment "
            "immunity expires."
        )
    return {
        "current_incentive": current,
        "needed_incentive": needed,
        "delta": delta,
        "needed_rank_from_bottom": needed_rank,
        "explanation": " ".join(parts),
    }


# --------------------------------------------------------------------------
# Registration window: is now a cheap time to (re)register?
# --------------------------------------------------------------------------

def _parse_timestamp(value: Any) -> Optional[float]:
    """Epoch seconds from an ISO string / datetime / epoch number, else None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        return ts if math.isfinite(ts) else None
    if isinstance(value, str):
        text = value.strip()
        try:
            return _parse_timestamp(float(text))
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _burn_series(burn_points: Iterable[Any]) -> list:
    """Normalise burn points to ``[(timestamp_or_None, burn_tao), ...]``.

    Accepts BurnPoint-like objects/dicts (``burn_tao`` plus ``observed_at``)
    and bare numbers.  Points with unusable values are dropped.  The series
    is sorted by timestamp when every point has one; otherwise the caller's
    order is trusted as chronological.
    """
    series = []
    for point in burn_points or []:
        if isinstance(point, (int, float)):
            value, ts = float(point), None
        else:
            raw = _get(point, "burn_tao")
            if raw is None:
                raw = _get(point, "burn")
            if raw is None:
                raw = _get(point, "value")
            value = _as_float(raw, math.nan)
            ts = _parse_timestamp(
                _get(point, "observed_at", _get(point, "timestamp"))
            )
        if math.isfinite(value):
            series.append((ts, value))
    if series and all(ts is not None for ts, _ in series):
        series.sort(key=lambda item: item[0])
    return series


def registration_window(burn_points: Iterable[Any],
                        current_burn: Optional[float]) -> dict:
    """Summarise the last 7 days of registration burn and advise on timing.

    The 7-day window is anchored at the newest point in the series (never
    at the wall clock, so the function stays deterministic); points without
    timestamps are all treated as inside the window, i.e. the caller is
    trusted to have passed a 7-day series.  ``percentile_of_current`` is a
    tie-aware percentile rank: the share of window points below the current
    burn plus half the share equal to it, so a burn pinned flat at one
    value reads 50 rather than a misleading 0 or 100.  Trend compares the
    median of the second half of the window with the first half; moves
    within 1% are ``flat``.
    """
    series = _burn_series(burn_points)
    timestamps = [ts for ts, _ in series if ts is not None]
    if timestamps:
        cutoff = max(timestamps) - 7 * 86400
        window = [(ts, v) for ts, v in series if ts is None or ts >= cutoff]
    else:
        window = series
    values = [v for _, v in window]

    if current_burn is None:
        current = values[-1] if values else None
    else:
        current = _as_float(current_burn, math.nan)
        if not math.isfinite(current):
            current = values[-1] if values else None

    if current is None:
        return {
            "current": None,
            "min_7d": None,
            "max_7d": None,
            "median_7d": None,
            "percentile_of_current": None,
            "trend": "flat",
            "advice": (
                "No burn data available; fetch the current registration "
                "burn and its history before deciding when to register."
            ),
        }
    if not values:
        return {
            "current": current,
            "min_7d": current,
            "max_7d": current,
            "median_7d": current,
            "percentile_of_current": 50.0,
            "trend": "flat",
            "advice": (
                f"Current burn is {current:.6g} TAO but no history is "
                f"available to judge whether that is cheap or expensive "
                f"for this subnet."
            ),
        }

    low, high = min(values), max(values)
    median = statistics.median(values)
    below = sum(1 for v in values if v < current)
    equal = sum(1 for v in values if v == current)
    percentile = (below + 0.5 * equal) / len(values) * 100.0

    if len(values) >= 4:
        half = len(values) // 2
        first_med = statistics.median(values[:half])
        second_med = statistics.median(values[-half:])
    elif len(values) >= 2:
        first_med, second_med = values[0], values[-1]
    else:
        first_med = second_med = values[0]
    if first_med > 0:
        change = (second_med - first_med) / first_med
    else:
        change = 0.0 if second_med == first_med else math.inf
    if change > 0.01:
        trend = "rising"
    elif change < -0.01:
        trend = "falling"
    else:
        trend = "flat"

    span = high - low
    position = (current - low) / span if span > 0 else 0.0
    stats_text = (
        f"7d range {low:.6g}-{high:.6g} TAO, median {median:.6g} TAO, "
        f"current {current:.6g} TAO at the {percentile:.0f}th percentile, "
        f"trend {trend}"
    )
    if span == 0 or (trend == "flat" and position <= 0.05):
        advice = (
            f"Burn has been flat at {current:.6g} TAO ({stats_text}), "
            f"possibly pinned at the subnet's minimum burn; waiting is "
            f"unlikely to make registration cheaper based on this window."
        )
    elif position <= 0.25 and trend == "rising":
        advice = (
            f"Relatively cheap but rising ({stats_text}); registering "
            f"sooner rather than later may lock in a lower burn."
        )
    elif position <= 0.25:
        advice = (
            f"Near the cheap end of the week ({stats_text}); this is a "
            f"reasonable window to register."
        )
    elif position >= 0.75 and trend == "falling":
        advice = (
            f"Expensive versus the week but falling ({stats_text}); "
            f"waiting may buy a cheaper registration if the trend holds."
        )
    elif position >= 0.75:
        advice = (
            f"Near the expensive end of the week ({stats_text}); register "
            f"now only if the slot is urgent, otherwise watch for the "
            f"burn to cool."
        )
    elif trend == "rising":
        advice = (
            f"Mid-range and rising ({stats_text}); no strong reason to "
            f"wait for a cheaper burn."
        )
    elif trend == "falling":
        advice = (
            f"Mid-range and falling ({stats_text}); a short wait may "
            f"reduce the burn, at the risk of someone else taking a slot."
        )
    else:
        advice = f"Mid-range and stable ({stats_text}); timing is neutral."

    return {
        "current": current,
        "min_7d": low,
        "max_7d": high,
        "median_7d": median,
        "percentile_of_current": percentile,
        "trend": trend,
        "advice": advice,
    }


# --------------------------------------------------------------------------
# Subnet-level pressure summary
# --------------------------------------------------------------------------

def _deregistration_count(payload: Any) -> Optional[int]:
    """Count events in a deregistrations payload of unknown exact shape.

    Accepts a bare list, or a dict carrying the list under a common key
    (possibly nested one level under ``data``), or a dict with an explicit
    count/total.  Returns ``None`` when no count can be derived, so the
    caller can distinguish "zero" from "unknown".
    """
    if payload is None:
        return None
    if isinstance(payload, (list, tuple)):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("count", "total", "recent_deregistrations"):
            value = _as_int(payload.get(key))
            if value is not None:
                return value
        for key in ("events", "deregistrations", "items", "results", "data"):
            inner = payload.get(key)
            if isinstance(inner, (list, tuple)):
                return len(inner)
            if isinstance(inner, dict):
                nested = _deregistration_count(inner)
                if nested is not None:
                    return nested
    return None


def subnet_pressure(snapshot: Any,
                    deregistrations_payload: Any = None) -> dict:
    """Subnet-level churn pressure: fullness, zero mass, immunity, deregs.

    ``recent_deregistrations`` is ``None`` when no payload was supplied or
    its shape carried no countable events -- unknown is reported as
    unknown, never as zero.
    """
    neurons = _neurons(snapshot)
    hyperparams = _hyperparams(snapshot)
    block = _current_block(snapshot)
    count = _neuron_count(snapshot, neurons)
    max_uids = _max_uids(snapshot)
    is_full = count >= max_uids
    eligible = _eligible_sorted(snapshot)
    zero_eligible = sum(1 for n in eligible if _incentive(n) <= 0)
    immune_count = sum(
        1 for n in neurons
        if not _is_burn(n) and _is_immune(n, hyperparams, block)
    )
    recent = _deregistration_count(deregistrations_payload)

    notes = []
    if is_full:
        notes.append(
            f"Subnet is full ({count}/{max_uids} UIDs): every new "
            f"registration prunes the bottom eligible UID."
        )
    else:
        notes.append(
            f"Subnet has {max_uids - count} open slot(s) "
            f"({count}/{max_uids} UIDs): registrations append until it "
            f"fills, so pruning pressure is latent, not active."
        )
    if eligible and zero_eligible:
        share = zero_eligible / len(eligible) * 100.0
        notes.append(
            f"{zero_eligible} of {len(eligible)} eligible UIDs "
            f"({share:.0f}%) earn zero incentive; among them the oldest "
            f"registration is pruned first, so churn risk is concentrated "
            f"in the oldest zero-incentive UIDs."
        )
    elif eligible:
        notes.append(
            f"All {len(eligible)} eligible UIDs earn positive incentive; "
            f"pruning order is decided by incentive, not age."
        )
    if immune_count:
        notes.append(
            f"{immune_count} UID(s) are still in immunity and will join "
            f"the eligible pool as their protection expires."
        )
    if recent is None:
        if deregistrations_payload is not None:
            notes.append(
                "Recent deregistration count could not be read from the "
                "payload provided."
            )
    elif recent == 0:
        notes.append("No recent deregistrations reported; slots are stable.")
    else:
        notes.append(
            f"{recent} recent deregistration(s) reported; slots are "
            f"actively turning over."
        )

    return {
        "neuron_count": count,
        "max_uids": max_uids,
        "is_full": is_full,
        "zero_incentive_eligible": zero_eligible,
        "immune_count": immune_count,
        "recent_deregistrations": recent,
        "churn_note": " ".join(notes),
    }
