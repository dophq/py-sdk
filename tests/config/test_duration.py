from datetime import timedelta

import pytest

from dopbase._config.duration import parse_duration
from dopbase.errors import DopbaseConfigError


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        (1500, 1.5),
        (90, 0.09),
        (0.5, 0.0005),
        (timedelta(minutes=2), 120.0),
        ("250ms", 0.25),
        ("30s", 30.0),
        ("1.5s", 1.5),
        ("5m", 300.0),
        ("2h", 7200.0),
        ("7d", 604800.0),
    ],
)
def test_reads_milliseconds_timedeltas_and_unit_strings_as_seconds(
    value: object, seconds: float
) -> None:
    assert parse_duration(value, "ttl") == seconds  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    [-1, float("nan"), float("inf"), True, timedelta(seconds=-1), "30", "5 minutes", "s", "", "٣s"],
)
def test_refuses_anything_else_naming_the_option(value: object) -> None:
    with pytest.raises(DopbaseConfigError, match=r"^ttl must be"):
        parse_duration(value, "ttl")  # type: ignore[arg-type]
