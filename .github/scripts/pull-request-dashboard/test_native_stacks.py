from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import patch

from native_stacks import list_native_stacks


def stack_payload(
    number: int = 21885,
    members: tuple[int, ...] = (1, 2, 3),
) -> dict:
    return {
        "id": 999,
        "number": number,
        "open": True,
        "pull_requests": [
            {
                "number": pr,
                "state": "open" if pr > 1 else "closed",
                "draft": pr == 3,
                "merged_at": None if pr > 1 else "2026-12-01T00:00:00Z",
            }
            for pr in members
        ],
    }


class NativeStacksTest(unittest.TestCase):
    @patch("native_stacks.gh_api")
    def test_reads_paginated_repository_stacks_without_losing_historical_positions(
        self, api,
    ) -> None:
        closed = {**stack_payload(77, (9,)), "open": False}
        api.return_value = [closed, stack_payload(), stack_payload(88, (8,))]

        stacks = list_native_stacks("owner/repo", {2, 3})

        api.assert_called_once_with("/repos/owner/repo/stacks?per_page=100", paginate=True)
        self.assertEqual([21885], [stack.number for stack in stacks])
        self.assertEqual([1, 2, 3], [member.number for member in stacks[0].members])
        self.assertTrue(stacks[0].members[0].merged)
        self.assertTrue(stacks[0].members[2].is_draft)

    @patch("native_stacks.gh_api")
    def test_rejects_malformed_or_ambiguous_metadata(self, api) -> None:
        invalid = [
            {},
            [{**stack_payload(), "number": True}],
            [{**stack_payload(), "pull_requests": []}],
            [stack_payload(members=(1, 1))],
            [stack_payload(), stack_payload(99)],
        ]
        missing_state = deepcopy(stack_payload())
        del missing_state["pull_requests"][0]["state"]
        invalid.append([missing_state])
        for value in invalid:
            with self.subTest(value=value):
                api.return_value = value
                with self.assertRaises(ValueError):
                    list_native_stacks("owner/repo", {1, 2, 3})


if __name__ == "__main__":
    unittest.main()
