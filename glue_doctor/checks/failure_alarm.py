from dataclasses import dataclass

from glue_doctor.checks.base import CheckSpec
from glue_doctor.checks.collect_error import NoParams
from glue_doctor.models import ALERT_STATES, Finding, JobAlerts, JobSnapshot, NotCounted, Severity
from glue_doctor.versions import format_version

_SOURCES = {
    "cloudwatch": "CloudWatch",
    "eventbridge": "EventBridge",
    "step-functions": "Step Functions",
}
_NOT_COUNTED = {
    "disabled": "is disabled",
    "no-targets": "has no targets",
    "no-actions": "has no alarm action",
    "actions-disabled": "has its actions disabled",
}
_RULE_HINT = 'an EventBridge rule for "Glue Job State Change" events with state FAILED and TIMEOUT'
_MISSING_HINT = (
    f"create {_RULE_HINT}, or a CloudWatch alarm on glue.error.ALL with "
    "--enable-observability-metrics set to true"
)
_NO_DATA_HINTS = {
    "not-spark": f"Only Spark jobs publish glue.error.ALL: replace the alarm with {_RULE_HINT}",
    "glue-version": (
        "Upgrade to Glue 4.0 or later and set --enable-observability-metrics to true, "
        f"or replace the alarm with {_RULE_HINT}"
    ),
    "dimensions": (
        "Set the alarm's dimensions to JobName, JobRunId=ALL, Type=count and "
        "ObservabilityGroup=error, with nothing else, and make sure the job sets "
        "--enable-observability-metrics to true"
    ),
    "metrics-off": "Set --enable-observability-metrics to true in the job's default arguments",
}


@dataclass(frozen=True)
class MissingFailureAlarmParams:
    step_functions: bool = True  # false: no Step Functions call, and no coverage from it


def _and_more(names: tuple) -> str:
    return f" (and {len(names) - 1} more)" if len(names) > 1 else ""


def check_missing_failure_alarm(
    job: JobSnapshot, params: MissingFailureAlarmParams
) -> list[Finding]:
    """Jobs with a silent alarm belong to failure-alarm-no-data, whatever that check reports."""
    alerts = job.alerts
    if alerts is None or alerts.silent_alarms or "FAILED" in alerts.undetermined:
        return []
    known = alerts.covered | alerts.undetermined
    uncovered = [state for state in ALERT_STATES if state not in known]
    if not uncovered:
        return []
    sources = "alarm or EventBridge rule"
    if params.step_functions:
        sources = "alarm, EventBridge rule or alerted state machine"
    message = f"No failure alert found: no {sources} covers {' or '.join(uncovered)}"
    remediation = _MISSING_HINT[0].upper() + _MISSING_HINT[1:]
    if alerts.not_counted:
        message += f"; {_describe(alerts.not_counted[0])}{_and_more(alerts.not_counted)}"
        remediation = f"Fix the alert named above, or {_MISSING_HINT}"
    return [
        Finding(
            check_id="missing-failure-alarm",
            severity=Severity.WARNING if "FAILED" in uncovered else Severity.INFO,
            resource_type="job",
            resource=job.name,
            message=message,
            remediation=remediation,
            evidence={
                "uncovered_states": uncovered,
                "not_counted": [
                    {"kind": alert.kind, "name": alert.name, "reason": alert.reason}
                    for alert in alerts.not_counted
                ],
            },
        )
    ]


def _describe(alert: NotCounted) -> str:
    return f"{alert.kind} {alert.name} {_NOT_COUNTED[alert.reason]}"


def check_failure_alarm_no_data(job: JobSnapshot, params: NoParams) -> list[Finding]:
    alerts = job.alerts
    if alerts is None or not alerts.silent_alarms:
        return []
    names = alerts.silent_alarms
    return [
        Finding(
            check_id="failure-alarm-no-data",
            severity=Severity.INFO if "FAILED" in alerts.covered else Severity.WARNING,
            resource_type="job",
            resource=job.name,
            message=(
                f"The failure alarm {names[0]}{_and_more(names)} never receives data "
                f"({_why_silent(job, alerts.silent_reason)}), {_other_coverage(alerts)}"
            ),
            remediation=_NO_DATA_HINTS[alerts.silent_reason],
            evidence={
                "alarms": list(names),
                "reason": alerts.silent_reason,
                "covered_by": list(alerts.covered_by),
                "coverage_known": not alerts.undetermined,
            },
        )
    ]


def _why_silent(job: JobSnapshot, reason: str) -> str:
    if reason == "glue-version":
        return f"Glue {format_version(job.glue_version)} does not publish observability metrics"
    return {
        "not-spark": "the job is not a Spark job",
        "dimensions": "its dimensions match no published metric",
        "metrics-off": "observability metrics are off",
    }[reason]


def _other_coverage(alerts: JobAlerts) -> str:
    """What the job's other alerts do, as the end of the message."""
    sources = " and ".join(_SOURCES[source] for source in alerts.covered_by)
    verb = "cover" if len(alerts.covered_by) > 1 else "covers"
    if "FAILED" in alerts.covered:
        gap = "" if "TIMEOUT" in alerts.covered | alerts.undetermined else ", except TIMEOUT"
        return f"but {sources} {verb} its failures{gap}"
    if alerts.undetermined:
        return "and other alert sources could not be fully read"
    if alerts.covered:
        return f"and {sources} {verb} only TIMEOUT"
    return "and no other failure alert was found"


MISSING_FAILURE_ALARM = CheckSpec(
    id="missing-failure-alarm",
    description="No working alert covers the job's failures",
    default_severity=Severity.WARNING,
    params_cls=MissingFailureAlarmParams,
    run=check_missing_failure_alarm,
    needs_alerts=True,
)

FAILURE_ALARM_NO_DATA = CheckSpec(
    id="failure-alarm-no-data",
    description="The job's failure alarm can never receive data",
    default_severity=Severity.WARNING,
    params_cls=NoParams,
    run=check_failure_alarm_no_data,
    needs_alerts=True,
)
