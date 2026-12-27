import pytest

from glue_doctor.checks.collect_error import NoParams
from glue_doctor.checks.failure_alarm import (
    MissingFailureAlarmParams,
    check_failure_alarm_no_data,
    check_missing_failure_alarm,
)
from glue_doctor.models import JobAlerts, NotCounted, Severity
from tests.factories import make_job

F = frozenset({"FAILED"})
T = frozenset({"TIMEOUT"})
BOTH = F | T
NO_DATA_WARNING = [("failure-alarm-no-data", Severity.WARNING)]
NO_DATA_INFO = [("failure-alarm-no-data", Severity.INFO)]
MISSING_WARNING = [("missing-failure-alarm", Severity.WARNING)]
MISSING_INFO = [("missing-failure-alarm", Severity.INFO)]


def silent(reason="metrics-off", alarms=("example-alarm",), **fields):
    return JobAlerts(silent_alarms=alarms, silent_reason=reason, **fields)


def missing(alerts, **params):
    job = make_job(alerts=alerts)
    return check_missing_failure_alarm(job, MissingFailureAlarmParams(**params))


def no_data(alerts, **job_fields):
    return check_failure_alarm_no_data(make_job(alerts=alerts, **job_fields), NoParams())


@pytest.mark.parametrize(
    "alerts, expected",
    [
        (None, []),
        (JobAlerts(covered=BOTH, covered_by=("cloudwatch",)), []),
        (silent(covered=BOTH, covered_by=("eventbridge",)), NO_DATA_INFO),
        (silent(covered=F, covered_by=("eventbridge",)), NO_DATA_INFO),
        (silent(covered=T, covered_by=("eventbridge",)), NO_DATA_WARNING),
        (silent(), NO_DATA_WARNING),
        (silent(undetermined=BOTH), NO_DATA_WARNING),
        (JobAlerts(), MISSING_WARNING),
        (JobAlerts(covered=T), MISSING_WARNING),
        (JobAlerts(covered=F), MISSING_INFO),
        (JobAlerts(undetermined=T), MISSING_WARNING),
        (JobAlerts(covered=F, undetermined=T), []),
        (JobAlerts(undetermined=BOTH), []),
        (JobAlerts(undetermined=F), []),
    ],
)
def test_which_check_reports_and_how_severely(alerts, expected):
    findings = missing(alerts) + no_data(alerts)
    assert [(f.check_id, f.severity) for f in findings] == expected
    assert all((f.resource_type, f.resource) == ("job", "example-job") for f in findings)


# --- failure-alarm-no-data ------------------------------------------------


def test_no_data_message_and_evidence():
    [finding] = no_data(silent())
    assert finding.message == (
        "The failure alarm example-alarm never receives data (observability metrics are off), "
        "and no other failure alert was found"
    )
    assert finding.evidence == {
        "alarms": ["example-alarm"],
        "reason": "metrics-off",
        "covered_by": [],
        "coverage_known": True,
    }


@pytest.mark.parametrize(
    "fields, ending, covered_by, known",
    [
        (
            {"covered": BOTH, "covered_by": ("eventbridge", "step-functions")},
            ", but EventBridge and Step Functions cover its failures",
            ["eventbridge", "step-functions"],
            True,
        ),
        (
            {"covered": BOTH, "covered_by": ("eventbridge",)},
            ", but EventBridge covers its failures",
            ["eventbridge"],
            True,
        ),
        (
            {"covered": F, "covered_by": ("eventbridge",)},
            ", but EventBridge covers its failures, except TIMEOUT",
            ["eventbridge"],
            True,
        ),
        (
            {"covered": T, "covered_by": ("eventbridge",)},
            ", and EventBridge covers only TIMEOUT",
            ["eventbridge"],
            True,
        ),
        (
            {"undetermined": BOTH},
            ", and other alert sources could not be fully read",
            [],
            False,
        ),
    ],
)
def test_no_data_message_variants(fields, ending, covered_by, known):
    [finding] = no_data(silent(**fields))
    assert finding.message.endswith(ending)
    assert finding.evidence["covered_by"] == covered_by
    assert finding.evidence["coverage_known"] is known


