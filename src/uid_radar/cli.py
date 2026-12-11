"""Command-line interface for UID Survival Radar.

Subcommands
-----------
check    Risk card for one UID/hotkey. Exit 2 = DANGER/CRITICAL,
         1 = WATCH, 0 = SAFE/IMMUNE, 3 = error. Built for cron/CI gating.
danger   Table of the most-at-risk UIDs on a subnet (a report; exit 0).
cost     Current registration burn + history window advice (exit 0).
watch    Check every entry of a watchlist file; exit code is the worst
         level found (3 if any entry errored). ``--alert-file`` writes
         alert payloads (see alerts.py) for DANGER+ entries. Payloads are
         only written to disk, never sent.
whatif   Incentive needed for a UID to reach a safer level (exit 0).
export   Write a JSON snapshot (danger zone + burn + immunity countdowns)
         for the static dashboard in web/index.html (exit 0).

Every subcommand accepts ``--json`` (machine-readable stdout) and
``--offline DIR`` (read fixtures from DIR instead of the network).
Human output is plain aligned text with no colour codes unless
``--color`` is passed. Errors go to stderr with exit code 3.

Mechanism assumptions (mirroring risk.py): a full subnet prunes the
eligible neuron (not immune, not the burn UID) with the lowest incentive
when a new burned registration arrives; block time is 12s wherever a
duration is shown.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# Data layer and risk engine are separate modules built against the same
# contract. Import defensively so `--help` and argument errors still work
# (and report a clean exit 3) if a sibling module is missing or broken.
_IMPORT_ERRORS: list[str] = []

try:  # pragma: no cover - exercised via whichever modules are present
    from .data import MetagraphedClient, RadarDataError
except Exception as exc:  # noqa: BLE001 - reported to the user verbatim
    _IMPORT_ERRORS.append(f"data layer unavailable: {exc}")

    class RadarDataError(Exception):
        """Fallback so error handling works without the data layer."""

    MetagraphedClient = None  # type: ignore[assignment]

try:  # pragma: no cover
    from .risk import (
        assess_uid,
        danger_zone,
        immunity_remaining_blocks,
        registration_window,
        subnet_pressure,
        what_if,
    )
except Exception as exc:  # noqa: BLE001
    _IMPORT_ERRORS.append(f"risk engine unavailable: {exc}")
    assess_uid = danger_zone = immunity_remaining_blocks = None  # type: ignore[assignment]
    registration_window = subnet_pressure = what_if = None  # type: ignore[assignment]

from .alerts import CHANNELS, build_alert

__all__ = ["main", "build_parser", "LEVEL_EXIT_CODES"]

LEVEL_EXIT_CODES = {
    "CRITICAL": 2,
    "DANGER": 2,
    "WATCH": 1,
    "SAFE": 0,
    "IMMUNE": 0,
}
_SEVERITY = {"IMMUNE": 0, "SAFE": 1, "WATCH": 2, "DANGER": 3, "CRITICAL": 4}
_LEVEL_ANSI = {
    "CRITICAL": "\033[1;31m",
    "DANGER": "\033[31m",
    "WATCH": "\033[33m",
    "SAFE": "\033[32m",
    "IMMUNE": "\033[34m",
}
_ANSI_RESET = "\033[0m"
BLOCK_SECONDS = 12  # stated assumption, same as risk.blocks_to_seconds


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _to_dict(obj: Any) -> dict:
    if isinstance(obj, dict):
        return dict(obj)
    if is_dataclass(obj):
        return asdict(obj)
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in vars(obj).items() if not k.startswith("_")}
    return {"value": obj}


def _fmt_num(value: Any, spec: str = ".6g") -> str:
    if value is None:
        return "-"
    try:
        return format(float(value), spec)
    except (TypeError, ValueError):
        return str(value)


def _fmt_tao(value: Any) -> str:
    if value is None:
        return "-"
    return f"{float(value):,.4f} TAO"


def _fmt_signed(value: Any) -> str:
    if value is None:
        return "-"
    return format(float(value), "+.6g")


def _short_hotkey(hotkey: Any) -> str:
    text = str(hotkey or "-")
    if len(text) <= 20:
        return text
    return f"{text[:10]}...{text[-6:]}"


def _level_text(level: str, color: bool) -> str:
    label = f"[{level}]"
    if color and level in _LEVEL_ANSI:
        return f"{_LEVEL_ANSI[level]}{label}{_ANSI_RESET}"
    return label


def _table(headers: list[str], rows: list[list[str]]) -> str:
    """Render an aligned plain-text table (no colour, no box drawing)."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = [
        "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip(),
        "  ".join("-" * widths[i] for i in range(len(headers))),
    ]
    for row in rows:
        lines.append(
            "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
        )
    return "\n".join(lines)


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _require(name: str, obj: Any) -> Any:
    if obj is None:
        detail = "; ".join(_IMPORT_ERRORS) or "module not installed"
        raise RadarDataError(f"{name} is unavailable ({detail})")
    return obj


