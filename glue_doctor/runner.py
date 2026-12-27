import fnmatch
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

from glue_doctor.checks import REGISTRY
from glue_doctor.config import Config, Suppression
from glue_doctor.models import AlertScope, CatalogSnapshot, Finding, JobSnapshot, Severity


@dataclass(frozen=True)
class SuppressedFinding:
    finding: Finding
    reason: str


@dataclass(frozen=True)
class AuditResult:
    findings: tuple[Finding, ...]
    suppressed: tuple[SuppressedFinding, ...]
    jobs_audited: int
    warnings: tuple[str, ...]
    tables_audited: int = 0


def _matching(finding: Finding, suppressions: Sequence[Suppression]) -> list[Suppression]:
    return [
        s
        for s in suppressions
        if s.check == finding.check_id
        and fnmatch.fnmatchcase(finding.resource, s.resource)
        and (s.resource_type is None or s.resource_type == finding.resource_type)
    ]


def _identity(finding: Finding) -> tuple:
    """Two findings with the same identity say exactly the same thing to the reader."""
    evidence = json.dumps(finding.evidence, sort_keys=True, default=str)
    return (
        finding.check_id,
        finding.severity,
        finding.resource_type,
        finding.resource,
        finding.message,
        evidence,
    )


def _subjects(spec, snapshots, catalog, alerts):
    optimizers = list(catalog.optimizers) if catalog else []
    tables = list(catalog.tables) if catalog else []
    scopes = list(catalog.scopes) if catalog else []
    if spec.subject == "job":
        return list(snapshots)
    if spec.subject == "optimizer":
        return optimizers
    if spec.subject == "table":
        return tables
    if alerts:
        scopes.append(alerts)
    return [*snapshots, *optimizers, *tables, *scopes]  # "any": collect-error


def run_checks(
    snapshots: Sequence[JobSnapshot],
    config: Config,
    today: date,
    catalog: CatalogSnapshot | None = None,
    alerts: AlertScope | None = None,
) -> AuditResult:
    findings: list[Finding] = []
    suppressed: list[SuppressedFinding] = []
    expired_hits: set[Suppression] = set()
    seen: set[tuple] = set()

    for check_id, spec in REGISTRY.items():
        settings = config.checks[check_id]
        if not settings.enabled:
            continue
        for subject in _subjects(spec, snapshots, catalog, alerts):
            for finding in spec.run(subject, settings.params):
                if settings.severity is not None:
                    finding = replace(finding, severity=settings.severity)
                if _identity(finding) in seen:
                    continue
                seen.add(_identity(finding))
                matches = _matching(finding, config.suppressions)
                active = [s for s in matches if s.until is None or today <= s.until]
                if active:
                    suppressed.append(SuppressedFinding(finding, active[0].reason))
                else:
                    findings.append(finding)
                    expired_hits.update(matches)

    findings.sort(key=lambda f: (-f.severity.rank, f.resource, f.check_id))
    warnings = sorted(
        f"suppression for '{s.check}' on '{s.resource}'"
        f"{f' ({s.resource_type})' if s.resource_type else ''} "
        f"expired on {s.until.isoformat()}; its findings are reported again"
        for s in expired_hits
    )
    return AuditResult(
        findings=tuple(findings),
        suppressed=tuple(suppressed),
        jobs_audited=len(snapshots),
        warnings=tuple(warnings),
        tables_audited=catalog.tables_audited if catalog else 0,
    )


def exit_code_for(findings: Sequence[Finding], fail_on: str) -> int:
    if fail_on == "never":
        return 0
    threshold = Severity(fail_on).rank
    return 1 if any(f.severity.rank >= threshold for f in findings) else 0
