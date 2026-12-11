"""Alert payload builders for UID Survival Radar.

This module only *builds* payload dictionaries shaped for common delivery
channels. It never sends anything: no network calls, no tokens, no chat IDs.
The caller (a cron job, a webhook relay, a Telegram bot the operator owns)
decides if and where a payload is delivered. ``radar watch --alert-file``
writes these payloads to a JSON file for exactly that hand-off.

Channels
--------
generic
    A flat, self-describing JSON object. Good default for custom relays.
webhook
    A Discord/Slack-compatible shape: ``text`` for Slack-style receivers,
    ``username`` + ``embeds`` for Discord-style receivers. Extra keys are
    ignored by both, so one payload serves either.
telegram
    Arguments for the Bot API ``sendMessage`` method. ``chat_id`` is a
    placeholder the operator must fill in; we never guess a destination.
"""

from __future__ import annotations

import html
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from typing import Any

__all__ = ["build_alert", "CHANNELS"]

CHANNELS = ("generic", "webhook", "telegram")

# Discord embed colours (decimal RGB) per risk level.
_LEVEL_COLORS = {
    "CRITICAL": 0xC0392B,  # red
    "DANGER": 0xE67E22,  # orange
    "WATCH": 0xF1C40F,  # yellow
    "SAFE": 0x27AE60,  # green
    "IMMUNE": 0x2980B9,  # blue
}


def _field(report: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a RiskReport dataclass or a plain dict."""
    if isinstance(report, dict):
        return report.get(name, default)
    return getattr(report, name, default)


def _report_dict(report: Any) -> dict:
    if isinstance(report, dict):
        return dict(report)
    if is_dataclass(report):
        return asdict(report)
    fields = (
        "netuid", "uid", "hotkey", "level", "incentive",
        "incentive_rank_from_bottom", "eligible_count", "danger_zone_size",
        "safety_margin", "immunity_blocks_left", "immunity_eta_hours",
        "percentile", "reasons",
    )
    return {name: _field(report, name) for name in fields}


def _message(report: Any) -> str:
    """One-paragraph human summary shared by every channel shape."""
    level = _field(report, "level", "UNKNOWN")
    netuid = _field(report, "netuid")
    uid = _field(report, "uid")
    rank = _field(report, "incentive_rank_from_bottom")
    eligible = _field(report, "eligible_count")
    incentive = _field(report, "incentive")
    reasons = _field(report, "reasons") or []

    parts = [f"[{level}] SN{netuid} UID {uid}"]
    if rank is not None and eligible is not None:
        parts.append(
            f"ranks #{rank} from the bottom among {eligible} eligible neurons"
        )
    if incentive is not None:
        parts.append(f"(incentive {incentive:.6g})")
    text = " ".join(parts) + "."
    if level in ("CRITICAL", "DANGER"):
        text += (
            " A new burned registration on a full subnet prunes the eligible"
            " neuron with the lowest incentive, so this UID is in the"
            " deregistration danger zone."
        )
    if reasons:
        text += " Reasons: " + "; ".join(str(r) for r in reasons)
    return text


def build_alert(report: Any, channel: str = "generic") -> dict:
    """Build an alert payload for ``report`` in the shape of ``channel``.

    ``report`` is a ``risk.RiskReport`` (or an equivalent dict). The result
    is JSON-serialisable and is never sent anywhere by this package.
    """
    if channel not in CHANNELS:
        raise ValueError(
            f"unknown alert channel {channel!r}; expected one of {CHANNELS}"
        )

    level = _field(report, "level", "UNKNOWN")
    message = _message(report)
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if channel == "generic":
        return {
            "type": "uid_survival_radar.alert",
            "version": 1,
            "channel": "generic",
            "generated_at": generated_at,
            "level": level,
            "netuid": _field(report, "netuid"),
            "uid": _field(report, "uid"),
            "hotkey": _field(report, "hotkey"),
            "incentive": _field(report, "incentive"),
            "incentive_rank_from_bottom": _field(
                report, "incentive_rank_from_bottom"
            ),
            "eligible_count": _field(report, "eligible_count"),
            "danger_zone_size": _field(report, "danger_zone_size"),
            "safety_margin": _field(report, "safety_margin"),
            "immunity_blocks_left": _field(report, "immunity_blocks_left"),
            "percentile": _field(report, "percentile"),
            "reasons": list(_field(report, "reasons") or []),
            "message": message,
            "report": _report_dict(report),
        }

    if channel == "webhook":
        fields = [
            {"name": "Subnet", "value": f"SN{_field(report, 'netuid')}",
             "inline": True},
            {"name": "UID", "value": str(_field(report, "uid")),
             "inline": True},
            {"name": "Level", "value": str(level), "inline": True},
        ]
        rank = _field(report, "incentive_rank_from_bottom")
        eligible = _field(report, "eligible_count")
        if rank is not None and eligible is not None:
            fields.append({
                "name": "Rank from bottom",
                "value": f"#{rank} of {eligible} eligible",
                "inline": True,
            })
        incentive = _field(report, "incentive")
        if incentive is not None:
            fields.append({
                "name": "Incentive", "value": f"{incentive:.6g}",
                "inline": True,
            })
        return {
            "channel": "webhook",
            "generated_at": generated_at,
            "username": "UID Survival Radar",
            "text": message,
            "embeds": [{
                "title": (
                    f"[{level}] SN{_field(report, 'netuid')}"
                    f" UID {_field(report, 'uid')} at deregistration risk"
                ),
                "description": message,
                "color": _LEVEL_COLORS.get(level, 0x95A5A6),
                "fields": fields,
                "footer": {"text": "UID Survival Radar - payload only, not sent"},
            }],
        }

    # telegram: Bot API sendMessage arguments; operator fills chat_id.
    title = (
        f"<b>[{html.escape(str(level))}] SN{_field(report, 'netuid')}"
        f" UID {_field(report, 'uid')}</b>"
    )
    return {
        "channel": "telegram",
        "generated_at": generated_at,
        "method": "sendMessage",
        "chat_id": "<chat_id>",
        "text": title + "\n" + html.escape(message),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
