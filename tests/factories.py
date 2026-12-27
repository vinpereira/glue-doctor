from typing import Any

from glue_doctor.models import (
    Alarm,
    AlarmMetric,
    CollectIssue,
    EventLogs,
    EventRule,
    JobAlerts,
    JobSnapshot,
    OptimizerRun,
    OptimizerSnapshot,
    RunSample,
    TableFiles,
)

OBSERVABLE_ARGS = {
    "--enable-job-insights": "true",
    "--enable-metrics": "true",
    "--enable-continuous-cloudwatch-log": "true",
}


def make_run(state: str = "SUCCEEDED", seconds: int = 600, timeout_min: int | None = None):
    return RunSample(
        state=state, started_on=None, execution_seconds=seconds, timeout_min=timeout_min
    )


def make_job(
    name: str = "example-job",
    command: str = "glueetl",
    glue_version: tuple[int, int] | None = (5, 1),
    timeout: int = 480,
    timeout_source: str = "explicit",
    special_args: dict[str, str] | None = None,
    runs: list[RunSample] | tuple[RunSample, ...] | None = None,
    collect_issues: tuple[CollectIssue, ...] = (),
    event_logs: EventLogs | None = None,
    alerts: JobAlerts | None = None,
) -> JobSnapshot:
    return JobSnapshot(
        name=name,
        command=command,
        glue_version=glue_version,
        timeout_min_effective=timeout,
        timeout_source=timeout_source,
        special_args=dict(OBSERVABLE_ARGS) if special_args is None else special_args,
        runs=None if runs is None else tuple(runs),
        collect_issues=collect_issues,
        event_logs=event_logs,
        alerts=alerts,
    )


def make_rule(
    name: str = "example-rule",
    enabled: bool = True,
    pattern: dict[str, Any] | None = None,
    targets: int | None = 1,
) -> EventRule:
    """An EventBridge rule; by default it alerts on every failed or timed-out Glue run."""
    if pattern is None:
        pattern = {
            "source": ["aws.glue"],
            "detail-type": ["Glue Job State Change"],
            "detail": {"state": ["FAILED", "TIMEOUT"]},
        }
    return EventRule(name=name, enabled=enabled, pattern=pattern, target_count=targets)


def make_alarm(name: str = "example-alarm", job: str = "example-job", **overrides: Any) -> Alarm:
    """A notifying alarm on the job's glue.error.ALL metric; `overrides` replace Alarm fields."""
    dimensions = {
        "JobName": job,
        "JobRunId": "ALL",
        "Type": "count",
        "ObservabilityGroup": "error",
    }
    fields: dict[str, Any] = {
        "name": name,
        "arn": f"arn:aws:cloudwatch:eu-central-1:123456789012:alarm:{name}",
        "actions_enabled": True,
        "has_actions": True,
        "metrics": (AlarmMetric("Glue", "glue.error.ALL", dimensions),),
    }
    return Alarm(**(fields | overrides))


def make_optimizer(
    optimizer_type: str = "retention",
    database: str = "example_db",
    table: str = "example_table",
    enabled: bool = True,
    last_event: str | None = "completed",
    age_days: int | None = 1,
    recent: tuple[str, ...] | None = None,
    has_error: bool = False,
    collect_issues: tuple[CollectIssue, ...] = (),
) -> OptimizerSnapshot:
    """`recent` lists event types newest first; `last_event=None` means the optimizer never ran."""
    last_run = None
    if last_event is not None:
        last_run = OptimizerRun(last_event, None, age_days, has_error)
    recent_runs = None
    if recent is not None:
        recent_runs = tuple(OptimizerRun(e, None, age_days, has_error) for e in recent)
    return OptimizerSnapshot(
        database=database,
        table=table,
        optimizer_type=optimizer_type,
        enabled=enabled,
        last_run=last_run,
        recent_runs=recent_runs,
        collect_issues=collect_issues,
    )


def make_table_files(
    database: str = "example_db",
    table: str = "example_table",
    has_snapshot: bool = True,
    total_data_files: int | None = 20000,
    total_files_size: int | None = 20000 * 102400,
    target_file_size: int = 536870912,
    target_is_default: bool = True,
    files_per_partition: float | None = 1.0,
    last_operation: str | None = "append",
    compaction: OptimizerSnapshot | None = "enabled",
    compaction_known: bool = True,
    collect_issues: tuple[CollectIssue, ...] = (),
) -> TableFiles:
    """`compaction="enabled"` builds an enabled compaction optimizer; pass None for none."""
    if compaction == "enabled":
        compaction = make_optimizer("compaction", database=database, table=table, last_event=None)
    return TableFiles(
        database=database,
        table=table,
        has_snapshot=has_snapshot,
        total_data_files=total_data_files,
        total_files_size=total_files_size,
        target_file_size=target_file_size,
        target_is_default=target_is_default,
        files_per_partition=files_per_partition,
        last_operation=last_operation,
        compaction=compaction,
        compaction_known=compaction_known,
        collect_issues=collect_issues,
    )
