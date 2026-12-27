import json

import pytest
from botocore.stub import Stubber

from glue_doctor import alert_sources, collector
from glue_doctor.alert_sources import attach_alerts, glue_jobs_of
from glue_doctor.collector import ReadOnlyViolation
from glue_doctor.models import AlertScope, CollectIssue, JobAlerts
from tests.factories import make_job

REGION = "eu-central-1"
ACCOUNT = "123456789012"
BOTH = frozenset({"FAILED", "TIMEOUT"})
METRICS_ON = {"--enable-observability-metrics": "true"}
SYNC = "arn:aws:states:::glue:startJobRun.sync"
ALARM_REQUEST = {"AlarmTypes": ["MetricAlarm", "CompositeAlarm"]}


class Aws:
    """A context whose clients answer only what the test queued, in order.

    botocore reports a call that was not queued as a BotoCoreError, which the code under test turns
    into an issue. That is why every test asserts the returned scope.
    """

    def __init__(self, context, events, cloudwatch, stepfunctions):
        self.context = context
        self.events = events
        self.cloudwatch = cloudwatch
        self.stepfunctions = stepfunctions

    def rules(self, *rules):
        self.events.add_response("list_rules", {"Rules": list(rules)}, {})

    def targets(self, rule, count=1):
        targets = [{"Id": str(i), "Arn": f"arn:aws:sqs:::{i}"} for i in range(count)]
        # The stub rejects an empty list: the API model gives it a minimum length of 1.
        response = {"Targets": targets} if targets else {}
        self.events.add_response("list_targets_by_rule", response, {"Rule": rule})

    def alarms(self, *metric, composite=()):
        response = {"MetricAlarms": list(metric), "CompositeAlarms": list(composite)}
        self.cloudwatch.add_response("describe_alarms", response, ALARM_REQUEST)

    def machines(self, *names):
        self.stepfunctions.add_response(
            "list_state_machines", {"stateMachines": [listed(name) for name in names]}, {}
        )

    def definition(self, name, definition):
        text = definition if isinstance(definition, str) else json.dumps(definition)
        self.stepfunctions.add_response(
            "describe_state_machine",
            {
                "stateMachineArn": machine_arn(name),
                "name": name,
                "definition": text,
                "roleArn": f"arn:aws:iam::{ACCOUNT}:role/example",
                "type": "STANDARD",
                "creationDate": 0,
            },
            {"stateMachineArn": machine_arn(name)},
        )

    def attach(self, *jobs, **options):
        return attach_alerts(self.context, list(jobs), **options)


@pytest.fixture
def aws(monkeypatch, tmp_path):
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "t")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "t")
    monkeypatch.setattr(collector, "account_id_of", lambda sts: ACCOUNT)
    # Stubber queues responses in call order, so keep collection sequential in tests.
    monkeypatch.setattr(collector, "MAX_WORKERS", 1)
    context = collector.connect(None, REGION)
    with (
        Stubber(context.events) as events,
        Stubber(context.cloudwatch) as cloudwatch,
        Stubber(context.stepfunctions) as stepfunctions,
    ):
        yield Aws(context, events, cloudwatch, stepfunctions)
        for stubber in (events, cloudwatch, stepfunctions):
            stubber.assert_no_pending_responses()


def rule(name="example-rule", state="ENABLED", **detail):
    pattern = {"source": ["aws.glue"], "detail": {"state": ["FAILED", "TIMEOUT"]} | detail}
    return {"Name": name, "State": state, "EventPattern": json.dumps(pattern)}


def machine_rule(name, machine):
    detail = {"status": ["FAILED"], "stateMachineArn": [machine_arn(machine)]}
    pattern = {"source": ["aws.states"], "detail": detail}
    return {"Name": name, "State": "ENABLED", "EventPattern": json.dumps(pattern)}


def dimensions(job):
    values = {"JobName": job, "JobRunId": "ALL", "Type": "count", "ObservabilityGroup": "error"}
    return [{"Name": key, "Value": value} for key, value in values.items()]


def alarm(name="example-alarm", job="example-job", **overrides):
    return {
        "AlarmName": name,
        "AlarmArn": f"arn:aws:cloudwatch:{REGION}:{ACCOUNT}:alarm:{name}",
        "ActionsEnabled": True,
        "AlarmActions": [f"arn:aws:sns:{REGION}:{ACCOUNT}:example-topic"],
        "Namespace": "Glue",
        "MetricName": "glue.error.ALL",
        "Dimensions": dimensions(job),
    } | overrides


