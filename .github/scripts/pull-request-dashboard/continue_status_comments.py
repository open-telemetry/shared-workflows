#!/usr/bin/env python3
"""Resume a pending pull request status comment rollout."""

import sys

from delivery import main
from telemetry import session as telemetry_session


if __name__ == "__main__":
    with telemetry_session(name="continue_status_comments.py"):
        sys.exit(main(status_comments_only=True))
