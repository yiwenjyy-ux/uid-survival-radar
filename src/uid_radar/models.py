"""Typed data models for UID Survival Radar.

These dataclasses mirror the public metagraph.sh API payloads (verified live
2026-12-11) but are deliberately tolerant: any field the API omits, renames,
or sends as ``null`` falls back to a safe default instead of crashing the
tool. A risk report built on slightly stale defaults beats no report at all
when a miner is about to lose a UID.

All amounts are in TAO unless the field name says otherwise. Block numbers
are Bittensor mainnet blocks; the chain targets ~12 seconds per block (the
conversion lives in ``risk.blocks_to_seconds``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


def _as_float(value: Any, default: float = 0.0) -> float:
    """Coerce an API value to float, tolerating None / strings / junk."""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    """Coerce an API value to int, tolerating None / floats / junk."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return bool(value)


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


@dataclass
class Neuron:
    """One registered UID slot on a subnet.

    Field names mirror the metagraph endpoint. ``rank`` and ``axon`` are
    legitimately ``null`` for inactive neurons, so they stay Optional.
    ``incentive`` is the miner score that decides pruning order when the
    subnet is full; ``dividends`` is the validator analogue.
    """

    uid: int = 0
    hotkey: str = ""
    coldkey: str = ""
    active: bool = False
    validator_permit: bool = False
    rank: Optional[float] = None
    trust: float = 0.0
    validator_trust: float = 0.0
    consensus: float = 0.0
    incentive: float = 0.0
    dividends: float = 0.0
    emission_tao: float = 0.0
    stake_tao: float = 0.0
    registered_at_block: int = 0
    is_immunity_period: bool = False
    axon: Optional[dict] = None
    is_burn_uid: bool = False
    # Extra fields observed in the live payload; kept so fixtures round-trip.
    axon_routable: Optional[bool] = None
    take: Optional[float] = None

    @classmethod
    def from_dict(cls, raw: Any) -> "Neuron":
        """Build from an API neuron dict; non-dict input yields a default."""
        if not isinstance(raw, dict):
            return cls()
        rank = raw.get("rank")
        take = raw.get("take")
        axon = raw.get("axon")
        routable = raw.get("axon_routable")
        return cls(
            uid=_as_int(raw.get("uid")),
            hotkey=_as_str(raw.get("hotkey")),
            coldkey=_as_str(raw.get("coldkey")),
            active=_as_bool(raw.get("active")),
            validator_permit=_as_bool(raw.get("validator_permit")),
            rank=None if rank is None else _as_float(rank),
            trust=_as_float(raw.get("trust")),
            validator_trust=_as_float(raw.get("validator_trust")),
            consensus=_as_float(raw.get("consensus")),
            incentive=_as_float(raw.get("incentive")),
            dividends=_as_float(raw.get("dividends")),
            emission_tao=_as_float(raw.get("emission_tao")),
            stake_tao=_as_float(raw.get("stake_tao")),
            registered_at_block=_as_int(raw.get("registered_at_block")),
            is_immunity_period=_as_bool(raw.get("is_immunity_period")),
            axon=axon if isinstance(axon, dict) else None,
            is_burn_uid=_as_bool(raw.get("is_burn_uid")),
            axon_routable=None if routable is None else _as_bool(routable),
            take=None if take is None else _as_float(take),
        )

    def to_dict(self) -> dict:
        return {
            "uid": self.uid,
            "hotkey": self.hotkey,
            "coldkey": self.coldkey,
            "active": self.active,
            "validator_permit": self.validator_permit,
            "rank": self.rank,
            "trust": self.trust,
            "validator_trust": self.validator_trust,
            "consensus": self.consensus,
            "incentive": self.incentive,
            "dividends": self.dividends,
            "emission_tao": self.emission_tao,
            "stake_tao": self.stake_tao,
            "registered_at_block": self.registered_at_block,
            "is_immunity_period": self.is_immunity_period,
            "axon": self.axon,
            "is_burn_uid": self.is_burn_uid,
            "axon_routable": self.axon_routable,
            "take": self.take,
        }


# Hyperparameter keys we model explicitly; anything else the API sends is
# preserved verbatim in Hyperparams.extra so fixtures never lose data.
_HYPERPARAM_FIELDS = (
    "immunity_period",
    "tempo",
    "max_validators",
    "min_burn_tao",
    "max_burn_tao",
    "burn_half_life",
    "burn_increase_mult",
    "target_regs_per_interval",
    "max_regs_per_block",
    "registration_allowed",
    "activity_cutoff",
)


