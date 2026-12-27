import boto3
import pytest

from glue_doctor import collector
from glue_doctor.collector import (
    S3_ALLOWED_OPERATIONS,
    S3_KEY_SUFFIXES,
    ReadOnlyViolation,
    install_read_only_guard,
)


@pytest.fixture
def guarded_glue():
    client = boto3.client(
        "glue", region_name="eu-central-1", aws_access_key_id="t", aws_secret_access_key="t"
    )
    install_read_only_guard(client)
    return client


def test_guard_blocks_paginators_of_other_operations(guarded_glue):
    # GetPartitions is a read, but it is not on the allowlist: the tool does not need it.
    paginator = guarded_glue.get_paginator("get_partitions")
    with pytest.raises(ReadOnlyViolation, match="GetPartitions"):
        list(paginator.paginate(DatabaseName="example_db", TableName="example_table"))


def test_guard_allows_the_catalog_reads_the_tool_needs(guarded_glue):
    from botocore.stub import Stubber

    with Stubber(guarded_glue) as stub:
        stub.add_response("get_databases", {"DatabaseList": []})
        stub.add_response("get_tables", {"TableList": []})
        assert guarded_glue.get_databases()["DatabaseList"] == []
        assert guarded_glue.get_tables(DatabaseName="example_db")["TableList"] == []


def test_guard_blocks_presigned_urls_of_mutating_operations(guarded_glue):
    with pytest.raises(ReadOnlyViolation, match="DeleteJob"):
        guarded_glue.generate_presigned_url("delete_job", Params={"JobName": "example-job"})


@pytest.fixture
def guarded_s3():
    client = boto3.client(
        "s3", region_name="eu-central-1", aws_access_key_id="t", aws_secret_access_key="t"
    )
    install_read_only_guard(
        client, service="s3", allowed=S3_ALLOWED_OPERATIONS, key_suffixes=S3_KEY_SUFFIXES
    )
    return client


_PUT_CONFIGURATION = {
    "Rules": [{"Status": "Enabled", "Filter": {"Prefix": ""}, "Expiration": {"Days": 1}}]
}


@pytest.mark.parametrize(
    "call, operation",
    [
        (
            lambda c: c.put_bucket_lifecycle_configuration(
                Bucket="example-logs", LifecycleConfiguration=_PUT_CONFIGURATION
            ),
            "PutBucketLifecycleConfiguration",
        ),
        (lambda c: c.delete_bucket_lifecycle(Bucket="example-logs"), "DeleteBucketLifecycle"),
        (lambda c: c.list_objects_v2(Bucket="example-logs"), "ListObjectsV2"),
        (lambda c: c.get_object(Bucket="example-logs", Key="example-key"), "GetObject"),
    ],
)
def test_s3_guard_blocks_everything_but_lifecycle_reads(guarded_s3, call, operation):
    with pytest.raises(ReadOnlyViolation, match=operation):
        call(guarded_s3)


@pytest.mark.parametrize(
    "key",
    [
        "x/metadata/1.metadata.json",
        "x/metadata/1.gz.metadata.json",
        "x/metadata/1.metadata.json.gz",
    ],
)
def test_s3_guard_allows_get_object_on_metadata_keys(guarded_s3, key):
    from botocore.stub import Stubber

    with Stubber(guarded_s3) as stub:
        stub.add_response("get_object", {"Body": b""}, {"Bucket": "example-lake", "Key": key})
        assert guarded_s3.get_object(Bucket="example-lake", Key=key)


@pytest.mark.parametrize("key", ["x/data/00001.parquet", "x/metadata/snap-1.avro", "metadata.json"])
def test_s3_guard_blocks_get_object_on_other_keys(guarded_s3, key):
    with pytest.raises(ReadOnlyViolation, match="GetObject"):
        guarded_s3.get_object(Bucket="example-lake", Key=key)


def test_the_s3_guard_does_not_affect_the_glue_guard(guarded_glue):
    with pytest.raises(ReadOnlyViolation, match="UpdateJob"):
        guarded_glue.update_job(JobName="example-job", JobUpdate={})


