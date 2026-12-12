"""Read native GitHub stack membership in base-to-tip order."""

from __future__ import annotations

from dataclasses import dataclass

from github_cli import gh_api


@dataclass(frozen=True)
class NativeStackMember:
    number: int
    state: str
    is_draft: bool
    merged: bool
    title: str = ""


@dataclass(frozen=True)
class NativeStack:
    number: int
    members: tuple[NativeStackMember, ...]


def _positive_number(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("native stack numbers must be positive integers")
    return value


def list_native_stacks(repo: str, open_numbers: set[int]) -> tuple[NativeStack, ...]:
    data = gh_api(f"/repos/{repo}/stacks?per_page=100", paginate=True)
    if not isinstance(data, list):
        raise ValueError("native stacks response must be an array")
    stacks = []
    seen_stacks: set[int] = set()
    seen_members: set[int] = set()
    for entry in data:
        if not isinstance(entry, dict) or type(entry.get("open")) is not bool:
            raise ValueError("native stack must report whether it is open")
        if not entry["open"]:
            continue
        number = _positive_number(entry.get("number"))
        raw_members = entry.get("pull_requests")
        if not isinstance(raw_members, list) or not raw_members:
            raise ValueError("native stack must contain pull requests")
        members = []
        for raw in raw_members:
            if (
                not isinstance(raw, dict)
                or raw.get("state") not in ("open", "closed")
                or type(raw.get("draft")) is not bool
                or "merged_at" not in raw
                or (
                    raw["merged_at"] is not None
                    and not isinstance(raw["merged_at"], str)
                )
            ):
                raise ValueError("invalid native stack pull request")
            members.append(NativeStackMember(
                number=_positive_number(raw.get("number")),
                state=raw["state"],
                is_draft=raw["draft"],
                merged=bool(raw["merged_at"]),
            ))
        if not any(member.number in open_numbers for member in members):
            continue
        numbers = {member.number for member in members}
        if (
            number in seen_stacks
            or numbers & seen_members
            or len(numbers) != len(members)
        ):
            raise ValueError("duplicate native stack membership")
        seen_stacks.add(number)
        seen_members.update(numbers)
        stacks.append(NativeStack(number, tuple(members)))
    return tuple(stacks)
