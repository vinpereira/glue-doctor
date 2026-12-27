import tomllib
from datetime import date

import pytest

from glue_doctor.checks import REGISTRY
from glue_doctor.config import default_config, parse_config
from glue_doctor.models import (
    AlertScope,
    CatalogScope,
    CatalogSnapshot,
    CollectIssue,
    Finding,
    JobAlerts,
    Severity,
)
from glue_doctor.runner import exit_code_for, run_checks
from tests.factories import make_job, make_optimizer, make_table_files

TODAY = date(2026, 10, 8)


def cfg(text=""):
    return parse_config(tomllib.loads(text))


def only(*enabled):
    """A config with every check disabled except the given ones."""
    lines = [f"[checks.{c}]\nenabled = false" for c in REGISTRY if c not in enabled]
    return "\n".join(lines)


def noisy_job(name="example-job"):
    # timeout 2880 with no runs -> generous warning; no flags -> observability info
    return make_job(name=name, timeout=2880, runs=(), special_args={})


def test_clean_job_has_no_findings():
    result = run_checks([make_job(runs=())], default_config(), TODAY)
    assert result.findings == () and result.suppressed == () and result.jobs_audited == 1


def test_findings_are_sorted_by_severity_then_job():
    result = run_checks([noisy_job("b"), noisy_job("a")], default_config(), TODAY)
    assert [(f.severity.value, f.resource) for f in result.findings] == [
        ("warning", "a"),
        ("warning", "b"),
        ("info", "a"),
        ("info", "b"),
    ]


def test_disabled_check_produces_nothing():
    result = run_checks([noisy_job()], cfg(only("observability-off")), TODAY)
    assert [f.check_id for f in result.findings] == ["observability-off"]


def test_severity_override_applies_to_the_check():
    config = cfg('[checks.observability-off]\nseverity = "error"')
    result = run_checks([noisy_job()], config, TODAY)
    severities = {f.check_id: f.severity for f in result.findings}
    assert severities["observability-off"] is Severity.ERROR
    assert severities["timeout-too-generous"] is Severity.WARNING


def test_suppression_moves_matching_findings_with_reason():
    config = cfg(
        '[[suppress]]\ncheck = "observability-off"\nresource = "legacy-*"\nreason = "known gap"'
    )
    result = run_checks([noisy_job("legacy-a"), noisy_job("new-b")], config, TODAY)
    assert [(s.finding.resource, s.reason) for s in result.suppressed] == [
        ("legacy-a", "known gap")
    ]
    remaining = {f.resource for f in result.findings if f.check_id == "observability-off"}
    assert remaining == {"new-b"}


def test_suppression_until_today_is_still_active():
    config = cfg('[[suppress]]\ncheck = "observability-off"\nreason = "x"\nuntil = 2026-10-08')
    result = run_checks([noisy_job()], config, TODAY)
    assert len(result.suppressed) == 1 and result.warnings == ()


def test_expired_suppression_returns_the_finding_and_warns_once():
    config = cfg('[[suppress]]\ncheck = "observability-off"\nreason = "x"\nuntil = 2026-10-07')
    result = run_checks([noisy_job("a"), noisy_job("b")], config, TODAY)
    assert result.suppressed == ()
    assert {f.resource for f in result.findings if f.check_id == "observability-off"} == {"a", "b"}
    assert len(result.warnings) == 1
    assert "expired on 2026-10-07" in result.warnings[0]


def test_suppression_with_a_type_does_not_match_another_type():
    job = make_job(
        name="example_db", collect_issues=(CollectIssue("GetJobRuns", "AccessDeniedException"),)
    )
    issue = CollectIssue("GetTables", "AccessDeniedException", "example_db")
    scope = CatalogScope("example_db", (issue,))
    config = cfg(
        '[[suppress]]\ncheck = "collect-error"\nresource = "example_db"\n'
        'resource_type = "catalog"\nreason = "known"'
    )
    result = run_checks([job], config, TODAY, catalog=CatalogSnapshot((), (scope,), 0))
    assert [(f.resource_type, f.resource) for f in result.findings] == [("job", "example_db")]
    assert [s.finding.resource_type for s in result.suppressed] == ["catalog"]


def test_expired_warning_names_the_resource_type():
    issue = CollectIssue("GetTables", "AccessDeniedException", "example_db")
    scope = CatalogScope("example_db", (issue,))
    config = cfg(
        '[[suppress]]\ncheck = "collect-error"\nresource = "example_db"\n'
        'resource_type = "catalog"\nreason = "x"\nuntil = 2026-10-07'
    )
    result = run_checks([], config, TODAY, catalog=CatalogSnapshot((), (scope,), 0))
    assert len(result.findings) == 1
    assert "(catalog)" in result.warnings[0]


def test_expired_suppression_that_matches_nothing_does_not_warn():
    config = cfg('[[suppress]]\ncheck = "glue-version"\nreason = "x"\nuntil = 2020-01-01')
    assert run_checks([noisy_job()], config, TODAY).warnings == ()


def test_collect_error_flows_through_like_any_other_check():
    job = make_job(collect_issues=(CollectIssue("GetJobRuns", "ThrottlingException"),))
    result = run_checks([job], default_config(), TODAY)
    assert [f.check_id for f in result.findings] == ["collect-error"]


@pytest.mark.parametrize(
    "severity, fail_on, expected",
    [
        ("warning", "warning", 1),
        ("warning", "error", 0),
        ("info", "warning", 0),
        ("info", "info", 1),
        ("error", "warning", 1),
        ("error", "never", 0),
    ],
)
def test_exit_code_for(severity, fail_on, expected):
    finding = Finding("x", Severity(severity), "job", "example-job", "m", "r")
    assert exit_code_for([finding], fail_on) == expected


