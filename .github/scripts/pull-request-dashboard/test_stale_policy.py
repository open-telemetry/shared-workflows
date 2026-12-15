from __future__ import annotations

import json
import unittest

from stale_policy import stale_policy_environment


class StalePolicyConfigTest(unittest.TestCase):
    def test_defaults_and_legacy_author_inputs_remain_compatible(self) -> None:
        self.assertEqual({
            "AUTHOR_REMINDER_AFTER_BUSINESS_DAYS": "2",
            "CLOSE_STALE_AFTER_DAYS": "0",
            "CLOSE_STALE_EXEMPT_LABELS_JSON": '["never stale", "never-stale"]',
            "AUTHOR_STALE_JSON": "null",
            "REVIEWER_STALE_JSON": "null",
            "DRAFT_STALE_JSON": "null",
        }, stale_policy_environment({}))
        env = stale_policy_environment({
            "author_reminder_after_business_days": 5,
            "close_stale_after_days": 14,
            "close_stale_exempt_labels": ["never-stale"],
        })
        self.assertEqual("5", env["AUTHOR_REMINDER_AFTER_BUSINESS_DAYS"])
        self.assertEqual("14", env["CLOSE_STALE_AFTER_DAYS"])
        self.assertEqual("null", env["AUTHOR_STALE_JSON"])
        self.assertEqual(["never stale", "never-stale"], json.loads(env["CLOSE_STALE_EXEMPT_LABELS_JSON"]))

    def test_nested_author_fields_override_flat_fields_individually(self) -> None:
        env = stale_policy_environment({
            "author_reminder_after_business_days": 2,
            "close_stale_after_days": 30,
            "author_stale": {"close_after_days": 14},
        })
        self.assertEqual("2", env["AUTHOR_REMINDER_AFTER_BUSINESS_DAYS"])
        self.assertEqual("14", env["CLOSE_STALE_AFTER_DAYS"])

    def test_nested_policies_use_flat_author_worker_protocol(self) -> None:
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

    def test_legacy_config_cannot_disable_or_customize_the_global_exemption(self) -> None:
        for labels in ([], ["never-stale"], ["never stale"], ["Never Stale", "never-stale"]):
            with self.subTest(labels=labels):
                env = stale_policy_environment({"close_stale_exempt_labels": labels})
                self.assertEqual(
                    ["never stale", "never-stale"],
                    json.loads(env["CLOSE_STALE_EXEMPT_LABELS_JSON"]),
                )
        with self.assertRaisesRegex(ValueError, "cannot add custom exemptions"):
            stale_policy_environment({"close_stale_exempt_labels": ["dependencies"]})

    def test_author_warning_is_optional_and_preserves_the_configured_close_interval(self) -> None:
        for config in (
            {"close_stale_after_days": 14, "author_stale": {"warn_after_days": 7}},
            {"author_stale": {"warn_after_days": 7, "close_after_days": 14}},
        ):
            with self.subTest(config=config):
                env = stale_policy_environment(config)
                self.assertEqual(
                    {"warn_after_days": 7, "close_after_days": 14},
                    json.loads(env["AUTHOR_STALE_JSON"]),
                )
                self.assertEqual("2", env["AUTHOR_REMINDER_AFTER_BUSINESS_DAYS"])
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
            {"close_stale_exempt_labels": None},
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


if __name__ == "__main__":
    unittest.main()
