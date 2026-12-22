"""Unit tests for ``collect.py`` static inspectors and end-to-end collection."""

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from collect import (
    HttpResponse,
    PublicHttpClient,
    SecurityPostureCollector,
    TransientTransportError,
    inspect_readme,
    inspect_workflows,
    load_repositories_file,
    parse_people_yml,
)


class FakeTransport:
    """In-memory URL router implementing the ``PublicHttpClient`` transport hook."""

    def __init__(self, routes: dict[str, tuple[int, str | dict | list]]) -> None:
        """Store a mapping of exact URL to ``(status_code, text_or_json_body)``."""
        self._routes = routes

    def __call__(self, url: str, headers: dict[str, str]) -> HttpResponse:
        """Return the configured stub response, or 404 for unknown URLs."""
        if url not in self._routes:
            return HttpResponse(status=404, headers={}, body=b"Not Found")
        status, body = self._routes[url]
        if isinstance(body, (dict, list)):
            encoded = json.dumps(body).encode("utf-8")
        else:
            encoded = body.encode("utf-8")
        return HttpResponse(status=status, headers={}, body=encoded)


class TestCollectHelpers(unittest.TestCase):
    """Verify workflow/README/people parsers and offline end-to-end collection."""

    def test_inspect_workflows_pinning_and_scanners(self) -> None:
        """Detect SHA-pinned vs unpinned actions (including flow style) and ignore run blocks."""
        workflows = {
            ".github/workflows/ci.yml": (
                "permissions:\n"
                "  attestations: write\n"
                "  id-token: write\n"
                "jobs:\n"
                "  build:\n"
                "    steps:\n"
                "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
                "      - uses: ./local-action\n"
                "      - uses: actions/attest@f7c74d28b9d84cb8768d0b8ca14a4bac6ef463e6 # v4.2.0\n"
                "      - run: |\n"
                "          echo 'uses: fake/unpinned@v1'\n"
                "  zizmor:\n"
                "    uses: open-telemetry/shared-workflows/.github/workflows/zizmor.yml@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
            ),
            ".github/workflows/scorecard.yml": (
                "jobs:\n"
                "  scorecard:\n"
                "    uses: open-telemetry/shared-workflows/.github/workflows/scorecard.yml@v0.27.0\n"
            ),
            ".github/workflows/flow.yml": (
                "jobs:\n"
                "  flow:\n"
                "    steps: [{uses: actions/checkout@v7}]\n"
            ),
        }
        result = inspect_workflows(workflows)
        self.assertEqual(result["workflow_count"], 3)
        self.assertFalse(result["all_actions_pinned"])
        unpinned_refs = [item["uses"] for item in result["unpinned_actions"]]
        self.assertEqual(
            unpinned_refs,
            [
                "actions/checkout@v7",
                "open-telemetry/shared-workflows/.github/workflows/scorecard.yml@v0.27.0",
            ],
        )
        self.assertTrue(result["has_zizmor"])
        self.assertTrue(result["has_scorecard_workflow"])
        self.assertTrue(result["has_release_attestation_workflow"])
        self.assertFalse(result["has_codeql"])

    def test_http_client_retries_transient_transport_and_timeout_errors(self) -> None:
        """TransientTransportError and TimeoutError are retried before failing."""
        attempts = 0
        sleeps: list[float] = []

        def flaky_transport(url: str, headers: dict[str, str]) -> HttpResponse:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TransientTransportError("DNS lookup failed")
            if attempts == 2:
                raise TimeoutError("socket timed out")
            return HttpResponse(status=200, headers={}, body=b'{"ok": true}')

        client = PublicHttpClient(
            token="test",
            transport=flaky_transport,
            sleep=sleeps.append,
            max_retries=3,
        )
        status, body = client.get_github_json("/rate_limit")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [1, 2])

    def test_load_maintainer_teams_marks_unavailable_on_partial_failure(self) -> None:
        """A denied team repos/members lookup marks maintainer teams unavailable."""
        routes = {
            "https://api.github.com/orgs/open-telemetry/teams?per_page=100&page=1": (
                200,
                [{"slug": "demo-maintainers"}],
            ),
            "https://api.github.com/orgs/open-telemetry/teams/demo-maintainers/repos?per_page=100&page=1": (
                200,
                [{"name": "demo-repo"}],
            ),
            "https://api.github.com/orgs/open-telemetry/teams/demo-maintainers/members?per_page=100&page=1": (
                403,
                {"message": "Forbidden"},
            ),
        }
        client = PublicHttpClient(token="test", transport=FakeTransport(routes))
        collector = SecurityPostureCollector(client)
        available, mapping = collector.load_maintainer_teams({"demo-repo"})
        self.assertFalse(available)
        self.assertEqual(mapping, {})

    def test_collect_propagates_people_yml_unavailable(self) -> None:
        """Missing community/people.yml records people_yml_loaded=False and avoids false missing Slack IDs."""
        routes = {
            "https://api.github.com/repos/open-telemetry/demo-repo": (
                200,
                {
                    "name": "demo-repo",
                    "private": False,
                    "archived": False,
                    "disabled": False,
                    "has_issues": True,
                    "default_branch": "main",
                    "html_url": "https://github.com/open-telemetry/demo-repo",
                },
            ),
            "https://api.github.com/repos/open-telemetry/demo-repo/private-vulnerability-reporting": (
                200,
                {"enabled": True},
            ),
            "https://api.github.com/repos/open-telemetry/demo-repo/git/trees/main?recursive=1": (
                200,
                {"truncated": False, "tree": []},
            ),
        }
        client = PublicHttpClient(token="test", transport=FakeTransport(routes))
        collector = SecurityPostureCollector(client, skip_scorecard=True)
        snapshot = collector.collect_all(
            selected_repositories=["demo-repo"],
            max_workers=1,
            teams_override={"demo-repo": ["alice"]},
        )
        self.assertFalse(snapshot["people_yml_loaded"])
        repo = snapshot["repositories"][0]
        self.assertFalse(repo["maintainers"]["people_yml_loaded"])
        self.assertEqual(repo["maintainers"]["missing_slack_member_id"], [])

    def test_inspect_readme(self) -> None:
        """Recognize Security heading and policy links in README.md."""
        info = inspect_readme(
            "# Demo\n\n## Security\n\nSee [SECURITY.md](https://github.com/open-telemetry/.github/blob/main/SECURITY.md).\n"
        )
        self.assertTrue(info["has_security_section"])
        self.assertTrue(info["has_security_policy_link"])

        missing = inspect_readme("# Demo\n\nJust a readme.\n")
        self.assertFalse(missing["has_security_section"])
        self.assertFalse(missing["has_security_policy_link"])

    def test_load_repositories_file(self) -> None:
        """Load opted-in repo names from repositories.json and reject empty/invalid files."""
        checked_in = Path(__file__).with_name("repositories.json")
        repos = load_repositories_file(checked_in)
        self.assertIn("opentelemetry-java-instrumentation", repos)

        with tempfile.TemporaryDirectory() as tmp:
            empty_file = Path(tmp) / "empty.json"
            empty_file.write_text('{"repositories": []}\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_repositories_file(empty_file)

    def test_parse_people_yml(self) -> None:
        """Normalize GitHub logins in community/people.yml case-insensitively."""
        people = parse_people_yml(
            "people:\n  AliceDev:\n    slackMemberId: U12345\n  bob:\n    {}\n"
        )
        self.assertEqual(people["alicedev"]["slackMemberId"], "U12345")
        self.assertEqual(people["bob"], {})

    def test_collect_all_end_to_end(self) -> None:
        """Collect an active repo including main-branch review rules while skipping archived repos."""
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
            "https://api.github.com/repos/open-telemetry/demo-repo/rules/branches/main": (
                200,
                [
                    {
                        "type": "pull_request",
                        "parameters": {
                            "required_approving_review_count": 2,
                            "require_code_owner_review": True,
                            "dismiss_stale_reviews_on_push": True,
                            "require_last_push_approval": False,
                        },
                    }
                ],
            ),
            "https://api.github.com/repos/open-telemetry/demo-repo/git/trees/main?recursive=1": (
                200,
                {
                    "truncated": False,
                    "tree": [
                        {"type": "blob", "path": "README.md"},
                        {"type": "blob", "path": "THREAT_MODEL.md"},
                        {"type": "blob", "path": ".github/otel-security.yaml"},
                        {"type": "blob", "path": ".github/renovate.json5"},
                        {"type": "blob", "path": ".github/workflows/ci.yml"},
                    ],
                },
            ),
            "https://raw.githubusercontent.com/open-telemetry/demo-repo/main/.github/otel-security.yaml": (
                200,
                "schema_version: 1\ncommitment_level: baseline\n",
            ),
            "https://raw.githubusercontent.com/open-telemetry/demo-repo/main/README.md": (
                200,
                "# Demo\n\n## Security\nSee SECURITY.md\n",
            ),
            "https://raw.githubusercontent.com/open-telemetry/demo-repo/main/.github/workflows/ci.yml": (
                200,
                "jobs:\n  ci:\n    steps:\n      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n",
            ),
            "https://api.scorecard.dev/projects/github.com/open-telemetry/demo-repo": (
                200,
                {
                    "score": 8.4,
                    "date": "2026-12-10",
                    "checks": [{"name": "Pinned-Dependencies", "score": 10}],
                },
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
        self.assertEqual(
            repo["main_branch_reviews"]["required_approving_review_count"], 2
        )
        self.assertTrue(repo["main_branch_reviews"]["require_code_owner_review"])
        self.assertTrue(repo["threat_model"]["present"])
        self.assertEqual(repo["maintainers"]["missing_slack_member_id"], ["bob"])
        self.assertEqual(repo["scorecard"]["score"], 8.4)

    def test_collect_handles_truncated_git_tree_on_monorepo(self) -> None:
        """When git/trees?recursive=1 is truncated, fallback listings find all security files."""
        routes = {
            "https://api.github.com/repos/open-telemetry/big-monorepo/private-vulnerability-reporting": (
                200,
                {"enabled": True},
            ),
            "https://api.github.com/repos/open-telemetry/big-monorepo/rules/branches/main": (
                200,
                [
                    {
                        "type": "pull_request",
                        "parameters": {"required_approving_review_count": 1},
                    }
                ],
            ),
            # Simulates GitHub truncating a huge tree before .github/ and README.md.
            "https://api.github.com/repos/open-telemetry/big-monorepo/git/trees/main?recursive=1": (
                200,
                {
                    "truncated": True,
                    "tree": [{"type": "blob", "path": "pkg/a/file.go"}],
                },
            ),
            "https://api.github.com/repos/open-telemetry/big-monorepo/contents?ref=main": (
                200,
                [{"type": "file", "path": "README.md"}],
            ),
            "https://api.github.com/repos/open-telemetry/big-monorepo/contents/.github?ref=main": (
                200,
                [
                    {"type": "file", "path": ".github/otel-security.yaml"},
                    {"type": "file", "path": ".github/security-insights.yml"},
                    {"type": "file", "path": ".github/dependabot.yml"},
                ],
            ),
            "https://api.github.com/repos/open-telemetry/big-monorepo/contents/.github/workflows?ref=main": (
                200,
                [{"type": "file", "path": ".github/workflows/release.yml"}],
            ),
            "https://raw.githubusercontent.com/open-telemetry/big-monorepo/main/.github/otel-security.yaml": (
                200,
                "schema_version: 1\ncommitment_level: standard\n",
            ),
            "https://raw.githubusercontent.com/open-telemetry/big-monorepo/main/.github/security-insights.yml": (
                200,
                (
                    "header:\n"
                    "  schema-version: 2.2.0\n"
                    "  last-reviewed: '2026-12-18'\n"
                    "repository:\n"
                    "  release:\n"
                    "    automated-pipeline: true\n"
                    "    distribution-points:\n"
                    "      - uri: https://github.com/open-telemetry/big-monorepo/releases\n"
                    "    attestations:\n"
                    "      - name: SLSA Build Provenance\n"
                    "        predicate-uri: https://slsa.dev/provenance/v1\n"
                    "        location: https://github.com/open-telemetry/big-monorepo/attestations\n"
                    "  security:\n"
                    "    assessments:\n"
                    "      self:\n"
                    "        evidence: https://github.com/open-telemetry/big-monorepo/blob/main/docs/THREAT_MODEL.md\n"
                ),
            ),
            "https://raw.githubusercontent.com/open-telemetry/big-monorepo/main/README.md": (
                200,
                "# Monorepo\n\n## Security\nSee SECURITY.md\n",
            ),
            "https://raw.githubusercontent.com/open-telemetry/big-monorepo/main/.github/workflows/release.yml": (
                200,
                "jobs:\n  release:\n    steps:\n      - uses: actions/attest@f7c74d28b9d84cb8768d0b8ca14a4bac6ef463e6\n",
            ),
            "https://api.scorecard.dev/projects/github.com/open-telemetry/big-monorepo": (
                200,
                {"score": 8.8, "date": "2026-12-10", "checks": []},
            ),
        }
        client = PublicHttpClient(token="test", transport=FakeTransport(routes))
        collector = SecurityPostureCollector(client)
        record = collector.collect_repository(
            {
                "name": "big-monorepo",
                "default_branch": "main",
                "has_issues": True,
                "html_url": "https://github.com/open-telemetry/big-monorepo",
            },
            people={"alice": {"slackMemberId": "U111"}},
            teams_available=True,
            maintainers=["alice"],
        )
        self.assertTrue(record["otel_security"]["present"])
        self.assertTrue(record["otel_security"]["valid"])
        self.assertTrue(record["security_insights"]["present"])
        self.assertTrue(record["security_insights"]["automated_pipeline"])
        self.assertEqual(record["security_insights"]["release_attestations_count"], 1)
        self.assertEqual(
            record["main_branch_reviews"]["required_approving_review_count"], 1
        )
        self.assertTrue(record["readme"]["has_security_section"])
        self.assertTrue(record["dependency_automation"]["has_dependabot"])
        self.assertEqual(record["workflows"]["workflow_count"], 1)
        self.assertTrue(record["workflows"]["has_release_attestation_workflow"])


if __name__ == "__main__":
    unittest.main()
