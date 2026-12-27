# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.5.0] - 2026-12-27

### Breaking

- `resource_type` in the JSON report can now be `account`, used by the `collect-error` findings of
  the account's alert sources (resource `alerts`). `schema_version` stays 2; a consumer that
  validates reports against its own copy of `report-v2.json` must update that copy.

### Added

- `missing-failure-alarm` check: reports jobs whose failures reach no working alert, that is, no
  EventBridge rule, CloudWatch alarm on `glue.error.ALL`, or state machine with a failure alert
  covers them. `warning` when `FAILED` is uncovered, `info` when only `TIMEOUT` is. An alert that
  exists but does not work (disabled, no targets, no action) is named in the message.
- `failure-alarm-no-data` check: reports jobs whose alarm on `glue.error.ALL` can never receive data
  (`metrics-off`, `not-spark`, `glue-version` or `dimensions` in the evidence). `warning`, or `info`
  when another alert covers the job's failures.
- `[checks.missing-failure-alarm] step_functions` (default `true`): set it to `false` to make no Step
  Functions call and not count state machines as alerts.
- `account` as a `resource_type` in `[[suppress]]`.

### Changed

- The two checks are enabled by default and need five new permissions: `events:ListRules`,
  `events:ListTargetsByRule`, `cloudwatch:DescribeAlarms`, `states:ListStateMachines` and
  `states:DescribeStateMachine` (plus `kms:Decrypt` for state machine definitions encrypted with a
  customer managed key). After upgrading without them the audit reports a `collect-error` on the
  account (exit code 1 by default). Grant the permissions, set `step_functions = false` to avoid the
  `states:` ones, or disable both checks to make none of these calls.

## [0.4.0] - 2026-11-15

### Added

- `iceberg-small-files` check, **disabled by default**: reports Iceberg tables of at least
  `min_total_size_mb` (1024) with at least `min_files` (1000) data files whose average file is below
  `max_avg_ratio` (0.1) of the target file size (512 MB unless the table sets
  `write.target-file-size-bytes`). The evidence says why compaction does not fix it
  (`compaction-not-configured`, `compaction-disabled`, `below-min-input-files`,
  `compaction-not-keeping-up` or `compaction-unknown`). Enable it with
  `[checks.iceberg-small-files] enabled = true`.
- `resource_type` in `[[suppress]]` (`job`, `table` or `catalog`): a suppression with it only
  matches findings of that type. Without it, any type matches, as before.
- Table-level `collect-error` findings for a table's metadata file: `GetObject` denied or missing,
  and `ReadTableMetadata` (`NoMetadataLocation`, `UnsupportedLocation`, `InvalidMetadata`,
  `MetadataTooLarge`, `SummaryMetricsMissing`).

### Changed

- With `iceberg-small-files` enabled, the tool reads each Iceberg table's current metadata file
  (one `GetObject` per table, at most 64 MB, plain or GZIP). This needs `s3:GetObject` on the
  tables' metadata files, plus `kms:Decrypt` for SSE-KMS buckets. Nothing is read from S3 data
  buckets while the check is off.
- The S3 read-only guard now allows `GetObject`, only for keys ending in `.metadata.json` or
  `.metadata.json.gz`; every other key is still blocked.
- `--no-catalog` also skips the metadata read.

## [0.3.1] - 2026-11-04

### Fixed

- A table without a catalog id no longer breaks a whole optimizer batch: the id falls back to the
  account id, and is left out of the request when none is known.
- An unexpected error during the catalog scan is reported as a `collect-error` on the catalog
  (operation `CatalogScan`) instead of aborting the audit with exit code 3, so the job results
  already collected are kept. A read-only guard violation still aborts.
- Identical findings (for example the three optimizers of one table denied the same way) are
  reported once.
- A retention or orphan-file-deletion run stuck in progress is described as "started N days ago and
  has not completed" instead of "no run for N days".
- The "no jobs were audited" warning is no longer shown when tables were audited.
- `--help`: the list of checks stays aligned for long check IDs, and the `audit` description
  mentions the optimizers.

### Changed

- The catalog `collect-error` hint also mentions the Lake Formation DESCRIBE permission, which is
  what a denial under Lake Formation needs.
- More tests: paging of the catalog calls, and the catalog scan tests no longer pass when an
  unexpected call is swallowed.