def expression_alarm(expression):
    raw = alarm(Metrics=[{"Id": "e1", "Expression": expression}])
    return {k: v for k, v in raw.items() if k not in ("Namespace", "MetricName", "Dimensions")}


def machine_arn(name):
    return f"arn:aws:states:{REGION}:{ACCOUNT}:stateMachine:{name}"


def listed(name):
    return {
        "stateMachineArn": machine_arn(name),
        "name": name,
        "type": "STANDARD",
        "creationDate": 0,
    }


def task(job, resource=SYNC, arguments="Parameters", **extra):
    return {"Type": "Task", "Resource": resource, arguments: {"JobName": job} | extra, "End": True}


def running(*jobs, **extra):
    states = {f"Run{i}": task(job, **extra) for i, job in enumerate(jobs)}
    return {"StartAt": "Run0", "States": states}


# --- glue_jobs_of ---------------------------------------------------------


def test_sync_tasks_are_found_at_any_depth():
    definition = {
        "States": {
            "Top": task("example-top"),
            "Parallel": {
                "Type": "Parallel",
                "Branches": [
                    {"States": {"Wait": {"Type": "Wait", "Seconds": 1}}},
                    {"States": {"A": task("example-parallel", arguments="Arguments")}},
                ],
            },
            "Map": {
                "Type": "Map",
                "ItemProcessor": {"States": {"B": task("example-map", arguments="Arguments")}},
            },
            "OldMap": {"Type": "Map", "Iterator": {"States": {"C": task("example-old-map")}}},
        }
    }
    assert glue_jobs_of(json.dumps(definition)) == {
        "example-top",
        "example-parallel",
        "example-map",
        "example-old-map",
    }


def test_job_names_that_are_not_literal_are_ignored():
    path = {"Type": "Task", "Resource": SYNC, "Parameters": {"JobName.$": "$.job"}}
    expression = task("{% $job %}", arguments="Arguments")
    whole = {"Type": "Task", "Resource": SYNC, "Arguments": "{% $arguments %}"}
    definition = {"States": {"A": path, "B": expression, "C": whole}}
    assert glue_jobs_of(json.dumps(definition)) == frozenset()


def test_tasks_that_do_not_wait_are_ignored():
    definition = running("example-job", resource="arn:aws:states:::glue:startJobRun")
    assert glue_jobs_of(json.dumps(definition)) == frozenset()


def test_other_partitions_are_supported():
    definition = running("example-job", resource="arn:aws-cn:states:::glue:startJobRun.sync")
    assert glue_jobs_of(json.dumps(definition)) == {"example-job"}


@pytest.mark.parametrize("text", ["", "{", "[]", '"text"'])
def test_an_invalid_definition_is_a_value_error(text):
    with pytest.raises(ValueError):
        glue_jobs_of(text)


# --- attach_alerts --------------------------------------------------------


def test_no_jobs_means_no_calls(aws):
    assert aws.attach() == ([], None)


def test_all_listings_are_paginated(aws):
    aws.events.add_response("list_rules", {"Rules": [], "NextToken": "2"}, {})
    aws.events.add_response(
        "list_rules", {"Rules": [rule(jobName=["example-a"])]}, {"NextToken": "2"}
    )
    aws.targets("example-rule")
    aws.cloudwatch.add_response(
        "describe_alarms", {"MetricAlarms": [], "NextToken": "2"}, ALARM_REQUEST
    )
    machine_alarm = alarm(
        "example-machine-alarm",
        Namespace="AWS/States",
        MetricName="ExecutionsFailed",
        Dimensions=[{"Name": "StateMachineArn", "Value": machine_arn("example-machine")}],
    )
    aws.cloudwatch.add_response(
        "describe_alarms",
        {"MetricAlarms": [alarm(job="example-b"), machine_alarm]},
        ALARM_REQUEST | {"NextToken": "2"},
    )
    aws.stepfunctions.add_response(
        "list_state_machines", {"stateMachines": [], "nextToken": "2"}, {}
    )
    aws.stepfunctions.add_response(
        "list_state_machines", {"stateMachines": [listed("example-machine")]}, {"nextToken": "2"}
    )
    aws.definition("example-machine", running("example-c"))

    jobs = [make_job(f"example-{x}", special_args=METRICS_ON) for x in "abc"]
    snapshots, scope = aws.attach(*jobs)

    assert scope is None
    assert [s.alerts.covered_by for s in snapshots] == [
        ("eventbridge",),
        ("cloudwatch",),
        ("step-functions",),
    ]


