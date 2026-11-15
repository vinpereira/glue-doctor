import gzip
import io
import json
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber

from glue_doctor import collector
from glue_doctor.collector import (
    S3_ALLOWED_OPERATIONS,
    S3_KEY_SUFFIXES,
    collect_catalog,
    install_read_only_guard,
)
from glue_doctor.models import CatalogScope, CollectIssue

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)
ACCOUNT = "123456789012"


@pytest.fixture(autouse=True)
def single_worker(monkeypatch):
    # Stubber queues responses in call order, so keep collection sequential in tests.
    monkeypatch.setattr(collector, "MAX_WORKERS", 1)


@pytest.fixture
def glue():
    client = boto3.client(
        "glue", region_name="eu-central-1", aws_access_key_id="t", aws_secret_access_key="t"
    )
    install_read_only_guard(client)
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()


@pytest.fixture
def s3():
    client = boto3.client(
        "s3", region_name="eu-central-1", aws_access_key_id="t", aws_secret_access_key="t"
    )
    install_read_only_guard(
        client, service="s3", allowed=S3_ALLOWED_OPERATIONS, key_suffixes=S3_KEY_SUFFIXES
    )
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()


def everything(_name):
    return True


def database(name):
    return {"Name": name, "CatalogId": ACCOUNT}


def table(name, table_type="ICEBERG"):
    return {"Name": name, "CatalogId": ACCOUNT, "Parameters": {"table_type": table_type}}


def not_found(db, tbl, optimizer_type):
    return {
        "error": {"ErrorCode": "EntityNotFoundException", "ErrorMessage": "not found"},
        "catalogId": ACCOUNT,
        "databaseName": db,
        "tableName": tbl,
        "type": optimizer_type,
    }


def configured(db, tbl, optimizer_type, event_type, ended_days_ago, enabled=True):
    ended = NOW - timedelta(days=ended_days_ago)
    return {
        "catalogId": ACCOUNT,
        "databaseName": db,
        "tableName": tbl,
        "tableOptimizer": {
            "type": optimizer_type,
            "configuration": {"enabled": enabled},
            "lastRun": {
                "eventType": event_type,
                "startTimestamp": ended - timedelta(minutes=5),
                "endTimestamp": ended,
            },
        },
    }


def batch(optimizers=(), failures=()):
    return {"TableOptimizers": list(optimizers), "Failures": list(failures)}


def run_at(event_type, days_ago, error=None):
    ended = NOW - timedelta(days=days_ago)
    entry = {
        "eventType": event_type,
        "startTimestamp": ended - timedelta(minutes=5),
        "endTimestamp": ended,
    }
    if error:
        entry["error"] = error
    return entry


def other_types_not_found(db, tbl, configured_type):
    return [not_found(db, tbl, t) for t in collector.OPTIMIZER_TYPES if t != configured_type]


def test_databases_are_filtered_and_non_iceberg_tables_skipped(glue):
    client, stub = glue
    stub.add_response(
        "get_databases", {"DatabaseList": [database("db_a"), database("db_b"), database("db_c")]}
    )
    stub.add_response(
        "get_tables", {"TableList": [table("t_ice", "iceberg"), table("t_hive", "EXTERNAL_TABLE")]}
    )
    stub.add_response("get_tables", {"TableList": []})  # db_c; db_b is excluded
    stub.add_response(
        "batch_get_table_optimizer",
        batch(failures=[not_found("db_a", "t_ice", t) for t in collector.OPTIMIZER_TYPES]),
    )
    catalog = collect_catalog(client, lambda name: name != "db_b", 2, now=NOW)
    assert catalog.tables_audited == 1
    assert catalog.optimizers == () and catalog.scopes == ()


