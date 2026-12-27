"""AWS clients, their read-only guard and most reads. Everything returned is immutable data.

The reads of the failure alert sources are in `alert_sources.py`, through the same clients.
"""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, NamedTuple

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

from glue_doctor import __version__
from glue_doctor.models import (
    SPARK_COMMANDS,
    CatalogScope,
    CatalogSnapshot,
    CollectIssue,
    EventLogs,
    JobSnapshot,
    LifecycleRule,
    OptimizerRun,
    OptimizerSnapshot,
    RunSample,
    TableFiles,
)
from glue_doctor.table_metadata import METADATA_SUFFIXES, MetadataError, decode, summarize
from glue_doctor.versions import parse_glue_version, resolve_timeout

ALLOWED_OPERATIONS = frozenset(
    {
        "GetJobs",
        "GetJobRuns",
        "GetDatabases",
        "GetTables",
        "BatchGetTableOptimizer",
        "ListTableOptimizerRuns",
    }
)
S3_ALLOWED_OPERATIONS = frozenset({"GetBucketLifecycleConfiguration", "GetObject"})
# GetObject is the only way to read a table's metadata file; it never reads anything else.
S3_KEY_SUFFIXES = {"GetObject": METADATA_SUFFIXES}
EVENTS_ALLOWED_OPERATIONS = frozenset({"ListRules", "ListTargetsByRule"})
CLOUDWATCH_ALLOWED_OPERATIONS = frozenset({"DescribeAlarms"})
STEPFUNCTIONS_ALLOWED_OPERATIONS = frozenset({"ListStateMachines", "DescribeStateMachine"})
METADATA_CAP = 64 * 1024 * 1024  # bytes read from one metadata file, raw and decompressed

# Glue-defined special arguments. User-defined arguments never enter a snapshot, so they cannot
# reach findings, evidence or logs.
SPECIAL_ARGS_ALLOWLIST = frozenset(
    {
        "--enable-metrics",
        "--enable-observability-metrics",
        "--enable-job-insights",
        "--enable-continuous-cloudwatch-log",
        "--enable-spark-ui",
        "--spark-event-logs-path",
        "--job-bookmark-option",
    }
)

MAX_WORKERS = 8
_BOTO_CONFIG = BotoConfig(
    retries={"mode": "adaptive", "max_attempts": 10},
    user_agent_extra=f"glue-doctor/{__version__}",
)


class ReadOnlyViolation(Exception):
    """An AWS operation outside the allowlist was attempted (a bug, never a user error)."""


class AuditAborted(Exception):
    """The audit cannot proceed (no credentials, GetJobs denied, no region); exit code 3."""


@dataclass(frozen=True)
class AwsContext:
    client: Any
    region: str
    account_id: str | None
    s3: Any = None
    events: Any = None
    cloudwatch: Any = None
    stepfunctions: Any = None


