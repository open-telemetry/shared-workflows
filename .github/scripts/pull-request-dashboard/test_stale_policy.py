from __future__ import annotations

import json
from pathlib import Path
import unittest

from stale_policy import LEGACY_STALE_SETTINGS, stale_policy_environment


class StalePolicyConfigTest(unittest.TestCase):
    def test_default_worker_inputs(self) -> None:
        self.assertEqual({
            "AUTHOR_REMINDER_AFTER_BUSINESS_DAYS": "2",
            "CLOSE_STALE_AFTER_DAYS": "0",
            "CLOSE_STALE_EXEMPT_LABELS_JSON": '["never stale", "never-stale"]',
            "AUTHOR_STALE_JSON": "null",
            "AUTHOR_STALE_REMIND_AFTER_BUSINESS_DAYS": "2",
            "AUTHOR_STALE_CLOSE_AFTER_REMINDER_DAYS": "0",
            "REVIEWER_STALE_JSON": "null",
            "DRAFT_STALE_JSON": "null",
        }, stale_policy_environment({}))

    def test_nested_policies_support_pinned_and_new_workers(self) -> None:
        env = stale_policy_environment({
            "author_stale": {
                "remind_after_business_days": 5, "close_after_days": 14,
            },
            "reviewer_stale": {
                "warn_after_days": 21, "close_after_days": 7,
                "warning_message": "One\n\nTwo",
            },
            "draft_stale": {"warn_after_days": 28, "close_after_days": 9},
        })
        self.assertEqual("5", env["AUTHOR_STALE_REMIND_AFTER_BUSINESS_DAYS"])
        self.assertEqual("14", env["AUTHOR_STALE_CLOSE_AFTER_REMINDER_DAYS"])
        self.assertEqual("5", env["AUTHOR_REMINDER_AFTER_BUSINESS_DAYS"])
        self.assertEqual("14", env["CLOSE_STALE_AFTER_DAYS"])
        self.assertEqual("One\n\nTwo", json.loads(env["REVIEWER_STALE_JSON"])["warning_message"])
        self.assertEqual(
            {"warn_after_days": 28, "close_after_days": 9},
            json.loads(env["DRAFT_STALE_JSON"]),
        )
        self.assertNotIn("warning_message", json.loads(env["DRAFT_STALE_JSON"]))

    def test_empty_policies_keep_all_timers_except_author_reminders_disabled(self) -> None:
        env = stale_policy_environment({
            "author_stale": {}, "reviewer_stale": {}, "draft_stale": {},
        })

        self.assertEqual("2", env["AUTHOR_REMINDER_AFTER_BUSINESS_DAYS"])
        self.assertEqual("0", env["CLOSE_STALE_AFTER_DAYS"])
        for mode in ("AUTHOR", "REVIEWER", "DRAFT"):
            self.assertEqual("null", env[f"{mode}_STALE_JSON"])

    def test_reviewer_and_draft_policies_require_both_intervals(self) -> None:
        for name in ("reviewer_stale", "draft_stale"):
            for policy in (
                {"warn_after_days": 21},
                {"close_after_days": 7},
                {"warning_message": "Custom warning"},
            ):
                with self.subTest(name=name, policy=policy), self.assertRaisesRegex(
                    ValueError, f"{name} requires both warn_after_days and close_after_days",
                ):
                    stale_policy_environment({name: policy})

    def test_author_warning_disables_reminder_based_closure_for_both_workers(self) -> None:
        policy = {"warn_after_days": 7, "close_after_days": 14}
        env = stale_policy_environment({"author_stale": policy})
        self.assertEqual(policy, json.loads(env["AUTHOR_STALE_JSON"]))
        self.assertEqual("0", env["AUTHOR_STALE_CLOSE_AFTER_REMINDER_DAYS"])
        self.assertEqual("0", env["CLOSE_STALE_AFTER_DAYS"])

    def test_invalid_policy_configuration_is_rejected(self) -> None:
        for config in (
            {"author_stale": None},
            {"author_stale": {"close_after_days": -1}},
            {"author_stale": {"remind_after_business_days": 0}},
            {"author_stale": {"warn_after_days": 7}},
            {"author_stale": {"warn_after_days": 7, "close_after_days": 0}},
            {"author_stale": {"warn_after_days": 0, "close_after_days": 14}},
            {"author_stale": {"warn_after_days": True, "close_after_days": 14}},
            {"author_stale": {"close_exempt_labels": "never-stale"}},
            {"author_stale": {"close_exempt_labels": ["never-stale"]}},
            {"reviewer_stale": {"exempt_labels": ["dependencies"]}},
            {"draft_stale": {"exempt_labels": []}},
            {"reviewer_stale": False},
            {"reviewer_stale": {"warn_after_days": True, "close_after_days": 7}},
            {"draft_stale": {"warn_after_days": 21, "close_after_days": 0}},
            {"draft_stale": {"warn_after_days": 21, "close_after_days": 7, "close_message": ""}},
            {"reviewer_stale": {"warn_after_days": 21, "close_after_days": 7, "warning_message": 1}},
            {"author_stale": {"typo": 14}},
            {"reviewer_stale": {"typo": 7}},
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                stale_policy_environment(config)

    def test_legacy_flat_stale_settings_are_rejected(self) -> None:
        for config in (
            {"author_reminder_after_business_days": 2},
            {"close_stale_after_days": 14},
            {"close_stale_exempt_labels": ["never-stale"]},
            {
                "author_stale": {"remind_after_business_days": 3},
                "close_stale_after_days": 14,
            },
        ):
            with self.subTest(config=config), self.assertRaisesRegex(
                ValueError, "legacy stale settings are not supported",
            ):
                stale_policy_environment(config)

    def test_repositories_config_uses_only_supported_stale_settings(self) -> None:
        config_path = Path(__file__).with_name("repositories.json")
        repositories = json.loads(config_path.read_text(encoding="utf-8"))
        for entry in repositories:
            with self.subTest(repo=entry.get("name")):
                self.assertEqual(set(), entry.keys() & LEGACY_STALE_SETTINGS)
                stale_policy_environment(entry)


if __name__ == "__main__":
    unittest.main()
