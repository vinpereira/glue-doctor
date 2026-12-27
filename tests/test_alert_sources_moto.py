import json

import boto3
from moto import mock_aws

from glue_doctor.alert_sources import attach_alerts
from glue_doctor.collector import connect
from glue_doctor.models import JobAlerts
from tests.factories import make_job

REGION = "eu-central-1"
TOPIC = "arn:aws:sns:eu-central-1:123456789012:example-topic"


def _alarm(cloudwatch, name, namespace, metric, dimensions):
    cloudwatch.put_metric_alarm(
        AlarmName=name,
        Namespace=namespace,
        MetricName=metric,
        Dimensions=[{"Name": key, "Value": value} for key, value in dimensions.items()],
        AlarmActions=[TOPIC],
        ComparisonOperator="GreaterThanThreshold",
        EvaluationPeriods=1,
        Period=60,
        Statistic="Sum",
        Threshold=0,
    )


@mock_aws
def test_alert_sources_round_trip_through_moto():
    events = boto3.client("events", region_name=REGION)
    cloudwatch = boto3.client("cloudwatch", region_name=REGION)
    stepfunctions = boto3.client("stepfunctions", region_name=REGION)

    pattern = {
        "source": ["aws.glue"],
        "detail": {"jobName": ["example-job-a"], "state": ["FAILED", "TIMEOUT"]},
    }
    events.put_rule(Name="example-rule", EventPattern=json.dumps(pattern))
    queue = "arn:aws:sqs:eu-central-1:123456789012:example-queue"
    events.put_targets(Rule="example-rule", Targets=[{"Id": "1", "Arn": queue}])

    job_dimensions = {
        "JobName": "example-job-b",
        "JobRunId": "ALL",
        "Type": "count",
        "ObservabilityGroup": "error",
    }
    _alarm(cloudwatch, "example-alarm", "Glue", "glue.error.ALL", job_dimensions)

    definition = {
        "StartAt": "Run",
        "States": {
            "Run": {
                "Type": "Task",
                "Resource": "arn:aws:states:::glue:startJobRun.sync",
                "Parameters": {"JobName": "example-job-c"},
                "End": True,
            }
        },
    }
    arn = stepfunctions.create_state_machine(
        name="example-machine",
        definition=json.dumps(definition),
        roleArn="arn:aws:iam::123456789012:role/example",
    )["stateMachineArn"]
    machine_dimensions = {"StateMachineArn": arn}
    _alarm(
        cloudwatch, "example-machine-alarm", "AWS/States", "ExecutionsFailed", machine_dimensions
    )

    args = {"--enable-observability-metrics": "true"}
    jobs = [make_job(f"example-job-{x}", special_args=args) for x in "abc"]
    snapshots, scope = attach_alerts(connect(None, REGION), jobs)

    assert scope is None
    assert [s.alerts.covered_by for s in snapshots] == [
        ("eventbridge",),
        ("cloudwatch",),
        ("step-functions",),
    ]


@mock_aws
def test_an_event_archive_is_not_an_alert():
    events = boto3.client("events", region_name=REGION)
    bus = events.describe_event_bus()["Arn"]
    events.create_archive(ArchiveName="example-archive", EventSourceArn=bus)
    pattern = json.dumps({"source": ["aws.glue"]})
    events.create_archive(
        ArchiveName="example-glue-archive", EventSourceArn=bus, EventPattern=pattern
    )

    [snapshot], scope = attach_alerts(connect(None, REGION), [make_job()])

    assert scope is None
    assert snapshot.alerts == JobAlerts()
