import dataclasses
import math

import pytest

from glue_doctor.checks.iceberg_small_files import SmallFilesParams, check_small_files
from glue_doctor.models import CollectIssue, Severity
from tests.factories import make_optimizer, make_table_files

TARGET = 536870912


def run(table, **params):
    return check_small_files(table, SmallFilesParams(**params))


def only(table, **params):
    [finding] = run(table, **params)
    return finding


# --- the rule -------------------------------------------------------------------------------


def test_small_files_below_min_input_files_are_reported():
    finding = only(make_table_files())
    assert finding.check_id == "iceberg-small-files"
    assert finding.severity is Severity.WARNING
    assert (finding.resource_type, finding.resource) == ("table", "example_db.example_table")
    assert finding.evidence["reason"] == "below-min-input-files"
    assert finding.evidence["compaction"] == "enabled"
    assert finding.evidence["min_input_files"] == 100
    assert finding.message == (
        "example_db.example_table: 20,000 data files averaging 0.1 MB, 0.02% of the 512 MB target; "
        "each write adds about 1 file(s) per partition, below minInputFiles (100), "
        "so compaction never starts"
    )


def test_average_at_or_above_the_limit_is_not_reported():
    files = 20000
    limit = math.ceil(0.1 * TARGET)  # the smallest whole-byte average that is not "small"
    assert run(make_table_files(total_files_size=files * limit)) == []
    assert len(run(make_table_files(total_files_size=files * limit - files))) == 1


def test_min_files_boundary():
    no_size_floor = {"min_total_size_mb": 0}
    few = make_table_files(total_data_files=999, total_files_size=999 * 1024)
    enough = make_table_files(total_data_files=1000, total_files_size=1000 * 1024)
    tiny = make_table_files(total_data_files=10, total_files_size=10)
    assert run(few, **no_size_floor) == []
    assert len(run(enough, **no_size_floor)) == 1
    assert len(run(tiny, min_files=10, **no_size_floor)) == 1


def test_total_size_floor_is_one_gb_by_default():
    assert SmallFilesParams().min_total_size_mb == 1024
    gigabyte = 1024 * 1048576
    below = make_table_files(total_data_files=20000, total_files_size=gigabyte - 1)
    exact = make_table_files(total_data_files=20000, total_files_size=gigabyte)
    assert run(below) == []
    assert len(run(exact)) == 1


def test_total_size_floor_is_configurable():
    small = make_table_files(total_data_files=2000, total_files_size=2000 * 1024)
    assert run(small) == []
    assert len(run(small, min_total_size_mb=0)) == 1


def test_ratio_is_configurable():
    table = make_table_files(total_files_size=20000 * int(0.3 * TARGET))
    assert run(table) == []
    assert len(run(table, max_avg_ratio=0.5)) == 1


def test_target_from_property_is_used():
    # a 60 MB average is fine against the 512 MB default (limit 51 MB) but small against 1 GB
    size = 20000 * 60 * 1048576
    assert run(make_table_files(total_files_size=size)) == []
    table = make_table_files(
        total_files_size=size, target_file_size=1024 * 1048576, target_is_default=False
    )
    finding = only(table)
    assert finding.evidence["target_is_default"] is False
    assert finding.evidence["target_file_size"] == 1024 * 1048576
    assert "1024 MB target" in finding.message


# --- why compaction does not fix it ---------------------------------------------------------


def enabled(min_input_files=None, enabled=True):
    optimizer = make_optimizer("compaction", enabled=enabled, last_event=None)
    return dataclasses.replace(optimizer, min_input_files=min_input_files)


@pytest.mark.parametrize(
    "kwargs, reason, state",
    [
        ({"compaction": None}, "compaction-not-configured", "not_configured"),
        ({"compaction": enabled(enabled=False)}, "compaction-disabled", "disabled"),
        ({"last_operation": "replace"}, "compaction-not-keeping-up", "enabled"),
        ({"last_operation": "overwrite"}, "below-min-input-files", "enabled"),
        ({"last_operation": "delete"}, "compaction-not-keeping-up", "enabled"),
        ({"last_operation": None}, "compaction-not-keeping-up", "enabled"),
        ({"files_per_partition": 150.0}, "compaction-not-keeping-up", "enabled"),
        ({"files_per_partition": None}, "compaction-not-keeping-up", "enabled"),
        (
            {"compaction": enabled(min_input_files=200), "files_per_partition": 150.0},
            "below-min-input-files",
            "enabled",
        ),
    ],
    ids=[
        "not-configured",
        "disabled",
        "after-replace",
        "after-overwrite",
        "after-delete",
        "no-operation",
        "enough-files-per-partition",
        "no-partition-ratio",
        "custom-min-input-files",
    ],
)
def test_each_reason(kwargs, reason, state):
    finding = only(make_table_files(**kwargs))
    assert finding.evidence["reason"] == reason
    assert finding.evidence["compaction"] == state


def test_unknown_compaction_is_never_called_not_configured():
    finding = only(make_table_files(compaction=None, compaction_known=False))
    assert finding.evidence["reason"] == "compaction-unknown"
    assert finding.evidence["compaction"] == "unknown"
    assert "not configured" not in finding.message
    assert "could not be read" in finding.message


def test_compaction_snapshot_with_issues_is_unknown():
    issue = CollectIssue(
        "ListTableOptimizerRuns", "ThrottlingException", "example_db.example_table"
    )
    broken = dataclasses.replace(enabled(), collect_issues=(issue,))
    finding = only(make_table_files(compaction=broken))
    assert finding.evidence["reason"] == "compaction-unknown"


def test_remediation_by_reason():
    below = only(make_table_files()).remediation
    assert "minInputFiles" in below and "rewrite_data_files" in below
    assert "rewrite_data_files" in only(make_table_files(compaction=None)).remediation
    assert (
        "Enable the table's compaction optimizer"
        in only(make_table_files(compaction=enabled(enabled=False))).remediation
    )
    keeping_up = only(make_table_files(last_operation="replace")).remediation
    assert "run history" in keeping_up


# --- when nothing is reported ---------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"has_snapshot": False, "total_data_files": None, "total_files_size": None},
        {"total_data_files": None},
        {"total_files_size": None},
        {
            "collect_issues": (
                CollectIssue("GetObject", "AccessDenied", "example_db.example_table"),
            )
        },
    ],
    ids=["empty-table", "no-file-count", "no-size", "read-failed"],
)
def test_no_finding_without_totals_or_with_issues(kwargs):
    assert run(make_table_files(**kwargs)) == []


# --- text and evidence ----------------------------------------------------------------------


def test_evidence_has_no_paths_and_the_text_never_says_suspended():
    finding = only(make_table_files())
    assert set(finding.evidence) == {
        "total_data_files",
        "total_files_size",
        "avg_file_size",
        "target_file_size",
        "target_is_default",
        "files_per_partition",
        "min_input_files",
        "last_operation",
        "compaction",
        "reason",
    }
    for value in finding.evidence.values():
        assert "s3://" not in str(value) and "/" not in str(value)
    assert "suspend" not in (finding.message + finding.remediation).lower()


@pytest.mark.parametrize(
    "kwargs, field",
    [
        ({"max_avg_ratio": 0}, "max_avg_ratio"),
        ({"max_avg_ratio": 1}, "max_avg_ratio"),
        ({"min_files": 0}, "min_files"),
        ({"min_total_size_mb": -1}, "min_total_size_mb"),
    ],
)
def test_params_are_validated(kwargs, field):
    with pytest.raises(ValueError, match=field):
        SmallFilesParams(**kwargs)
