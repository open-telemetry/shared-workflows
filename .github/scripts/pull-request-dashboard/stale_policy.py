"""Repository configuration shared by stale policy workers."""

from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Any

from utils import parse_ts


def policy_object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def days(value: Any, name: str, *, allow_zero: bool = False) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < (0 if allow_zero else 1)
    ):
        raise ValueError(f"{name} must be a {'nonnegative' if allow_zero else 'positive'} integer")
    return value


def labels(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(label, str) and label.strip() for label in value
    ):
        raise ValueError(f"{name} must be an array of nonempty label names")
    return value


def inactivity_policy(value: Any, name: str) -> dict[str, Any]:
    policy = policy_object(value, name)
    allowed = {"warn_after_days", "close_after_days", "exempt_labels", "warning_message", "close_message"}
    if policy.keys() - allowed:
        raise ValueError(f"unknown {name} settings: {sorted(policy.keys() - allowed)}")
    result: dict[str, Any] = {
        "warn_after_days": days(policy.get("warn_after_days", 21), f"{name}.warn_after_days"),
        "close_after_days": days(policy.get("close_after_days", 7), f"{name}.close_after_days"),
        "exempt_labels": labels(policy.get("exempt_labels", []), f"{name}.exempt_labels"),
    }
    for field in ("warning_message", "close_message"):
        if field in policy:
            if not isinstance(policy[field], str) or not policy[field].strip():
                raise ValueError(f"{name}.{field} must be nonempty Markdown")
            result[field] = policy[field]
    return result


def stale_policy_environment(config: dict[str, Any]) -> dict[str, str]:
    author = policy_object(config.get("author_stale", {}), "author_stale")
    allowed = {"remind_after_business_days", "close_after_days", "close_exempt_labels"}
    if author.keys() - allowed:
        raise ValueError(f"unknown author_stale settings: {sorted(author.keys() - allowed)}")
    # Flat values remain the worker protocol, including for older scripts
    # selected during a staged rollout.
    env = {
        "AUTHOR_REMINDER_AFTER_BUSINESS_DAYS": str(days(
            author.get("remind_after_business_days", config.get("author_reminder_after_business_days", 5)),
            "author_stale.remind_after_business_days",
        )),
        "CLOSE_STALE_AFTER_DAYS": str(days(
            author.get("close_after_days", config.get("close_stale_after_days", 0)),
            "author_stale.close_after_days", allow_zero=True,
        )),
        "CLOSE_STALE_EXEMPT_LABELS_JSON": json.dumps(labels(
            author.get("close_exempt_labels", config.get("close_stale_exempt_labels", [])),
            "author_stale.close_exempt_labels",
        )),
    }
    for name in ("reviewer_stale", "draft_stale"):
        env[f"{name.upper()}_JSON"] = json.dumps(
            inactivity_policy(config[name], name) if name in config else None
        )
    return env


def configured_inactivity_policies() -> dict[str, dict[str, Any]]:
    result = {}
    for mode in ("reviewer", "draft"):
        name = f"{mode}_stale"
        value = json.loads(os.environ.get(f"{name.upper()}_JSON", "null"))
        if value is not None:
            result[mode] = inactivity_policy(value, name)
    return result


def live_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    parsed = parse_ts(value)
    return parsed if parsed is not None and parsed.utcoffset() is not None else None