@pytest.mark.parametrize(
    "call, operation",
    [
        (
            lambda c: c.create_table_optimizer(
                CatalogId="123456789012",
                DatabaseName="example_db",
                TableName="example_table",
                Type="compaction",
                TableOptimizerConfiguration={
                    "roleArn": "arn:aws:iam::123456789012:role/example",
                    "enabled": True,
                },
            ),
            "CreateTableOptimizer",
        ),
        (
            lambda c: c.update_table_optimizer(
                CatalogId="123456789012",
                DatabaseName="example_db",
                TableName="example_table",
                Type="compaction",
                TableOptimizerConfiguration={
                    "roleArn": "arn:aws:iam::123456789012:role/example",
                    "enabled": False,
                },
            ),
            "UpdateTableOptimizer",
        ),
        (
            lambda c: c.delete_table_optimizer(
                CatalogId="123456789012",
                DatabaseName="example_db",
                TableName="example_table",
                Type="compaction",
            ),
            "DeleteTableOptimizer",
        ),
        (lambda c: c.delete_table(DatabaseName="example_db", Name="example_table"), "DeleteTable"),
    ],
)
def test_glue_guard_blocks_changes_to_optimizers_and_tables(guarded_glue, call, operation):
    with pytest.raises(ReadOnlyViolation, match=operation):
        call(guarded_glue)


MACHINE_ARN = "arn:aws:states:eu-central-1:123456789012:stateMachine:example-machine"


@pytest.fixture
def connected(monkeypatch, tmp_path):
    """The real `connect`, so these tests cover the guards it registers and not a copy of them."""
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "t")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "t")
    monkeypatch.setattr(collector, "account_id_of", lambda sts: "123456789012")
    return collector.connect(None, "eu-central-1")


@pytest.mark.parametrize(
    "call, operation",
    [
        (lambda c: c.events.put_rule(Name="example-rule"), "PutRule"),
        (lambda c: c.events.delete_rule(Name="example-rule"), "DeleteRule"),
        (
            lambda c: c.events.test_event_pattern(EventPattern="{}", Event="{}"),
            "TestEventPattern",
        ),
        (
            lambda c: c.cloudwatch.put_metric_data(Namespace="x", MetricData=[]),
            "PutMetricData",
        ),
        (lambda c: c.cloudwatch.delete_alarms(AlarmNames=["example-alarm"]), "DeleteAlarms"),
        (
            lambda c: c.stepfunctions.start_execution(stateMachineArn=MACHINE_ARN),
            "StartExecution",
        ),
        (
            lambda c: c.stepfunctions.delete_state_machine(stateMachineArn=MACHINE_ARN),
            "DeleteStateMachine",
        ),
    ],
)
def test_alert_clients_block_writes(connected, call, operation):
    with pytest.raises(ReadOnlyViolation, match=operation):
        call(connected)


def test_alert_clients_allow_the_reads_the_tool_needs(connected):
    from botocore.stub import Stubber

    machine = {
        "stateMachineArn": MACHINE_ARN,
        "name": "example-machine",
        "definition": "{}",
        "roleArn": "arn:aws:iam::123456789012:role/example",
        "type": "STANDARD",
        "creationDate": 0,
    }
    with (
        Stubber(connected.events) as events,
        Stubber(connected.cloudwatch) as cloudwatch,
        Stubber(connected.stepfunctions) as stepfunctions,
    ):
        events.add_response("list_rules", {"Rules": []})
        events.add_response("list_targets_by_rule", {})
        cloudwatch.add_response("describe_alarms", {"MetricAlarms": []})
        stepfunctions.add_response("list_state_machines", {"stateMachines": []})
        stepfunctions.add_response("describe_state_machine", machine)
        assert connected.events.list_rules()["Rules"] == []
        assert "Targets" not in connected.events.list_targets_by_rule(Rule="example-rule")
        assert connected.cloudwatch.describe_alarms()["MetricAlarms"] == []
        assert connected.stepfunctions.list_state_machines()["stateMachines"] == []
        response = connected.stepfunctions.describe_state_machine(stateMachineArn=MACHINE_ARN)
        assert response["definition"] == "{}"
