from dataclasses import dataclass

from glue_doctor.checks.base import CheckSpec
from glue_doctor.models import (
    CatalogScope,
    CollectIssue,
    Finding,
    JobSnapshot,
    OptimizerSnapshot,
    Severity,
    TableFiles,
)

_DENIED = frozenset({"AccessDenied", "AccessDeniedException", "AllAccessDisabled"})
_CATALOG_OPERATIONS = frozenset(
    {"GetDatabases", "GetTables", "BatchGetTableOptimizer", "ListTableOptimizerRuns"}
)
_S3_HINT = (
    "Grant s3:GetLifecycleConfiguration on the event-log bucket, or set "
    "[checks.spark-ui-no-lifecycle] enabled = false; the audit of this resource is incomplete"
)
_CATALOG_HINT = (
    "Grant glue:GetDatabases, glue:GetTables, glue:BatchGetTableOptimizer and "
    "glue:ListTableOptimizerRuns (with Lake Formation, also the DESCRIBE permission on the "
    "database or table), or set [checks.iceberg-optimizer-suspended] enabled = false; "
    "the audit of this resource is incomplete"
)
_OBJECT_HINT = (
    "Grant s3:GetObject on the table's metadata files (and kms:Decrypt for SSE-KMS buckets), "
    "or set [checks.iceberg-small-files] enabled = false; the audit of this resource is incomplete"
)
_METADATA_HINT = (
    "The table's metadata file could not be read or understood, so the table was not assessed "
    "by iceberg-small-files; the audit of this resource is incomplete"
)
_SCAN_HINT = (
    "An unexpected error stopped the catalog scan; retry, and report it at "
    "https://github.com/vinpereira/glue-doctor/issues if it persists. The audit of this "
    "resource is incomplete"
)
_GENERIC_HINT = (
    "Grant the missing read permission or retry; the audit of this resource is incomplete"
)


@dataclass(frozen=True)
class NoParams:
    """Checks without tunable parameters use this empty dataclass."""


def _hint(issue: CollectIssue) -> str:
    if issue.operation == "CatalogScan":
        return _SCAN_HINT
    if issue.operation == "ReadTableMetadata":
        return _METADATA_HINT
    if issue.code in _DENIED:
        if issue.operation == "GetObject":
            return _OBJECT_HINT
        if issue.operation == "GetBucketLifecycleConfiguration":
            return _S3_HINT
        if issue.operation in _CATALOG_OPERATIONS:
            return _CATALOG_HINT
    return _GENERIC_HINT


def _identify(
    subject: JobSnapshot | OptimizerSnapshot | TableFiles | CatalogScope,
) -> tuple[str, str]:
    if isinstance(subject, JobSnapshot):
        return "job", subject.name
    if isinstance(subject, OptimizerSnapshot | TableFiles):
        return "table", subject.resource
    return "catalog", subject.resource


def check_collect_error(
    subject: JobSnapshot | OptimizerSnapshot | TableFiles | CatalogScope, params: NoParams
) -> list[Finding]:
    resource_type, resource = _identify(subject)
    findings = []
    for issue in subject.collect_issues:
        evidence = {"operation": issue.operation, "error_code": issue.code}
        if issue.target is not None:
            evidence["target"] = issue.target
        findings.append(
            Finding(
                check_id="collect-error",
                severity=Severity.WARNING,
                resource_type=resource_type,
                resource=resource,
                message=(
                    f"Could not read data for this resource ({issue.operation}: {issue.code}); "
                    "checks that need it were skipped"
                ),
                remediation=_hint(issue),
                evidence=evidence,
            )
        )
    return findings


COLLECT_ERROR = CheckSpec(
    id="collect-error",
    description="A resource's data could not be read (audit incomplete)",
    default_severity=Severity.WARNING,
    params_cls=NoParams,
    run=check_collect_error,
    subject="any",
)
