"""Parsers, validators, and YAML writers for OpenTelemetry security posture metadata.

This module handles two complementary per-repository metadata files:

1. ``.github/otel-security.yaml`` — OpenTelemetry-specific security commitment
   metadata (commitment level, artifact scope, threat model path, and
   self-attested release controls).
2. ``.github/security-insights.yml`` (or legacy ``SECURITY-INSIGHTS.yml``) —
   OpenSSF Security Insights metadata (v1 or v2), read for informational
   tracking and fallback distribution-point scope.

It also provides helpers for generating onboarding YAML (including commented-out
configuration guidance) and surgically updating ``commitment_level`` during
automated downgrade PRs while preserving human-written comments and formatting.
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
VALID_ATTESTED_RELEASES_STATUSES = ("enabled", "not_applicable", "disabled")
ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "commitment_level",
        "scope",
        "threat_model",
        "attestations",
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
        scope_description: Human-readable summary of covered artifacts,
            services, or websites.
        excluded_artifacts: Optional list of experimental or out-of-scope
            artifacts excluded from the commitment.
        threat_model: Optional repo-relative path or URL to the threat model.
        attested_releases_status: Self-attested release attestation state (one
            of ``VALID_ATTESTED_RELEASES_STATUSES``) or ``None`` if omitted or
            invalid.
        attested_releases_url: Repo-relative path or URL explaining how users
            verify release attestations/SBOMs or reproduce builds.
        attested_releases_notes: Optional free-text notes (e.g., attestation
            mechanism, SBOM format, or why ``not_applicable`` applies).
        two_person_release_approval: Whether two-person release approval is
            attested as enabled (required for ``elevated``).
        two_person_release_evidence: Link or repo path documenting the
            two-person release approval mechanism.
        errors: Validation error messages collected while parsing.
    """

    present: bool
    valid: bool
    schema_version: int | None = None
    commitment_level: str = "undeclared"
    scope_description: str | None = None
    excluded_artifacts: list[str] = field(default_factory=list)
    threat_model: str | None = None
    attested_releases_status: str | None = None
    attested_releases_url: str | None = None
    attested_releases_notes: str | None = None
    two_person_release_approval: bool = False
    two_person_release_evidence: str | None = None
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this config into the JSON-compatible snapshot shape."""
        return {
            "present": self.present,
            "valid": self.valid,
            "schema_version": self.schema_version,
            "commitment_level": self.commitment_level,
            "scope_description": self.scope_description,
            "excluded_artifacts": list(self.excluded_artifacts),
            "threat_model": self.threat_model,
            "attestations": {
                "attested_releases": {
                    "status": self.attested_releases_status,
                    "url": self.attested_releases_url,
                    "notes": self.attested_releases_notes,
                },
                "two_person_release_approval": {
                    "enabled": self.two_person_release_approval,
                    "evidence": self.two_person_release_evidence,
                },
            },
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class SecurityInsightsSummary:
    """Subset of OpenSSF ``security-insights.yml`` fields tracked for posture.

    Supports both v1 (top-level ``distribution-points``) and v2
    (nested ``repository.release`` and ``repository.documentation``) schemas.

    Attributes:
        present: Whether a Security Insights file was found in the repository.
        path: Repository path where the file was found.
        schema_version: Raw ``header.schema-version`` string, if present.
        major_version: Parsed major version integer (e.g., ``1`` or ``2``).
        last_reviewed: Raw ``header.last-reviewed`` value as a string.
        last_updated: Raw ``header.last-updated`` value as a string.
        distribution_points_count: Number of declared distribution points.
        security_policy: Value of ``repository.documentation.security-policy``
            (v2 only).
        automated_pipeline: Value of ``repository.release.automated-pipeline``
            (v2 only).
        errors: Parse errors if the YAML document was malformed.
    """

    present: bool
    path: str | None = None
    schema_version: str | None = None
    major_version: int | None = None
    last_reviewed: str | None = None
    last_updated: str | None = None
    distribution_points_count: int = 0
    security_policy: str | None = None
    automated_pipeline: bool | None = None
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
            "security_policy": self.security_policy,
            "automated_pipeline": self.automated_pipeline,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class _ParsedAttestations:
    """Internal container for validated ``attestations`` sub-fields."""

    attested_releases_status: str | None = None
    attested_releases_url: str | None = None
    attested_releases_notes: str | None = None
    two_person_enabled: bool = False
    two_person_evidence: str | None = None


def _parse_optional_string(
    mapping: dict[str, Any],
    key: str,
    field_label: str,
    errors: list[str],
) -> str | None:
    """Extract an optional string field, treating blank strings as ``None``.

    Non-string values (other than ``None``) append a validation error.
    """
    value = mapping.get(key)
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    if value is not None:
        errors.append(f"{field_label} must be a string")
    return None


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


def _parse_scope(
    raw: dict[str, Any],
    errors: list[str],
) -> tuple[str | None, list[str]]:
    """Validate the optional ``scope`` mapping (description and excluded_artifacts)."""
    scope = raw.get("scope")
    if scope is None:
        return None, []
    if not isinstance(scope, dict):
        errors.append("scope must be a YAML mapping")
        return None, []

    scope_description: str | None = None
    desc = scope.get("description")
    if desc is not None:
        if isinstance(desc, str) and desc.strip():
            scope_description = desc.strip()
        else:
            errors.append("scope.description must be a non-empty string")

    excluded_artifacts: list[str] = []
    excluded = scope.get("excluded_artifacts")
    if excluded is not None:
        if isinstance(excluded, list) and all(
            isinstance(item, str) and item.strip() for item in excluded
        ):
            excluded_artifacts = [item.strip() for item in excluded]
        else:
            errors.append(
                "scope.excluded_artifacts must be a list of non-empty strings"
            )

    return scope_description, excluded_artifacts


def _parse_threat_model(raw: dict[str, Any], errors: list[str]) -> str | None:
    """Validate the optional top-level ``threat_model`` path or URL."""
    threat_model = raw.get("threat_model")
    if threat_model is None:
        return None
    if isinstance(threat_model, str) and threat_model.strip():
        return threat_model.strip()
    errors.append("threat_model must be a non-empty string")
    return None


def _parse_attestations(
    raw: dict[str, Any],
    errors: list[str],
) -> _ParsedAttestations:
    """Validate the optional ``attestations`` mapping and its nested blocks."""
    attestations = raw.get("attestations")
    if attestations is None:
        return _ParsedAttestations()
    if not isinstance(attestations, dict):
        errors.append("attestations must be a YAML mapping")
        return _ParsedAttestations()

    attested_status: str | None = None
    attested_url: str | None = None
    attested_notes: str | None = None
    attested = attestations.get("attested_releases")
    if attested is not None:
        if not isinstance(attested, dict):
            errors.append("attestations.attested_releases must be a mapping")
        else:
            status = attested.get("status")
            if (
                isinstance(status, str)
                and status in VALID_ATTESTED_RELEASES_STATUSES
            ):
                attested_status = status
            else:
                errors.append(
                    "attestations.attested_releases.status must be one of "
                    + ", ".join(VALID_ATTESTED_RELEASES_STATUSES)
                )
            attested_url = _parse_optional_string(
                attested, "url", "attestations.attested_releases.url", errors
            )
            attested_notes = _parse_optional_string(
                attested, "notes", "attestations.attested_releases.notes", errors
            )

    two_person_enabled = False
    two_person_evidence: str | None = None
    two_person = attestations.get("two_person_release_approval")
    if two_person is not None:
        if not isinstance(two_person, dict):
            errors.append(
                "attestations.two_person_release_approval must be a mapping"
            )
        else:
            enabled = two_person.get("enabled")
            if isinstance(enabled, bool):
                two_person_enabled = enabled
            else:
                errors.append(
                    "attestations.two_person_release_approval.enabled must be a boolean"
                )
            two_person_evidence = _parse_optional_string(
                two_person,
                "evidence",
                "attestations.two_person_release_approval.evidence",
                errors,
            )

    return _ParsedAttestations(
        attested_releases_status=attested_status,
        attested_releases_url=attested_url,
        attested_releases_notes=attested_notes,
        two_person_enabled=two_person_enabled,
        two_person_evidence=two_person_evidence,
    )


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
    scope_description, excluded_artifacts = _parse_scope(raw, errors)
    parsed_threat_model = _parse_threat_model(raw, errors)
    parsed_attestations = _parse_attestations(raw, errors)

    unknown = sorted(set(raw.keys()) - ALLOWED_TOP_LEVEL_KEYS)
    if unknown:
        errors.append(f"unknown top-level keys: {', '.join(unknown)}")

    return OtelSecurityConfig(
        present=True,
        valid=not errors,
        schema_version=parsed_version,
        commitment_level=parsed_level,
        scope_description=scope_description,
        excluded_artifacts=excluded_artifacts,
        threat_model=parsed_threat_model,
        attested_releases_status=parsed_attestations.attested_releases_status,
        attested_releases_url=parsed_attestations.attested_releases_url,
        attested_releases_notes=parsed_attestations.attested_releases_notes,
        two_person_release_approval=parsed_attestations.two_person_enabled,
        two_person_release_evidence=parsed_attestations.two_person_evidence,
        errors=errors,
    )


def _extract_major_version(schema_version: str | None) -> int | None:
    """Return the integer major version prefix from a semver string, if valid."""
    if not schema_version:
        return None
    first_part = schema_version.split(".", 1)[0]
    return int(first_part) if first_part.isdigit() else None


def _string_or_none(value: Any) -> str | None:
    """Convert a non-None scalar header field to a stripped string."""
    return str(value).strip() if value is not None else None


def parse_security_insights_yaml(
    content: str | None,
    *,
    path: str | None = None,
) -> SecurityInsightsSummary:
    """Parse key posture metadata from OpenSSF ``security-insights.yml`` (v1 or v2).

    Args:
        content: Raw YAML text, or ``None`` if no Security Insights file exists.
        path: Repository-relative path where the file was located.

    Returns:
        A ``SecurityInsightsSummary`` with extracted header and release fields.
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
    security_policy: str | None = None
    automated_pipeline: bool | None = None

    if major_version == 1:
        # Security Insights v1 stores distribution-points directly at root.
        dist = raw.get("distribution-points")
        if isinstance(dist, list):
            distribution_points_count = len(dist)
    else:
        # Security Insights v2 nests release and documentation under repository.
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

        docs = (
            repository.get("documentation")
            if isinstance(repository.get("documentation"), dict)
            else {}
        )
        if isinstance(docs.get("security-policy"), str):
            security_policy = docs["security-policy"].strip()

    return SecurityInsightsSummary(
        present=True,
        path=path,
        schema_version=schema_version,
        major_version=major_version,
        last_reviewed=last_reviewed,
        last_updated=last_updated,
        distribution_points_count=distribution_points_count,
        security_policy=security_policy,
        automated_pipeline=automated_pipeline,
    )