def _describe(exc: Exception) -> str:
    """A short, safe description of an AWS error; never includes the raw response."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "Unknown")
        return f"{exc.operation_name}: {code}"
    return f"{type(exc).__name__}: {exc}"


def _issue(operation: str, exc: Exception, target: str | None = None) -> CollectIssue:
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "Unknown")
    else:
        code = type(exc).__name__
    return CollectIssue(operation, code, target)


def install_read_only_guard(
    client: Any,
    service: str = "glue",
    allowed: frozenset[str] = ALLOWED_OPERATIONS,
    key_suffixes: dict[str, tuple[str, ...]] | None = None,
) -> None:
    """Block every operation outside `allowed`; `key_suffixes` also limits the S3 key of one."""
    rules = key_suffixes or {}

    def _guard(params: Any, model: Any, **kwargs: Any) -> None:
        if model.name not in allowed:
            raise ReadOnlyViolation(f"operation {model.name} is not allowed")
        suffixes = rules.get(model.name)
        if suffixes is not None and not str(params.get("Key", "")).endswith(suffixes):
            raise ReadOnlyViolation(f"operation {model.name} is not allowed on this key")

    client.meta.events.register(f"before-parameter-build.{service}.*", _guard)


def account_id_of(sts_client: Any) -> str | None:
    try:
        return sts_client.get_caller_identity()["Account"]
    except (BotoCoreError, ClientError):
        return None


def connect(profile: str | None, region: str | None) -> AwsContext:
    try:
        session = boto3.Session(profile_name=profile, region_name=region)
        region_name = session.region_name
        if not region_name:
            raise AuditAborted("no AWS region configured; pass --region or set AWS_DEFAULT_REGION")
        glue = session.client("glue", config=_BOTO_CONFIG)
        install_read_only_guard(glue)
        s3 = session.client("s3", config=_BOTO_CONFIG)
        install_read_only_guard(
            s3, service="s3", allowed=S3_ALLOWED_OPERATIONS, key_suffixes=S3_KEY_SUFFIXES
        )
        # The guard is registered under botocore's service ID, which is not always the client name.
        events = session.client("events", config=_BOTO_CONFIG)
        install_read_only_guard(events, "eventbridge", EVENTS_ALLOWED_OPERATIONS)
        cloudwatch = session.client("cloudwatch", config=_BOTO_CONFIG)
        install_read_only_guard(cloudwatch, "cloudwatch", CLOUDWATCH_ALLOWED_OPERATIONS)
        stepfunctions = session.client("stepfunctions", config=_BOTO_CONFIG)
        install_read_only_guard(stepfunctions, "sfn", STEPFUNCTIONS_ALLOWED_OPERATIONS)
        account_id = account_id_of(session.client("sts"))
    except (BotoCoreError, ValueError) as exc:  # e.g. ProfileNotFound or an invalid endpoint
        raise AuditAborted(_describe(exc)) from exc
    return AwsContext(
        client=glue,
        region=region_name,
        account_id=account_id,
        s3=s3,
        events=events,
        cloudwatch=cloudwatch,
        stepfunctions=stepfunctions,
    )


def build_snapshot(raw: dict[str, Any]) -> JobSnapshot:
    version = parse_glue_version(raw.get("GlueVersion"))
    timeout, source = resolve_timeout(raw.get("Timeout"), version)
    arguments = raw.get("DefaultArguments") or {}
    return JobSnapshot(
        name=raw["Name"],
        command=(raw.get("Command") or {}).get("Name", ""),
        glue_version=version,
        timeout_min_effective=timeout,
        timeout_source=source,
        special_args={k: v for k, v in arguments.items() if k in SPECIAL_ARGS_ALLOWLIST},
    )


def _to_run(raw: dict[str, Any]) -> RunSample:
    return RunSample(
        state=raw.get("JobRunState", ""),
        started_on=raw.get("StartedOn"),
        execution_seconds=int(raw.get("ExecutionTime", 0)),
        timeout_min=raw.get("Timeout"),
    )


def _fetch_jobs(client: Any) -> Iterator[dict[str, Any]]:
    for page in client.get_paginator("get_jobs").paginate():
        yield from page["Jobs"]


def _fetch_runs(client: Any, job_name: str, wanted: int) -> tuple[RunSample, ...]:
    """Newest-first runs; stops once `wanted` SUCCEEDED runs have been seen.

    Counting only SUCCEEDED runs is enough for every check: each of them needs at most `wanted`
    runs in SUCCEEDED (and, for the tight-timeout check, TIMEOUT) state, and a SUCCEEDED run also
    counts as one of those. TIMEOUT runs alone must not end the paging.
    """
    runs: list[RunSample] = []
    succeeded = 0
    paginator = client.get_paginator("get_job_runs")
    for page in paginator.paginate(JobName=job_name, PaginationConfig={"PageSize": 200}):
        for raw in page["JobRuns"]:
            run = _to_run(raw)
            runs.append(run)
            if run.state == "SUCCEEDED":
                succeeded += 1
        if succeeded >= wanted:
            break
    return tuple(runs)


def _collect_one(client: Any, raw: dict[str, Any], wanted_runs: int) -> JobSnapshot:
    snapshot = build_snapshot(raw)
    if wanted_runs <= 0:
        return snapshot
    try:
        return replace(snapshot, runs=_fetch_runs(client, snapshot.name, wanted_runs))
    except (BotoCoreError, ClientError) as exc:
        return replace(snapshot, collect_issues=(_issue("GetJobRuns", exc),))


def event_log_target(job: JobSnapshot) -> tuple[str, str] | None:
    """The (bucket, prefix) where a Spark job writes its UI event logs, if it does.

    The prefix is empty for the bucket root and otherwise ends with "/", because Glue writes the
    files inside that location.
    """
    if job.command not in SPARK_COMMANDS:
        return None
    if job.special_args.get("--enable-spark-ui", "").strip().lower() != "true":
        return None
    path = job.special_args.get("--spark-event-logs-path", "").strip()
    if not path.startswith("s3://"):
        return None
    bucket, _, prefix = path[len("s3://") :].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, prefix


def parse_lifecycle_rules(raw_rules: list[dict[str, Any]]) -> tuple[LifecycleRule, ...]:
    """Reduce S3 lifecycle rules to the facts needed to decide whether logs are expired."""
    parsed = []
    for raw in raw_rules:
        flt = raw.get("Filter") or {}
        both = flt.get("And") or {}
        expiration = raw.get("Expiration") or {}
        parsed.append(
            LifecycleRule(
                enabled=raw.get("Status") == "Enabled",
                prefix=flt.get("Prefix") or both.get("Prefix") or raw.get("Prefix") or "",
                expires=expiration.get("Days") is not None or expiration.get("Date") is not None,
                scoped=any(k in flt for k in ("Tag", "ObjectSizeGreaterThan", "ObjectSizeLessThan"))
                or any(k in both for k in ("Tags", "ObjectSizeGreaterThan", "ObjectSizeLessThan")),
            )
        )
    return tuple(parsed)


def _fetch_lifecycle(s3_client: Any, bucket: str) -> tuple[LifecycleRule, ...] | CollectIssue:
    operation = "GetBucketLifecycleConfiguration"
    try:
        response = s3_client.get_bucket_lifecycle_configuration(Bucket=bucket)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "NoSuchLifecycleConfiguration":
            return ()
        return _issue(operation, exc, bucket)
    except BotoCoreError as exc:
        return _issue(operation, exc, bucket)
    except ReadOnlyViolation as exc:
        # For a bucket in another region, botocore's redirector calls HeadBucket when the redirect
        # does not name the region. The guard blocks it (the allowlist stays strict); that bucket
        # is reported as unreadable instead of failing the whole audit. Any other violation is a
        # bug and must surface.
        if "HeadBucket" in str(exc):
            return CollectIssue(operation, "BucketRegionUnresolved", bucket)
        raise
    return parse_lifecycle_rules(response.get("Rules", []))


def _attach_event_logs(snapshots: list[JobSnapshot], s3_client: Any) -> list[JobSnapshot]:
    targets = {snapshot.name: event_log_target(snapshot) for snapshot in snapshots}
    buckets = sorted({target[0] for target in targets.values() if target})
    if not buckets:
        return snapshots
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        fetched = pool.map(lambda bucket: _fetch_lifecycle(s3_client, bucket), buckets)
        results = dict(zip(buckets, fetched, strict=True))
    attached = []
    for snapshot in snapshots:
        target = targets[snapshot.name]
        if target is None:
            attached.append(snapshot)
            continue
        bucket, prefix = target
        result = results[bucket]
        if isinstance(result, CollectIssue):
            attached.append(
                replace(
                    snapshot,
                    event_logs=EventLogs(bucket, prefix, None),
                    collect_issues=(*snapshot.collect_issues, result),
                )
            )
        else:
            attached.append(replace(snapshot, event_logs=EventLogs(bucket, prefix, result)))
    return attached


def collect_snapshots(
    client: Any,
    job_filter: Callable[[str], bool],
    wanted_runs: int,
    s3_client: Any = None,
) -> list[JobSnapshot]:
    try:
        raw_jobs = [job for job in _fetch_jobs(client) if job_filter(job["Name"])]
    except (BotoCoreError, ClientError) as exc:
        raise AuditAborted(_describe(exc)) from exc
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        snapshots = list(pool.map(lambda raw: _collect_one(client, raw, wanted_runs), raw_jobs))
    if s3_client is not None:
        snapshots = _attach_event_logs(snapshots, s3_client)
    return snapshots


OPTIMIZER_TYPES = ("compaction", "retention", "orphan_file_deletion")
BATCH_LIMIT = 20  # BatchGetTableOptimizer accepts at most 20 entries per call
HISTORY_FLOOR = 10  # runs kept for a failing optimizer, so a streak can be reported up to this


def _list_databases(client: Any) -> list[dict[str, Any]]:
    return [
        database
        for page in client.get_paginator("get_databases").paginate()
        for database in page["DatabaseList"]
    ]


class IcebergTable(NamedTuple):
    database: str
    table: str
    catalog_id: str | None
    metadata_location: str | None


def _iceberg_tables(
    client: Any, database: dict[str, Any], default_catalog_id: str | None = None
) -> tuple[list[IcebergTable], CollectIssue | None]:
    """The Iceberg tables of one database, or the read failure."""
    name = database["Name"]
    found: list[IcebergTable] = []
    try:
        for page in client.get_paginator("get_tables").paginate(DatabaseName=name):
            for table in page["TableList"]:
                if (table.get("Parameters") or {}).get("table_type", "").upper() == "ICEBERG":
                    catalog_id = (
                        table.get("CatalogId") or database.get("CatalogId") or default_catalog_id
                    )
                    location = (table.get("Parameters") or {}).get("metadata_location")
                    found.append(IcebergTable(name, table["Name"], catalog_id, location))
    except (BotoCoreError, ClientError) as exc:
        return [], _issue("GetTables", exc, name)
    return found, None


def _to_optimizer_run(raw: dict[str, Any], now: datetime) -> OptimizerRun:
    ended = raw.get("endTimestamp") or raw.get("startTimestamp")
    return OptimizerRun(
        event_type=str(raw.get("eventType", "")).lower(),
        ended_on=ended,
        age_days=(now - ended).days if ended else None,
        has_error=bool(raw.get("error")),
    )


def _batch_get(
    client: Any, entries: list[dict[str, str]], now: datetime
) -> tuple[list[OptimizerSnapshot], CollectIssue | None]:
    """One BatchGetTableOptimizer call: the configured optimizers, or the whole-call failure."""
    try:
        response = client.batch_get_table_optimizer(Entries=entries)
    except (BotoCoreError, ClientError) as exc:
        return [], _issue("BatchGetTableOptimizer", exc, "catalog")
    snapshots = []
    for item in response.get("TableOptimizers", []):
        optimizer = item.get("tableOptimizer") or {}
        last = optimizer.get("lastRun")
        configuration = optimizer.get("configuration") or {}
        compaction = (configuration.get("compactionConfiguration") or {}).get(
            "icebergConfiguration"
        ) or {}
        snapshots.append(
            OptimizerSnapshot(
                database=item["databaseName"],
                table=item["tableName"],
                optimizer_type=optimizer.get("type", ""),
                enabled=bool(configuration.get("enabled")),
                last_run=_to_optimizer_run(last, now) if last else None,
                min_input_files=compaction.get("minInputFiles"),
            )
        )
    for failure in response.get("Failures", []):
        code = (failure.get("error") or {}).get("ErrorCode", "Unknown")
        if code == "EntityNotFoundException":
            continue  # the optimizer is simply not configured for that table
        snapshots.append(
            OptimizerSnapshot(
                database=failure["databaseName"],
                table=failure["tableName"],
                optimizer_type=failure.get("type", ""),
                enabled=False,
                last_run=None,
                collect_issues=(
                    CollectIssue(
                        "BatchGetTableOptimizer",
                        code,
                        f"{failure['databaseName']}.{failure['tableName']}",
                    ),
                ),
            )
        )
    return snapshots, None


def _history(
    client: Any, optimizer: OptimizerSnapshot, catalog_id: str | None, limit: int, now: datetime
) -> OptimizerSnapshot:
    """Read the run history of a failing optimizer; the API ordering is not trusted."""
    try:
        owner = {"CatalogId": catalog_id} if catalog_id else {}
        runs = [
            run
            for page in client.get_paginator("list_table_optimizer_runs").paginate(
                **owner,
                DatabaseName=optimizer.database,
                TableName=optimizer.table,
                Type=optimizer.optimizer_type,
            )
            for run in page["TableOptimizerRuns"]
        ]
    except (BotoCoreError, ClientError) as exc:
        issue = _issue("ListTableOptimizerRuns", exc, optimizer.resource)
        return replace(optimizer, collect_issues=(*optimizer.collect_issues, issue))
    epoch = datetime.min.replace(tzinfo=UTC)
    runs.sort(key=lambda r: r.get("startTimestamp") or epoch, reverse=True)
    return replace(optimizer, recent_runs=tuple(_to_optimizer_run(r, now) for r in runs[:limit]))


def _read_table_files(
    s3_client: Any,
    table: IcebergTable,
    compaction: OptimizerSnapshot | None,
    compaction_known: bool,
) -> TableFiles:
    """Read one table's current metadata file; a failure is an issue on the table, never raised."""
    resource = f"{table.database}.{table.table}"
    base = TableFiles(
        table.database, table.table, compaction=compaction, compaction_known=compaction_known
    )

    def failed(operation: str, code: str) -> TableFiles:
        return replace(base, collect_issues=(CollectIssue(operation, code, resource),))

    location = table.metadata_location
    if not location:
        return failed("ReadTableMetadata", "NoMetadataLocation")
    bucket, _, key = location.removeprefix("s3://").partition("/")
    if not location.startswith("s3://") or not bucket or not key.endswith(METADATA_SUFFIXES):
        return failed("ReadTableMetadata", "UnsupportedLocation")
    try:
        raw = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read(METADATA_CAP + 1)
    except (BotoCoreError, ClientError) as exc:
        issue = _issue("GetObject", exc, resource)
        return replace(base, collect_issues=(issue,))
    except ReadOnlyViolation as exc:
        if "HeadBucket" in str(exc):  # same cross-region case as the lifecycle read
            return failed("GetObject", "BucketRegionUnresolved")
        raise
    try:
        summary = summarize(decode(raw, METADATA_CAP))
    except MetadataError as exc:
        return failed("ReadTableMetadata", exc.code)
    return replace(base, **summary)


