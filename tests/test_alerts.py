import pytest

from glue_doctor.alerts import (
    UNPREDICTABLE,
    Match,
    glue_event,
    live_alarms,
    machine_event,
    match_pattern,
    resolve,
    rules_to_read,
)
from glue_doctor.models import (
    AlarmMetric,
    AlertSources,
    CollectIssue,
    JobAlerts,
    NotCounted,
    StateMachine,
)
from tests.factories import make_alarm, make_job, make_rule

REGION = "eu-central-1"
ACCOUNT = "123456789012"
BOTH = frozenset({"FAILED", "TIMEOUT"})
METRICS_ON = {"--enable-observability-metrics": "true"}

E = {
    "source": "aws.glue",
    "detail": {"jobName": "etl-a[1]", "state": "FAILED", "message": UNPREDICTABLE},
}

# --- pattern matching -----------------------------------------------------


@pytest.mark.parametrize(
    "matcher, expected",
    [
        ("etl-a[1]", Match.YES),
        ("etl-b", Match.NO),
        ({"prefix": "etl-"}, Match.YES),
        ({"prefix": "x-"}, Match.NO),
        ({"prefix": {"equals-ignore-case": "ETL-"}}, Match.YES),
        ({"suffix": "[1]"}, Match.YES),
        ({"suffix": {"equals-ignore-case": "A[1]"}}, Match.YES),
        ({"equals-ignore-case": "ETL-A[1]"}, Match.YES),
        ({"wildcard": "etl-*"}, Match.YES),
        ({"wildcard": "etl-a[1]"}, Match.YES),
        ({"wildcard": "etl-?[1]"}, Match.NO),
        ({"wildcard": "etl.a*"}, Match.NO),
        ({"wildcard": r"etl-\*"}, Match.NO),
        ({"anything-but": "etl-a[1]"}, Match.NO),
        ({"anything-but": ["x", "y"]}, Match.YES),
        ({"anything-but": {"prefix": "etl-"}}, Match.NO),
        ({"anything-but": {"prefix": ["x-", "y-"]}}, Match.YES),
        ({"anything-but": {"suffix": "[1]"}}, Match.NO),
        ({"anything-but": {"equals-ignore-case": "ETL-A[1]"}}, Match.NO),
        ({"anything-but": {"wildcard": "etl-*"}}, Match.NO),
        ({"anything-but": {"numeric": [">", 1]}}, Match.UNKNOWN),
        ({"exists": True}, Match.YES),
        ({"exists": False}, Match.NO),
        ({"numeric": [">", 1]}, Match.UNKNOWN),
        ({"cidr": "10.0.0.0/24"}, Match.UNKNOWN),
    ],
)
def test_operators(matcher, expected):
    assert match_pattern({"detail": {"jobName": [matcher]}}, E) is expected


@pytest.mark.parametrize(
    "wildcard, value, expected",
    [
        (r"a\*b", "a*b", Match.YES),
        (r"a\*b", "axb", Match.NO),
        (r"a\\*", "a\\b", Match.YES),
    ],
)
def test_wildcard_escapes(wildcard, value, expected):
    assert match_pattern({"name": [{"wildcard": wildcard}]}, {"name": value}) is expected


@pytest.mark.parametrize(
    "matchers, expected",
    [
        (["etl-b", "etl-a[1]"], Match.YES),
        (["etl-b", {"numeric": [">", 1]}], Match.UNKNOWN),
        (["etl-a[1]", {"numeric": [">", 1]}], Match.YES),
    ],
)
def test_a_list_is_an_or(matchers, expected):
    assert match_pattern({"detail": {"jobName": matchers}}, E) is expected


def test_fields_are_an_and():
    assert match_pattern({"source": ["aws.glue"], "detail": {"state": ["FAILED"]}}, E) is Match.YES
    assert match_pattern({"source": ["aws.glue"], "detail": {"state": ["X"]}}, E) is Match.NO


def test_a_definite_no_wins_over_unknown():
    assert match_pattern({"detail": {"message": ["x"], "state": ["SUCCEEDED"]}}, E) is Match.NO
    assert match_pattern({"detail": {"message": ["x"], "state": ["FAILED"]}}, E) is Match.UNKNOWN


