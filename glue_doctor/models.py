from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

SPARK_COMMANDS = frozenset({"glueetl", "gluestreaming"})
ALERT_STATES = ("FAILED", "TIMEOUT")  # the run states a failure alert should cover


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"

    @property
    def rank(self) -> int:
        return _RANK[self.value]


_RANK = {"info": 1, "warning": 2, "error": 3}


@dataclass(frozen=True)
class RunSample:
    state: str
    started_on: datetime | None
    execution_seconds: int
    timeout_min: int | None


@dataclass(frozen=True)
class CollectIssue:
    operation: str
    code: str
    target: str | None = None  # the bucket, database or "database.table" where the read failed


@dataclass(frozen=True)
class LifecycleRule:
    """One S3 lifecycle rule, reduced to what matters for expiring Spark UI event logs."""

    enabled: bool
    prefix: str  # empty means the whole bucket
    expires: bool  # removes current objects (Expiration with Days or Date)
    scoped: bool  # filtered by tag or object size, so it reaches only part of the objects


@dataclass(frozen=True)
class EventLogs:
    """Where a job writes its Spark UI event logs and which lifecycle rules apply there.

    `rules` is None when the bucket could not be read (the job also has a CollectIssue) and an
    empty tuple when the bucket has no lifecycle configuration.
    """

    bucket: str
    prefix: str  # empty for the bucket root, otherwise ends with "/"
    rules: tuple[LifecycleRule, ...] | None


@dataclass(frozen=True)
class EventRule:
    """An EventBridge rule. `target_count` is None when its targets were not read."""

    name: str
    enabled: bool
    pattern: dict[str, Any]
    target_count: int | None = None
    managed: bool = False  # created by an AWS service, not by the user


@dataclass(frozen=True)
class AlarmMetric:
    namespace: str
    name: str
    dimensions: dict[str, str]


@dataclass(frozen=True)
class Alarm:
    """A CloudWatch metric or composite alarm, reduced to what decides whether it alerts."""

    name: str
    arn: str
    actions_enabled: bool
    has_actions: bool
    metrics: tuple[AlarmMetric, ...] = ()
    queries: tuple[str, ...] = ()  # Metrics Insights queries
    rule: str | None = None  # the AlarmRule of a composite alarm


@dataclass(frozen=True)
class StateMachine:
    """A state machine and the Glue jobs it runs and waits for."""

    arn: str
    glue_jobs: frozenset[str]


@dataclass(frozen=True)
class AlertSources:
    """Everything that may alert on a failure. `complete` is False when a source was not read."""

    region: str
    account_id: str | None
    rules: tuple[EventRule, ...] = ()
    alarms: tuple[Alarm, ...] = ()
    machines: tuple[StateMachine, ...] = ()
    complete: bool = True


@dataclass(frozen=True)
class NotCounted:
    """An alert that watches the job but cannot notify anybody."""

    kind: str  # "rule" or "alarm"
    name: str
    reason: str  # disabled, no-targets, no-actions or actions-disabled


@dataclass(frozen=True)
class JobAlerts:
    """Which ALERT_STATES of one job are alerted on, and which could not be determined.

    `silent_alarms` are failure alarms that can never receive data; they are listed only when no
    failure alarm of the job works.
    """

    covered: frozenset[str] = frozenset()
    covered_by: tuple[str, ...] = ()  # cloudwatch, eventbridge, step-functions
    undetermined: frozenset[str] = frozenset()
    silent_alarms: tuple[str, ...] = ()
    silent_reason: str | None = None  # not-spark, glue-version, dimensions or metrics-off
    not_counted: tuple[NotCounted, ...] = ()
    unresolved: tuple[CollectIssue, ...] = ()


@dataclass(frozen=True)
class AlertScope:
    """Account-level failures while reading the alert sources, reported once and not per job."""

    collect_issues: tuple[CollectIssue, ...]
    resource: str = "alerts"


@dataclass(frozen=True)
class JobSnapshot:
    name: str
    command: str
    glue_version: tuple[int, int] | None
    timeout_min_effective: int
    timeout_source: str
    special_args: dict[str, str]
    runs: tuple[RunSample, ...] | None = None
    collect_issues: tuple[CollectIssue, ...] = ()
    event_logs: EventLogs | None = None
    alerts: JobAlerts | None = None  # None when the alert sources were not read


@dataclass(frozen=True)
class Finding:
    check_id: str
    severity: Severity
    resource_type: str  # "job", "table", "catalog" or "account"
    resource: str  # a job name, "database.table", "catalog" / a database name, or "alerts"
    message: str
    remediation: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OptimizerRun:
    """One run of a table optimizer. `age_days` is computed at collection time."""

    event_type: str  # lowercase: starting, in_progress, completed, failed
    ended_on: datetime | None
    age_days: int | None
    has_error: bool


@dataclass(frozen=True)
class OptimizerSnapshot:
    """A configured table optimizer. `recent_runs` (newest first) is only read for suspects."""

    database: str
    table: str
    optimizer_type: str  # compaction, retention or orphan_file_deletion
    enabled: bool
    last_run: OptimizerRun | None
    recent_runs: tuple[OptimizerRun, ...] | None = None
    min_input_files: int | None = None  # compaction only: minInputFiles when configured
    collect_issues: tuple[CollectIssue, ...] = ()

    @property
    def resource(self) -> str:
        return f"{self.database}.{self.table}"


@dataclass(frozen=True)
class CatalogScope:
    """A catalog-level read failure: `resource` is "catalog" or a database name."""

    resource: str
    collect_issues: tuple[CollectIssue, ...]


@dataclass(frozen=True)
class TableFiles:
    """What the current metadata file of one Iceberg table says about its data files.

    `compaction` is the table's compaction optimizer (None when none is configured); when
    `compaction_known` is False its state could not be read, so None does not mean "not configured".
    """

    database: str
    table: str
    has_snapshot: bool = False
    total_data_files: int | None = None
    total_files_size: int | None = None
    target_file_size: int = 536870912
    target_is_default: bool = True
    files_per_partition: float | None = None  # added files / changed partitions of the last write
    last_operation: str | None = None
    compaction: OptimizerSnapshot | None = None
    compaction_known: bool = True
    collect_issues: tuple[CollectIssue, ...] = ()

    @property
    def resource(self) -> str:
        return f"{self.database}.{self.table}"


@dataclass(frozen=True)
class CatalogSnapshot:
    optimizers: tuple[OptimizerSnapshot, ...]
    scopes: tuple[CatalogScope, ...]
    tables_audited: int
    tables: tuple[TableFiles, ...] = ()
