from dopbase._client.changes import diff_values, to_values
from dopbase._http.snapshot import SecretEntry


def test_lets_server_values_win_over_defaults() -> None:
    assert to_values([SecretEntry("A", "s")], {"A": "d", "B": "d"}) == {"A": "s", "B": "d"}


def test_diffs_by_key() -> None:
    changes = diff_values({"A": "1", "B": "1", "C": "1"}, {"A": "2", "B": "1", "D": "1"})
    assert (changes.added, changes.changed, changes.removed) == (["D"], ["A"], ["C"])
    assert not diff_values({"A": "1"}, {"A": "1"})