def test_or_combines_alternatives():
    miss = {"source": ["x"]}
    hit = {"detail": {"state": ["FAILED"]}}
    unknown = {"detail": {"message": ["x"]}}
    assert match_pattern({"$or": [miss, hit]}, E) is Match.YES
    assert match_pattern({"$or": [miss, miss]}, E) is Match.NO
    assert match_pattern({"$or": [miss, unknown]}, E) is Match.UNKNOWN
    assert match_pattern({"$or": [miss, hit], "source": ["x"]}, E) is Match.NO


@pytest.mark.parametrize(
    "matcher, expected",
    [("x", Match.NO), ({"exists": False}, Match.YES), ({"anything-but": "x"}, Match.NO)],
)
def test_absent_field(matcher, expected):
    assert match_pattern({"detail": {"other": [matcher]}}, E) is expected


@pytest.mark.parametrize(
    "matcher, expected",
    [
        ({"exists": True}, Match.YES),
        ({"exists": False}, Match.NO),
        ("x", Match.UNKNOWN),
        ({"anything-but": "x"}, Match.UNKNOWN),
    ],
)
def test_unpredictable_field(matcher, expected):
    assert match_pattern({"detail": {"message": [matcher]}}, E) is expected


def test_leaf_matcher_over_an_object_is_unknown():
    assert match_pattern({"detail": ["x"]}, E) is Match.UNKNOWN


# --- synthetic events -----------------------------------------------------


def test_glue_event_fields():
    failed = glue_event("example-job", "FAILED", REGION, ACCOUNT)
    timeout = glue_event("example-job", "TIMEOUT", REGION, None)
    assert failed["source"] == "aws.glue"
    assert failed["detail-type"] == "Glue Job State Change"
    assert failed["region"] == REGION
    assert failed["account"] == ACCOUNT
    assert timeout["account"] is UNPREDICTABLE
    assert failed["detail"]["jobName"] == "example-job"
    assert (failed["detail"]["state"], timeout["detail"]["state"]) == ("FAILED", "TIMEOUT")
    assert failed["detail"]["severity"] == "ERROR"
    assert timeout["detail"]["severity"] is UNPREDICTABLE
    assert failed["id"] is failed["time"] is UNPREDICTABLE
    assert failed["detail"]["jobRunId"] is failed["detail"]["message"] is UNPREDICTABLE


ARN = "arn:aws:states:eu-central-1:123456789012:stateMachine:example-machine"


def test_machine_event_fields():
    event = machine_event(ARN, REGION, ACCOUNT)
    assert event["source"] == "aws.states"
    assert event["detail-type"] == "Step Functions Execution Status Change"
    assert event["detail"]["status"] == "FAILED"
    assert event["detail"]["stateMachineArn"] == ARN
    assert event["resources"] is event["detail"]["executionArn"] is UNPREDICTABLE


# --- live alarms ----------------------------------------------------------


def silent_child():
    return make_alarm("child", has_actions=False)


def composite(name, rule, has_actions=True):
    return make_alarm(name, metrics=(), rule=rule, has_actions=has_actions)


def test_alarm_needs_enabled_actions_and_an_action():
    assert live_alarms([make_alarm("a")]) == {"a"}
    assert live_alarms([make_alarm("a", actions_enabled=False)]) == frozenset()
    assert live_alarms([make_alarm("a", has_actions=False)]) == frozenset()


@pytest.mark.parametrize(
    "rule",
    [
        'ALARM("child")',
        "ALARM(child)",
        'ALARM( "arn:aws:cloudwatch:eu-central-1:123456789012:alarm:child" )',
        'OK("x") AND ALARM("child")',
    ],
)
def test_composite_makes_its_children_live(rule):
    assert live_alarms([silent_child(), composite("top", rule)]) == {"top", "child"}


def test_nested_composites_are_followed():
    middle = composite("middle", 'ALARM("child")', has_actions=False)
    alarms = [silent_child(), middle, composite("top", 'ALARM("middle")')]
    assert live_alarms(alarms) == {"top", "middle", "child"}