## [0.3.0] - 2026-10-18

### Breaking

- The report is now about resources, not only jobs. Each finding has `resource_type` (`job`,
  `table` or `catalog`) and `resource`; the former `job` field is gone. The JSON `schema_version`
  is 2 and the schema file is `glue_doctor/schemas/report-v2.json` (`report-v1.json` was removed).
  `summary` gains `tables_audited` (Iceberg tables whose optimizers were read).
- In `[[suppress]]` the key `job` is now `resource` (a glob over the resource name). An old config
  fails with exit code 2 and a message that names the new key. `--job` and `[jobs]` are unchanged.
- `--job` and `[jobs]` filter jobs only: the Iceberg optimizer scan of the whole catalog still runs,
  so a pipeline gated on one job also gates on every optimizer and needs the new Glue permissions.
  Pass `--no-catalog` to skip it, narrow it with `[catalog] include` / `exclude`, or turn it off with
  `[checks.iceberg-optimizer-suspended] enabled = false`.

### Added

- `iceberg-optimizer-suspended` check: reports Iceberg table optimizers (compaction, snapshot
  retention, orphan file deletion) whose last runs keep failing (`min_failures`, default 2) and
  retention or orphan-file-deletion optimizers with no run for more than `stale_days` (default 7).
- `[catalog] include` / `exclude`: database globs for the catalog scan, and `--no-catalog` to skip
  the scan for one run (no catalog call is made).
- A catalog read failure is reported as a `collect-error` with `resource_type` `catalog` (the
  resource is `catalog` or the database name) and does not stop the audit of jobs.

### Changed

- The check needs four new Glue permissions: `glue:GetDatabases`, `glue:GetTables`,
  `glue:BatchGetTableOptimizer` and `glue:ListTableOptimizerRuns`. After upgrading without them the
  catalog is reported as a `collect-error` (exit code 1 by default). Grant the permissions, or set
  `[checks.iceberg-optimizer-suspended] enabled = false`; with the check disabled no catalog call
  is made.
- The `collect-error` hint now depends on the operation and error code: the S3 hint only for
  denials of the lifecycle read, a catalog hint for catalog denials, and a generic hint otherwise.
- The `collect-error` evidence includes `target` (the bucket, database or `database.table`) when
  the read that failed has one.

## [0.2.0] - 2026-10-15

### Added

- `spark-ui-no-lifecycle` check: reports Glue jobs whose Spark UI event logs in S3 are not covered
  by an enabled lifecycle rule that expires objects, so they grow without bound. A bucket whose
  region cannot be resolved is reported as a `collect-error` (`BucketRegionUnresolved`) instead of
  failing the audit.

### Changed

- The check needs the new IAM permission `s3:GetLifecycleConfiguration` on the event-log buckets.
  After upgrading without it, each job with Spark UI enabled is reported as a `collect-error`
  (exit code 1 by default). Grant the permission, or set
  `[checks.spark-ui-no-lifecycle] enabled = false`; with the check disabled no S3 call is made.
- The `collect-error` remediation now names the missing S3 permission and the way to disable the
  check when the denied operation is the lifecycle read.

## [0.1.1] - 2026-10-13

### Fixed

- Run collection no longer stops early when TIMEOUT runs crowd out successful ones, which could
  leave `timeout-too-generous` with too few runs to compare against.

### Changed

- CI and release workflows install dependencies with `--locked`, so a stale `uv.lock` fails the
  build instead of being re-resolved silently.
- Tests now cover colors on a real terminal with and without `NO_COLOR`, and the read-only guard
  on paginators and presigned URLs.

## [0.1.0] - 2026-10-13

### Added

- `glue-doctor audit`: read-only audit of the Glue jobs of one account and region.
- Checks: `timeout-too-generous`, `timeout-too-tight`, `glue-version` (Glue 5.1 and 6.0 supported),
  `observability-off`, `collect-error`.
- Optional TOML configuration with per-check parameters, severity overrides and suppressions with a
  mandatory `reason` and an optional `until` date.
- Table and JSON output (`schema_version: 1`) and exit codes 0/1/2/3 with `--fail-on`.
- Read-only guard: only `GetJobs` and `GetJobRuns` can be called on Glue; user-defined job
  arguments never enter a report.
- Release workflow: publishing is blocked unless the tag matches the package version and lint
  and tests pass.
