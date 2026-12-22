"""Parsers, validators, and YAML writers for OpenTelemetry security posture metadata.

This module handles two complementary, non-overlapping per-repository files:

1. ``.github/otel-security.yaml`` — Lightweight OpenTelemetry-specific file
   declaring only ``schema_version`` and ``commitment_level`` so onboarding
   stays minimal and automated downgrade PRs only touch one typed field.
2. ``.github/security-insights.yml`` — OpenSSF Security Insights v2 file
   (recommended; legacy ``SECURITY-INSIGHTS.yml`` v1 is still parsed when
   present) supplying standard, non-duplicated metadata:
   - ``repository.release.distribution-points`` (covered artifacts / scope)
   - ``repository.release.automated-pipeline`` & ``repository.release.attestations``
     (automated releases, SLSA provenance, SBOMs, signatures)
   - ``repository.security.assessments.self`` (threat model / self-assessment link)
   - ``repository.documentation.governance`` & ``review-policy`` (release
     approval and governance policy links)

It also provides helpers for generating onboarding ``.github/otel-security.yaml``
with plain-language guidance and a copy-pasteable ``.github/security-insights.yml``
(v2) example, plus surgical line-preserving ``commitment_level`` updates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml


# Ordered commitment levels from lowest to highest, per
# open-telemetry/sig-security/docs/security-commitments-level.md.
LEVELS = ("undeclared", "baseline", "standard", "elevated")
LEVEL_RANK = {level: index for index, level in enumerate(LEVELS)}

SUPPORTED_SCHEMA_VERSION = 1
OTEL_SECURITY_PATH = ".github/otel-security.yaml"
SECURITY_INSIGHTS_PATHS = (
    ".github/security-insights.yml",
    "SECURITY-INSIGHTS.yml",
)
ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "commitment_level",
    }
)


@dataclass(frozen=True)
class OtelSecurityConfig:
    """Parsed and validated representation of ``.github/otel-security.yaml``.

    Attributes:
        present: Whether ``.github/otel-security.yaml`` exists in the repo.
        valid: Whether the file parsed without schema or type errors. Missing
            files are represented as ``present=False, valid=True``.
        schema_version: Declared integer schema version (must equal
            ``SUPPORTED_SCHEMA_VERSION`` when valid).
        commitment_level: One of ``LEVELS``; defaults to ``"undeclared"`` when
            missing or invalid.
        errors: Validation error messages collected while parsing.
    """

    present: bool
    valid: bool
    schema_version: int | None = None
    commitment_level: str = "undeclared"
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this config into the JSON-compatible snapshot shape."""
        return {
            "present": self.present,
            "valid": self.valid,
            "schema_version": self.schema_version,
            "commitment_level": self.commitment_level,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class SecurityInsightsSummary:
    """Subset of OpenSSF ``security-insights.yml`` fields tracked for posture.

    Recommends OpenSSF Security Insights v2 (``.github/security-insights.yml``
    inheriting ``project:`` via ``header.project-si-source``), while keeping
    read-only fallback support for legacy v1 ``SECURITY-INSIGHTS.yml`` files.

    Attributes:
        present: Whether a Security Insights file was found in the repository.
        path: Repository path where the file was found.
        schema_version: Raw ``header.schema-version`` string, if present.
        major_version: Parsed major version integer (e.g., ``1`` or ``2``).
        last_reviewed: Raw ``header.last-reviewed`` value as a string.
        last_updated: Raw ``header.last-updated`` value as a string.
        distribution_points_count: Number of declared distribution points.
        automated_pipeline: Value of ``repository.release.automated-pipeline``
            (v2 only).
        release_attestations: Validated ``repository.release.attestations``
            entries (each with ``name``, ``predicate_uri``, ``location``, and
            optional ``comment``).
        security_policy: Value of ``repository.documentation.security-policy``
            (v2 only).
        governance_url: Value of ``repository.documentation.governance`` (v2).
        review_policy_url: Value of ``repository.documentation.review-policy`` (v2).
        self_assessment_name: Value of ``repository.security.assessments.self.name``.
        self_assessment_date: Value of ``repository.security.assessments.self.date``.
        self_assessment_evidence: Value of
            ``repository.security.assessments.self.evidence`` (e.g., threat model URL).
        errors: Parse errors if the YAML document was malformed.
    """

    present: bool
    path: str | None = None
    schema_version: str | None = None
    major_version: int | None = None
    last_reviewed: str | None = None
    last_updated: str | None = None
    distribution_points_count: int = 0
    automated_pipeline: bool | None = None
    release_attestations: list[dict[str, str | None]] = field(default_factory=list)
    security_policy: str | None = None
    governance_url: str | None = None
    review_policy_url: str | None = None
    self_assessment_name: str | None = None
    self_assessment_date: str | None = None
    self_assessment_evidence: str | None = None
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this summary into the JSON-compatible snapshot shape."""
        return {
            "present": self.present,
            "path": self.path,
            "schema_version": self.schema_version,
            "major_version": self.major_version,
            "last_reviewed": self.last_reviewed,
            "last_updated": self.last_updated,
            "distribution_points_count": self.distribution_points_count,
            "automated_pipeline": self.automated_pipeline,
            "release_attestations": [dict(item) for item in self.release_attestations],
            "release_attestations_count": len(self.release_attestations),
            "security_policy": self.security_policy,
            "governance_url": self.governance_url,
            "review_policy_url": self.review_policy_url,
            "self_assessment_name": self.self_assessment_name,
            "self_assessment_date": self.self_assessment_date,
            "self_assessment_evidence": self.self_assessment_evidence,
            "errors": list(self.errors),
        }


def _parse_schema_version(raw: dict[str, Any], errors: list[str]) -> int | None:
    """Validate top-level ``schema_version`` (rejecting booleans, which subclass int)."""
    schema_version = raw.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != SUPPORTED_SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {SUPPORTED_SCHEMA_VERSION} (got {schema_version!r})"
        )
        return None
    return schema_version


def _parse_commitment_level(raw: dict[str, Any], errors: list[str]) -> str:
    """Validate top-level ``commitment_level``, falling back to ``'undeclared'``."""
    commitment_level = raw.get("commitment_level")
    if not isinstance(commitment_level, str) or commitment_level not in LEVELS:
        errors.append(
            f"commitment_level must be one of {', '.join(LEVELS)} (got {commitment_level!r})"
        )
        return "undeclared"
    return commitment_level


def parse_otel_security_yaml(content: str | None) -> OtelSecurityConfig:
    """Parse and validate ``.github/otel-security.yaml`` content.

    Args:
        content: Raw UTF-8 text of ``.github/otel-security.yaml``, or ``None``
            if the file does not exist in the repository.

    Returns:
        An ``OtelSecurityConfig`` instance. When ``content`` is ``None``,
        returns a default ``undeclared`` config with ``present=False`` and
        ``valid=True``. When validation fails, ``valid`` is ``False`` and
        ``errors`` lists every problem discovered.
    """
    if content is None:
        return OtelSecurityConfig(present=False, valid=True)

    try:
        raw = yaml.safe_load(content)
    except yaml.YAMLError as error:
        return OtelSecurityConfig(
            present=True,
            valid=False,
            errors=[f"invalid YAML: {error}"],
        )

    if not isinstance(raw, dict):
        return OtelSecurityConfig(
            present=True,
            valid=False,
            errors=["root document must be a YAML mapping"],
        )

    errors: list[str] = []
    parsed_version = _parse_schema_version(raw, errors)
    parsed_level = _parse_commitment_level(raw, errors)

    unknown = sorted(
        str(key) for key in raw.keys() if key not in ALLOWED_TOP_LEVEL_KEYS
    )
    if unknown:
        errors.append(f"unknown top-level keys: {', '.join(unknown)}")

    return OtelSecurityConfig(
        present=True,
        valid=not errors,
        schema_version=parsed_version,
        commitment_level=parsed_level,
        errors=errors,
    )


def _extract_major_version(schema_version: str | None) -> int | None:
    """Return the integer major version prefix from a semver string, if valid."""
    if not schema_version:
        return None
    first_part = schema_version.split(".", 1)[0]
    return int(first_part) if first_part.isdigit() else None


def _string_or_none(value: Any) -> str | None:
    """Convert a non-None scalar header field to a stripped string, or ``None`` if blank."""
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _parse_release_attestations(
    raw_attestations: Any,
) -> list[dict[str, str | None]]:
    """Extract valid ``repository.release.attestations`` entries from v2 Security Insights.

    Per OpenSSF Security Insights v2.2.0 ``#Attestation``, each entry requires
    ``name``, ``predicate-uri``, and ``location`` (with optional ``comment``).
    """
    if not isinstance(raw_attestations, list):
        return []
    parsed: list[dict[str, str | None]] = []
    for entry in raw_attestations:
        if not isinstance(entry, dict):
            continue
        name = _string_or_none(entry.get("name"))
        predicate_uri = _string_or_none(entry.get("predicate-uri"))
        location = _string_or_none(entry.get("location"))
        comment = _string_or_none(entry.get("comment"))
        if name and predicate_uri and location:
            parsed.append(
                {
                    "name": name,
                    "predicate_uri": predicate_uri,
                    "location": location,
                    "comment": comment,
                }
            )
    return parsed


def parse_security_insights_yaml(
    content: str | None,
    *,
    path: str | None = None,
) -> SecurityInsightsSummary:
    """Parse posture metadata from OpenSSF ``.github/security-insights.yml`` (v2).

    Also retains read-only fallback extraction of ``distribution-points`` for
    legacy v1 ``SECURITY-INSIGHTS.yml`` files.

    Args:
        content: Raw YAML text, or ``None`` if no Security Insights file exists.
        path: Repository-relative path where the file was located.

    Returns:
        A ``SecurityInsightsSummary`` with extracted header, release,
        documentation, and self-assessment fields.
    """
    if content is None:
        return SecurityInsightsSummary(present=False)

    try:
        raw = yaml.safe_load(content)
    except yaml.YAMLError as error:
        return SecurityInsightsSummary(
            present=True,
            path=path,
            errors=[f"invalid YAML: {error}"],
        )

    if not isinstance(raw, dict):
        return SecurityInsightsSummary(
            present=True,
            path=path,
            errors=["root document must be a YAML mapping"],
        )

    header = raw.get("header") if isinstance(raw.get("header"), dict) else {}
    schema_version = _string_or_none(header.get("schema-version"))
    major_version = _extract_major_version(schema_version)
    last_reviewed = _string_or_none(header.get("last-reviewed"))
    last_updated = _string_or_none(header.get("last-updated"))

    distribution_points_count = 0
    automated_pipeline: bool | None = None
    release_attestations: list[dict[str, str | None]] = []
    security_policy: str | None = None
    governance_url: str | None = None
    review_policy_url: str | None = None
    self_assessment_name: str | None = None
    self_assessment_date: str | None = None
    self_assessment_evidence: str | None = None

    if major_version == 1:
        # Legacy Security Insights v1 stores distribution-points directly at root.
        dist = raw.get("distribution-points")
        if isinstance(dist, list):
            distribution_points_count = len(dist)
    else:
        # OpenSSF Security Insights v2 nests repository metadata under `repository:`.
        repository = (
            raw.get("repository") if isinstance(raw.get("repository"), dict) else {}
        )
        release = (
            repository.get("release")
            if isinstance(repository.get("release"), dict)
            else {}
        )
        dist = release.get("distribution-points")
        if isinstance(dist, list):
            distribution_points_count = len(dist)
        if isinstance(release.get("automated-pipeline"), bool):
            automated_pipeline = release["automated-pipeline"]
        release_attestations = _parse_release_attestations(release.get("attestations"))

        docs = (
            repository.get("documentation")
            if isinstance(repository.get("documentation"), dict)
            else {}
        )
        security_policy = _string_or_none(docs.get("security-policy"))
        governance_url = _string_or_none(docs.get("governance"))
        review_policy_url = _string_or_none(docs.get("review-policy"))

        security = (
            repository.get("security")
            if isinstance(repository.get("security"), dict)
            else {}
        )
        assessments = (
            security.get("assessments")
            if isinstance(security.get("assessments"), dict)
            else {}
        )
        self_assessment = (
            assessments.get("self")
            if isinstance(assessments.get("self"), dict)
            else {}
        )
        self_assessment_name = _string_or_none(self_assessment.get("name"))
        self_assessment_date = _string_or_none(self_assessment.get("date"))
        self_assessment_evidence = _string_or_none(self_assessment.get("evidence"))

    return SecurityInsightsSummary(
        present=True,
        path=path,
        schema_version=schema_version,
        major_version=major_version,
        last_reviewed=last_reviewed,
        last_updated=last_updated,
        distribution_points_count=distribution_points_count,
        automated_pipeline=automated_pipeline,
        release_attestations=release_attestations,
        security_policy=security_policy,
        governance_url=governance_url,
        review_policy_url=review_policy_url,
        self_assessment_name=self_assessment_name,
        self_assessment_date=self_assessment_date,
        self_assessment_evidence=self_assessment_evidence,
    )


def render_minimal_otel_security_yaml(commitment_level: str = "undeclared") -> str:
    """Render the initial ``.github/otel-security.yaml`` file for onboarding PRs.

    Keeps ``.github/otel-security.yaml`` strictly to ``schema_version`` and
    ``commitment_level``, and includes plain-language instructions plus a
    copy-pasteable OpenSSF Security Insights v2 (``.github/security-insights.yml``)
    example showing how to declare scope, release/SBOM attestations, threat
    model evidence, and release governance/review policies without duplication.

    Args:
        commitment_level: Initial commitment level (must be in ``LEVELS``).

    Returns:
        Formatted YAML document with plain-language comments.

    Raises:
        ValueError: If ``commitment_level`` is not a recognized level.
    """
    if commitment_level not in LEVELS:
        raise ValueError(f"unsupported commitment_level: {commitment_level}")
    return (
        "# OpenTelemetry repository security commitment level.\n"
        "# Policy: https://github.com/open-telemetry/sig-security/blob/main/docs/security-commitments-level.md\n"
        "# Schema: https://raw.githubusercontent.com/open-telemetry/shared-workflows/main/security-posture/schema/otel-security.schema.json\n"
        f"schema_version: {SUPPORTED_SCHEMA_VERSION}\n"
        "\n"
        "# Security commitment level for this repository:\n"
        "#   undeclared - Default for onboarding or non-software/meta repos (no commitment claimed).\n"
        "#   baseline   - Public issues, private vulnerability reporting, maintainer Slack IDs in\n"
        "#                community/people.yml, README Security section, and covered artifacts in\n"
        "#                .github/security-insights.yml.\n"
        "#   standard   - Baseline + SHA-pinned GitHub Actions, OpenSSF Scorecard >= 8.0,\n"
        "#                attested releases in .github/security-insights.yml, and Standard SLAs.\n"
        "#   elevated   - Standard + release governance/approval policy in\n"
        "#                .github/security-insights.yml and Elevated SLAs.\n"
        f"commitment_level: {commitment_level}\n"
        "\n"
        "# ---------------------------------------------------------------------------\n"
        "# Next step: create .github/security-insights.yml (OpenSSF Security Insights v2)\n"
        "# ---------------------------------------------------------------------------\n"
        "# In addition to this file, create `.github/security-insights.yml` (OpenSSF\n"
        "# Security Insights v2) to provide:\n"
        "#\n"
        "#   1. Covered artifacts / packages (`repository.release.distribution-points`)\n"
        "#      -> Lists the packages, binaries, or images this repo publishes (Baseline).\n"
        "#   2. Automated release pipeline (`repository.release.automated-pipeline: true`)\n"
        "#      and release / SBOM attestations (`repository.release.attestations`)\n"
        "#      -> Declares verifiable build provenance (e.g., `actions/attest` /\n"
        "#         `gh attestation verify`), SBOMs, or Cosign signatures (Standard).\n"
        "#   3. Threat model / self-assessment (`repository.security.assessments.self.evidence`)\n"
        "#      -> Links to `THREAT_MODEL.md` or another threat model document (Informational).\n"
        "#   4. Release approval attestation in `repository.release.attestations`\n"
        "#      (with `approval`, `two-person`, or `two_person` in `name` or `predicate-uri`)\n"
        "#      -> Declares verifiable independent release approval controls (Elevated).\n"
        "#      (`repository.documentation.governance` and `review-policy` are tracked as\n"
        "#      informational links.)\n"
        "#\n"
        "# Required when using `header.project-si-source`:\n"
        "#   Omit the top-level `project:` block (it is inherited from\n"
        "#   `open-telemetry/.github/security-insights.yml`). Put all repo-specific\n"
        "#   fields under `repository:` — `project.documentation.*` (`release-process`,\n"
        "#   `signature-verification`) and `project.vulnerability-reporting.in-scope` /\n"
        "#   `out-of-scope` cannot be set in a child file.\n"
        "#\n"
        "# Example `.github/security-insights.yml` (OpenSSF Security Insights v2):\n"
        "#\n"
        "#   header:\n"
        "#     schema-version: 2.2.0\n"
        "#     last-updated: '2026-12-18'\n"
        "#     last-reviewed: '2026-12-18'\n"
        "#     url: https://raw.githubusercontent.com/open-telemetry/<repo>/main/.github/security-insights.yml\n"
        "#     project-si-source: https://raw.githubusercontent.com/open-telemetry/.github/main/security-insights.yml\n"
        "#   repository:\n"
        "#     url: https://github.com/open-telemetry/<repo>\n"
        "#     status: active\n"
        "#     accepts-change-request: true\n"
        "#     accepts-automated-change-request: true\n"
        "#     core-team:\n"
        "#       - name: <Maintainer Name>\n"
        "#         primary: true\n"
        "#     license:\n"
        "#       expression: Apache-2.0\n"
        "#       url: https://github.com/open-telemetry/<repo>/blob/main/LICENSE\n"
        "#     documentation:\n"
        "#       security-policy: https://github.com/open-telemetry/.github/blob/main/SECURITY.md\n"
        "#       governance: https://github.com/open-telemetry/<repo>/blob/main/RELEASING.md\n"
        "#       review-policy: https://github.com/open-telemetry/<repo>/blob/main/CONTRIBUTING.md\n"
        "#     release:\n"
        "#       automated-pipeline: true\n"
        "#       distribution-points:\n"
        "#         - uri: https://github.com/open-telemetry/<repo>/releases\n"
        "#           comment: GitHub Releases (binaries, archives, checksums)\n"
        "#       attestations:\n"
        "#         - name: SLSA Build Provenance\n"
        "#           predicate-uri: https://slsa.dev/provenance/v1\n"
        "#           location: https://github.com/open-telemetry/<repo>/attestations\n"
        "#           comment: Verify with `gh attestation verify <artifact> --repo open-telemetry/<repo>`\n"
        "#         - name: Release SBOM\n"
        "#           predicate-uri: https://spdx.dev/Document\n"
        "#           location: https://github.com/open-telemetry/<repo>/releases\n"
        "#           comment: SPDX SBOMs published with release artifacts\n"
        "#     security:\n"
        "#       assessments:\n"
        "#         self:\n"
        "#           name: Threat Model\n"
        "#           evidence: https://github.com/open-telemetry/<repo>/blob/main/THREAT_MODEL.md\n"
        "#           comment: Repository threat model and security self-assessment\n"
    )


def update_commitment_level_yaml(content: str, new_level: str) -> str:
    """Surgically update ``commitment_level`` while preserving comments and layout.

    Uses ``yaml.compose`` source character offsets so quoted keys (e.g.
    ``"commitment_level": standard``), quoted scalar values, and flow-style
    mappings (e.g. ``{schema_version: 1, commitment_level: standard}``) are
    all handled without losing surrounding comments or formatting.

    Args:
        content: Existing contents of ``.github/otel-security.yaml``.
        new_level: Target commitment level (must be in ``LEVELS``).

    Returns:
        Updated YAML text with the ``commitment_level`` value replaced.

    Raises:
        ValueError: If ``new_level`` is invalid, ``content`` is not a valid
            YAML mapping, or no scalar ``commitment_level`` key is found.
    """
    if new_level not in LEVELS:
        raise ValueError(f"unsupported commitment_level: {new_level}")

    try:
        root = yaml.compose(content)
    except yaml.YAMLError as error:
        raise ValueError(
            f"invalid YAML in .github/otel-security.yaml: {error}"
        ) from error

    if not isinstance(root, yaml.MappingNode):
        raise ValueError("root document must be a YAML mapping")

    for key_node, value_node in root.value:
        if (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.value == "commitment_level"
            and isinstance(value_node, yaml.ScalarNode)
        ):
            start = value_node.start_mark.index
            end = value_node.end_mark.index
            quote = value_node.style if value_node.style in ('"', "'") else ""
            replacement = f"{quote}{new_level}{quote}"
            if start == end:
                # Empty scalar (e.g. `commitment_level:\n`); insert with leading space.
                replacement = f" {replacement}"
            return content[:start] + replacement + content[end:]

    raise ValueError("commitment_level key not found in .github/otel-security.yaml")
