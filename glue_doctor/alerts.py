"""Decide which failure alerts cover a job. Pure functions over the alert sources."""

import re
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any

from glue_doctor.models import (
    ALERT_STATES,
    SPARK_COMMANDS,
    Alarm,
    AlarmMetric,
    AlertSources,
    CollectIssue,
    EventRule,
    JobAlerts,
    JobSnapshot,
    NotCounted,
)


class Match(StrEnum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


# An event field that is always present but whose value cannot be known in advance.
UNPREDICTABLE: Any = object()
_ABSENT: Any = object()

# Step Functions creates these rules to track nested executions; they alert nobody.
_STEP_FUNCTIONS_RULE_PREFIX = "StepFunctionsGetEventsFor"

# From the furthest to the nearest to working: the last one takes a single fix.
_SILENT_REASONS = ("not-spark", "glue-version", "dimensions", "metrics-off")
_OBSERVABILITY_SINCE = (4, 0)

_ALARM_REFERENCE = re.compile(
    r"""(?P<negated>\bNOT\s+)?\bALARM\s*\(\s*(?:"(?P<quoted>[^"]*)"|(?P<bare>[^"\s)]+))\s*\)"""
)


# --- EventBridge patterns -------------------------------------------------


def match_pattern(pattern: Mapping[str, Any], event: Mapping[str, Any]) -> Match:
    """Evaluate an EventBridge pattern; UNKNOWN when the outcome cannot be predicted."""
    results = []
    for key, expected in pattern.items():
        if key == "$or":
            results.append(_any(match_pattern(option, event) for option in expected))
        else:
            results.append(_match_field(expected, event.get(key, _ABSENT)))
    return _all(results)


def _all(results: Iterable[Match]) -> Match:
    found = set(results)
    if Match.NO in found:
        return Match.NO
    return Match.UNKNOWN if Match.UNKNOWN in found else Match.YES


def _any(results: Iterable[Match]) -> Match:
    found = set(results)
    if Match.YES in found:
        return Match.YES
    return Match.UNKNOWN if Match.UNKNOWN in found else Match.NO


def _match_field(expected: Any, value: Any) -> Match:
    if isinstance(expected, Mapping):
        if value is UNPREDICTABLE:
            return Match.UNKNOWN
        return match_pattern(expected, value if isinstance(value, Mapping) else {})
    if not isinstance(expected, list) or isinstance(value, Mapping):
        return Match.UNKNOWN
    if value == []:
        value = _ABSENT
    return _any(_match_value(matcher, value) for matcher in expected)


def _match_value(matcher: Any, value: Any) -> Match:
    if isinstance(matcher, Mapping) and set(matcher) == {"exists"}:
        return Match.YES if matcher["exists"] == (value is not _ABSENT) else Match.NO
    if value is _ABSENT:
        return Match.NO
    if value is UNPREDICTABLE:
        return Match.UNKNOWN
    result = _apply(matcher, value) if isinstance(matcher, Mapping) else matcher == value
    if result is None:
        return Match.UNKNOWN
    return Match.YES if result else Match.NO


def _apply(matcher: Mapping[str, Any], value: str) -> bool | None:
    """Apply a one-operator matcher; None when the operator is not supported."""
    if len(matcher) != 1:
        return None
    [(operator, operand)] = matcher.items()
    if operator == "anything-but":
        return _anything_but(operand, value)
    if operator in ("prefix", "suffix") and isinstance(operand, Mapping):
        if set(operand) != {"equals-ignore-case"}:
            return None
        operand, value = operand["equals-ignore-case"], value.lower()
        operand = operand.lower() if isinstance(operand, str) else operand
    if not isinstance(operand, str):
        return None
    match operator:
        case "prefix":
            return value.startswith(operand)
        case "suffix":
            return value.endswith(operand)
        case "equals-ignore-case":
            return value.lower() == operand.lower()
        case "wildcard":
            return _wildcard(operand).fullmatch(value) is not None
    return None


def _anything_but(operand: Any, value: str) -> bool | None:
    if isinstance(operand, Mapping):
        if len(operand) != 1:
            return None
        [(operator, options)] = operand.items()
        excluded = [
            _apply({operator: option}, value)
            for option in (options if isinstance(options, list) else [options])
        ]
        if True in excluded:
            return False
        return None if None in excluded else True
    options = operand if isinstance(operand, list) else [operand]
    if any(isinstance(option, (Mapping, list)) for option in options):
        return None
    return value not in options


def _wildcard(text: str) -> re.Pattern[str]:
    r"""Only `*` is special; `\*` and `\\` are literal characters."""
    parts = []
    for token in re.findall(r"\\[*\\]|.", text, re.DOTALL):
        parts.append(".*" if token == "*" else re.escape(token[-1]))
    return re.compile("".join(parts), re.DOTALL)


# --- synthetic events -----------------------------------------------------


def glue_event(job_name: str, state: str, region: str, account_id: str | None) -> dict[str, Any]:
    """The event Glue sends when a run of the job ends in `state`."""
    return _event("aws.glue", "Glue Job State Change", region, account_id) | {
        "resources": [],
        "detail": {
            "jobName": job_name,
            # The documentation shows ERROR for failed runs and does not say for timeouts.
            "severity": "ERROR" if state == "FAILED" else UNPREDICTABLE,
            "state": state,
            "jobRunId": UNPREDICTABLE,
            "message": UNPREDICTABLE,
        },
    }


def machine_event(arn: str, region: str, account_id: str | None) -> dict[str, Any]:
    """The event Step Functions sends when an execution of the state machine fails."""
    unpredictable = (
        "executionArn",
        "name",
        "startDate",
        "stopDate",
        "input",
        "inputDetails",
        "output",
        "outputDetails",
        "error",
        "cause",
        "stateMachineVersionArn",
        "stateMachineAliasArn",
        "redriveCount",
        "redriveDate",
        "redriveStatus",
        "redriveStatusReason",
    )
    return _event("aws.states", "Step Functions Execution Status Change", region, account_id) | {
        "resources": UNPREDICTABLE,
        "detail": dict.fromkeys(unpredictable, UNPREDICTABLE)
        | {"stateMachineArn": arn, "status": "FAILED"},
    }


def _event(source: str, detail_type: str, region: str, account_id: str | None) -> dict[str, Any]:
    return {
        "version": "0",
        "id": UNPREDICTABLE,
        "detail-type": detail_type,
        "source": source,
        "account": account_id or UNPREDICTABLE,
        "time": UNPREDICTABLE,
        "region": region,
    }


# --- alarms and rules -----------------------------------------------------


def live_alarms(alarms: Iterable[Alarm]) -> frozenset[str]:
    """Names of the alarms that notify, directly or through a composite alarm that does."""
    alarms = list(alarms)
    by_reference = {alarm.name: alarm for alarm in alarms} | {alarm.arn: alarm for alarm in alarms}
    live: set[str] = set()
    pending = [alarm for alarm in alarms if _blocked_alarm(alarm) is None]
    while pending:
        alarm = pending.pop()
        if alarm.name in live:
            continue
        live.add(alarm.name)
        for reference in _ALARM_REFERENCE.finditer(alarm.rule or ""):
            child = by_reference.get(reference["quoted"] or reference["bare"])
            if child is not None and not reference["negated"]:
                pending.append(child)
    return frozenset(live)


def _blocked_alarm(alarm: Alarm) -> str | None:
    if not alarm.has_actions:
        return "no-actions"
    return None if alarm.actions_enabled else "actions-disabled"


def _blocked_rule(rule: EventRule) -> str | None:
    if not rule.enabled:
        return "disabled"
    return "no-targets" if rule.target_count == 0 else None


def rules_to_read(rules: Iterable[EventRule], events: Iterable[Mapping[str, Any]]) -> list[str]:
    """Names of the enabled rules that match, or may match, at least one of the events."""
    events = list(events)
    return [
        rule.name
        for rule in _alerting_rules(rules)
        if rule.enabled
        and any(match_pattern(rule.pattern, event) is not Match.NO for event in events)
    ]


def _alerting_rules(rules: Iterable[EventRule]) -> list[EventRule]:
    return [rule for rule in rules if not _is_plumbing(rule)]


def _is_plumbing(rule: EventRule) -> bool:
    """Whether an AWS feature created the rule for its own use, so that it alerts nobody.

    Other managed rules do alert: AWS User Notifications works through them.
    """
    if rule.name.startswith(_STEP_FUNCTIONS_RULE_PREFIX):
        return True
    # Event archives skip replayed events; schema discovery listens to the bus, whatever the source.
    return rule.managed and ("replay-name" in rule.pattern or "source" not in rule.pattern)


# --- coverage of one job --------------------------------------------------


def resolve(job: JobSnapshot, sources: AlertSources) -> JobAlerts:
    """Work out which failure states of the job reach an alert."""
    coverage = _Coverage()
    live = live_alarms(sources.alarms)
    rules = _alerting_rules(sources.rules)
    machines = [machine.arn for machine in sources.machines if job.name in machine.glue_jobs]

    silent = _job_alarms(job, sources.alarms, live, coverage)
    for state in ALERT_STATES:
        event = glue_event(job.name, state, sources.region, sources.account_id)
        for rule in rules:
            matched = match_pattern(rule.pattern, event)
            blocked = _blocked_rule(rule)
            if blocked is None:
                coverage.add_rule(rule, matched, "eventbridge", {state})
            elif matched is Match.YES:
                coverage.skip(NotCounted("rule", rule.name, blocked))
    for arn in machines:
        if any(a.name in live and _watches_machine(a, arn) for a in sources.alarms):
            coverage.cover("step-functions", ALERT_STATES)
        event = machine_event(arn, sources.region, sources.account_id)
        for rule in rules:
            if _blocked_rule(rule) is None:
                matched = match_pattern(rule.pattern, event)
                coverage.add_rule(rule, matched, "step-functions", ALERT_STATES)

    metrics = ("glue.error", "executionsfailed") if machines else ("glue.error",)
    for alarm in sources.alarms:
        queries = " ".join(alarm.queries).lower()
        if alarm.name in live and any(metric in queries for metric in metrics):
            issue = CollectIssue("ReadAlarm", "UnsupportedAlarm", alarm.name)
            coverage.doubt(ALERT_STATES, issue)
    if not sources.complete:
        coverage.doubt(ALERT_STATES)
    return coverage.result(silent)


class _Coverage:
    """Collects the coverage of one job. Sources and skipped alerts keep their first position."""

    def __init__(self) -> None:
        self.covered: set[str] = set()
        self.unknown: set[str] = set()
        self.sources: dict[str, None] = {}
        self.not_counted: dict[NotCounted, None] = {}
        self.issues: dict[CollectIssue, None] = {}

    def cover(self, source: str, states: Iterable[str]) -> None:
        self.covered.update(states)
        self.sources[source] = None

    def skip(self, alert: NotCounted) -> None:
        self.not_counted[alert] = None

    def doubt(self, states: Iterable[str], issue: CollectIssue | None = None) -> None:
        self.unknown.update(states)
        if issue is not None:
            self.issues[issue] = None

    def add_rule(self, rule: EventRule, matched: Match, source: str, states: Iterable[str]) -> None:
        if matched is Match.UNKNOWN:
            self.doubt(states, CollectIssue("ReadEventPattern", "UnsupportedPattern", rule.name))
        elif matched is Match.YES and rule.target_count is None:
            self.doubt(states)  # the failed read of the targets is reported on its own
        elif matched is Match.YES:
            self.cover(source, states)

    def result(self, silent: list[tuple[str, str]]) -> JobAlerts:
        return JobAlerts(
            covered=frozenset(self.covered),
            covered_by=tuple(self.sources),
            undetermined=frozenset(self.unknown - self.covered),
            silent_alarms=tuple(name for name, _ in silent),
            silent_reason=silent[0][1] if silent else None,
            not_counted=tuple(self.not_counted),
            # An alert on FAILED is enough: doubts about TIMEOUT alone are not worth a report.
            unresolved=() if "FAILED" in self.covered else tuple(self.issues),
        )


def _job_alarms(
    job: JobSnapshot, alarms: Iterable[Alarm], live: frozenset[str], coverage: _Coverage
) -> list[tuple[str, str]]:
    """Add the job's failure alarms to the coverage and return the silent ones with the reason."""
    silent = []
    working = False
    for alarm in alarms:
        metrics = [m for m in alarm.metrics if _watches_job(m, job.name)]
        if not metrics:
            continue
        if alarm.name not in live:
            reason = _blocked_alarm(alarm)
            if reason is not None:
                coverage.skip(NotCounted("alarm", alarm.name, reason))
            continue
        reasons = [_silent_reason(job, metric) for metric in metrics]
        if None in reasons:
            working = True
        else:
            silent.append((alarm.name, max(reasons, key=_SILENT_REASONS.index)))
    if working:
        coverage.cover("cloudwatch", ALERT_STATES)
        return []
    return sorted(silent, key=lambda item: -_SILENT_REASONS.index(item[1]))


def _watches_job(metric: AlarmMetric, job_name: str) -> bool:
    return (
        metric.namespace == "Glue"
        and metric.name == "glue.error.ALL"
        and metric.dimensions.get("JobName") == job_name
    )


def _watches_machine(alarm: Alarm, arn: str) -> bool:
    return any(
        metric.namespace == "AWS/States"
        and metric.name == "ExecutionsFailed"
        and metric.dimensions == {"StateMachineArn": arn}
        for metric in alarm.metrics
    )


def _silent_reason(job: JobSnapshot, metric: AlarmMetric) -> str | None:
    """Why the metric can never receive data from the job; None when it can."""
    if job.command not in SPARK_COMMANDS:
        return "not-spark"
    if job.glue_version is not None and job.glue_version < _OBSERVABILITY_SINCE:
        return "glue-version"
    published = {
        "JobName": job.name,
        "JobRunId": "ALL",
        "Type": "count",
        "ObservabilityGroup": "error",
    }
    if metric.dimensions != published:
        return "dimensions"
    flag = job.special_args.get("--enable-observability-metrics", "")
    return None if flag.strip().lower() == "true" else "metrics-off"