def test_exit_code_without_findings_is_zero():
    assert exit_code_for([], "info") == 0


def test_optimizer_findings_use_their_own_subject_and_count_tables():
    broken = make_optimizer("compaction", last_event="failed", recent=("failed", "failed"))
    catalog = CatalogSnapshot((broken,), (), 5)
    result = run_checks([make_job(runs=())], default_config(), TODAY, catalog=catalog)
    [finding] = result.findings
    assert (finding.check_id, finding.resource_type) == ("iceberg-optimizer-suspended", "table")
    assert result.tables_audited == 5 and result.jobs_audited == 1


def test_job_checks_never_run_on_optimizers():
    # every job check stays enabled; only the optimizer check is off, so a job check that
    # received an optimizer would crash or report it
    no_optimizer_check = cfg("[checks.iceberg-optimizer-suspended]\nenabled = false")
    catalog = CatalogSnapshot((make_optimizer("retention", age_days=30),), (), 1)
    assert run_checks([], no_optimizer_check, TODAY, catalog=catalog).findings == ()


def test_identical_findings_are_reported_once():
    issue = CollectIssue(
        "BatchGetTableOptimizer", "AccessDeniedException", "example_db.example_table"
    )
    optimizers = tuple(
        make_optimizer(kind, collect_issues=(issue,))
        for kind in ("compaction", "retention", "orphan_file_deletion")
    )
    result = run_checks([], default_config(), TODAY, catalog=CatalogSnapshot(optimizers, (), 1))
    assert [f.check_id for f in result.findings] == ["collect-error"]


def test_findings_that_differ_in_evidence_are_both_kept():
    def issue(table):
        return CollectIssue(
            "BatchGetTableOptimizer", "AccessDeniedException", f"example_db.{table}"
        )

    optimizers = (
        make_optimizer("retention", table="t_a", collect_issues=(issue("t_a"),)),
        make_optimizer("retention", table="t_b", collect_issues=(issue("t_b"),)),
    )
    result = run_checks([], default_config(), TODAY, catalog=CatalogSnapshot(optimizers, (), 2))
    assert sorted(f.resource for f in result.findings) == ["example_db.t_a", "example_db.t_b"]


def test_table_files_reach_table_and_any_checks_only():
    broken = make_table_files(
        collect_issues=(CollectIssue("GetObject", "AccessDenied", "example_db.example_table"),)
    )
    catalog = CatalogSnapshot((), (), 1, (broken, make_table_files(table="healthy")))
    config = cfg("[checks.iceberg-small-files]\nenabled = true")
    result = run_checks([], config, TODAY, catalog=catalog)
    assert sorted((f.check_id, f.resource_type, f.resource) for f in result.findings) == [
        ("collect-error", "table", "example_db.example_table"),
        ("iceberg-small-files", "table", "example_db.healthy"),
    ]


def test_small_files_check_is_off_by_default_in_the_runner():
    catalog = CatalogSnapshot((), (), 1, (make_table_files(),))
    assert run_checks([], default_config(), TODAY, catalog=catalog).findings == ()


def test_catalog_scopes_become_collect_errors():
    issue = CollectIssue("GetDatabases", "AccessDeniedException", "catalog")
    scope = CatalogScope("catalog", (issue,))
    result = run_checks([], default_config(), TODAY, catalog=CatalogSnapshot((), (scope,), 0))
    [finding] = result.findings
    assert (finding.check_id, finding.resource_type, finding.resource) == (
        "collect-error",
        "catalog",
        "catalog",
    )


def test_optimizer_findings_can_be_suppressed_by_resource_glob():
    broken = make_optimizer("compaction", last_event="failed", recent=("failed", "failed"))
    config = cfg(
        '[[suppress]]\ncheck = "iceberg-optimizer-suspended"\n'
        'resource = "example_db.*"\nreason = "known"'
    )
    result = run_checks([], config, TODAY, catalog=CatalogSnapshot((broken,), (), 1))
    assert result.findings == () and len(result.suppressed) == 1


DENIED_RULES = AlertScope((CollectIssue("ListRules", "AccessDeniedException"),))


def test_alert_scope_becomes_a_collect_error():
    result = run_checks([make_job(runs=())], default_config(), TODAY, alerts=DENIED_RULES)
    [finding] = result.findings
    assert (finding.check_id, finding.resource_type, finding.resource) == (
        "collect-error",
        "account",
        "alerts",
    )


def test_alert_scope_can_be_suppressed_by_resource_type():
    config = cfg(
        '[[suppress]]\ncheck = "collect-error"\nresource_type = "account"\nreason = "known"'
    )
    result = run_checks([], config, TODAY, alerts=DENIED_RULES)
    assert result.findings == () and len(result.suppressed) == 1


def test_alert_scope_reaches_no_other_check():
    # every other check stays enabled: one that received the scope would crash or report it
    config = cfg(
        "[checks.collect-error]\nenabled = false\n[checks.iceberg-small-files]\nenabled = true"
    )
    assert run_checks([], config, TODAY, alerts=DENIED_RULES).findings == ()


def test_disabling_no_data_does_not_move_the_job_to_missing():
    alerts = JobAlerts(silent_alarms=("example-alarm",), silent_reason="metrics-off")
    config = cfg("[checks.failure-alarm-no-data]\nenabled = false")
    assert run_checks([make_job(runs=(), alerts=alerts)], config, TODAY).findings == ()