def test_no_data_message_counts_the_other_alarms():
    [finding] = no_data(silent(alarms=("example-alarm", "other-alarm")))
    assert finding.message.startswith(
        "The failure alarm example-alarm (and 1 more) never receives data"
    )
    assert finding.evidence["alarms"] == ["example-alarm", "other-alarm"]


@pytest.mark.parametrize(
    "reason, version, text, hint",
    [
        ("not-spark", None, "the job is not a Spark job", "EventBridge rule"),
        (
            "glue-version",
            (3, 0),
            "Glue 3.0 does not publish observability metrics",
            "Upgrade to Glue 4.0 or later",
        ),
        (
            "dimensions",
            (5, 1),
            "its dimensions match no published metric",
            "JobRunId=ALL, Type=count and ObservabilityGroup=error",
        ),
        (
            "metrics-off",
            (5, 1),
            "observability metrics are off",
            "Set --enable-observability-metrics to true",
        ),
    ],
)
def test_no_data_reasons(reason, version, text, hint):
    [finding] = no_data(silent(reason), glue_version=version)
    assert f"never receives data ({text})" in finding.message
    assert hint in finding.remediation
    assert finding.evidence["reason"] == reason


# --- missing-failure-alarm ------------------------------------------------


def test_missing_message_and_evidence():
    [finding] = missing(JobAlerts())
    assert finding.message == (
        "No failure alert found: no alarm, EventBridge rule or alerted state machine covers "
        "FAILED or TIMEOUT"
    )
    assert finding.remediation == (
        'Create an EventBridge rule for "Glue Job State Change" events with state FAILED and '
        "TIMEOUT, or a CloudWatch alarm on glue.error.ALL with --enable-observability-metrics "
        "set to true"
    )
    assert finding.evidence == {"uncovered_states": ["FAILED", "TIMEOUT"], "not_counted": []}


def test_missing_message_names_only_the_uncovered_state():
    [finding] = missing(JobAlerts(covered=F))
    assert finding.message.endswith("covers TIMEOUT")
    assert finding.evidence["uncovered_states"] == ["TIMEOUT"]


def test_missing_message_without_step_functions():
    [finding] = missing(JobAlerts(), step_functions=False)
    assert finding.message.endswith("no alarm or EventBridge rule covers FAILED or TIMEOUT")


def test_undetermined_states_are_not_called_uncovered():
    [finding] = missing(JobAlerts(undetermined=T))
    assert finding.evidence["uncovered_states"] == ["FAILED"]


@pytest.mark.parametrize(
    "kind, reason, suffix",
    [
        ("rule", "disabled", "; rule example-rule is disabled"),
        ("rule", "no-targets", "; rule example-rule has no targets"),
        ("alarm", "no-actions", "; alarm example-alarm has no alarm action"),
        ("alarm", "actions-disabled", "; alarm example-alarm has its actions disabled"),
    ],
)
def test_missing_names_an_alert_that_does_not_count(kind, reason, suffix):
    name = f"example-{kind}"
    [finding] = missing(JobAlerts(not_counted=(NotCounted(kind, name, reason),)))
    assert finding.message.endswith(suffix)
    assert finding.evidence["not_counted"] == [{"kind": kind, "name": name, "reason": reason}]
    assert finding.remediation.startswith("Fix the alert named above, or create an EventBridge")


def test_missing_names_the_first_of_several_alerts_that_do_not_count():
    alerts = JobAlerts(
        not_counted=(
            NotCounted("rule", "example-rule", "disabled"),
            NotCounted("alarm", "example-alarm", "no-actions"),
        )
    )
    [finding] = missing(alerts)
    assert finding.message.endswith("; rule example-rule is disabled (and 1 more)")
    assert len(finding.evidence["not_counted"]) == 2
