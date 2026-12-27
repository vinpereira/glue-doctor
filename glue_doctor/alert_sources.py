"""Read what may alert on a job failure: EventBridge rules, CloudWatch alarms, Step Functions."""

import json
import re
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from glue_doctor import collector
from glue_doctor.alerts import glue_event, machine_event, resolve, rules_to_read
from glue_doctor.collector import AwsContext, ReadOnlyViolation
from glue_doctor.models import (
    ALERT_STATES,
    Alarm,
    AlarmMetric,
    AlertScope,
    AlertSources,
    CollectIssue,
    EventRule,
    JobSnapshot,
    StateMachine,
)

# Only the .sync integration waits for the run, so only there a failed run fails the execution.
_SYNC_JOB_RUN = re.compile(r"arn:[^:]+:states:::glue:startJobRun\.sync")


def glue_jobs_of(definition: str) -> frozenset[str]:
    """The Glue jobs a state machine runs and waits for, when their names are literal.

    Raises ValueError when the definition is not a JSON object.
    """
    parsed = json.loads(definition)
    if not isinstance(parsed, dict):
        raise ValueError("the definition is not a JSON object")
    return frozenset(_job_names(parsed))


def _job_names(machine: dict[str, Any]) -> Iterator[str]:
    for state in (machine.get("States") or {}).values():
        if _SYNC_JOB_RUN.fullmatch(str(state.get("Resource", ""))):
            for field in ("Parameters", "Arguments"):
                arguments = state.get(field)
                name = arguments.get("JobName") if isinstance(arguments, dict) else None
                if isinstance(name, str) and not name.startswith("{%"):
                    yield name
        nested = [*state.get("Branches", []), state.get("ItemProcessor"), state.get("Iterator")]
        for inner in nested:
            if inner:
                yield from _job_names(inner)


def attach_alerts(
    aws: AwsContext, snapshots: list[JobSnapshot], step_functions: bool = True
) -> tuple[list[JobSnapshot], AlertScope | None]:
    """Fill `alerts` on every job; the scope holds what could not be read, or None.

    An unexpected error becomes an issue, so the job results already collected are kept.
    A read-only guard violation is never swallowed.
    """
    if not snapshots:
        return [], None
    try:
        return _Reader(aws, snapshots).run(step_functions)
    except ReadOnlyViolation:
        raise
    except Exception as exc:
        return snapshots, AlertScope((CollectIssue("AlertScan", type(exc).__name__),))


