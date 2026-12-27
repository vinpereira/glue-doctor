from glue_doctor.checks.base import CheckSpec
from glue_doctor.checks.collect_error import COLLECT_ERROR
from glue_doctor.checks.failure_alarm import FAILURE_ALARM_NO_DATA, MISSING_FAILURE_ALARM
from glue_doctor.checks.iceberg_optimizer import ICEBERG_OPTIMIZER_SUSPENDED
from glue_doctor.checks.iceberg_small_files import ICEBERG_SMALL_FILES
from glue_doctor.checks.observability import OBSERVABILITY_OFF
from glue_doctor.checks.spark_ui import SPARK_UI_NO_LIFECYCLE
from glue_doctor.checks.timeout import TIMEOUT_TOO_GENEROUS, TIMEOUT_TOO_TIGHT
from glue_doctor.checks.version import GLUE_VERSION

REGISTRY: dict[str, CheckSpec] = {
    spec.id: spec
    for spec in (
        TIMEOUT_TOO_GENEROUS,
        TIMEOUT_TOO_TIGHT,
        GLUE_VERSION,
        OBSERVABILITY_OFF,
        MISSING_FAILURE_ALARM,
        FAILURE_ALARM_NO_DATA,
        SPARK_UI_NO_LIFECYCLE,
        ICEBERG_OPTIMIZER_SUSPENDED,
        ICEBERG_SMALL_FILES,
        COLLECT_ERROR,
    )
}

__all__ = ["REGISTRY", "CheckSpec"]
