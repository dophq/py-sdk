import pytest

from dopbase._http.snapshot import MAX_ENTRIES, validate_snapshot
from dopbase.errors import DopbaseValidationError

BASE = {
    "projectId": "prj_1",
    "project": "payment-service",
    "environment": "production",
    "environmentId": "env_000123",
    "revision": "abc",
    "entries": [{"key": "A", "value": "1"}],
}


def test_keeps_only_the_known_fields() -> None:
    snapshot = validate_snapshot({**BASE, "extra": True})
    assert snapshot.to_json() == BASE


@pytest.mark.parametrize(
    "data",
    [
        None,
        {**BASE, "project": ""},
        {**BASE, "revision": None},
        {**BASE, "entries": {}},
        {**BASE, "entries": [{"key": "A"}]},
        {**BASE, "entries": ["A=1"]},
        {**BASE, "entries": [{"key": "", "value": "x"}]},
        {**BASE, "entries": [{"key": "A=B", "value": "x"}]},
        {**BASE, "entries": [{"key": "A\0", "value": "x"}]},
        {**BASE, "entries": [{"key": "A", "value": "x\0"}]},
        {**BASE, "entries": [{"key": "A", "value": "1"}, {"key": "A", "value": "2"}]},
        {**BASE, "entries": [{"key": f"K{i}", "value": ""} for i in range(MAX_ENTRIES + 1)]},
    ],
    ids=[
        "missing data",
        "empty project",
        "missing revision",
        "entries not a list",
        "malformed entry",
        "entry not an object",
        "empty key",
        "key with =",
        "key with NUL",
        "value with NUL",
        "duplicate key",
        "too many entries",
    ],
)
def test_refuses_what_dopbase_run_refuses(data: object) -> None:
    with pytest.raises(DopbaseValidationError) as caught:
        validate_snapshot(data, "req-9")
    assert (caught.value.code, caught.value.request_id) == ("RESPONSE_INVALID", "req-9")


def test_accepts_exactly_the_entry_limit() -> None:
    entries = [{"key": f"K{i}", "value": ""} for i in range(MAX_ENTRIES)]
    assert len(validate_snapshot({**BASE, "entries": entries}).entries) == MAX_ENTRIES


def test_names_the_key_but_never_the_value() -> None:
    with pytest.raises(DopbaseValidationError) as caught:
        validate_snapshot({**BASE, "entries": [{"key": "SECRET", "value": "hunter2\0"}]})
    assert "SECRET" in str(caught.value)
    assert "hunter2" not in str(caught.value)
    assert caught.value.issues[0].key == "SECRET"
