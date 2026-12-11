import argparse
import os
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from archive import Archive
from collect_hosted import open_snapshot, remote_tip
from config import collection_config, target_repository
from github_data import DataError, GitHub
from scorecard import COMMAND_ERRORS, main as scorecard_main


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    try:
        repo = target_repository(args.repository)
        info = GitHub().public(repo)
        if info["archived"] or info["disabled"]:
            raise DataError(f"{repo} is archived or disabled")
        history_args = []
        if args.incremental:
            collection_start, _ = collection_config()
            settled_through = datetime.now(timezone.utc).date() - timedelta(days=2)
            if (args.start is None or args.end is None
                    or not collection_start <= args.start <= args.end <= settled_through):
                raise DataError(f"Use ordered UTC merge dates from {collection_start} through {settled_through}; "
                                "later days are unsettled")
            expected = remote_tip()
            if not expected:
                raise DataError("Run the review evidence collector before updating instructions")
            archive_path = args.work / "archive.sqlite3"
            with closing(Archive(archive_path)) as archive:
                open_snapshot(archive, expected, None, (repo,))
            history_args = ["--incremental", "--archive", str(archive_path),
                            "--window", str(args.start), str(args.end)]
        elif args.start is not None or args.end is not None:
            raise DataError("Only Update accepts merge dates")
        result = scorecard_main([
            "draft-instructions", "--repo", repo,
            "--output-dir", str(args.artifact),
            "--trace-file", str(args.work / "copilot-trace.jsonl"),
            *history_args,
        ])
        if result:
            return result
        patch = args.artifact / "copilot-instructions.patch"
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"publish={str(not args.preview and patch.stat().st_size > 0).lower()}", file=output)
        return 0
    except COMMAND_ERRORS as error:
        parser.exit(1, f"Instruction generation stopped: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
