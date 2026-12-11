import json
import unittest
from datetime import UTC, datetime

from collect import (
    HttpResponse,
    PublicHttpClient,
    SecurityPostureCollector,
    inspect_readme,
    inspect_workflows,
    parse_people_yml,
)


class FakeTransport:
    def __init__(self, routes: dict[str, tuple[int, str | dict | list]]) -> None:
        self._routes = routes

    def __call__(self, url: str, headers: dict[str, str]) -> HttpResponse:
        if url not in self._routes:
            return HttpResponse(status=404, headers={}, body=b"Not Found")
        status, body = self._routes[url]
        if isinstance(body, (dict, list)):
            encoded = json.dumps(body).encode("utf-8")
        else:
            encoded = body.encode("utf-8")
        return HttpResponse(status=status, headers={}, body=encoded)


class TestCollectHelpers(unittest.TestCase):
    def test_inspect_workflows_pinning_and_scanners(self) -> None:
        workflows = {
            ".github/workflows/ci.yml": (
                "permissions:\n"
                "  id-token: write\n"
                "steps:\n"
                "  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
                "  - uses: ./local-action\n"
                "  - uses: open-telemetry/shared-workflows/.github/workflows/zizmor.yml@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
            ),
            ".github/workflows/scorecard.yml": (
                "uses: open-telemetry/shared-workflows/.github/workflows/scorecard.yml@v0.27.0\n"
            ),
        }
        result = inspect_workflows(workflows)
        self.assertEqual(result["workflow_count"], 2)
        self.assertFalse(result["all_actions_pinned"])
        self.assertEqual(len(result["unpinned_actions"]), 1)
        self.assertTrue(result["has_zizmor"])
        self.assertTrue(result["has_scorecard_workflow"])
        self.assertTrue(result["has_oidc_permission"])
        self.assertFalse(result["has_codeql"])

    def test_inspect_readme(self) -> None:
        info = inspect_readme(
            "# Demo\n\n## Security\n\nSee [SECURITY.md](https://github.com/open-telemetry/.github/blob/main/SECURITY.md).\n"
        )
        self.assertTrue(info["has_security_section"])
        self.assertTrue(info["has_security_policy_link"])

        missing = inspect_readme("# Demo\n\nJust a readme.\n")
        self.assertFalse(missing["has_security_section"])
        self.assertFalse(missing["has_security_policy_link"])

    def test_parse_people_yml(self) -> None:
        people = parse_people_yml(
            "people:\n  AliceDev:\n    slackMemberId: U12345\n  bob:\n    {}\n"
        )
        self.assertEqual(people["alicedev"]["slackMemberId"], "U12345")
        self.assertEqual(people["bob"], {})

    def test_collect_all_end_to_end(self) -> None:
        routes = {
            "https://api.github.com/orgs/open-telemetry/repos?type=public&sort=full_name&direction=asc&per_page=100&page=1": (
                200,
                [
                    {
                        "name": "demo-repo",
                        "private": False,
                        "archived": False,
                        "disabled": False,
                        "has_issues": True,
                        "default_branch": "main",
                        "html_url": "https://github.com/open-telemetry/demo-repo",
                    },
                    {
                        "name": "archived-repo",
                        "private": False,
                        "archived": True,
                        "disabled": False,
                    },
                ],
            ),
            "https://raw.githubusercontent.com/open-telemetry/community/main/people.yml": (
                200,
                "people:\n  alice:\n    slackMemberId: U111\n  bob: {}\n",
            ),
            "https://api.github.com/orgs/open-telemetry/teams?per_page=100&page=1": (
                200,
                [{"slug": "demo-maintainers"}],
            ),
            "https://api.github.com/orgs/open-telemetry/teams/demo-maintainers/repos?per_page=100&page=1": (
                200,
                [{"name": "demo-repo"}],
            ),
            "https://api.github.com/orgs/open-telemetry/teams/demo-maintainers/members?per_page=100&page=1": (
                200,
                [{"login": "alice"}, {"login": "bob"}],
            ),
            "https://api.github.com/repos/open-telemetry/demo-repo/private-vulnerability-reporting": (
                200,
                {"enabled": True},
            ),
            "https://api.github.com/repos/open-telemetry/demo-repo/git/trees/main?recursive=1": (
                200,
                {
                    "tree": [
                        {"type": "blob", "path": "README.md"},
                        {"type": "blob", "path": "THREAT_MODEL.md"},
                        {"type": "blob", "path": ".github/otel-security.yaml"},
                        {"type": "blob", "path": ".github/renovate.json5"},
                        {"type": "blob", "path": ".github/workflows/ci.yml"},
                    ]
                },
            ),
            "https://raw.githubusercontent.com/open-telemetry/demo-repo/main/.github/otel-security.yaml": (
                200,
                "schema_version: 1\ncommitment_level: baseline\nscope:\n  description: Core SDK\n",
            ),
            "https://raw.githubusercontent.com/open-telemetry/demo-repo/main/README.md": (
                200,
                "# Demo\n\n## Security\nSee SECURITY.md\n",
            ),
            "https://raw.githubusercontent.com/open-telemetry/demo-repo/main/.github/workflows/ci.yml": (
                200,
                "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n",
            ),
            "https://api.scorecard.dev/projects/github.com/open-telemetry/demo-repo": (
                200,
                {"score": 8.4, "date": "2026-12-10", "checks": [{"name": "Pinned-Dependencies", "score": 10}]},
            ),
        }
        client = PublicHttpClient(token="test", transport=FakeTransport(routes))
        collector = SecurityPostureCollector(
            client,
            now=lambda: datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
        )
        snapshot = collector.collect_all(max_workers=1)
        self.assertEqual(snapshot["repository_count"], 1)
        repo = snapshot["repositories"][0]
        self.assertEqual(repo["repository"], "demo-repo")
        self.assertTrue(repo["private_vulnerability_reporting_enabled"])
        self.assertTrue(repo["threat_model"]["present"])
        self.assertEqual(repo["maintainers"]["missing_slack_member_id"], ["bob"])
        self.assertEqual(repo["scorecard"]["score"], 8.4)


if __name__ == "__main__":
    unittest.main()
