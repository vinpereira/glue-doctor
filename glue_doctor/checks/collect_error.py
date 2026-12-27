from dataclasses import dataclass

from glue_doctor.checks.base import CheckSpec
from glue_doctor.models import (
    AlertScope,
    CatalogScope,
    CollectIssue,
    Finding,
    JobSnapshot,
    OptimizerSnapshot,
    Severity,
    TableFiles,
)

Subject = JobSnapshot | OptimizerSnapshot | TableFiles | CatalogScope | AlertScope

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
_ALERTS_OFF = (
    "set enabled = false in both [checks.missing-failure-alarm] and "
    "[checks.failure-alarm-no-data]; the audit of failure alerts is incomplete"
)
_STATES_OFF = (
    "set step_functions = false in [checks.missing-failure-alarm]; "
    "the audit of failure alerts is incomplete"
)
_EVENTS_HINT = f"Grant events:ListRules and events:ListTargetsByRule, or {_ALERTS_OFF}"
_ALARMS_HINT = f"Grant cloudwatch:DescribeAlarms, or {_ALERTS_OFF}"
_STATES_HINT = f"Grant states:ListStateMachines and states:DescribeStateMachine, or {_STATES_OFF}"
_STATES_KMS_HINT = (
    f"Grant kms:Decrypt on the key that encrypts the state machine definition, or {_STATES_OFF}"
)
_ALERT_DENIED_HINTS = {
    "ListRules": _EVENTS_HINT,
    "ListTargetsByRule": _EVENTS_HINT,
    "DescribeAlarms": _ALARMS_HINT,
    "ListStateMachines": _STATES_HINT,
    "DescribeStateMachine": _STATES_HINT,
}
_PATTERN_HINT = (
    "The rule's event pattern uses something glue-doctor cannot evaluate, so jobs it may cover "
    "were not reported as missing an alert; check the rule by hand"
)
_ALARM_QUERY_HINT = (
    "The alarm uses a Metrics Insights query, which glue-doctor cannot evaluate, so jobs it may "
    "cover were not reported as missing an alert; check the alarm by hand"
)
_UNEVALUATED_ALERTS = {
    "ReadEventPattern": "the EventBridge rule",
    "ReadAlarm": "the CloudWatch alarm",
}
_ALERT_SCAN_HINT = (
    "An unexpected error stopped the alert scan; retry, and report it at "
    "https://github.com/vinpereira/glue-doctor/issues if it persists. "
    "No job was assessed for failure alerts"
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
    if issue.operation == "AlertScan":
        return _ALERT_SCAN_HINT
    if issue.operation == "ReadEventPattern":
        return _PATTERN_HINT
    if issue.operation == "ReadAlarm":
        return _ALARM_QUERY_HINT
    if issue.operation == "DescribeStateMachine" and issue.code == "KmsAccessDeniedException":
        return _STATES_KMS_HINT
    if issue.code in _DENIED:
        if issue.operation == "GetObject":
            return _OBJECT_HINT
        if issue.operation == "GetBucketLifecycleConfiguration":
            return _S3_HINT
        if issue.operation in _CATALOG_OPERATIONS:
            return _CATALOG_HINT
        if issue.operation in _ALERT_DENIED_HINTS:
            return _ALERT_DENIED_HINTS[issue.operation]
    return _GENERIC_HINT


def _message(issue: CollectIssue) -> str:
    # The hint is to check this alert by hand, and the table does not print the evidence.
    alert = _UNEVALUATED_ALERTS.get(issue.operation)
    if alert is not None and issue.target is not None:
        return (
            f"Could not evaluate {alert} {issue.target} ({issue.code}); "
            "jobs it may cover were not assessed for failure alerts"
        )
    return (
        f"Could not read data for this resource ({issue.operation}: {issue.code}); "
        "checks that need it were skipped"
    )


def _identify(subject: Subject) -> tuple[str, str]:
    if isinstance(subject, JobSnapshot):
        return "job", subject.name
    if isinstance(subject, OptimizerSnapshot | TableFiles):
        return "table", subject.resource
    if isinstance(subject, AlertScope):
        return "account", subject.resource
    return "catalog", subject.resource


def check_collect_error(subject: Subject, params: NoParams) -> list[Finding]:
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
                message=_message(issue),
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