def test_describe_alarms_asks_for_composite_alarms(aws):
    aws.rules()
    child = alarm("example-child", AlarmActions=[])
    parent = {
        "AlarmName": "example-parent",
        "AlarmArn": "arn:aws:cloudwatch:eu-central-1:123456789012:alarm:example-parent",
        "ActionsEnabled": True,
        "AlarmActions": ["arn:aws:sns:eu-central-1:123456789012:example-topic"],
        "AlarmRule": 'ALARM("example-child")',
    }
    aws.alarms(child, composite=[parent])
    [snapshot], scope = aws.attach(make_job(special_args=METRICS_ON))
    assert scope is None
    assert snapshot.alerts.covered == BOTH
    assert snapshot.alerts.covered_by == ("cloudwatch",)


def test_metric_math_alarm_counts(aws):
    aws.rules()
    metric = {
        "Namespace": "Glue",
        "MetricName": "glue.error.ALL",
        "Dimensions": dimensions("example-job"),
    }
    stat = {"Id": "m1", "MetricStat": {"Metric": metric, "Period": 60, "Stat": "Sum"}}
    math = expression_alarm("m1 * 1")
    aws.alarms(math | {"Metrics": [stat, *math["Metrics"]]})
    [snapshot], scope = aws.attach(make_job(special_args=METRICS_ON))
    assert scope is None
    assert snapshot.alerts.covered_by == ("cloudwatch",)


@pytest.mark.parametrize("keyword", ["SELECT", "select", "\n Select"])
def test_metrics_insights_alarm_is_reported_as_not_understood(aws, keyword):
    query = f'{keyword} SUM("glue.error.ALL") FROM "Glue"'
    aws.rules()
    aws.alarms(expression_alarm(query))
    [snapshot], scope = aws.attach(make_job(), step_functions=False)
    assert scope == AlertScope((CollectIssue("ReadAlarm", "UnsupportedAlarm", "example-alarm"),))
    assert snapshot.alerts.undetermined == BOTH


def test_an_expression_that_is_not_a_query_is_ignored(aws):
    aws.rules()
    aws.alarms(expression_alarm("glue.error * 1"))
    [snapshot], scope = aws.attach(make_job(), step_functions=False)
    assert scope is None
    assert snapshot.alerts.undetermined == frozenset()


def test_targets_are_read_only_for_matching_rules(aws):
    scheduled = {
        "Name": "example-schedule",
        "State": "ENABLED",
        "ScheduleExpression": "rate(1 day)",
    }
    aws.rules(rule("other-rule", jobName=["other-job"]), scheduled, rule("example-rule"))
    aws.targets("example-rule")
    aws.alarms()
    [snapshot], scope = aws.attach(make_job())
    assert scope is None
    assert snapshot.alerts.covered_by == ("eventbridge",)


@pytest.mark.parametrize(
    "state, covered",
    [("ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS", BOTH), ("DISABLED", frozenset())],
)
def test_only_the_disabled_state_disables_a_rule(aws, state, covered):
    aws.rules(rule(state=state))
    if covered:
        aws.targets("example-rule")
    aws.alarms()
    [snapshot], scope = aws.attach(make_job(), step_functions=False)
    assert scope is None
    assert snapshot.alerts.covered == covered


def test_a_rule_without_targets_does_not_count(aws):
    aws.rules(rule())
    aws.targets("example-rule", count=0)
    aws.alarms()
    [snapshot], scope = aws.attach(make_job(), step_functions=False)
    assert scope is None
    assert snapshot.alerts.covered == frozenset()
    assert [alert.reason for alert in snapshot.alerts.not_counted] == ["no-targets"]