def _make_client(args: argparse.Namespace) -> Any:
    client_cls = _require("MetagraphedClient", MetagraphedClient)
    if getattr(args, "offline", None):
        return client_cls(offline_fixture_dir=args.offline)
    return client_cls()


def _resolve_uid(snapshot: Any, uid: Optional[int], hotkey: Optional[str]) -> int:
    if uid is not None:
        return uid
    neuron = snapshot.by_hotkey(hotkey)
    if neuron is None:
        raise ValueError(
            f"hotkey {hotkey} not found on subnet {_get(snapshot, 'netuid')}"
        )
    return int(_get(neuron, "uid"))


def _pressure(snapshot: Any) -> Optional[dict]:
    """Subnet pressure stats, or None if the engine cannot provide them."""
    if subnet_pressure is None:
        return None
    try:
        return _to_dict(subnet_pressure(snapshot))
    except Exception:  # noqa: BLE001 - pressure is context, never fatal
        return None


def _burn_window(client: Any, netuid: int, current_burn: Any) -> tuple[Optional[dict], list, Optional[str]]:
    """(window dict, history points, error note) - history is best-effort."""
    try:
        points = client.burn_history(netuid) or []
    except Exception as exc:  # noqa: BLE001 - cost still reports current burn
        return None, [], str(exc)
    if registration_window is None:
        return None, list(points), "risk engine unavailable"
    try:
        window = _to_dict(registration_window(points, current_burn))
    except Exception as exc:  # noqa: BLE001
        return None, list(points), str(exc)
    return window, list(points), None


def _worst_level(levels: list[str]) -> Optional[str]:
    if not levels:
        return None
    return max(levels, key=lambda lv: _SEVERITY.get(lv, 0))


