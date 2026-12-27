from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from glue_doctor.models import Finding, Severity


@dataclass(frozen=True)
class CheckSpec:
    """A registered check.

    `params_cls` is a dataclass whose fields are the check's TOML parameters; it validates
    itself in `__post_init__` (raising ValueError). Checks with `needs_runs=True` must expose a
    `history` field, used to decide how many runs the collector fetches. Checks with
    `needs_event_log_lifecycle=True` make the collector read the S3 lifecycle configuration
    of each Spark UI event-log bucket. Checks with `needs_catalog=True` make it scan the Data
    Catalog, and `subject` says which snapshots the check runs on. Checks with
    `needs_table_metadata=True` also make it read each Iceberg table's metadata file from S3.
    Checks with `needs_alerts=True` make it read the EventBridge rules, CloudWatch alarms and
    state machines that may alert on a failed job. A check with `enabled_by_default=False` runs
    only when its config enables it.
    """

    id: str
    description: str
    default_severity: Severity
    params_cls: type
    run: Callable[[Any, Any], list[Finding]]
    needs_runs: bool = False
    needs_event_log_lifecycle: bool = False
    needs_catalog: bool = False
    needs_table_metadata: bool = False
    needs_alerts: bool = False
    enabled_by_default: bool = True
    subject: str = "job"  # "job", "optimizer", "table" or "any" (every kind, collect-error)
