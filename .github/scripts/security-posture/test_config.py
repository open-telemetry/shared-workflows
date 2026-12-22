"""Unit tests for ``config.py`` metadata parsing and YAML rendering helpers."""

import unittest

from config import (
    parse_otel_security_yaml,
    parse_security_insights_yaml,
    render_minimal_otel_security_yaml,
    update_commitment_level_yaml,
)


class TestConfigParsing(unittest.TestCase):
    """Verify parsing, validation, and surgical YAML editing in ``config.py``."""

    def test_missing_file_defaults_to_undeclared(self) -> None:
        """Absent .github/otel-security.yaml is valid and defaults to undeclared."""
        cfg = parse_otel_security_yaml(None)
        self.assertFalse(cfg.present)
        self.assertTrue(cfg.valid)
        self.assertEqual(cfg.commitment_level, "undeclared")

    def test_minimal_valid_yaml_includes_security_insights_v2_guidance(self) -> None:
        """Initial onboarding YAML parses as undeclared and explains security-insights.yml v2."""
        raw = render_minimal_otel_security_yaml("undeclared")
        cfg = parse_otel_security_yaml(raw)
        self.assertTrue(cfg.present)
        self.assertTrue(cfg.valid, cfg.errors)
        self.assertEqual(cfg.schema_version, 1)
        self.assertEqual(cfg.commitment_level, "undeclared")

        # Plain-language Security Insights v2 instructions, caveat, and example.
        self.assertIn("In addition to this file, create", raw)
        self.assertIn(".github/security-insights.yml", raw)
        self.assertIn("header.project-si-source", raw)
        self.assertIn("Omit the top-level `project:` block", raw)
        self.assertIn("repository.release.distribution-points", raw)
        self.assertIn("repository.release.attestations", raw)
        self.assertIn("repository.security.assessments.self.evidence", raw)
        self.assertIn("repository.documentation.governance", raw)
        self.assertIn("SBOM", raw)
        self.assertNotIn("SECURITY-INSIGHTS.yml", raw)

        # Updating commitment_level must only touch the active key, not comments.
        bumped = update_commitment_level_yaml(raw, "baseline")
        self.assertIn("\ncommitment_level: baseline\n", bumped)
        self.assertIn("project-si-source:", bumped)

    def test_valid_standard_declaration_yaml(self) -> None:
        """Lightweight otel-security.yaml only requires schema_version and commitment_level."""
        raw = "schema_version: 1\ncommitment_level: standard\n"
        cfg = parse_otel_security_yaml(raw)
        self.assertTrue(cfg.valid, cfg.errors)
        self.assertEqual(cfg.schema_version, 1)
        self.assertEqual(cfg.commitment_level, "standard")

    def test_invalid_level_and_unknown_key(self) -> None:
        """Unsupported schema version, unknown level, and extra top-level keys fail."""
        raw = """
schema_version: 2
commitment_level: super_high
extra_field: true
123: numeric_key
"""
        cfg = parse_otel_security_yaml(raw)
        self.assertFalse(cfg.valid)
        self.assertEqual(len(cfg.errors), 3)
        self.assertIn("123", cfg.errors[2])
        self.assertIn("extra_field", cfg.errors[2])

    def test_surgical_level_update_preserves_comments(self) -> None:
        """Updating commitment_level preserves surrounding comments and formatting."""
        original = (
            "# Header comment\n"
            "schema_version: 1\n"
            "commitment_level: standard  # inline note\n"
            "# Trailing note\n"
        )
        updated = update_commitment_level_yaml(original, "baseline")
        self.assertIn("# Header comment\n", updated)
        self.assertIn("commitment_level: baseline  # inline note\n", updated)
        self.assertIn("# Trailing note\n", updated)

    def test_surgical_level_update_handles_quoted_keys_and_flow_style(self) -> None:
        """Updater handles quoted keys, quoted scalar values, and flow-style YAML."""
        quoted = 'schema_version: 1\n"commitment_level": "standard"  # keep\n'
        updated_quoted = update_commitment_level_yaml(quoted, "baseline")
        self.assertEqual(
            updated_quoted,
            'schema_version: 1\n"commitment_level": "baseline"  # keep\n',
        )
        self.assertEqual(
            parse_otel_security_yaml(updated_quoted).commitment_level, "baseline"
        )

        flow = "{schema_version: 1, commitment_level: elevated}\n"
        updated_flow = update_commitment_level_yaml(flow, "standard")
        self.assertEqual(
            updated_flow, "{schema_version: 1, commitment_level: standard}\n"
        )
        self.assertEqual(
            parse_otel_security_yaml(updated_flow).commitment_level, "standard"
        )

    def test_security_insights_v2_extracts_all_posture_fields(self) -> None:
        """OpenSSF Security Insights v2 extracts release attestations, assessments, and docs."""
        v2 = """
header:
  schema-version: 2.2.0
  last-reviewed: '2026-12-18'
  last-updated: '2026-12-18'
  project-si-source: https://raw.githubusercontent.com/open-telemetry/.github/main/security-insights.yml
repository:
  documentation:
    security-policy: https://github.com/open-telemetry/.github/blob/main/SECURITY.md
    governance: https://github.com/open-telemetry/demo/blob/main/RELEASING.md
    review-policy: https://github.com/open-telemetry/demo/blob/main/CONTRIBUTING.md
  release:
    automated-pipeline: true
    distribution-points:
      - uri: https://www.nuget.org/packages/OpenTelemetry
        comment: NuGet
    attestations:
      - name: SLSA Build Provenance
        predicate-uri: https://slsa.dev/provenance/v1
        location: https://github.com/open-telemetry/demo/attestations
        comment: gh attestation verify
      - name: Release SBOM
        predicate-uri: https://spdx.dev/Document
        location: https://github.com/open-telemetry/demo/releases
  security:
    assessments:
      self:
        name: Threat Model
        date: '2026-12-01'
        evidence: https://github.com/open-telemetry/demo/blob/main/THREAT_MODEL.md
        comment: Repo threat model
"""
        parsed_v2 = parse_security_insights_yaml(v2, path=".github/security-insights.yml")
        self.assertTrue(parsed_v2.present)
        self.assertEqual(parsed_v2.major_version, 2)
        self.assertEqual(parsed_v2.distribution_points_count, 1)
        self.assertTrue(parsed_v2.automated_pipeline)
        self.assertEqual(len(parsed_v2.release_attestations), 2)
        self.assertEqual(
            parsed_v2.release_attestations[0]["predicate_uri"],
            "https://slsa.dev/provenance/v1",
        )
        self.assertEqual(
            parsed_v2.governance_url,
            "https://github.com/open-telemetry/demo/blob/main/RELEASING.md",
        )
        self.assertEqual(
            parsed_v2.review_policy_url,
            "https://github.com/open-telemetry/demo/blob/main/CONTRIBUTING.md",
        )
        self.assertEqual(
            parsed_v2.self_assessment_evidence,
            "https://github.com/open-telemetry/demo/blob/main/THREAT_MODEL.md",
        )

        # Legacy v1 remains readable as a fallback when already present in older repos.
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