def test_no_iceberg_tables_means_no_optimizer_calls(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_hive", "EXTERNAL_TABLE")]})
    calls = []
    client.meta.events.register(
        "before-parameter-build.glue.*",
        lambda params, model, **kwargs: calls.append(model.name),
    )
    catalog = collect_catalog(client, everything, 2, now=NOW)  # no batch response is queued
    assert calls == ["GetDatabases", "GetTables"]
    assert catalog.tables_audited == 0 and catalog.optimizers == ()
    assert catalog.scopes == ()  # a swallowed unexpected call would show up as an issue


def test_batches_never_exceed_20_entries(glue):
    client, stub = glue
    sizes = []
    client.meta.events.register(
        "before-parameter-build.glue.BatchGetTableOptimizer",
        lambda params, **kwargs: sizes.append(len(params["Entries"])),
    )
    tables = [table(f"t_{n}") for n in range(7)]  # 7 tables x 3 types = 21 entries
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": tables})
    stub.add_response("batch_get_table_optimizer", batch())
    stub.add_response("batch_get_table_optimizer", batch())
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert sizes == [20, 1]
    assert catalog.tables_audited == 7


def test_configured_optimizers_become_snapshots_and_not_found_is_skipped(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    stub.add_response(
        "batch_get_table_optimizer",
        batch(
            [
                configured("db_a", "t_ice", "retention", "completed", 2),
                configured("db_a", "t_ice", "orphan_file_deletion", "COMPLETED", 10),
            ],
            [not_found("db_a", "t_ice", "compaction")],
        ),
    )
    catalog = collect_catalog(client, everything, 2, now=NOW)  # healthy: no history call queued
    by_type = {o.optimizer_type: o for o in catalog.optimizers}
    assert sorted(by_type) == ["orphan_file_deletion", "retention"]
    retention = by_type["retention"]
    assert retention.resource == "db_a.t_ice" and retention.enabled is True
    assert (retention.last_run.event_type, retention.last_run.age_days) == ("completed", 2)
    assert by_type["orphan_file_deletion"].last_run.event_type == "completed"  # lowercased
    assert by_type["orphan_file_deletion"].last_run.age_days == 10
    assert retention.recent_runs is None and retention.collect_issues == ()


def test_optimizer_without_a_last_run_is_kept_with_no_run(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    never_ran = {
        "catalogId": ACCOUNT,
        "databaseName": "db_a",
        "tableName": "t_ice",
        "tableOptimizer": {"type": "compaction", "configuration": {"enabled": True}},
    }
    stub.add_response(
        "batch_get_table_optimizer",
        batch([never_ran], other_types_not_found("db_a", "t_ice", "compaction")),
    )
    [optimizer] = collect_catalog(client, everything, 2, now=NOW).optimizers
    assert optimizer.optimizer_type == "compaction" and optimizer.last_run is None


def test_failed_last_run_triggers_a_history_lookup_sorted_newest_first(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    stub.add_response(
        "batch_get_table_optimizer",
        batch(
            [configured("db_a", "t_ice", "compaction", "failed", 1, enabled=False)],
            other_types_not_found("db_a", "t_ice", "compaction"),
        ),
    )
    stub.add_response(
        "list_table_optimizer_runs",
        {  # deliberately oldest first: the collector must not trust the API ordering
            "TableOptimizerRuns": [
                run_at("completed", 5),
                run_at("failed", 3, error="boom"),
                run_at("failed", 1, error="boom"),
                run_at("failed", 2, error="boom"),
            ]
        },
        {"CatalogId": ACCOUNT, "DatabaseName": "db_a", "TableName": "t_ice", "Type": "compaction"},
    )
    [optimizer] = collect_catalog(client, everything, 2, now=NOW).optimizers
    assert optimizer.enabled is False
    assert [r.event_type for r in optimizer.recent_runs] == [
        "failed",
        "failed",
        "failed",
        "completed",
    ]
    assert [r.age_days for r in optimizer.recent_runs] == [1, 2, 3, 5]
    assert all(r.has_error for r in optimizer.recent_runs[:3])
    assert optimizer.recent_runs[3].has_error is False


@pytest.mark.parametrize("min_failures, expected", [(2, 10), (15, 15)])
def test_history_is_capped_at_the_floor_or_min_failures(glue, min_failures, expected):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    stub.add_response(
        "batch_get_table_optimizer",
        batch(
            [configured("db_a", "t_ice", "compaction", "failed", 0)],
            other_types_not_found("db_a", "t_ice", "compaction"),
        ),
    )
    stub.add_response(
        "list_table_optimizer_runs",
        {"TableOptimizerRuns": [run_at("failed", n) for n in range(30)]},
    )
    [optimizer] = collect_catalog(client, everything, min_failures, now=NOW).optimizers
    assert len(optimizer.recent_runs) == expected


def test_entry_failure_other_than_not_found_becomes_an_issue_on_that_table(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    denied = not_found("db_a", "t_ice", "compaction")
    denied["error"]["ErrorCode"] = "AccessDeniedException"
    stub.add_response(
        "batch_get_table_optimizer",
        batch(failures=[denied, *other_types_not_found("db_a", "t_ice", "compaction")]),
    )
    [optimizer] = collect_catalog(client, everything, 2, now=NOW).optimizers
    assert optimizer.resource == "db_a.t_ice" and optimizer.last_run is None
    assert optimizer.collect_issues == (
        CollectIssue("BatchGetTableOptimizer", "AccessDeniedException", "db_a.t_ice"),
    )


def test_whole_batch_failure_is_a_catalog_issue(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    stub.add_client_error("batch_get_table_optimizer", service_error_code="AccessDeniedException")
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert catalog.optimizers == ()
    assert catalog.scopes == (
        CatalogScope(
            "catalog", (CollectIssue("BatchGetTableOptimizer", "AccessDeniedException", "catalog"),)
        ),
    )


def test_tables_in_a_failed_batch_call_are_not_counted_as_audited(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    stub.add_client_error("batch_get_table_optimizer", service_error_code="AccessDeniedException")
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert catalog.tables_audited == 0


def test_only_tables_of_the_failed_chunk_are_left_out_of_the_count(glue):
    client, stub = glue
    tables = [table(f"t_{n}") for n in range(7)]  # 21 entries: chunks of 20 and 1 (t_6 only)
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": tables})
    stub.add_response("batch_get_table_optimizer", batch())
    stub.add_client_error("batch_get_table_optimizer", service_error_code="ThrottlingException")
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert catalog.tables_audited == 6


def test_a_table_split_across_chunks_is_not_audited_if_either_chunk_fails(glue):
    client, stub = glue
    tables = [table(f"t_{n}") for n in range(7)]  # t_6 has 2 entries in chunk 1 and 1 in chunk 2
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": tables})
    stub.add_client_error("batch_get_table_optimizer", service_error_code="ThrottlingException")
    stub.add_response("batch_get_table_optimizer", batch())
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert catalog.tables_audited == 0  # chunk 1 held t_0..t_5 and part of t_6; chunk 2 the rest


def test_get_databases_failure_is_a_catalog_issue_and_stops_the_scan(glue):
    client, stub = glue
    stub.add_client_error("get_databases", service_error_code="AccessDeniedException")
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert catalog.tables_audited == 0 and catalog.optimizers == ()
    assert catalog.scopes == (
        CatalogScope(
            "catalog", (CollectIssue("GetDatabases", "AccessDeniedException", "catalog"),)
        ),
    )


def test_get_tables_failure_of_one_database_keeps_the_others(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a"), database("db_b")]})
    stub.add_client_error("get_tables", service_error_code="AccessDeniedException")  # db_a
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})  # db_b
    stub.add_response(
        "batch_get_table_optimizer",
        batch(
            [configured("db_b", "t_ice", "retention", "completed", 1)],
            other_types_not_found("db_b", "t_ice", "retention"),
        ),
    )
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert [o.resource for o in catalog.optimizers] == ["db_b.t_ice"]
    assert catalog.scopes == (
        CatalogScope("db_a", (CollectIssue("GetTables", "AccessDeniedException", "db_a"),)),
    )
    assert catalog.tables_audited == 1


def test_history_failure_becomes_an_issue_on_that_optimizer(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    stub.add_response(
        "batch_get_table_optimizer",
        batch(
            [configured("db_a", "t_ice", "compaction", "failed", 1)],
            other_types_not_found("db_a", "t_ice", "compaction"),
        ),
    )
    stub.add_client_error("list_table_optimizer_runs", service_error_code="ThrottlingException")
    [optimizer] = collect_catalog(client, everything, 2, now=NOW).optimizers
    assert optimizer.recent_runs is None
    assert optimizer.collect_issues == (
        CollectIssue("ListTableOptimizerRuns", "ThrottlingException", "db_a.t_ice"),
    )


def test_identical_catalog_issues_are_reported_once(glue):
    client, stub = glue
    tables = [table(f"t_{n}") for n in range(7)]  # two batch calls, both denied
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": tables})
    stub.add_client_error("batch_get_table_optimizer", service_error_code="AccessDeniedException")
    stub.add_client_error("batch_get_table_optimizer", service_error_code="AccessDeniedException")
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert len(catalog.scopes) == 1 and len(catalog.scopes[0].collect_issues) == 1


def bare_table(name):
    return {"Name": name, "Parameters": {"table_type": "ICEBERG"}}  # no CatalogId


def test_missing_catalog_id_is_omitted_instead_of_sent_as_none(glue):
    client, stub = glue
    entries = []
    client.meta.events.register(
        "before-parameter-build.glue.BatchGetTableOptimizer",
        lambda params, **kwargs: entries.extend(params["Entries"]),
    )
    stub.add_response("get_databases", {"DatabaseList": [{"Name": "db_a"}]})
    stub.add_response("get_tables", {"TableList": [bare_table("t_ice")]})
    stub.add_response("batch_get_table_optimizer", batch())
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert catalog.scopes == () and catalog.tables_audited == 1
    assert len(entries) == 3 and all("catalogId" not in e for e in entries)


def test_default_catalog_id_fills_in_for_tables_without_one(glue):
    client, stub = glue
    entries = []
    client.meta.events.register(
        "before-parameter-build.glue.BatchGetTableOptimizer",
        lambda params, **kwargs: entries.extend(params["Entries"]),
    )
    stub.add_response("get_databases", {"DatabaseList": [{"Name": "db_a"}]})
    stub.add_response("get_tables", {"TableList": [bare_table("t_ice")]})
    stub.add_response(
        "batch_get_table_optimizer",
        batch(
            [configured("db_a", "t_ice", "compaction", "failed", 1)],
            other_types_not_found("db_a", "t_ice", "compaction"),
        ),
    )
    stub.add_response(
        "list_table_optimizer_runs",
        {"TableOptimizerRuns": [run_at("failed", 1)]},
        {
            "CatalogId": ACCOUNT,
            "DatabaseName": "db_a",
            "TableName": "t_ice",
            "Type": "compaction",
        },
    )
    catalog = collect_catalog(client, everything, 2, now=NOW, default_catalog_id=ACCOUNT)
    assert catalog.scopes == ()
    assert all(e["catalogId"] == ACCOUNT for e in entries)


def test_an_unexpected_error_becomes_a_catalog_issue(glue, monkeypatch):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})

    def broken(*args, **kwargs):
        raise KeyError("databaseName")

    monkeypatch.setattr(collector, "_batch_get", broken)
    catalog = collect_catalog(client, everything, 2, now=NOW)
    assert catalog.optimizers == () and catalog.tables_audited == 0
    assert catalog.scopes == (
        CatalogScope("catalog", (CollectIssue("CatalogScan", "KeyError", "catalog"),)),
    )


def test_a_guard_violation_is_never_swallowed_by_the_catalog_scan(glue, monkeypatch):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})

    def forbidden(*args, **kwargs):
        raise collector.ReadOnlyViolation("glue:CreateTableOptimizer")

    monkeypatch.setattr(collector, "_batch_get", forbidden)
    with pytest.raises(collector.ReadOnlyViolation):
        collect_catalog(client, everything, 2, now=NOW)


def test_get_databases_is_followed_across_pages(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")], "NextToken": "t1"})
    stub.add_response("get_databases", {"DatabaseList": [database("db_b")]}, {"NextToken": "t1"})
    stub.add_response("get_tables", {"TableList": [table("t_a")]}, {"DatabaseName": "db_a"})
    stub.add_response("get_tables", {"TableList": [table("t_b")]}, {"DatabaseName": "db_b"})
    stub.add_response("batch_get_table_optimizer", batch())
    assert collect_catalog(client, everything, 2, now=NOW).tables_audited == 2


def test_get_tables_is_followed_across_pages(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_a")], "NextToken": "t1"})
    stub.add_response(
        "get_tables",
        {"TableList": [table("t_b")]},
        {"DatabaseName": "db_a", "NextToken": "t1"},
    )
    stub.add_response("batch_get_table_optimizer", batch())
    assert collect_catalog(client, everything, 2, now=NOW).tables_audited == 2


def test_optimizer_history_is_followed_across_pages_and_sorted(glue):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("db_a")]})
    stub.add_response("get_tables", {"TableList": [table("t_ice")]})
    stub.add_response(
        "batch_get_table_optimizer",
        batch(
            [configured("db_a", "t_ice", "compaction", "failed", 0)],
            other_types_not_found("db_a", "t_ice", "compaction"),
        ),
    )
    stub.add_response(
        "list_table_optimizer_runs",
        {"TableOptimizerRuns": [run_at("completed", 5)], "NextToken": "t1"},
    )
    stub.add_response(
        "list_table_optimizer_runs",
        {"TableOptimizerRuns": [run_at("failed", 1), run_at("failed", 2)]},
        {
            "CatalogId": ACCOUNT,
            "DatabaseName": "db_a",
            "TableName": "t_ice",
            "Type": "compaction",
            "NextToken": "t1",
        },
    )
    [optimizer] = collect_catalog(client, everything, 2, now=NOW).optimizers
    assert [r.event_type for r in optimizer.recent_runs] == ["failed", "failed", "completed"]


# --- table metadata (iceberg-small-files) ---------------------------------------------------

LAKE = "example-lake-bucket"
KEY = "example_db/example_table/metadata/00007-abc.metadata.json"
LOCATION = f"s3://{LAKE}/{KEY}"
SUMMARY = {
    "operation": "append",
    "total-data-files": "4812",
    "total-files-size": str(4812 * 102400),
    "added-data-files": "300",
    "changed-partition-count": "300",
}


def metadata_body(summary=None, gz=False):
    document = {
        "current-snapshot-id": 1,
        "snapshots": [{"snapshot-id": 1, "summary": SUMMARY if summary is None else summary}],
        "properties": {},
    }
    raw = json.dumps(document).encode()
    return gzip.compress(raw) if gz else raw


def body(raw):
    return {"Body": StreamingBody(io.BytesIO(raw), len(raw))}


def iceberg(name, location=LOCATION):
    parameters = {"table_type": "ICEBERG"}
    if location is not None:
        parameters["metadata_location"] = location
    return {"Name": name, "CatalogId": ACCOUNT, "Parameters": parameters}


def queue_scan(stub, tables, optimizers=(), failures=()):
    stub.add_response("get_databases", {"DatabaseList": [database("example_db")]})
    stub.add_response("get_tables", {"TableList": tables})
    stub.add_response("batch_get_table_optimizer", batch(optimizers, failures))


def expect_get_object(stub, response=None, key=KEY, error=None):
    params = {"Bucket": LAKE, "Key": key}
    if error:
        stub.add_client_error("get_object", service_error_code=error, expected_params=params)
    else:
        stub.add_response("get_object", response, params)


def compaction(min_input_files=None, enabled=True):
    entry = configured("example_db", "example_table", "compaction", "completed", 1, enabled)
    if min_input_files is not None:
        entry["tableOptimizer"]["configuration"]["compactionConfiguration"] = {
            "icebergConfiguration": {"strategy": "binpack", "minInputFiles": min_input_files}
        }
    return entry


def scan_with_metadata(glue, s3, tables, optimizers=(), failures=(), **kwargs):
    client, stub = glue
    s3_client, _ = s3
    queue_scan(stub, tables, optimizers, failures)
    return collect_catalog(client, everything, 2, now=NOW, s3_client=s3_client, **kwargs)


def test_no_s3_client_means_no_metadata_read(glue):
    client, stub = glue
    queue_scan(stub, [iceberg("example_table")], failures=[])
    assert collect_catalog(client, everything, 2, now=NOW).tables == ()


def test_metadata_is_read_into_table_files(glue, s3):
    expect_get_object(s3[1], body(metadata_body()))
    optimizers = [compaction(min_input_files=50)]
    failures = other_types_not_found("example_db", "example_table", "compaction")
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table")], optimizers, failures)
    [files] = catalog.tables
    assert files.resource == "example_db.example_table"
    assert (files.total_data_files, files.total_files_size) == (4812, 4812 * 102400)
    assert files.files_per_partition == 1.0 and files.last_operation == "append"
    assert files.target_file_size == 536870912 and files.target_is_default is True
    assert files.compaction.min_input_files == 50 and files.compaction.enabled is True
    assert files.compaction_known is True and files.collect_issues == ()


def test_gzip_metadata_is_read_too(glue, s3):
    key = KEY.replace(".metadata.json", ".gz.metadata.json")
    expect_get_object(s3[1], body(metadata_body(gz=True)), key=key)
    table = iceberg("example_table", f"s3://{LAKE}/{key}")
    catalog = scan_with_metadata(glue, s3, [table])
    assert catalog.tables[0].total_data_files == 4812


def test_table_without_compaction_has_none(glue, s3):
    expect_get_object(s3[1], body(metadata_body()))
    retention = configured("example_db", "example_table", "retention", "completed", 1)
    failures = other_types_not_found("example_db", "example_table", "retention")
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table")], [retention], failures)
    [files] = catalog.tables
    assert files.compaction is None and files.compaction_known is True


def test_min_input_files_absent_is_none(glue, s3):
    expect_get_object(s3[1], body(metadata_body()))
    failures = other_types_not_found("example_db", "example_table", "compaction")
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table")], [compaction()], failures)
    assert catalog.tables[0].compaction.min_input_files is None


def test_failed_batch_marks_compaction_unknown(glue, s3):
    client, stub = glue
    stub.add_response("get_databases", {"DatabaseList": [database("example_db")]})
    stub.add_response("get_tables", {"TableList": [iceberg("example_table")]})
    stub.add_client_error("batch_get_table_optimizer", service_error_code="AccessDeniedException")
    expect_get_object(s3[1], body(metadata_body()))
    catalog = collect_catalog(client, everything, 2, now=NOW, s3_client=s3[0])
    [files] = catalog.tables
    assert files.compaction is None and files.compaction_known is False
    assert files.total_data_files == 4812


def test_get_object_denied_is_an_issue_on_that_table(glue, s3):
    other_key = "example_db/other_table/metadata/00001-def.metadata.json"
    expect_get_object(s3[1], error="AccessDenied")
    expect_get_object(s3[1], body(metadata_body()), key=other_key)
    tables = [iceberg("example_table"), iceberg("other_table", f"s3://{LAKE}/{other_key}")]
    failures = [
        not_found("example_db", t, kind)
        for t in ("example_table", "other_table")
        for kind in collector.OPTIMIZER_TYPES
    ]
    catalog = scan_with_metadata(glue, s3, tables, failures=failures)
    denied, fine = catalog.tables
    assert denied.collect_issues == (
        CollectIssue("GetObject", "AccessDenied", "example_db.example_table"),
    )
    assert fine.collect_issues == () and fine.total_data_files == 4812


def test_no_such_key_is_an_issue_on_that_table(glue, s3):
    expect_get_object(s3[1], error="NoSuchKey")
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table")])
    assert catalog.tables[0].collect_issues == (
        CollectIssue("GetObject", "NoSuchKey", "example_db.example_table"),
    )


def test_missing_metadata_location_is_an_issue(glue, s3):
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table", location=None)])
    assert catalog.tables[0].collect_issues == (
        CollectIssue("ReadTableMetadata", "NoMetadataLocation", "example_db.example_table"),
    )


@pytest.mark.parametrize(
    "location",
    [
        f"s3a://{LAKE}/x/metadata/1.metadata.json",
        f"s3://{LAKE}/x/metadata/1.avro",
        "gs://example-lake-bucket/x/metadata/1.metadata.json",
        f"s3://{LAKE}",
    ],
)
def test_unsupported_metadata_key_is_an_issue_not_a_violation(glue, s3, location):
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table", location)])
    assert catalog.tables[0].collect_issues == (
        CollectIssue("ReadTableMetadata", "UnsupportedLocation", "example_db.example_table"),
    )


@pytest.mark.parametrize(
    "raw, code",
    [(b"not json", "InvalidMetadata"), (b"x" * 11, "MetadataTooLarge")],
)
def test_content_errors_become_read_table_metadata_issues(glue, s3, monkeypatch, raw, code):
    monkeypatch.setattr(collector, "METADATA_CAP", 10)
    expect_get_object(s3[1], body(raw))
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table")])
    assert catalog.tables[0].collect_issues == (
        CollectIssue("ReadTableMetadata", code, "example_db.example_table"),
    )


def test_missing_summary_metrics_is_an_issue(glue, s3):
    summary = {"operation": "append"}
    expect_get_object(s3[1], body(metadata_body(summary)))
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table")])
    assert catalog.tables[0].collect_issues == (
        CollectIssue("ReadTableMetadata", "SummaryMetricsMissing", "example_db.example_table"),
    )


def test_head_bucket_violation_is_bucket_region_unresolved(glue, s3, monkeypatch):
    def cross_region(**kwargs):
        raise collector.ReadOnlyViolation("operation HeadBucket is not allowed")

    monkeypatch.setattr(s3[0], "get_object", cross_region)
    catalog = scan_with_metadata(glue, s3, [iceberg("example_table")])
    assert catalog.tables[0].collect_issues == (
        CollectIssue("GetObject", "BucketRegionUnresolved", "example_db.example_table"),
    )


def test_any_other_guard_violation_still_aborts(glue, s3, monkeypatch):
    def forbidden(**kwargs):
        raise collector.ReadOnlyViolation("operation PutObject is not allowed")

    monkeypatch.setattr(s3[0], "get_object", forbidden)
    with pytest.raises(collector.ReadOnlyViolation):
        scan_with_metadata(glue, s3, [iceberg("example_table")])
