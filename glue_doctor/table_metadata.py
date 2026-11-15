"""Decode an Iceberg table's current metadata file into the few numbers the audit needs.

Pure functions, no AWS. A `MetadataError` carries the `CollectIssue` code the collector reports.
"""

import gzip
import io
import json
from typing import Any

METADATA_SUFFIXES = (".metadata.json", ".metadata.json.gz")
DEFAULT_TARGET_FILE_SIZE = 536870912  # 512 MB, Iceberg's default write.target-file-size-bytes
_GZIP_MAGIC = b"\x1f\x8b"
_TARGET_PROPERTY = "write.target-file-size-bytes"


class MetadataError(Exception):
    """The metadata file cannot be assessed; `code` is the collect-error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def decode(raw: bytes, cap: int) -> dict[str, Any]:
    """Parse a metadata file body (plain or GZIP), refusing more than `cap` bytes of either."""
    if len(raw) > cap:
        raise MetadataError("MetadataTooLarge")
    if raw[:2] == _GZIP_MAGIC:
        try:
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read(cap + 1)
        except (OSError, EOFError) as exc:
            raise MetadataError("InvalidMetadata") from exc
        if len(raw) > cap:
            raise MetadataError("MetadataTooLarge")
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise MetadataError("InvalidMetadata") from exc
    if not isinstance(document, dict):
        raise MetadataError("InvalidMetadata")
    return document


def _count(summary: dict[str, Any], key: str) -> int | None:
    """A snapshot summary value (a string by spec) as a non-negative int, or None."""
    try:
        value = int(summary[key])
    except (KeyError, TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _target_file_size(properties: Any) -> tuple[int, bool]:
    try:
        size = int((properties or {})[_TARGET_PROPERTY])
    except (KeyError, TypeError, ValueError):
        return DEFAULT_TARGET_FILE_SIZE, True
    return (size, False) if size > 0 else (DEFAULT_TARGET_FILE_SIZE, True)


def summarize(metadata: dict[str, Any]) -> dict[str, Any]:
    """The current snapshot's totals and the table's target file size."""
    target, target_is_default = _target_file_size(metadata.get("properties"))
    result: dict[str, Any] = {
        "has_snapshot": False,
        "total_data_files": None,
        "total_files_size": None,
        "target_file_size": target,
        "target_is_default": target_is_default,
        "files_per_partition": None,
        "last_operation": None,
    }
    current = metadata.get("current-snapshot-id")
    if current is None or current == -1:
        return result
    snapshot = next(
        (s for s in metadata.get("snapshots") or [] if s.get("snapshot-id") == current), None
    )
    if snapshot is None:
        raise MetadataError("InvalidMetadata")
    summary = snapshot.get("summary") or {}
    if "total-data-files" not in summary or "total-files-size" not in summary:
        raise MetadataError("SummaryMetricsMissing")
    files, size = _count(summary, "total-data-files"), _count(summary, "total-files-size")
    if files is None or size is None:
        raise MetadataError("InvalidMetadata")
    added, partitions = (
        _count(summary, "added-data-files"),
        _count(summary, "changed-partition-count"),
    )
    result.update(
        has_snapshot=True,
        total_data_files=files,
        total_files_size=size,
        files_per_partition=added / partitions if added is not None and partitions else None,
        last_operation=summary.get("operation"),
    )
    return result