@dataclass
class Hyperparams:
    """Subnet hyperparameters that drive registration cost and pruning.

    Defaults are the common mainnet values (immunity 5000 blocks, tempo 360)
    so a partial payload still produces sane risk math; real values always
    override them when present.
    """

    immunity_period: int = 5000
    tempo: int = 360
    max_validators: int = 64
    min_burn_tao: float = 0.0
    max_burn_tao: float = 0.0
    burn_half_life: int = 0
    burn_increase_mult: float = 1.0
    target_regs_per_interval: int = 0
    max_regs_per_block: int = 0
    registration_allowed: bool = True
    activity_cutoff: int = 0
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Any) -> "Hyperparams":
        if not isinstance(raw, dict):
            return cls()
        extra = {k: v for k, v in raw.items() if k not in _HYPERPARAM_FIELDS}
        return cls(
            immunity_period=_as_int(raw.get("immunity_period"), 5000),
            tempo=_as_int(raw.get("tempo"), 360),
            max_validators=_as_int(raw.get("max_validators"), 64),
            min_burn_tao=_as_float(raw.get("min_burn_tao")),
            max_burn_tao=_as_float(raw.get("max_burn_tao")),
            burn_half_life=_as_int(raw.get("burn_half_life")),
            burn_increase_mult=_as_float(raw.get("burn_increase_mult"), 1.0),
            target_regs_per_interval=_as_int(raw.get("target_regs_per_interval")),
            max_regs_per_block=_as_int(raw.get("max_regs_per_block")),
            registration_allowed=_as_bool(raw.get("registration_allowed"), True),
            activity_cutoff=_as_int(raw.get("activity_cutoff")),
            extra=extra,
        )

    def to_dict(self) -> dict:
        data = {name: getattr(self, name) for name in _HYPERPARAM_FIELDS}
        data.update(self.extra)
        return data


@dataclass
class BurnPoint:
    """One observed registration-burn price (TAO) at a point in time."""

    observed_at: str = ""
    burn_tao: float = 0.0

    @classmethod
    def from_dict(cls, raw: Any) -> "BurnPoint":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            observed_at=_as_str(raw.get("observed_at")),
            burn_tao=_as_float(raw.get("burn_tao")),
        )

    def to_dict(self) -> dict:
        return {"observed_at": self.observed_at, "burn_tao": self.burn_tao}


@dataclass
class SubnetSnapshot:
    """Everything the risk engine needs about one subnet at one block.

    Assembled from three API calls (metagraph + hyperparameters + burn).
    ``block_number`` is the metagraph's block; the burn endpoint may be a
    few blocks fresher, which is immaterial at 12s/block for risk purposes.
    """

    netuid: int = 0
    block_number: int = 0
    captured_at: str = ""
    neurons: list = field(default_factory=list)  # list[Neuron]
    hyperparams: Hyperparams = field(default_factory=Hyperparams)
    burn_tao: float = 0.0

    @property
    def neuron_count(self) -> int:
        return len(self.neurons)

    def neuron(self, uid: int) -> Optional[Neuron]:
        """Look up a neuron by UID; None if the slot is not registered."""
        for n in self.neurons:
            if n.uid == uid:
                return n
        return None

    def by_hotkey(self, hotkey: str) -> Optional[Neuron]:
        """Look up a neuron by hotkey (exact match); None if absent."""
        for n in self.neurons:
            if n.hotkey == hotkey:
                return n
        return None

    def to_dict(self) -> dict:
        """Flat JSON shape shared by fixtures, cache files and the web demo."""
        return {
            "netuid": self.netuid,
            "block_number": self.block_number,
            "captured_at": self.captured_at,
            "neuron_count": len(self.neurons),
            "burn_tao": self.burn_tao,
            "hyperparams": self.hyperparams.to_dict(),
            "neurons": [n.to_dict() for n in self.neurons],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "SubnetSnapshot":
        """Rebuild from ``to_dict`` output (tolerates missing keys)."""
        if not isinstance(raw, dict):
            return cls()
        neurons_raw = raw.get("neurons")
        neurons = (
            [Neuron.from_dict(n) for n in neurons_raw]
            if isinstance(neurons_raw, list)
            else []
        )
        return cls(
            netuid=_as_int(raw.get("netuid")),
            block_number=_as_int(raw.get("block_number")),
            captured_at=_as_str(raw.get("captured_at")),
            neurons=neurons,
            hyperparams=Hyperparams.from_dict(raw.get("hyperparams")),
            burn_tao=_as_float(raw.get("burn_tao")),
        )