def _merge_scopes(issues: list[CollectIssue]) -> tuple[CatalogScope, ...]:
    grouped: dict[str, list[CollectIssue]] = {}
    for issue in issues:
        bucket = grouped.setdefault(issue.target or "catalog", [])
        if issue not in bucket:
            bucket.append(issue)
    return tuple(CatalogScope(resource, tuple(found)) for resource, found in grouped.items())


def collect_catalog(
    client: Any,
    database_filter: Callable[[str], bool],
    min_failures: int,
    now: datetime | None = None,
    default_catalog_id: str | None = None,
    s3_client: Any = None,
) -> CatalogSnapshot:
    """Scan the Data Catalog for Iceberg tables and read their configured optimizers.

    With an `s3_client` it also reads each table's current metadata file (see `TableFiles`).

    An unexpected error becomes a catalog issue, so the job results already collected are kept.
    A read-only guard violation is never swallowed.
    """
    try:
        return _scan_catalog(
            client, database_filter, min_failures, now, default_catalog_id, s3_client
        )
    except ReadOnlyViolation:
        raise
    except Exception as exc:
        issue = CollectIssue("CatalogScan", type(exc).__name__, "catalog")
        return CatalogSnapshot((), _merge_scopes([issue]), 0)


def _scan_catalog(
    client: Any,
    database_filter: Callable[[str], bool],
    min_failures: int,
    now: datetime | None,
    default_catalog_id: str | None,
    s3_client: Any,
) -> CatalogSnapshot:
    now = now or datetime.now(UTC)
    limit = max(min_failures, HISTORY_FLOOR)
    issues: list[CollectIssue] = []
    try:
        databases = [d for d in _list_databases(client) if database_filter(d["Name"])]
    except (BotoCoreError, ClientError) as exc:
        return CatalogSnapshot((), _merge_scopes([_issue("GetDatabases", exc, "catalog")]), 0)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        listed = list(
            pool.map(lambda db: _iceberg_tables(client, db, default_catalog_id), databases)
        )
        tables: list[IcebergTable] = []
        for found, issue in listed:
            tables.extend(found)
            if issue is not None:
                issues.append(issue)
        catalog_ids = {(t.database, t.table): t.catalog_id for t in tables}
        entries = [
            {
                **({"catalogId": t.catalog_id} if t.catalog_id else {}),
                "databaseName": t.database,
                "tableName": t.table,
                "type": kind,
            }
            for t in tables
            for kind in OPTIMIZER_TYPES
        ]
        chunks = [entries[i : i + BATCH_LIMIT] for i in range(0, len(entries), BATCH_LIMIT)]
        optimizers: list[OptimizerSnapshot] = []
        unread: set[tuple[str, str]] = set()  # tables with an entry in a failed batch call
        results = pool.map(lambda c: _batch_get(client, c, now), chunks)
        for chunk, (found, call_issue) in zip(chunks, results, strict=True):
            optimizers.extend(found)
            if call_issue is not None:
                issues.append(call_issue)
                unread.update((e["databaseName"], e["tableName"]) for e in chunk)
        suspects = [
            o for o in optimizers if o.last_run is not None and o.last_run.event_type == "failed"
        ]
        refreshed = dict(
            zip(
                [id(o) for o in suspects],
                pool.map(
                    lambda o: _history(
                        client, o, catalog_ids.get((o.database, o.table)), limit, now
                    ),
                    suspects,
                ),
                strict=True,
            )
        )
    optimizers = [refreshed.get(id(o), o) for o in optimizers]
    audited = len(tables) - len(unread)
    files: list[TableFiles] = []
    if s3_client is not None:
        compactions = {
            (o.database, o.table): o for o in optimizers if o.optimizer_type == "compaction"
        }

        def read(table: IcebergTable) -> TableFiles:
            compaction = compactions.get((table.database, table.table))
            known = (table.database, table.table) not in unread and not (
                compaction and compaction.collect_issues
            )
            return _read_table_files(s3_client, table, compaction, known)

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            files = list(pool.map(read, tables))
    return CatalogSnapshot(tuple(optimizers), _merge_scopes(issues), audited, tuple(files))
