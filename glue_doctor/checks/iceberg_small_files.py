from dataclasses import dataclass

from glue_doctor.checks.base import CheckSpec
from glue_doctor.models import Finding, Severity, TableFiles

CHECK_ID = "iceberg-small-files"
DEFAULT_MIN_INPUT_FILES = 100  # Glue's default for the compaction optimizer's minInputFiles
_MB = 1048576


@dataclass(frozen=True)
class SmallFilesParams:
    max_avg_ratio: float = 0.1
    min_files: int = 1000
    min_total_size_mb: int = 1024  # tables smaller than this are not worth compacting

    def __post_init__(self) -> None:
        if not 0 < self.max_avg_ratio < 1:
            raise ValueError("max_avg_ratio must be greater than 0 and less than 1")
        if self.min_files < 1:
            raise ValueError("min_files must be at least 1")
        if self.min_total_size_mb < 0:
            raise ValueError("min_total_size_mb must not be negative")


_REMEDIATION = {
    "compaction-not-configured": (
        "Enable Data Catalog compaction for the table, or compact it from the writing engine "
        "(rewrite_data_files)"
    ),
    "compaction-disabled": "Enable the table's compaction optimizer",
    "below-min-input-files": (
        "Lower minInputFiles in the compaction configuration, write fewer and larger files "
        "(coarser partitions or larger commits), or run rewrite_data_files"
    ),
    "compaction-not-keeping-up": (
        "Check the compaction optimizer's run history and the writers' file sizes"
    ),
    "compaction-unknown": (
        "Check the compaction optimizer's run history and the writers' file sizes"
    ),
}


def _explain(table: TableFiles) -> tuple[str, str, str, int | None]:
    """The reason compaction does not fix the table: (reason, state, message clause, minInputFiles)."""
    compaction = table.compaction
    if (compaction is None and not table.compaction_known) or (
        compaction is not None and compaction.collect_issues
    ):
        return "compaction-unknown", "unknown", "compaction state could not be read", None
    if compaction is None:
        return "compaction-not-configured", "not_configured", "compaction is not configured", None
    minimum = compaction.min_input_files or DEFAULT_MIN_INPUT_FILES
    if not compaction.enabled:
        return "compaction-disabled", "disabled", "compaction is disabled", minimum
    # files per partition describes the writers after an append or a partition overwrite, but
    # not after a compaction (replace) or a delete
    per_partition = table.files_per_partition
    written = table.last_operation in ("append", "overwrite")
    if written and per_partition is not None and per_partition < minimum:
        clause = (
            f"each write adds about {round(per_partition, 1):g} file(s) per partition, "
            f"below minInputFiles ({minimum}), so compaction never starts"
        )
        return "below-min-input-files", "enabled", clause, minimum
    return (
        "compaction-not-keeping-up",
        "enabled",
        "compaction is enabled but files stay small",
        minimum,
    )


def check_small_files(table: TableFiles, params: SmallFilesParams) -> list[Finding]:
    files, size = table.total_data_files, table.total_files_size
    if not table.has_snapshot or table.collect_issues or files is None or size is None:
        return []
    if files < params.min_files or size < params.min_total_size_mb * _MB:
        return []
    average = size / files
    if average >= params.max_avg_ratio * table.target_file_size:
        return []
    reason, state, clause, minimum = _explain(table)
    message = (
        f"{table.resource}: {files:,} data files averaging {average / _MB:.1f} MB, "
        f"{average / table.target_file_size * 100:.2f}% of the "
        f"{table.target_file_size / _MB:g} MB target; {clause}"
    )
    return [
        Finding(
            check_id=CHECK_ID,
            severity=Severity.WARNING,
            resource_type="table",
            resource=table.resource,
            message=message,
            remediation=_REMEDIATION[reason],
            evidence={
                "total_data_files": files,
                "total_files_size": size,
                "avg_file_size": round(average),
                "target_file_size": table.target_file_size,
                "target_is_default": table.target_is_default,
                "files_per_partition": table.files_per_partition,
                "min_input_files": minimum,
                "last_operation": table.last_operation,
                "compaction": state,
                "reason": reason,
            },
        )
    ]


ICEBERG_SMALL_FILES = CheckSpec(
    id=CHECK_ID,
    description="Iceberg tables whose data files are far below the target size (disabled by default)",
    default_severity=Severity.WARNING,
    params_cls=SmallFilesParams,
    run=check_small_files,
    needs_catalog=True,
    needs_table_metadata=True,
    enabled_by_default=False,
    subject="table",
)