def render_minimal_otel_security_yaml(commitment_level: str = "undeclared") -> str:
    """Render the initial ``.github/otel-security.yaml`` file for onboarding PRs.

    Includes commented-out configuration for ``scope``, ``threat_model``, and
    ``attestations`` (explaining attested release provenance, SBOM
    attestations, verification docs, and two-person release approval) so
    maintainers can see what each flag means and uncomment fields directly on
    the onboarding PR when opting into ``baseline``, ``standard``, or
    ``elevated``.

    Args:
        commitment_level: Initial commitment level (must be in ``LEVELS``).

    Returns:
        Formatted YAML document with inline explanatory comments.

    Raises:
        ValueError: If ``commitment_level`` is not a recognized level.
    """
    if commitment_level not in LEVELS:
        raise ValueError(f"unsupported commitment_level: {commitment_level}")
    return (
        "# OpenTelemetry repository security commitment metadata.\n"
        "# Policy: https://github.com/open-telemetry/sig-security/blob/main/docs/security-commitments-level.md\n"
        "# Recommendations: https://github.com/open-telemetry/sig-security/blob/main/docs/recommendations.md\n"
        "# Schema: https://raw.githubusercontent.com/open-telemetry/shared-workflows/main/security-posture/schema/otel-security.schema.json\n"
        f"schema_version: {SUPPORTED_SCHEMA_VERSION}\n"
        "\n"
        "# Security commitment level for this repository:\n"
        "#   undeclared - Default for onboarding or non-software/meta repos (no commitment claimed).\n"
        "#   baseline   - Public issues, private vulnerability reporting, maintainer Slack IDs in\n"
        "#                community/people.yml, README Security section, and documented scope below.\n"
        "#   standard   - Baseline + SHA-pinned GitHub Actions, OpenSSF Scorecard >= 8.0,\n"
        "#                attested releases below, and Standard vulnerability response SLAs.\n"
        "#   elevated   - Standard + two-person release approval below and Elevated response SLAs.\n"
        f"commitment_level: {commitment_level}\n"
        "\n"
        "# ---------------------------------------------------------------------------\n"
        "# Required for 'baseline', 'standard', and 'elevated'\n"
        "# ---------------------------------------------------------------------------\n"
        "# scope:\n"
        "#   # Explain which artifacts, packages, services, or websites are covered by\n"
        "#   # this repository's security commitment (also satisfied if distribution-points\n"
        "#   # are listed in .github/security-insights.yml).\n"
        '#   description: "Covers the stable API, SDK, and OTLP exporters published from this repository."\n'
        "#   # Optional: experimental or out-of-scope components excluded from this commitment.\n"
        "#   excluded_artifacts:\n"
        '#     - "Experimental/0.x packages (best-effort security support only)"\n'
        "\n"
        "# ---------------------------------------------------------------------------\n"
        "# Informational (recommended for repositories shipping software)\n"
        "# ---------------------------------------------------------------------------\n"
        "# Repo-relative path or URL to this repository's artifact threat model\n"
        "# (defaults to THREAT_MODEL.md if present).\n"
        '# threat_model: "THREAT_MODEL.md"\n'
        "\n"
        "# ---------------------------------------------------------------------------\n"
        "# Self-attested release controls (required for 'standard' and 'elevated')\n"
        "# ---------------------------------------------------------------------------\n"
        "# attestations:\n"
        "#   # Required for 'standard' and 'elevated'.\n"
        "#   # Confirm that consumer-facing release artifacts (binaries, packages, container\n"
        "#   # images, and SBOMs where published) ship with verifiable provenance attestations\n"
        "#   # (e.g., GitHub Artifact Attestations via `actions/attest` / `gh attestation verify`\n"
        "#   # or Sigstore Cosign) and documented instructions explaining how users verify\n"
        "#   # attestations/SBOMs or rebuild releases from source.\n"
        "#   # See sig-security/docs/recommendations.md#integrity.\n"
        "#   attested_releases:\n"
        '#     status: "enabled" # enabled | not_applicable | disabled\n'
        '#     # Required when status is "enabled": repo path or URL to verification/release docs.\n'
        '#     url: "RELEASING.md"\n'
        "#     # Optional context (e.g., attestation tooling, SBOM format/attestation details,\n"
        '#     # or why status is "not_applicable" for repos that do not publish release artifacts).\n'
        '#     notes: "Releases publish SLSA provenance and SBOM attestations verified via gh attestation verify."\n'
        "#\n"
        "#   # Required for 'elevated'.\n"
        "#   # Confirm that no single maintainer can publish a release without approval\n"
        "#   # from at least one other maintainer or approver.\n"
        "#   two_person_release_approval:\n"
        "#     enabled: false\n"
        "#     # Required when enabled is true: link or repo path to protected environment\n"
        "#     # rules, release workflow, or governance documentation.\n"
        '#     evidence: ""\n'
    )


