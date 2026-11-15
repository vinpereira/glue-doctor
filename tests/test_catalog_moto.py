import gzip
import json

import boto3
from moto import mock_aws

from glue_doctor import collector
from glue_doctor.collector import _iceberg_tables, _list_databases, collect_catalog

REGION = "eu-central-1"


@mock_aws
def test_databases_and_iceberg_tables_round_trip_through_moto():
    glue = boto3.client("glue", region_name=REGION)
    glue.create_database(DatabaseInput={"Name": "example_db"})
    glue.create_database(DatabaseInput={"Name": "other_db"})
    for name, table_type in (("ice_table", "ICEBERG"), ("hive_table", "EXTERNAL_TABLE")):
        glue.create_table(
            DatabaseName="example_db",
            TableInput={"Name": name, "Parameters": {"table_type": table_type}},
        )
    databases = _list_databases(glue)
    assert sorted(d["Name"] for d in databases) == ["example_db", "other_db"]
    by_name = {d["Name"]: d for d in databases}
    tables, issue = _iceberg_tables(glue, by_name["example_db"])
    assert issue is None
    assert [(t.database, t.table) for t in tables] == [("example_db", "ice_table")]
    assert _iceberg_tables(glue, by_name["other_db"]) == ([], None)


@mock_aws
def test_metadata_round_trip_through_moto(monkeypatch):
    # moto does not implement BatchGetTableOptimizer, so that one call is replaced; the table
    # listing and the S3 read are real moto calls.
    monkeypatch.setattr(collector, "_batch_get", lambda client, entries, now: ([], None))
    glue = boto3.client("glue", region_name=REGION)
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(
        Bucket="example-lake-bucket", CreateBucketConfiguration={"LocationConstraint": REGION}
    )
    key = "example_db/example_table/metadata/00001-abc.gz.metadata.json"
    document = {
        "current-snapshot-id": 7,
        "snapshots": [
            {
                "snapshot-id": 7,
                "summary": {
                    "operation": "append",
                    "total-data-files": "2000",
                    "total-files-size": str(2000 * 1024),
                },
            }
        ],
        "properties": {"write.target-file-size-bytes": "134217728"},
    }
    s3.put_object(
        Bucket="example-lake-bucket", Key=key, Body=gzip.compress(json.dumps(document).encode())
    )
    glue.create_database(DatabaseInput={"Name": "example_db"})
    glue.create_table(
        DatabaseName="example_db",
        TableInput={
            "Name": "example_table",
            "Parameters": {
                "table_type": "ICEBERG",
                "metadata_location": f"s3://example-lake-bucket/{key}",
            },
        },
    )
    catalog = collect_catalog(glue, lambda _name: True, 2, s3_client=s3)
    [files] = catalog.tables
    assert files.collect_issues == ()
    assert (files.total_data_files, files.total_files_size) == (2000, 2000 * 1024)
    assert (files.target_file_size, files.target_is_default) == (134217728, False)
