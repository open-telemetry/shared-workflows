"""Repository configuration shared by stale policy workers."""

from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Any

from utils import parse_ts


NEVER_STALE_LABELS = frozenset({"never stale", "never-stale"})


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
    author = policy_object(config.get("author_stale", {}), "author_stale")
    allowed = {"remind_after_business_days", "warn_after_days", "close_after_days"}
    if author.keys() - allowed:
        raise ValueError(f"unknown author_stale settings: {sorted(author.keys() - allowed)}")
    if "close_stale_exempt_labels" in config:
        legacy_labels = config["close_stale_exempt_labels"]
        if not isinstance(legacy_labels, list) or any(
            not isinstance(label, str) or label.casefold() not in NEVER_STALE_LABELS
            for label in legacy_labels
        ):
            raise ValueError(
                "close_stale_exempt_labels cannot add custom exemptions; "
                "use the built-in 'never stale' or 'never-stale' label"
            )
    # Flat values remain the worker protocol, including for older scripts
    # selected during a staged rollout.
    env = {
        "AUTHOR_REMINDER_AFTER_BUSINESS_DAYS": str(days(
            author.get("remind_after_business_days", config.get("author_reminder_after_business_days", 2)),
            "author_stale.remind_after_business_days",
        )),
        "CLOSE_STALE_AFTER_DAYS": str(days(
            author.get("close_after_days", config.get("close_stale_after_days", 0)),
            "author_stale.close_after_days", allow_zero=True,
        )),
        "CLOSE_STALE_EXEMPT_LABELS_JSON": json.dumps(sorted(NEVER_STALE_LABELS)),
        "AUTHOR_STALE_JSON": "null",
    }
    if "warn_after_days" in author:
        policy = inactivity_policy({
            "warn_after_days": author["warn_after_days"],
            "close_after_days": int(env["CLOSE_STALE_AFTER_DAYS"]),
        }, "author_stale")
        env["AUTHOR_STALE_JSON"] = json.dumps(policy)
        # A worker without warning support must not close before a warning.
        env["CLOSE_STALE_AFTER_DAYS"] = "0"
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