def test_cyclic_composites_terminate():
    a = composite("a", 'ALARM("b")', has_actions=False)
    b = composite("b", 'ALARM("a")', has_actions=False)
    assert live_alarms([a, b]) == frozenset()
    assert live_alarms([composite("a", 'ALARM("b")'), b]) == {"a", "b"}


@pytest.mark.parametrize(
    "rule",
    ['OK("child") OR INSUFFICIENT_DATA("child")', 'ALARM("x") AND NOT ALARM("child")'],
)
def test_ok_and_insufficient_data_do_not_count(rule):
    assert live_alarms([silent_child(), composite("top", rule)]) == {"top"}


# --- resolve: CloudWatch alarms -------------------------------------------


def sources(**kwargs):
    return AlertSources(REGION, ACCOUNT, **kwargs)


def metric_job(**kwargs):
    """A job that publishes the observability metrics."""
    return make_job(special_args=dict(METRICS_ON), **kwargs)


def error_metric(namespace="Glue", name="glue.error.ALL", drop=(), **dimensions):
    full = {
        "JobName": "example-job",
        "JobRunId": "ALL",
        "Type": "count",
        "ObservabilityGroup": "error",
    } | dimensions
    return AlarmMetric(namespace, name, {k: v for k, v in full.items() if k not in drop})


WRONG = (error_metric(JobRunId="jr_1"),)


def test_working_alarm_covers_both_states():
    alerts = resolve(metric_job(), sources(alarms=(make_alarm(),)))
    assert alerts == JobAlerts(covered=BOTH, covered_by=("cloudwatch",))


@pytest.mark.parametrize(
    "job, metrics, reason",
    [
        (metric_job(command="pythonshell"), None, "not-spark"),
        (metric_job(glue_version=(3, 0)), None, "glue-version"),
        (metric_job(), WRONG, "dimensions"),
        (metric_job(), (error_metric(drop=("Type",)),), "dimensions"),
        (metric_job(), (error_metric(Extra="x"),), "dimensions"),
        (make_job(special_args={}), None, "metrics-off"),
        (
            make_job(special_args={"--enable-observability-metrics": "false"}),
            None,
            "metrics-off",
        ),
        (
            make_job(command="pythonshell", glue_version=(3, 0), special_args={}),
            None,
            "not-spark",
        ),
        (make_job(glue_version=None, special_args={}), None, "metrics-off"),
    ],
)
def test_silent_reasons(job, metrics, reason):
    alarm = make_alarm() if metrics is None else make_alarm(metrics=metrics)
    alerts = resolve(job, sources(alarms=(alarm,)))
    assert alerts == JobAlerts(silent_alarms=("example-alarm",), silent_reason=reason)


def test_flag_value_is_case_insensitive():
    job = make_job(special_args={"--enable-observability-metrics": " True "})
    assert resolve(job, sources(alarms=(make_alarm(),))).covered == BOTH


def test_one_working_alarm_is_enough():
    alarms = (make_alarm("a", metrics=WRONG), make_alarm("b"))
    alerts = resolve(metric_job(), sources(alarms=alarms))
    assert alerts == JobAlerts(covered=BOTH, covered_by=("cloudwatch",))


def test_reason_comes_from_the_alarm_nearest_to_working():
    alarms = (make_alarm("a", metrics=WRONG), make_alarm("b"))
    alerts = resolve(make_job(special_args={}), sources(alarms=alarms))
    assert alerts.silent_reason == "metrics-off"
    assert alerts.silent_alarms == ("b", "a")


@pytest.mark.parametrize(
    "overrides, reason",
    [({"has_actions": False}, "no-actions"), ({"actions_enabled": False}, "actions-disabled")],
)
def test_alarm_that_is_not_live_is_not_counted(overrides, reason):
    alerts = resolve(metric_job(), sources(alarms=(make_alarm(**overrides),)))
    assert alerts == JobAlerts(not_counted=(NotCounted("alarm", "example-alarm", reason),))