class _Reader:
    """One pass over the alert sources; keeps what was read and what failed."""

    def __init__(self, aws: AwsContext, snapshots: list[JobSnapshot]) -> None:
        self.aws = aws
        self.snapshots = snapshots
        self.sources = AlertSources(aws.region, aws.account_id)
        self.issues: list[CollectIssue] = []
        self.targets_read: set[str] = set()

    def run(self, step_functions: bool) -> tuple[list[JobSnapshot], AlertScope | None]:
        # Read first, then replace: a failed read updates `self.sources` itself.
        rules = tuple(self._list("ListRules", self._rules))
        alarms = tuple(self._list("DescribeAlarms", self._alarms))
        self.sources = replace(self.sources, rules=rules, alarms=alarms)
        self._read_targets(
            glue_event(job.name, state, self.aws.region, self.aws.account_id)
            for job in self.snapshots
            for state in ALERT_STATES
        )
        resolved = self._resolve()
        # Step Functions is the most expensive source, so it is read only when it can matter.
        if step_functions and any(s.alerts.covered != set(ALERT_STATES) for s in resolved):
            machines = tuple(self._machines())
            self.sources = replace(self.sources, machines=machines)
            self._read_targets(
                machine_event(machine.arn, self.aws.region, self.aws.account_id)
                for machine in self.sources.machines
            )
            resolved = self._resolve()
        unresolved = [issue for s in resolved for issue in s.alerts.unresolved]
        issues = tuple(dict.fromkeys([*self.issues, *unresolved]))
        return resolved, AlertScope(issues) if issues else None

    def _resolve(self) -> list[JobSnapshot]:
        return [replace(s, alerts=resolve(s, self.sources)) for s in self.snapshots]

    def _incomplete(self, issue: CollectIssue) -> None:
        self.issues.append(issue)
        self.sources = replace(self.sources, complete=False)

    def _list(self, operation: str, read: Callable[[], Iterable[Any]]) -> list[Any]:
        """A whole listing; a partial one is dropped, as the sources are incomplete anyway."""
        try:
            return list(read())
        except (BotoCoreError, ClientError) as exc:
            self._incomplete(collector._issue(operation, exc))
            return []

    def _rules(self) -> Iterator[EventRule]:
        for page in self.aws.events.get_paginator("list_rules").paginate():
            for raw in page["Rules"]:
                if raw.get("EventPattern"):  # a scheduled rule has none
                    yield EventRule(
                        name=raw["Name"],
                        enabled=raw.get("State") != "DISABLED",
                        pattern=json.loads(raw["EventPattern"]),
                        managed=bool(raw.get("ManagedBy")),
                    )

    def _alarms(self) -> Iterator[Alarm]:
        paginator = self.aws.cloudwatch.get_paginator("describe_alarms")
        # Without AlarmTypes the API returns metric alarms only.
        for page in paginator.paginate(AlarmTypes=["MetricAlarm", "CompositeAlarm"]):
            for raw in (*page.get("MetricAlarms", []), *page.get("CompositeAlarms", [])):
                yield _to_alarm(raw)

    def _read_targets(self, events: Iterable[dict[str, Any]]) -> None:
        """Count the targets of the rules that may match one of the events, each rule once."""
        names = [
            name
            for name in rules_to_read(self.sources.rules, events)
            if name not in self.targets_read
        ]
        self.targets_read.update(names)
        with ThreadPoolExecutor(max_workers=collector.MAX_WORKERS) as pool:
            counts = dict(zip(names, pool.map(self._count_targets, names), strict=True))
        for count in counts.values():
            if isinstance(count, CollectIssue):
                self.issues.append(count)
        rules = tuple(
            replace(rule, target_count=counts[rule.name])
            if isinstance(counts.get(rule.name), int)
            else rule
            for rule in self.sources.rules
        )
        self.sources = replace(self.sources, rules=rules)

    def _count_targets(self, rule: str) -> int | CollectIssue:
        paginator = self.aws.events.get_paginator("list_targets_by_rule")
        try:
            return sum(len(page.get("Targets", [])) for page in paginator.paginate(Rule=rule))
        except (BotoCoreError, ClientError) as exc:
            return collector._issue("ListTargetsByRule", exc)

    def _machines(self) -> list[StateMachine]:
        """The state machines that run at least one of the audited jobs."""
        arns = self._list("ListStateMachines", self._machine_arns)
        with ThreadPoolExecutor(max_workers=collector.MAX_WORKERS) as pool:
            results = list(pool.map(self._machine, arns))
        audited = {snapshot.name for snapshot in self.snapshots}
        machines = []
        for result in results:
            if isinstance(result, CollectIssue):
                self._incomplete(result)
            elif result is not None and result.glue_jobs & audited:
                machines.append(result)
        return machines

    def _machine_arns(self) -> Iterator[str]:
        for page in self.aws.stepfunctions.get_paginator("list_state_machines").paginate():
            for raw in page["stateMachines"]:
                yield raw["stateMachineArn"]

    def _machine(self, arn: str) -> StateMachine | CollectIssue | None:
        """Reduce a definition to its Glue jobs at once: it may hold secrets."""
        operation = "DescribeStateMachine"
        try:
            response = self.aws.stepfunctions.describe_state_machine(stateMachineArn=arn)
        except (BotoCoreError, ClientError) as exc:
            issue = collector._issue(operation, exc)
            # Deleted after the listing: it alerts nobody.
            return None if issue.code == "StateMachineDoesNotExist" else issue
        try:
            return StateMachine(arn, glue_jobs_of(response["definition"]))
        except ValueError:
            return CollectIssue(operation, "InvalidDefinition")


def _to_alarm(raw: dict[str, Any]) -> Alarm:
    queries = raw.get("Metrics") or []
    metrics = [query["MetricStat"]["Metric"] for query in queries if query.get("MetricStat")]
    if raw.get("MetricName"):
        metrics.append(raw)
    expressions = [query.get("Expression") or "" for query in queries]
    return Alarm(
        name=raw["AlarmName"],
        arn=raw["AlarmArn"],
        actions_enabled=bool(raw.get("ActionsEnabled")),
        has_actions=bool(raw.get("AlarmActions")),
        metrics=tuple(_to_metric(metric) for metric in metrics),
        # Any other expression is metric math over the metrics above.
        queries=tuple(e for e in expressions if e.lstrip().upper().startswith("SELECT")),
        rule=raw.get("AlarmRule"),
    )


def _to_metric(raw: dict[str, Any]) -> AlarmMetric:
    return AlarmMetric(
        namespace=raw.get("Namespace", ""),
        name=raw.get("MetricName", ""),
        dimensions={d["Name"]: d["Value"] for d in raw.get("Dimensions", [])},
    )
