import json
import re
from datetime import date
from pathlib import Path

from github_data import DataError


OWNER = "open-telemetry"
CONFIG = Path(__file__).with_name("repositories.json")
INCREMENTAL_CONFIG = CONFIG.parent.parent / "copilot-review-instructions-incremental" / "repositories.json"


def repository_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", value):
        raise DataError("Use a repository name without an owner, path, or URL")
    return value.lower()


def load_config(path=CONFIG, *, allow_empty=False):
    settings = json.loads(path.read_text(encoding="utf-8"))
    repos = settings["repositories"]
    if (not repos and not allow_empty) or any(name != repository_name(name)
                        or entry.keys() != {"publish_instructions"}
                        or type(entry["publish_instructions"]) is not bool
                        for name, entry in repos.items()):
        raise DataError("Invalid Copilot review instructions opt-in configuration")
    return date.fromisoformat(settings["start"]), repos


def collection_config():
    start, repos = load_config()
    incremental_start, incremental = load_config(INCREMENTAL_CONFIG, allow_empty=True)
    return min(start, incremental_start) if incremental else start, {**repos, **incremental}


def target_repository(value, *, incremental=False):
    name = repository_name(value)
    _, repos = load_config(INCREMENTAL_CONFIG, allow_empty=True) if incremental else load_config()
    if name not in repos:
        raise DataError(f"{OWNER}/{name} has not opted in to this instruction workflow")
    return f"{OWNER}/{name}", repos[name]["publish_instructions"]