@pytest.mark.parametrize(
    "metric",
    [
        error_metric(name="glue.error.OUT_OF_MEMORY"),
        error_metric(namespace="AWS/Glue"),
        error_metric(JobName="other-job"),
    ],
)
def test_category_metrics_and_other_jobs_do_not_count(metric):
    assert resolve(metric_job(), sources(alarms=(make_alarm(metrics=(metric,)),))) == JobAlerts()


def test_metrics_insights_alarm_leaves_coverage_undetermined():
    query = 'SELECT SUM("glue.error.ALL") FROM "Glue" GROUP BY JobName'
    alerts = resolve(metric_job(), sources(alarms=(make_alarm(metrics=(), queries=(query,)),)))
    issue = CollectIssue("ReadAlarm", "UnsupportedAlarm", "example-alarm")
    assert alerts == JobAlerts(undetermined=BOTH, unresolved=(issue,))

    not_live = make_alarm(metrics=(), queries=(query,), has_actions=False)
    assert resolve(metric_job(), sources(alarms=(not_live,))) == JobAlerts()


# --- resolve: EventBridge rules -------------------------------------------


def glue_rule(name="example-rule", enabled=True, targets=1, **detail):
    pattern = {"source": ["aws.glue"], "detail": detail}
    return make_rule(name, enabled=enabled, targets=targets, pattern=pattern)


def test_rule_covers_the_states_it_matches():
    alerts = resolve(make_job(), sources(rules=(make_rule(),)))
    assert alerts == JobAlerts(covered=BOTH, covered_by=("eventbridge",))
    alerts = resolve(make_job(), sources(rules=(glue_rule(state=["FAILED"]),)))
    assert alerts == JobAlerts(covered=frozenset({"FAILED"}), covered_by=("eventbridge",))


@pytest.mark.parametrize(
    "overrides, reason", [({"enabled": False}, "disabled"), ({"targets": 0}, "no-targets")]
)
def test_rule_that_cannot_alert_is_not_counted(overrides, reason):
    alerts = resolve(make_job(), sources(rules=(make_rule(**overrides),)))
    assert alerts == JobAlerts(not_counted=(NotCounted("rule", "example-rule", reason),))


def test_unread_targets_leave_coverage_undetermined():
    alerts = resolve(make_job(), sources(rules=(make_rule(targets=None),)))
    assert alerts == JobAlerts(undetermined=BOTH)


def test_unknown_pattern_is_unresolved():
    unknown = glue_rule(state=["FAILED"], message=[{"prefix": "x"}])
    issue = CollectIssue("ReadEventPattern", "UnsupportedPattern", "example-rule")
    alerts = resolve(make_job(), sources(rules=(unknown,)))
    assert alerts == JobAlerts(undetermined=frozenset({"FAILED"}), unresolved=(issue,))

    alerts = resolve(make_job(), sources(rules=(unknown, make_rule("works"))))
    assert alerts == JobAlerts(covered=BOTH, covered_by=("eventbridge",))


def test_severity_filter_covers_failed_without_an_issue():
    alerts = resolve(make_job(), sources(rules=(glue_rule(severity=["ERROR"]),)))
    assert alerts.covered == {"FAILED"}
    assert alerts.undetermined == {"TIMEOUT"}
    assert alerts.unresolved == ()


# --- resolve: Step Functions ----------------------------------------------

MACHINE = StateMachine(ARN, frozenset({"example-job"}))


def machine_alarm(arn=ARN):
    metric = AlarmMetric("AWS/States", "ExecutionsFailed", {"StateMachineArn": arn})
    return make_alarm(metrics=(metric,))


def machine_rule(name="example-rule", enabled=True, **detail):
    pattern = {"source": ["aws.states"], "detail": detail or {"status": ["FAILED"]}}
    return make_rule(name, enabled=enabled, pattern=pattern)


