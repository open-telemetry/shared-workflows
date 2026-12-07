import json
import re
from datetime import date
from pathlib import Path

from github_data import DataError


OWNER = "open-telemetry"
CONFIG = Path(__file__).with_name("repositories.json")


def repository_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", value):
        raise DataError("Use a repository name without an owner, path, or URL")
    return value.lower()


def collection_config(path=CONFIG):
    settings = json.loads(path.read_text(encoding="utf-8"))
    repos = settings["repositories"]
    if (not isinstance(repos, list) or not repos
            or any(name != repository_name(name) for name in repos) or len(set(repos)) != len(repos)):
        raise DataError("Expected a nonempty list of unique lowercase repository names for evidence collection")
    return date.fromisoformat(settings["start"]), tuple(f"{OWNER}/{name}" for name in repos)


def target_repository(value):
    return f"{OWNER}/{repository_name(value)}"
