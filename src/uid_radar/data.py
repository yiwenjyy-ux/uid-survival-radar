"""Data access layer: fetch subnet state, cache it, or replay fixtures.

Primary source is the free, keyless metagraph.sh API
(``https://api.metagraph.sh/api/v1``), verified live 2026-12-11. Every
response uses the envelope ``{ok, schema_version, data, meta}``; this module
unwraps it and turns payloads into the typed models in ``models.py``.

Design choices, honestly stated:

* Read-only forever. No wallet, no signing, no keys — this tool only warns.
* TaoStats' current API requires a key (401 without one), so it is an
  optional adapter skeleton keyed off ``TAOSTATS_API_KEY`` and never a
  requirement. The radar works fully without it.
* Offline mode replays JSON fixtures captured from the real API, so demos
  and tests never depend on the network being up.
* A short on-disk cache (120s TTL) keeps repeated CLI invocations polite
  toward a free public API; 12s blocks mean 120s is at most ~10 blocks old.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional, Union
from urllib import error, request

from .models import BurnPoint, Hyperparams, Neuron, SubnetSnapshot

DEFAULT_BASE_URL = "https://api.metagraph.sh/api/v1"
USER_AGENT = "uid-survival-radar/0.1 (+https://api.metagraph.sh; read-only miner risk tool)"
CACHE_TTL_SECONDS = 120
_MAX_RETRIES = 2  # retries after the first attempt, on 5xx / network errors
_BACKOFF_BASE_SECONDS = 0.5


class RadarDataError(Exception):
    """Raised when subnet data cannot be fetched or parsed.

    The message is written for a human at a terminal: what was requested,
    what went wrong, and (where useful) what to try instead.
    """


def _unwrap_envelope(payload: object, url: str) -> dict:
    """Validate the {ok, data} envelope and return the data payload."""
    if not isinstance(payload, dict):
        raise RadarDataError(f"Unexpected response from {url}: not a JSON object.")
    if payload.get("ok") is not True:
        detail = payload.get("error") or payload.get("message") or "ok != true"
        raise RadarDataError(f"API reported failure for {url}: {detail}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RadarDataError(f"Unexpected response from {url}: missing 'data' object.")
    return data


class MetagraphedClient:
    """Client for the metagraph.sh API with cache + offline fixture modes.

    Parameters mirror the module contract. ``offline_fixture_dir`` switches
    every method to reading ``sn{netuid}_*.json`` files from that directory
    (the layout ``save_fixture`` and the capture script produce) and never
    touches the network.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        cache_dir: Optional[Union[str, Path]] = None,
        timeout: float = 20,
        offline_fixture_dir: Optional[Union[str, Path]] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.timeout = timeout
        self.offline_fixture_dir = (
            Path(offline_fixture_dir) if offline_fixture_dir else None
        )

    # -- transport ---------------------------------------------------------

    def _get(self, path: str) -> dict:
        """GET one endpoint, unwrap the envelope, retry transient failures.

        Retries (2, exponential backoff) apply to HTTP 5xx and network-level
        errors only. A 4xx is a caller/data problem and fails immediately —
        retrying it would just hammer a free API for nothing.
        """
        url = f"{self.base_url}{path}"
        last_error: Optional[Exception] = None
        for attempt in range(_MAX_RETRIES + 1):
            if attempt:
                time.sleep(_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))
            req = request.Request(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            try:
                with request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read()
            except error.HTTPError as exc:
                if 500 <= exc.code < 600:
                    last_error = exc
                    continue
                raise RadarDataError(
                    f"HTTP {exc.code} from {url} — the subnet or resource "
                    f"may not exist, or the API rejected the request."
                ) from exc
            except (error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                continue
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RadarDataError(
                    f"Could not parse JSON from {url}: {exc}"
                ) from exc
            return _unwrap_envelope(payload, url)
        raise RadarDataError(
            f"Failed to fetch {url} after {_MAX_RETRIES + 1} attempts: "
            f"{last_error}. Check your connection, or run offline with "
            f"--offline fixtures/."
        )

    # -- offline helpers ---------------------------------------------------

    def _offline_path(self, filename: str) -> Path:
        assert self.offline_fixture_dir is not None
        path = self.offline_fixture_dir / filename
        if not path.is_file():
            raise RadarDataError(
                f"Offline fixture not found: {path}. Capture it first or "
                f"drop --offline to use the live API."
            )
        return path

    def _read_json_file(self, path: Path) -> dict:
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise RadarDataError(f"Could not read fixture {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise RadarDataError(f"Fixture {path} is not a JSON object.")
        return data

    # -- cache helpers -----------------------------------------------------

    def _cache_path(self, netuid: int) -> Optional[Path]:
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"sn{netuid}_snapshot.json"

    def _read_cache(self, netuid: int) -> Optional[SubnetSnapshot]:
        path = self._cache_path(netuid)
        if path is None or not path.is_file():
            return None
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return None
        if age > CACHE_TTL_SECONDS:
            return None
        try:
            return load_fixture(path)
        except RadarDataError:
            return None  # a corrupt cache must never break a live fetch

    def _write_cache(self, snapshot: SubnetSnapshot) -> None:
        path = self._cache_path(snapshot.netuid)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            save_fixture(snapshot, path)
        except OSError:
            pass  # caching is best-effort; the snapshot itself is what matters

    # -- public API --------------------------------------------------------

    def snapshot(self, netuid: int) -> SubnetSnapshot:
        """Full subnet state: metagraph + hyperparameters + current burn."""
        if self.offline_fixture_dir is not None:
            return load_fixture(self._offline_path(f"sn{netuid}_snapshot.json"))

        cached = self._read_cache(netuid)
        if cached is not None:
            return cached

        metagraph = self._get(f"/subnets/{netuid}/metagraph")
        hyper = self._get(f"/subnets/{netuid}/hyperparameters")
        burn = self._get(f"/subnets/{netuid}/burn")

        neurons_raw = metagraph.get("neurons")
        neurons = (
            [Neuron.from_dict(n) for n in neurons_raw]
            if isinstance(neurons_raw, list)
            else []
        )
        snapshot = SubnetSnapshot(
            netuid=int(metagraph.get("netuid") or netuid),
            block_number=int(metagraph.get("block_number") or 0),
            captured_at=str(metagraph.get("captured_at") or ""),
            neurons=neurons,
            hyperparams=Hyperparams.from_dict(hyper.get("hyperparameters")),
            burn_tao=float(burn.get("burn_tao") or 0.0),
        )
        self._write_cache(snapshot)
        return snapshot

    def burn_history(self, netuid: int) -> list:
        """Recent burn-price observations, oldest first.

        The API returns points newest-first; we reverse them so callers can
        treat the list as a time series without thinking about it.
        """
        if self.offline_fixture_dir is not None:
            payload = self._read_json_file(
                self._offline_path(f"sn{netuid}_burn_history.json")
            )
        else:
            payload = self._get(f"/subnets/{netuid}/burn/history")
        points_raw = payload.get("points")
        points = (
            [BurnPoint.from_dict(p) for p in points_raw]
            if isinstance(points_raw, list)
            else []
        )
        points.reverse()
        return points

    def deregistrations(self, netuid: int) -> dict:
        """Raw deregistration payload (uid-reuse derivation, lower bound).

        Returned unmodelled on purpose: the derivation metadata (lookback,
        unattributed count) matters for honest churn reporting, and the risk
        engine reads only the counts/events it needs.
        """
        if self.offline_fixture_dir is not None:
            return self._read_json_file(
                self._offline_path(f"sn{netuid}_deregistrations.json")
            )
        return self._get(f"/subnets/{netuid}/deregistrations")


class TaoStatsClient:
    """Optional TaoStats adapter skeleton — never required.

    TaoStats' current API answers 401 without a key, and this project does
    not ask miners to register anywhere. If a user already has a key they
    can export ``TAOSTATS_API_KEY``; until the adapter is fleshed out its
    methods raise a clear error instead of pretending to work.
    """

    def __init__(self, api_key: Optional[str] = None) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get(
            "TAOSTATS_API_KEY"
        )

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def snapshot(self, netuid: int) -> SubnetSnapshot:
        if not self.available:
            raise RadarDataError(
                "TaoStats adapter needs TAOSTATS_API_KEY (its API returns "
                "401 without one). The default metagraph.sh source needs "
                "no key — just use MetagraphedClient."
            )
        raise RadarDataError(
            "TaoStats adapter is a skeleton in this build; use "
            "MetagraphedClient (free, keyless) for live data."
        )


# -- fixture serialisation ---------------------------------------------------


def save_fixture(snapshot: SubnetSnapshot, path: Union[str, Path]) -> Path:
    """Write a snapshot as flat JSON (the shape fixtures/cache/web share)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(snapshot.to_dict(), fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    return path


def load_fixture(path: Union[str, Path]) -> SubnetSnapshot:
    """Load a snapshot written by ``save_fixture``.

    Tolerates two wrappings seen in the wild — ``{"snapshot": {...}}`` and a
    raw API envelope ``{"ok": true, "data": {...}}`` — so hand-captured
    files still load.
    """
    path = Path(path)
    try:
        with path.open("r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except OSError as exc:
        raise RadarDataError(f"Could not read fixture {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RadarDataError(f"Fixture {path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RadarDataError(f"Fixture {path} is not a JSON object.")
    inner = payload.get("snapshot")
    if isinstance(inner, dict):
        payload = inner
    elif payload.get("ok") is True and isinstance(payload.get("data"), dict):
        payload = payload["data"]
    return SubnetSnapshot.from_dict(payload)
