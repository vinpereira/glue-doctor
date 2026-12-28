# Roadmap

What is planned after v0.5.0. Nothing here is a commitment or has a date, and check IDs are working
names until released.

Each item keeps three kinds of statements apart:

- **Verified in the AWS documentation**: stated by the AWS documentation (checked in October 2026).
- **Observed**: seen once in a read-only spike against a real account. Useful, but not a documented
  guarantee.
- **To validate**: an idea or an open question that must be settled before the check is built.

## Next

Not decided yet. The candidates are under [Later](#later).

## Known gaps in released checks

All of these are ideas to validate, not decisions.

- `spark-ui-no-lifecycle`
  - A versioned bucket needs `NoncurrentVersionExpiration` too; detecting it needs
    `s3:GetBucketVersioning`.
  - An `Expiration` date far in the future counts as expiring.
  - Directory buckets are not supported (the AWS documentation lists a different permission and
    endpoint for them) and are reported as a `collect-error`.
  - `s3a://` and `s3n://` paths are ignored; confirm whether Glue accepts them.
  - A bucket whose region cannot be resolved without a `HeadBucket` call is reported as
    `BucketRegionUnresolved`. Widen the allowlist only if real accounts hit this often.
- `iceberg-optimizer-suspended`
  - The failure rule has no real failing optimizer to confirm it yet; whether a service-side stop
    ever shows up as `enabled = false`, or only as failed runs, is still to validate.
  - Optimizers configured at the catalog level (without a table-level entry) are not read.
  - Tables hidden by Lake Formation are not listed, so they are not audited.
  - A compaction optimizer that never ran is not reported here; `iceberg-small-files` (opt-in)
    covers the case where it is structurally unable to run.
- `iceberg-small-files`
  - `minInputFiles` set at the catalog level (without a table-level entry) is not read; the
    default of 100 is assumed.
  - It does not read manifests, so it cannot count files per partition exactly; it uses the last
    write's added files over its changed partitions.
  - Whether `BatchGetTableOptimizer` returns `minInputFiles` explicitly could not be told apart
    from the default in a real account.
  - A long snapshot retention (the data prefix holds several times the current snapshot) is not
    reported; it can be intentional (time travel). See [Later](#later).
- `missing-failure-alarm` and `failure-alarm-no-data`
  - The AWS documentation does not say whether a run that ends in `TIMEOUT` increments
    `glue.error.ALL`, nor which `severity` its event carries. Observing one real timeout would settle
    both.
  - CloudWatch log alarms and alarms on custom metrics are not recognised.
  - Only the default event bus is read; rules on custom buses are not.
  - An alert on a parent state machine does not count for the state machines it starts.
  - Metrics Insights alarms are not evaluated; they are reported as a `collect-error`.
- Timeout checks use the job's current timeout. In a real account about one run in five carried a
  different timeout, mostly from timeouts changed over time; per-run timeouts are not used.

## Later

- Snapshot retention as an informational check (retention far beyond what the table needs). On hold:
  a spike showed it can be measured exactly, but found no case worth reporting.
  - Verified in the AWS documentation: the `retention` optimizer keeps 5 days and at least 1 snapshot
    unless the optimizer or the table sets other values.
  - Observed: the storage held only by old snapshots can be computed from the metadata file that
    `iceberg-small-files` already reads, with no new call or permission. With a *root* being a
    retained snapshot whose parent is absent or no longer retained:

    ```text
    retained = sum(total-files-size of each root) + sum(added-files-size of every other snapshot)
    history  = retained - total-files-size of the current snapshot
    ```

    It matched an S3 listing to the byte in 60 of 82 tables; the other 22 also held files that no
    retained snapshot accounts for. Summing `removed-files-size` instead gives zero for a table
    that was replaced, because its snapshots have no parent.
  - To validate: thresholds. The ratio alone is misleading (tiny tables reach 10 times their current
    size), so it needs a size floor too; a starting point is history of at least 3 times the current
    size and at least 10 GiB, as `info` and off by default. Tags and branches were barely present in
    the spike.
- Orphan files in Iceberg tables: a separate problem, invisible in the metadata file; finding them
  needs a listing of the data bucket, which the tool does not do.
- Reading Iceberg manifests for exact per-partition file counts.
- Worker type and count suggestions from job metrics (without hardcoding worker types). On hold: a
  spike on two accounts found nothing worth reporting.
  - Verified in the AWS documentation: `glue.driver.workerUtilization` needs Glue 4.0 or later and
    `--enable-observability-metrics`; a standard Spark job needs at least 2 workers.
  - Observed: about nine tenths of the DPU-hours or more came from jobs already at 2 workers. The only
    active larger job in each account averaged about 80% utilization, with peaks at 100%.
  - Observed: the metric seems to count the driver as busy, so it cannot go below 1/N with N workers.
  - To validate: thresholds. A starting point is more than 2 workers, no auto scaling, utilization
    below 50% and a floor of idle DPU-hours, suggesting auto scaling instead of a worker count. It
    would need `cloudwatch:GetMetricData`, a new permission and a paid call. Under-provisioning has no
    documented threshold.
- Job bookmarks enabled but unused (needs a reliable signal first).
- Version checks for Python shell and Ray jobs.
- Multi-region and multi-account runs; optional `GLUE_DOCTOR_*` environment variables.
- A pack of curated CloudWatch Logs Insights queries for Glue.

## Done

- 0.5.0: `missing-failure-alarm` and `failure-alarm-no-data` (EventBridge rules, CloudWatch alarms and
  Step Functions as alert sources), `account` as a `resource_type`.
- 0.4.0: `iceberg-small-files` (opt-in; reads each Iceberg table's current metadata file),
  `resource_type` in `[[suppress]]`.
- 0.3.1: catalog scan hardening, clearer optimizer messages, `--help` fixes.
- 0.3.0: `iceberg-optimizer-suspended` (failing runs, and daily optimizers that stopped; compaction is
  never reported for "no run"), `[catalog]` filters, the `resource` rename (report schema 2).
- 0.2.0: `spark-ui-no-lifecycle`.
- 0.1.1: locked dependencies in CI, `NO_COLOR` and guard tests, run paging fix.
- 0.1.0: `timeout-too-generous`, `timeout-too-tight`, `glue-version`, `observability-off`,
  `collect-error`.
