import gzip
import json

import pytest

from glue_doctor.table_metadata import DEFAULT_TARGET_FILE_SIZE, MetadataError, decode, summarize

FULL_SUMMARY = {
    "operation": "append",
    "total-data-files": "4812",
    "total-files-size": "492000000",
    "added-data-files": "300",
    "changed-partition-count": "300",
}


def metadata(summary=None, properties=None, current=1):
    document = {
        "snapshots": [{"snapshot-id": 1, "summary": FULL_SUMMARY if summary is None else summary}],
        "properties": properties or {},
    }
    if current is not ...:
        document["current-snapshot-id"] = current
    return document


def raw(document):
    return json.dumps(document).encode()


def code_of(excinfo):
    return excinfo.value.code


# --- decode ---------------------------------------------------------------------------------


def test_decode_plain_json():
    document = metadata()
    assert decode(raw(document), cap=10_000) == document


def test_decode_gzip():
    document = metadata()
    assert decode(gzip.compress(raw(document)), cap=10_000) == document


def test_decode_too_large_raw():
    with pytest.raises(MetadataError) as excinfo:
        decode(raw(metadata()), cap=10)
    assert code_of(excinfo) == "MetadataTooLarge"


def test_decode_gzip_bomb():
    bomb = gzip.compress(b" " * 100_000)  # a few hundred bytes that explode when decompressed
    assert len(bomb) < 1_000
    with pytest.raises(MetadataError) as excinfo:
        decode(bomb, cap=1_000)
    assert code_of(excinfo) == "MetadataTooLarge"


@pytest.mark.parametrize(
    "body",
    [b"not json", b"\x1f\x8bnot really gzip", b"[1, 2, 3]", b""],
    ids=["text", "bad-gzip", "json-list", "empty"],
)
def test_decode_invalid(body):
    with pytest.raises(MetadataError) as excinfo:
        decode(body, cap=10_000)
    assert code_of(excinfo) == "InvalidMetadata"


# --- summarize ------------------------------------------------------------------------------


def test_summarize_reads_totals_target_and_partition_ratio():
    result = summarize(metadata(properties={"write.target-file-size-bytes": "134217728"}))
    assert result == {
        "has_snapshot": True,
        "total_data_files": 4812,
        "total_files_size": 492000000,
        "target_file_size": 134217728,
        "target_is_default": False,
        "files_per_partition": 1.0,
        "last_operation": "append",
    }


def test_summarize_default_target():
    result = summarize(metadata())
    assert result["target_file_size"] == DEFAULT_TARGET_FILE_SIZE == 536870912
    assert result["target_is_default"] is True


def test_invalid_target_property_falls_back_to_the_default():
    result = summarize(metadata(properties={"write.target-file-size-bytes": "lots"}))
    assert result["target_file_size"] == DEFAULT_TARGET_FILE_SIZE
    assert result["target_is_default"] is True


@pytest.mark.parametrize("current", [..., None, -1], ids=["absent", "null", "minus-one"])
def test_no_current_snapshot(current):
    result = summarize(metadata(current=current))
    assert result["has_snapshot"] is False
    assert result["total_data_files"] is None and result["total_files_size"] is None


@pytest.mark.parametrize("missing", ["total-data-files", "total-files-size"])
def test_missing_totals_raise_summary_metrics_missing(missing):
    summary = {k: v for k, v in FULL_SUMMARY.items() if k != missing}
    with pytest.raises(MetadataError) as excinfo:
        summarize(metadata(summary=summary))
    assert code_of(excinfo) == "SummaryMetricsMissing"


@pytest.mark.parametrize("missing", ["total-data-files", "total-files-size"])
def test_non_numeric_totals_are_invalid(missing):
    with pytest.raises(MetadataError) as excinfo:
        summarize(metadata(summary={**FULL_SUMMARY, missing: "many"}))
    assert code_of(excinfo) == "InvalidMetadata"


@pytest.mark.parametrize("changed", ["0", None, "many"], ids=["zero", "absent", "non-numeric"])
def test_summary_edge_values(changed):
    summary = {k: v for k, v in FULL_SUMMARY.items() if k != "changed-partition-count"}
    if changed is not None:
        summary["changed-partition-count"] = changed
    result = summarize(metadata(summary=summary))
    assert result["files_per_partition"] is None
    assert result["total_data_files"] == 4812


def test_summary_without_operation_still_works():
    summary = {k: v for k, v in FULL_SUMMARY.items() if k != "operation"}
    assert summarize(metadata(summary=summary))["last_operation"] is None


def test_current_snapshot_id_not_in_snapshots_is_invalid():
    with pytest.raises(MetadataError) as excinfo:
        summarize(metadata(current=99))
    assert code_of(excinfo) == "InvalidMetadata"