def test_step_functions_is_not_called_when_every_job_is_covered(aws):
    aws.rules(rule())
    aws.targets("example-rule")
    aws.alarms()
    snapshots, scope = aws.attach(make_job("example-a"), make_job("example-b"))
    assert scope is None
    assert [s.alerts.covered for s in snapshots] == [BOTH, BOTH]


def test_step_functions_is_not_called_when_disabled(aws):
    aws.rules()
    aws.alarms()
    [snapshot], scope = aws.attach(make_job(), step_functions=False)
    assert scope is None
    assert snapshot.alerts.covered == frozenset()
    assert snapshot.alerts.undetermined == frozenset()


def test_step_functions_is_called_when_only_timeout_is_uncovered(aws):
    aws.rules(
        rule(state="ENABLED") | {"EventPattern": json.dumps({"detail": {"state": ["FAILED"]}})}
    )
    aws.targets("example-rule")
    aws.alarms()
    aws.machines()
    [snapshot], scope = aws.attach(make_job())
    assert scope is None
    assert snapshot.alerts.covered == {"FAILED"}


def test_rules_for_a_relevant_state_machine_get_their_targets_read(aws):
    aws.rules(
        machine_rule("example-machine-rule", "example-machine"),
        machine_rule("other-machine-rule", "other-machine"),
    )
    aws.alarms()
    aws.machines("example-machine", "other-machine")
    aws.definition("example-machine", running("example-job"))
    aws.definition("other-machine", running("other-job"))
    aws.targets("example-machine-rule")
    [snapshot], scope = aws.attach(make_job())
    assert scope is None
    assert snapshot.alerts.covered_by == ("step-functions",)
    assert snapshot.alerts.covered == BOTH


def test_targets_of_one_rule_are_read_once(aws):
    either = {"source": ["aws.glue", "aws.states"], "account": [ACCOUNT]}
    aws.rules({"Name": "example-rule", "State": "ENABLED", "EventPattern": json.dumps(either)})
    aws.targets("example-rule", count=0)
    aws.alarms()
    aws.machines("example-machine")
    aws.definition("example-machine", running("example-job"))
    [snapshot], scope = aws.attach(make_job())
    assert scope is None
    assert snapshot.alerts.covered == frozenset()


# --- failures -------------------------------------------------------------


@pytest.mark.parametrize(
    "operation, code",
    [
        ("ListRules", "AccessDeniedException"),
        ("ListTargetsByRule", "AccessDeniedException"),
        ("DescribeAlarms", "AccessDenied"),
        ("ListStateMachines", "AccessDeniedException"),
        ("DescribeStateMachine", "AccessDeniedException"),
    ],
)
def test_denied_calls_become_account_issues(aws, operation, code):
    # Everything that does not depend on the denied call is still queued, so it must be read.
    if operation == "ListRules":
        aws.events.add_client_error("list_rules", code)
    else:
        aws.rules(rule())
        if operation == "ListTargetsByRule":
            aws.events.add_client_error("list_targets_by_rule", code)
        else:
            aws.targets("example-rule", count=0)
    if operation == "DescribeAlarms":
        aws.cloudwatch.add_client_error("describe_alarms", code)
    else:
        aws.alarms()
    if operation == "ListStateMachines":
        aws.stepfunctions.add_client_error("list_state_machines", code)
    else:
        aws.machines("example-machine")
        if operation == "DescribeStateMachine":
            aws.stepfunctions.add_client_error("describe_state_machine", code)
        else:
            aws.definition("example-machine", running("example-job"))

    [snapshot], scope = aws.attach(make_job())

    assert scope == AlertScope((CollectIssue(operation, code),))
    assert scope.resource == "alerts"
    assert snapshot.alerts.undetermined == BOTH


def test_a_denial_on_many_definitions_is_reported_once(aws):
    aws.rules()
    aws.alarms()
    aws.machines("example-a", "example-b", "example-c")
    for _ in range(3):
        aws.stepfunctions.add_client_error("describe_state_machine", "AccessDeniedException")
    _, scope = aws.attach(make_job())
    assert scope == AlertScope((CollectIssue("DescribeStateMachine", "AccessDeniedException"),))


