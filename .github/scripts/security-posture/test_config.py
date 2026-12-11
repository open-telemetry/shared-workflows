import unittest

from config import (
    parse_otel_security_yaml,
    parse_security_insights_yaml,
    render_minimal_otel_security_yaml,
    update_commitment_level_yaml,
)


class TestConfigParsing(unittest.TestCase):
    def test_missing_file_defaults_to_undeclared(self) -> None:
        cfg = parse_otel_security_yaml(None)
        self.assertFalse(cfg.present)
        self.assertTrue(cfg.valid)
        self.assertEqual(cfg.commitment_level, "undeclared")

    def test_minimal_valid_yaml(self) -> None:
        raw = render_minimal_otel_security_yaml("undeclared")
        cfg = parse_otel_security_yaml(raw)
        self.assertTrue(cfg.present)
        self.assertTrue(cfg.valid)
        self.assertEqual(cfg.schema_version, 1)
        self.assertEqual(cfg.commitment_level, "undeclared")

    def test_full_standard_yaml(self) -> None:
        raw = """
schema_version: 1
commitment_level: standard
scope:
  description: "Stable SDK and OTLP exporters."
  excluded_artifacts:
    - "Experimental 0.x packages"
threat_model: "THREAT_MODEL.md"
attestations:
  reproducible_releases:
    documented: true
    url: "RELEASING.md"
  oidc_publishing:
    status: "enabled"
    notes: "GitHub OIDC trusted publishing."
  two_person_release_approval:
    enabled: false
    evidence: ""
"""
        cfg = parse_otel_security_yaml(raw)
        self.assertTrue(cfg.valid, cfg.errors)
        self.assertEqual(cfg.commitment_level, "standard")
        self.assertEqual(cfg.scope_description, "Stable SDK and OTLP exporters.")
        self.assertEqual(cfg.excluded_artifacts, ["Experimental 0.x packages"])
        self.assertEqual(cfg.threat_model, "THREAT_MODEL.md")
        self.assertTrue(cfg.reproducible_releases_documented)
        self.assertEqual(cfg.reproducible_releases_url, "RELEASING.md")
        self.assertEqual(cfg.oidc_publishing_status, "enabled")
        self.assertFalse(cfg.two_person_release_approval)

    def test_invalid_level_and_unknown_key(self) -> None:
        raw = """
schema_version: 2
commitment_level: super_high
extra_field: true
"""
        cfg = parse_otel_security_yaml(raw)
        self.assertFalse(cfg.valid)
        self.assertEqual(len(cfg.errors), 3)

    def test_surgical_level_update_preserves_comments(self) -> None:
        original = (
            "# Header comment\n"
            "schema_version: 1\n"
            "commitment_level: standard  # inline note\n"
            "scope:\n"
            "  description: Demo\n"
        )
        updated = update_commitment_level_yaml(original, "baseline")
        self.assertIn("# Header comment\n", updated)
        self.assertIn("commitment_level: baseline  # inline note\n", updated)
        self.assertIn("  description: Demo\n", updated)

    def test_security_insights_v2_and_v1(self) -> None:
        v2 = """
header:
  schema-version: 2.0.0
  last-reviewed: '2026-09-24'
repository:
  documentation:
    security-policy: https://opentelemetry.io/docs/security/security-response/
  release:
    automated-pipeline: true
    distribution-points:
      - uri: https://www.nuget.org/packages/OpenTelemetry
        comment: NuGet
"""
        parsed_v2 = parse_security_insights_yaml(v2, path=".github/security-insights.yml")
        self.assertTrue(parsed_v2.present)
        self.assertEqual(parsed_v2.major_version, 2)
        self.assertEqual(parsed_v2.distribution_points_count, 1)
        self.assertTrue(parsed_v2.automated_pipeline)

        v1 = """
header:
  schema-version: "1.0.0"
  last-reviewed: "2025-08-04"
distribution-points:
  - pkg:golang/go.opentelemetry.io/otel
  - pkg:golang/go.opentelemetry.io/otel/sdk
"""
        parsed_v1 = parse_security_insights_yaml(v1, path="SECURITY-INSIGHTS.yml")
        self.assertEqual(parsed_v1.major_version, 1)
        self.assertEqual(parsed_v1.distribution_points_count, 2)


if __name__ == "__main__":
    unittest.main()