@pytest.mark.parametrize("alert", [{"alarms": (machine_alarm(),)}, {"rules": (machine_rule(),)}])
def test_alerted_state_machine_covers_both_states(alert):
    alerts = resolve(make_job(), sources(machines=(MACHINE,), **alert))
    assert alerts == JobAlerts(covered=BOTH, covered_by=("step-functions",))
    other = StateMachine(ARN, frozenset({"other-job"}))
    assert resolve(make_job(), sources(machines=(other,), **alert)) == JobAlerts()


@pytest.mark.parametrize(
    "alert",
    [
        {},
        {"alarms": (machine_alarm(ARN + "-2"),)},
        {"rules": (machine_rule(enabled=False),)},
        {"rules": (machine_rule(status=["SUCCEEDED"]),)},
    ],
)
def test_unalerted_state_machine_covers_nothing(alert):
    alerts = resolve(make_job(), sources(machines=(MACHINE,), **alert))
    assert alerts.covered == frozenset()
    assert alerts.undetermined == frozenset()


def test_step_functions_managed_rule_is_not_an_alert():
    managed = machine_rule(
        "StepFunctionsGetEventsForStepFunctionsExecutionRule",
        status=["FAILED", "SUCCEEDED", "TIMED_OUT", "ABORTED"],
    )
    assert resolve(make_job(), sources(machines=(MACHINE,), rules=(managed,))) == JobAlerts()
    assert rules_to_read([managed], [machine_event(ARN, REGION, ACCOUNT)]) == []


def test_machine_alert_that_cannot_be_evaluated_is_unresolved():
    rule = machine_rule(status=["FAILED"], cause=[{"prefix": "x"}])
    alerts = resolve(make_job(), sources(machines=(MACHINE,), rules=(rule,)))
    issue = CollectIssue("ReadEventPattern", "UnsupportedPattern", "example-rule")
    assert alerts == JobAlerts(undetermined=BOTH, unresolved=(issue,))

    alarm = make_alarm(metrics=(), queries=('SELECT SUM(ExecutionsFailed) FROM "AWS/States"',))
    alerts = resolve(make_job(), sources(machines=(MACHINE,), alarms=(alarm,)))
    issue = CollectIssue("ReadAlarm", "UnsupportedAlarm", "example-alarm")
    assert alerts == JobAlerts(undetermined=BOTH, unresolved=(issue,))
    assert resolve(make_job(), sources(alarms=(alarm,))) == JobAlerts()


# --- resolve: combined ----------------------------------------------------


def test_silent_alarm_with_other_coverage():
    job = make_job(special_args={})
    alerts = resolve(job, sources(alarms=(make_alarm(),), rules=(make_rule(),)))
    assert alerts == JobAlerts(
        covered=BOTH,
        covered_by=("eventbridge",),
        silent_alarms=("example-alarm",),
        silent_reason="metrics-off",
    )


def test_sources_are_listed_in_a_stable_order():
    found = sources(
        alarms=(make_alarm(), make_alarm("m", metrics=machine_alarm().metrics)),
        rules=(make_rule(),),
        machines=(MACHINE,),
    )
    alerts = resolve(metric_job(), found)
    assert alerts.covered_by == ("cloudwatch", "eventbridge", "step-functions")


def test_incomplete_sources_leave_uncovered_states_undetermined():
    assert resolve(metric_job(), sources(complete=False)) == JobAlerts(undetermined=BOTH)

    failed_only = (glue_rule(state=["FAILED"]),)
    alerts = resolve(metric_job(), sources(rules=failed_only, complete=False))
    assert (alerts.covered, alerts.undetermined) == ({"FAILED"}, {"TIMEOUT"})

    alerts = resolve(metric_job(), sources(alarms=(make_alarm(),), complete=False))
    assert alerts.undetermined == frozenset()


def test_rules_to_read_skips_definite_misses():
    rules = [
        glue_rule("mine", jobName=["example-job"]),
        glue_rule("other", jobName=["other-job"]),
        glue_rule("disabled", enabled=False, jobName=["example-job"]),
        glue_rule("unknown", message=["x"]),
    ]
    events = (glue_event("example-job", state, REGION, ACCOUNT) for state in ("FAILED", "TIMEOUT"))
    assert rules_to_read(rules, events) == ["mine", "unknown"]