def test_encrypted_definition(aws):
    aws.rules(machine_rule("example-machine-rule", "example-machine"))
    aws.alarms()
    aws.machines("example-encrypted", "example-machine")
    aws.stepfunctions.add_client_error("describe_state_machine", "KmsAccessDeniedException")
    aws.definition("example-machine", running("example-job"))
    aws.targets("example-machine-rule")
    [snapshot], scope = aws.attach(make_job())
    assert scope == AlertScope((CollectIssue("DescribeStateMachine", "KmsAccessDeniedException"),))
    assert snapshot.alerts.covered_by == ("step-functions",)


def test_deleted_state_machine_is_not_an_issue(aws):
    aws.rules()
    aws.alarms()
    aws.machines("example-machine")
    aws.stepfunctions.add_client_error("describe_state_machine", "StateMachineDoesNotExist")
    [snapshot], scope = aws.attach(make_job())
    assert scope is None
    assert snapshot.alerts.undetermined == frozenset()


def test_one_unsupported_pattern_is_reported_once_for_many_jobs(aws):
    aws.rules(rule(jobRunId=[{"numeric": [">", 1]}]))
    aws.targets("example-rule")
    aws.alarms()
    jobs = [make_job(f"example-{i}") for i in range(5)]
    snapshots, scope = aws.attach(*jobs, step_functions=False)
    issue = CollectIssue("ReadEventPattern", "UnsupportedPattern", "example-rule")
    assert scope == AlertScope((issue,))
    assert all(s.alerts.undetermined == BOTH for s in snapshots)


def test_definition_text_never_leaves_the_collector(aws):
    aws.rules()
    aws.alarms()
    aws.machines("example-broken", "example-machine")
    aws.definition("example-broken", '{"Comment": "hunter2"')
    aws.definition("example-machine", running("example-job", Arguments={"--password": "hunter2"}))
    result = aws.attach(make_job())
    [snapshot], scope = result
    assert scope == AlertScope((CollectIssue("DescribeStateMachine", "InvalidDefinition"),))
    assert snapshot.alerts.undetermined == BOTH
    assert "hunter2" not in repr(result)


def test_unexpected_error_keeps_the_jobs(aws, monkeypatch):
    def broken(job, sources):
        raise KeyError("hunter2")

    monkeypatch.setattr(alert_sources, "resolve", broken)
    aws.rules()
    aws.alarms()
    job = make_job()
    assert aws.attach(job) == ([job], AlertScope((CollectIssue("AlertScan", "KeyError"),)))


def test_read_only_violation_surfaces(aws, monkeypatch):
    def violation(job, sources):
        raise ReadOnlyViolation("operation PutRule is not allowed")

    monkeypatch.setattr(alert_sources, "resolve", violation)
    aws.rules()
    aws.alarms()
    with pytest.raises(ReadOnlyViolation):
        aws.attach(make_job())


NOT_REPLAYED = {"replay-name": [{"exists": False}]}


def managed_rule(pattern, **fields):
    raw = {"Name": "example-rule", "State": "ENABLED", "EventPattern": json.dumps(pattern)}
    return raw | {"ManagedBy": "example.amazonaws.com"} | fields


@pytest.mark.parametrize(
    "pattern",
    [
        NOT_REPLAYED,  # an archive of every event
        {"source": ["aws.glue"]} | NOT_REPLAYED,  # an archive of some events
        {"account": [ACCOUNT]},  # an AWS feature that listens to the whole bus
    ],
)
def test_managed_rule_of_an_event_bus_feature_is_not_an_alert(aws, pattern):
    aws.rules(managed_rule(pattern))
    aws.alarms()
    [snapshot], scope = aws.attach(make_job(), step_functions=False)
    assert scope is None
    assert snapshot.alerts == JobAlerts()


@pytest.mark.parametrize(
    "raw",
    [
        # AWS User Notifications alerts through managed rules like this one.
        managed_rule({"source": ["aws.glue"], "detail-type": ["Glue Job State Change"]}),
        # The same filters in a rule of the user: any target counts.
        {k: v for k, v in managed_rule(NOT_REPLAYED).items() if k != "ManagedBy"},
    ],
)
def test_other_rules_still_count_as_alerts(aws, raw):
    aws.rules(raw)
    aws.targets("example-rule")
    aws.alarms()
    [snapshot], scope = aws.attach(make_job(), step_functions=False)
    assert scope is None
    assert snapshot.alerts == JobAlerts(covered=BOTH, covered_by=("eventbridge",))
