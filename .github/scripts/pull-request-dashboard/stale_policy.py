"""Repository configuration shared by stale policy workers."""

from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Any

from utils import parse_ts


NEVER_STALE_LABELS = frozenset({"never stale", "never-stale"})
LEGACY_STALE_SETTINGS = frozenset({
    "author_reminder_after_business_days",
    "close_stale_after_days",
    "close_stale_exempt_labels",
})


def has_never_stale_label(pr: dict[str, Any]) -> bool:
    return any(
        isinstance(name := label.get("name"), str)
        and name.casefold() in NEVER_STALE_LABELS
        for label in pr.get("labels") or []
    )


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


def inactivity_policy(value: Any, name: str) -> dict[str, Any] | None:
    policy = policy_object(value, name)
    allowed = {"warn_after_days", "close_after_days", "warning_message", "close_message"}
    if policy.keys() - allowed:
        raise ValueError(f"unknown {name} settings: {sorted(policy.keys() - allowed)}")
    if not policy:
        return None
    if "warn_after_days" not in policy or "close_after_days" not in policy:
        raise ValueError(f"{name} requires both warn_after_days and close_after_days")
    result: dict[str, Any] = {
        "warn_after_days": days(policy["warn_after_days"], f"{name}.warn_after_days"),
        "close_after_days": days(policy["close_after_days"], f"{name}.close_after_days"),
    }
    for field in ("warning_message", "close_message"):
        if field in policy:
            if not isinstance(policy[field], str) or not policy[field].strip():
                raise ValueError(f"{name}.{field} must be nonempty Markdown")
            result[field] = policy[field]
    return result


def stale_policy_environment(config: dict[str, Any]) -> dict[str, str]:
    legacy = sorted(config.keys() & LEGACY_STALE_SETTINGS)
    if legacy:
        raise ValueError(
            f"legacy stale settings are not supported: {legacy}; "
            "use author_stale and built-in never-stale labels instead"
        )
    author = policy_object(config.get("author_stale", {}), "author_stale")
    allowed = {"remind_after_business_days", "warn_after_days", "close_after_days"}
    if author.keys() - allowed:
        raise ValueError(f"unknown author_stale settings: {sorted(author.keys() - allowed)}")
    reminder = days(
        author.get("remind_after_business_days", 2), "author_stale.remind_after_business_days",
    )
    close = days(
        author.get("close_after_days", 0), "author_stale.close_after_days", allow_zero=True,
    )
    warning = None
    if "warn_after_days" in author:
        warning = inactivity_policy({
            "warn_after_days": author["warn_after_days"],
            "close_after_days": close,
        }, "author_stale")
        # A warning must be delivered before this policy can close a PR.
        close = 0
    env = {
        "AUTHOR_STALE_JSON": json.dumps(warning),
        "AUTHOR_STALE_REMIND_AFTER_BUSINESS_DAYS": str(reminder),
        "AUTHOR_STALE_CLOSE_AFTER_REMINDER_DAYS": str(close),
        # Keep v0.30.0 workers compatible until promotion and drain completion.
        "AUTHOR_REMINDER_AFTER_BUSINESS_DAYS": str(reminder),
        "CLOSE_STALE_AFTER_DAYS": str(close),
        "CLOSE_STALE_EXEMPT_LABELS_JSON": json.dumps(sorted(NEVER_STALE_LABELS)),
    }
    for name in ("reviewer_stale", "draft_stale"):
        env[f"{name.upper()}_JSON"] = json.dumps(
            inactivity_policy(config[name], name) if name in config else None
        )
    return env


def configured_inactivity_policies() -> dict[str, dict[str, Any]]:
    result = {}
    for mode in ("author", "reviewer", "draft"):
        name = f"{mode}_stale"
        value = json.loads(os.environ.get(f"{name.upper()}_JSON", "null"))
        if value is not None:
            policy = inactivity_policy(value, name)
            if policy is not None:
                result[mode] = policy
    return result


def live_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    parsed = parse_ts(value)
    return parsed if parsed is not None and parsed.utcoffset() is not None else None
