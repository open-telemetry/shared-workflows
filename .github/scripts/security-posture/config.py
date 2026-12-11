"""Parsers and validators for .github/otel-security.yaml and security-insights.yml."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml


LEVELS = ("undeclared", "baseline", "standard", "elevated")
LEVEL_RANK = {level: index for index, level in enumerate(LEVELS)}
SUPPORTED_SCHEMA_VERSION = 1
OTEL_SECURITY_PATH = ".github/otel-security.yaml"
SECURITY_INSIGHTS_PATHS = (
    ".github/security-insights.yml",
    "SECURITY-INSIGHTS.yml",
)
VALID_OIDC_STATUSES = ("enabled", "partial", "not_applicable", "disabled")


@dataclass(frozen=True)
class OtelSecurityConfig:
    present: bool
    valid: bool
    schema_version: int | None = None
    commitment_level: str = "undeclared"
    scope_description: str | None = None
    excluded_artifacts: list[str] = field(default_factory=list)
    threat_model: str | None = None
    reproducible_releases_documented: bool = False
    reproducible_releases_url: str | None = None
    oidc_publishing_status: str | None = None
    oidc_publishing_notes: str | None = None
    two_person_release_approval: bool = False
    two_person_release_evidence: str | None = None
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "present": self.present,
            "valid": self.valid,
            "schema_version": self.schema_version,
            "commitment_level": self.commitment_level,
            "scope_description": self.scope_description,
            "excluded_artifacts": list(self.excluded_artifacts),
            "threat_model": self.threat_model,
            "attestations": {
                "reproducible_releases": {
                    "documented": self.reproducible_releases_documented,
                    "url": self.reproducible_releases_url,
                },
                "oidc_publishing": {
                    "status": self.oidc_publishing_status,
                    "notes": self.oidc_publishing_notes,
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


def parse_otel_security_yaml(content: str | None) -> OtelSecurityConfig:
    """Parse and validate .github/otel-security.yaml content."""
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

    schema_version = raw.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != SUPPORTED_SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {SUPPORTED_SCHEMA_VERSION} (got {schema_version!r})"
        )
        parsed_version = None
    else:
        parsed_version = schema_version

    commitment_level = raw.get("commitment_level")
    if not isinstance(commitment_level, str) or commitment_level not in LEVELS:
        errors.append(
            f"commitment_level must be one of {', '.join(LEVELS)} (got {commitment_level!r})"
        )
        parsed_level = "undeclared"
    else:
        parsed_level = commitment_level

    scope = raw.get("scope")
    scope_description: str | None = None
    excluded_artifacts: list[str] = []
    if scope is not None:
        if not isinstance(scope, dict):
            errors.append("scope must be a YAML mapping")
        else:
            desc = scope.get("description")
            if desc is not None:
                if isinstance(desc, str) and desc.strip():
                    scope_description = desc.strip()
                else:
                    errors.append("scope.description must be a non-empty string")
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

    threat_model = raw.get("threat_model")
    parsed_threat_model: str | None = None
    if threat_model is not None:
        if isinstance(threat_model, str) and threat_model.strip():
            parsed_threat_model = threat_model.strip()
        else:
            errors.append("threat_model must be a non-empty string")

    attestations = raw.get("attestations")
    reproducible_doc = False
    reproducible_url: str | None = None
    oidc_status: str | None = None
    oidc_notes: str | None = None
    two_person_enabled = False
    two_person_evidence: str | None = None

    if attestations is not None:
        if not isinstance(attestations, dict):
            errors.append("attestations must be a YAML mapping")
        else:
            repro = attestations.get("reproducible_releases")
            if repro is not None:
                if not isinstance(repro, dict):
                    errors.append("attestations.reproducible_releases must be a mapping")
                else:
                    documented = repro.get("documented")
                    if isinstance(documented, bool):
                        reproducible_doc = documented
                    else:
                        errors.append(
                            "attestations.reproducible_releases.documented must be a boolean"
                        )
                    url = repro.get("url")
                    if isinstance(url, str) and url.strip():
                        reproducible_url = url.strip()
                    elif url is not None and not isinstance(url, str):
                        errors.append(
                            "attestations.reproducible_releases.url must be a string"
                        )

            oidc = attestations.get("oidc_publishing")
            if oidc is not None:
                if not isinstance(oidc, dict):
                    errors.append("attestations.oidc_publishing must be a mapping")
                else:
                    status = oidc.get("status")
                    if isinstance(status, str) and status in VALID_OIDC_STATUSES:
                        oidc_status = status
                    else:
                        errors.append(
                            "attestations.oidc_publishing.status must be one of "
                            + ", ".join(VALID_OIDC_STATUSES)
                        )
                    notes = oidc.get("notes")
                    if isinstance(notes, str) and notes.strip():
                        oidc_notes = notes.strip()
                    elif notes is not None and not isinstance(notes, str):
                        errors.append(
                            "attestations.oidc_publishing.notes must be a string"
                        )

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
                    evidence = two_person.get("evidence")
                    if isinstance(evidence, str) and evidence.strip():
                        two_person_evidence = evidence.strip()
                    elif evidence is not None and not isinstance(evidence, str):
                        errors.append(
                            "attestations.two_person_release_approval.evidence must be a string"
                        )

    allowed_keys = {
        "schema_version",
        "commitment_level",
        "scope",
        "threat_model",
        "attestations",
    }
    unknown = sorted(set(raw.keys()) - allowed_keys)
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
        reproducible_releases_documented=reproducible_doc,
        reproducible_releases_url=reproducible_url,
        oidc_publishing_status=oidc_status,
        oidc_publishing_notes=oidc_notes,
        two_person_release_approval=two_person_enabled,
        two_person_release_evidence=two_person_evidence,
        errors=errors,
    )


def parse_security_insights_yaml(
    content: str | None,
    *,
    path: str | None = None,
) -> SecurityInsightsSummary:
    """Parse key posture metadata from OpenSSF security-insights.yml (v1 or v2)."""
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
    schema_version_raw = header.get("schema-version")
    schema_version = (
        str(schema_version_raw).strip() if schema_version_raw is not None else None
    )
    major_version: int | None = None
    if schema_version:
        first_part = schema_version.split(".", 1)[0]
        if first_part.isdigit():
            major_version = int(first_part)

    last_reviewed = (
        str(header["last-reviewed"]).strip()
        if header.get("last-reviewed") is not None
        else None
    )
    last_updated = (
        str(header["last-updated"]).strip()
        if header.get("last-updated") is not None
        else None
    )

    distribution_points_count = 0
    security_policy: str | None = None
    automated_pipeline: bool | None = None

    if major_version == 1:
        dist = raw.get("distribution-points")
        if isinstance(dist, list):
            distribution_points_count = len(dist)
    else:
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
    """Render the minimal onboarding .github/otel-security.yaml file."""
    if commitment_level not in LEVELS:
        raise ValueError(f"unsupported commitment_level: {commitment_level}")
    return (
        "# OpenTelemetry security commitment metadata.\n"
        "# See https://github.com/open-telemetry/sig-security/blob/main/docs/security-commitments-level.md\n"
        f"schema_version: {SUPPORTED_SCHEMA_VERSION}\n"
        f"commitment_level: {commitment_level}\n"
    )


def update_commitment_level_yaml(content: str, new_level: str) -> str:
    """Surgically update commitment_level while preserving comments and formatting."""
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
            # Preserve inline comment if present.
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