def update_commitment_level_yaml(content: str, new_level: str) -> str:
    """Surgically update ``commitment_level`` while preserving comments and layout.

    Operates line-by-line rather than round-tripping through ``yaml.safe_dump``
    so maintainer comments, key ordering, and quoting in the rest of the file
    remain untouched.

    Args:
        content: Existing contents of ``.github/otel-security.yaml``.
        new_level: Target commitment level (must be in ``LEVELS``).

    Returns:
        Updated YAML text with the first ``commitment_level:`` entry replaced.

    Raises:
        ValueError: If ``new_level`` is invalid or no ``commitment_level:`` key
            is found in ``content``.
    """
    if new_level not in LEVELS:
        raise ValueError(f"unsupported commitment_level: {new_level}")

    lines = content.splitlines(keepends=True)
    updated: list[str] = []
    replaced = False

    for line in lines:
        stripped = line.lstrip()
        if not replaced and stripped.startswith("commitment_level:"):
            indent = line[: len(line) - len(stripped)]
            newline = "\n" if line.endswith("\n") else ""
            # Preserve any trailing inline comment on the commitment_level line.
            after_colon = stripped[len("commitment_level:") :]
            comment = ""
            if "#" in after_colon:
                comment = "  #" + after_colon.split("#", 1)[1].rstrip("\r\n")
            updated.append(f"{indent}commitment_level: {new_level}{comment}{newline}")
            replaced = True
        else:
            updated.append(line)

    if not replaced:
        raise ValueError("commitment_level key not found in .github/otel-security.yaml")
    return "".join(updated)