# --------------------------------------------------------------------------
# Argument parsing
# --------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    """ArgumentParser that exits 3 (our error code) instead of 2.

    Exit 2 is reserved for "DANGER/CRITICAL" so scripts can tell a usage
    error apart from a genuine risk alert.
    """

    def error(self, message: str) -> None:  # noqa: D102
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {number}")
    return number


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {number}")
    return number


def _add_common(parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    default = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "--json", action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="print machine-readable JSON instead of text",
    )
    parser.add_argument(
        "--offline", metavar="DIR", default=default,
        help="read fixtures from DIR instead of calling the network",
    )
    parser.add_argument(
        "--color", action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="colourise risk levels (off by default)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="uid-radar",
        description=(
            "UID Survival Radar: deregistration-risk warnings for Bittensor"
            " miners. Exit codes: 0 safe/immune, 1 watch, 2 danger/critical,"
            " 3 error."
        ),
    )
    _add_common(parser, suppress_defaults=False)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        child = sub.add_parser(name, help=help_text, description=help_text)
        _add_common(child, suppress_defaults=True)
        return child

    p = add("check", "risk card for one UID or hotkey (exit code = risk level)")
    p.add_argument("--netuid", type=_non_negative_int, required=True)
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--uid", type=_non_negative_int)
    target.add_argument("--hotkey")
    p.add_argument("--danger-zone", type=_positive_int, default=16,
                   help="danger-zone size in UIDs (default 16)")

    p = add("danger", "table of the most-at-risk UIDs on a subnet")
    p.add_argument("--netuid", type=_non_negative_int, required=True)
    p.add_argument("--top", type=_positive_int, default=16,
                   help="how many UIDs to show (default 16)")

    p = add("cost", "registration burn now, history window, timing advice")
    p.add_argument("--netuid", type=_non_negative_int, required=True)

    p = add("watch", "check every entry in a watchlist file")
    p.add_argument("--file", required=True, help="watchlist JSON file")
    p.add_argument("--danger-zone", type=_positive_int, default=16)
    p.add_argument("--alert-file", metavar="PATH",
                   help="write alert payloads for DANGER+ entries to PATH")
    p.add_argument("--alert-channel", choices=CHANNELS, default="generic",
                   help="payload shape for --alert-file (default generic)")

    p = add("whatif", "incentive needed for a UID to reach a safer level")
    p.add_argument("--netuid", type=_non_negative_int, required=True)
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--uid", type=_non_negative_int)
    target.add_argument("--hotkey")
    p.add_argument("--target-level", choices=("SAFE", "WATCH", "DANGER"),
                   default="SAFE")

    p = add("export", "write dashboard JSON (danger zone + burn + immunity)")
    p.add_argument("--netuid", type=_non_negative_int, required=True)
    p.add_argument("--out", default="web/data.json",
                   help="output path (default web/data.json)")
    p.add_argument("--top", type=_positive_int, default=16,
                   help="danger-zone size to export (default 16)")

    return parser


# --------------------------------------------------------------------------
# Subcommands
# --------------------------------------------------------------------------

def _cmd_check(args: argparse.Namespace) -> int:
    client = _make_client(args)
    snapshot = client.snapshot(args.netuid)
    uid = _resolve_uid(snapshot, args.uid, args.hotkey)
    report = _require("assess_uid", assess_uid)(
        snapshot, uid, danger_zone=args.danger_zone
    )
    level = str(_get(report, "level", "SAFE"))
    if args.json:
        payload = _to_dict(report)
        payload["block_number"] = _get(snapshot, "block_number")
        payload["captured_at"] = _get(snapshot, "captured_at")
        _emit_json(payload)
    else:
        print(_render_card(report, snapshot, color=args.color))
    return LEVEL_EXIT_CODES.get(level, 0)


def _render_card(report: Any, snapshot: Any, *, color: bool) -> str:
    level = str(_get(report, "level", "UNKNOWN"))
    netuid = _get(report, "netuid")
    uid = _get(report, "uid")
    rank = _get(report, "incentive_rank_from_bottom")
    eligible = _get(report, "eligible_count")
    zone = _get(report, "danger_zone_size")
    immunity_left = _get(report, "immunity_blocks_left") or 0
    eta_hours = _get(report, "immunity_eta_hours")

    lines = [
        f"UID Survival Radar - SN{netuid} UID {uid}  {_level_text(level, color)}",
        f"  Hotkey        {_short_hotkey(_get(report, 'hotkey'))}",
        f"  Incentive     {_fmt_num(_get(report, 'incentive'))}"
        f"  (percentile {_fmt_num(_get(report, 'percentile'), '.1f')})",
    ]
    if rank is not None and eligible is not None:
        lines.append(
            f"  Rank          #{rank} from bottom of {eligible} eligible"
            f"  (danger zone: bottom {zone})"
        )
    lines.append(
        f"  Safety margin {_fmt_signed(_get(report, 'safety_margin'))}"
        " vs danger-line incentive"
    )
    if immunity_left > 0:
        eta = eta_hours if eta_hours is not None else (
            immunity_left * BLOCK_SECONDS / 3600
        )
        lines.append(
            f"  Immunity      {immunity_left:,} blocks left"
            f" (~{eta:.1f}h at {BLOCK_SECONDS}s/block)"
        )
    else:
        lines.append("  Immunity      expired - eligible for pruning")
    block = _get(snapshot, "block_number")
    if block is not None:
        lines.append(f"  Snapshot      block {block:,}")
    reasons = _get(report, "reasons") or []
    if reasons:
        lines.append("  Reasons:")
        lines.extend(f"    - {reason}" for reason in reasons)
    if level in ("CRITICAL", "DANGER", "WATCH"):
        lines.append(
            f"  Next          uid-radar whatif --netuid {netuid} --uid {uid}"
        )
    return "\n".join(lines)


def _cmd_danger(args: argparse.Namespace) -> int:
    client = _make_client(args)
    snapshot = client.snapshot(args.netuid)
    reports = _require("danger_zone", danger_zone)(snapshot, size=args.top)
    pressure = _pressure(snapshot)
    if args.json:
        _emit_json({
            "netuid": args.netuid,
            "block_number": _get(snapshot, "block_number"),
            "captured_at": _get(snapshot, "captured_at"),
            "pressure": pressure,
            "danger_zone": [_to_dict(r) for r in reports],
        })
        return 0

    block = _get(snapshot, "block_number")
    print(
        f"Danger zone - SN{args.netuid}"
        f" (block {block:,}, most at risk first)" if isinstance(block, int)
        else f"Danger zone - SN{args.netuid} (most at risk first)"
    )
    if pressure:
        print(
            f"  neurons {pressure.get('neuron_count')}/{pressure.get('max_uids')}"
            f"  full={'yes' if pressure.get('is_full') else 'no'}"
            f"  zero-incentive eligible={pressure.get('zero_incentive_eligible')}"
            f"  immune={pressure.get('immune_count')}"
        )
        if pressure.get("churn_note"):
            print(f"  {pressure['churn_note']}")
    rows = []
    for i, report in enumerate(reports, start=1):
        immunity_left = _get(report, "immunity_blocks_left") or 0
        rows.append([
            str(i),
            str(_get(report, "uid")),
            _level_text(str(_get(report, "level")), args.color),
            _fmt_num(_get(report, "incentive")),
            f"#{_get(report, 'incentive_rank_from_bottom')}"
            f"/{_get(report, 'eligible_count')}",
            _fmt_signed(_get(report, "safety_margin")),
            f"{immunity_left:,}" if immunity_left else "-",
            _short_hotkey(_get(report, "hotkey")),
        ])
    print(_table(
        ["#", "UID", "LEVEL", "INCENTIVE", "RANK", "MARGIN", "IMMUNE_BLK", "HOTKEY"],
        rows,
    ))
    return 0


def _cmd_cost(args: argparse.Namespace) -> int:
    client = _make_client(args)
    snapshot = client.snapshot(args.netuid)
    current = _get(snapshot, "burn_tao")
    window, points, note = _burn_window(client, args.netuid, current)
    if current is None and window is not None:
        current = window.get("current")
    if args.json:
        _emit_json({
            "netuid": args.netuid,
            "block_number": _get(snapshot, "block_number"),
            "burn_tao": current,
            "window": window,
            "history_points": len(points),
            "history_note": note,
        })
        return 0

    print(f"Registration cost - SN{args.netuid}"
          f" (block {_get(snapshot, 'block_number')})")
    print(f"  Burn now      {_fmt_tao(current)}")
    if window:
        print(f"  7d min        {_fmt_tao(window.get('min_7d'))}")
        print(f"  7d median     {_fmt_tao(window.get('median_7d'))}")
        print(f"  7d max        {_fmt_tao(window.get('max_7d'))}")
        print(
            "  Percentile    "
            f"{_fmt_num(window.get('percentile_of_current'), '.1f')}"
            " (0 = cheapest in window)"
        )
        print(f"  Trend         {window.get('trend', '-')}")
        if window.get("advice"):
            print(f"  Advice        {window['advice']}")
    elif note:
        print(f"  History       unavailable ({note})")
    return 0


def _load_watchlist(path: str) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = raw.get("watchlist") if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or not entries:
        raise ValueError(
            f"{path}: expected a non-empty JSON list of"
            " {netuid, uid|hotkey, label} entries"
        )
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or "netuid" not in entry:
            raise ValueError(f"{path}: entry {i} is missing 'netuid'")
        if "uid" not in entry and "hotkey" not in entry:
            raise ValueError(f"{path}: entry {i} needs 'uid' or 'hotkey'")
    return entries


def _cmd_watch(args: argparse.Namespace) -> int:
    entries = _load_watchlist(args.file)
    client = _make_client(args)
    assess = _require("assess_uid", assess_uid)

    snapshots: dict[int, Any] = {}  # one fetch per subnet, however many UIDs
    results: list[dict] = []
    reports: list[Any] = []
    errors: list[dict] = []

    for entry in entries:
        netuid = int(entry["netuid"])
        label = str(entry.get("label") or f"SN{netuid}")
        try:
            if netuid not in snapshots:
                snapshots[netuid] = client.snapshot(netuid)
            snapshot = snapshots[netuid]
            uid = _resolve_uid(
                snapshot,
                int(entry["uid"]) if entry.get("uid") is not None else None,
                entry.get("hotkey"),
            )
            report = assess(snapshot, uid, danger_zone=args.danger_zone)
        except Exception as exc:  # noqa: BLE001 - one bad entry must not hide the rest
            errors.append({"label": label, "netuid": netuid, "error": str(exc)})
            continue
        reports.append(report)
        row = _to_dict(report)
        row["label"] = label
        results.append(row)

    levels = [str(r.get("level")) for r in results]
    worst = _worst_level(levels)
    by_level: dict[str, int] = {}
    for level in levels:
        by_level[level] = by_level.get(level, 0) + 1

    alerts_written = 0
    if args.alert_file:
        payloads = [
            build_alert(report, channel=args.alert_channel)
            for report in reports
            if str(_get(report, "level")) in ("DANGER", "CRITICAL")
        ]
        out_path = Path(args.alert_file)
        if out_path.parent != Path(""):
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payloads, indent=2, default=str) + "\n", encoding="utf-8"
        )
        alerts_written = len(payloads)

    if args.json:
        _emit_json({
            "results": results,
            "errors": errors,
            "summary": {
                "total": len(entries),
                "checked": len(results),
                "by_level": by_level,
                "worst_level": worst,
            },
            "alert_file": args.alert_file,
            "alerts_written": alerts_written,
        })
    else:
        print(f"Watchlist - {len(results)}/{len(entries)} checked")
        rows = [[
            str(r["label"]),
            f"SN{r.get('netuid')}",
            str(r.get("uid")),
            _level_text(str(r.get("level")), args.color),
            f"#{r.get('incentive_rank_from_bottom')}/{r.get('eligible_count')}",
            _fmt_num(r.get("incentive")),
        ] for r in results]
        if rows:
            print(_table(
                ["LABEL", "SUBNET", "UID", "LEVEL", "RANK", "INCENTIVE"], rows
            ))
        for error in errors:
            print(
                f"  error: {error['label']} (SN{error['netuid']}): {error['error']}",
                file=sys.stderr,
            )
        counts = ", ".join(
            f"{level}={by_level[level]}"
            for level in sorted(by_level, key=lambda lv: -_SEVERITY.get(lv, 0))
        )
        print(f"Summary: {counts or 'none'}; worst = {worst or '-'}")
        if args.alert_file:
            print(
                f"Wrote {alerts_written} alert payload(s)"
                f" ({args.alert_channel}) to {args.alert_file}"
            )

    if errors:
        return 3
    return LEVEL_EXIT_CODES.get(worst or "SAFE", 0)


def _cmd_whatif(args: argparse.Namespace) -> int:
    client = _make_client(args)
    snapshot = client.snapshot(args.netuid)
    uid = _resolve_uid(snapshot, args.uid, args.hotkey)
    result = _to_dict(_require("what_if", what_if)(
        snapshot, uid, target_level=args.target_level
    ))
    if args.json:
        payload = {"netuid": args.netuid, "uid": uid,
                   "target_level": args.target_level}
        payload.update(result)
        _emit_json(payload)
        return 0

    print(f"What-if - SN{args.netuid} UID {uid} -> {args.target_level}")
    print(f"  Current incentive  {_fmt_num(result.get('current_incentive'))}")
    print(f"  Needed incentive   {_fmt_num(result.get('needed_incentive'))}")
    print(f"  Delta              {_fmt_signed(result.get('delta'))}")
    if result.get("needed_rank_from_bottom") is not None:
        print(
            "  Needed rank        "
            f"#{result['needed_rank_from_bottom']} from bottom or better"
        )
    if result.get("explanation"):
        print(f"  {result['explanation']}")
    return 0


def _immunity_watch(snapshot: Any, limit: int = 32) -> list[dict]:
    """Neurons still in immunity, soonest expiry first (dashboard feed)."""
    block = _get(snapshot, "block_number") or 0
    hyperparams = _get(snapshot, "hyperparams")
    immunity_period = _get(hyperparams, "immunity_period") or 0
    rows = []
    for neuron in _get(snapshot, "neurons") or []:
        if immunity_remaining_blocks is not None:
            try:
                left = immunity_remaining_blocks(neuron, hyperparams, block)
            except Exception:  # noqa: BLE001 - fall back to the raw formula
                left = None
        else:
            left = None
        if left is None:
            registered = _get(neuron, "registered_at_block")
            if registered is None:
                continue
            left = max(0, registered + immunity_period - block)
        if left > 0:
            rows.append({
                "uid": _get(neuron, "uid"),
                "hotkey": _get(neuron, "hotkey"),
                "incentive": _get(neuron, "incentive"),
                "immunity_blocks_left": left,
                "immunity_eta_hours": round(left * BLOCK_SECONDS / 3600, 2),
            })
    rows.sort(key=lambda r: r["immunity_blocks_left"])
    return rows[:limit]


def _cmd_export(args: argparse.Namespace) -> int:
    client = _make_client(args)
    snapshot = client.snapshot(args.netuid)
    reports = _require("danger_zone", danger_zone)(snapshot, size=args.top)
    current_burn = _get(snapshot, "burn_tao")
    window, points, note = _burn_window(client, args.netuid, current_burn)
    hyperparams = _get(snapshot, "hyperparams")

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "uid-radar export",
        "netuid": args.netuid,
        "block_number": _get(snapshot, "block_number"),
        "captured_at": _get(snapshot, "captured_at"),
        "burn_tao": current_burn,
        "burn_window": window,
        "burn_history_note": note,
        "burn_points": [
            {
                "observed_at": _get(p, "observed_at"),
                "burn_tao": _get(p, "burn_tao"),
            }
            for p in points
        ],
        "pressure": _pressure(snapshot),
        "hyperparams": {
            key: _get(hyperparams, key)
            for key in (
                "immunity_period", "tempo", "min_burn_tao", "max_burn_tao",
                "activity_cutoff", "registration_allowed",
            )
        },
        "danger_zone": [_to_dict(r) for r in reports],
        "immunity_watch": _immunity_watch(snapshot),
        "assumptions": (
            "Full subnet prunes the eligible neuron (not immune, not burn UID)"
            " with the lowest incentive on a new burned registration;"
            f" block time {BLOCK_SECONDS}s."
        ),
    }
    out_path = Path(args.out)
    if out_path.parent != Path(""):
        out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8"
    )
    if args.json:
        _emit_json({
            "out": str(out_path),
            "netuid": args.netuid,
            "danger_zone_count": len(payload["danger_zone"]),
            "immunity_watch_count": len(payload["immunity_watch"]),
            "burn_tao": current_burn,
        })
    else:
        print(
            f"Wrote {out_path}: SN{args.netuid}"
            f" danger_zone={len(payload['danger_zone'])}"
            f" immunity_watch={len(payload['immunity_watch'])}"
            f" burn={_fmt_tao(current_burn)}"
        )
        print("Open web/index.html (it loads data.json next to it).")
    return 0


_COMMANDS = {
    "check": _cmd_check,
    "danger": _cmd_danger,
    "cost": _cmd_cost,
    "watch": _cmd_watch,
    "whatif": _cmd_whatif,
    "export": _cmd_export,
}


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point. Returns the process exit code (see module docstring)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help(sys.stderr)
        return 3
    try:
        return _COMMANDS[args.command](args)
    except (RadarDataError, ValueError, KeyError, OSError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
