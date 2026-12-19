from dopbase._environ.inject import InjectOptions, inject


def test_skips_reserved_and_code_loading_names_unless_allowed() -> None:
    env: dict[str, str] = {}
    result = inject(
        env,
        {
            "APP": "1",
            "PATH": "/evil",
            "HOME": "/evil",
            "DOPBASE_TOKEN": "x",
            "XDG_CONFIG_HOME": "x",
            "LC_ALL": "x",
            "PYTHONPATH": "/evil",
            "GIT_CONFIG_COUNT": "1",
            "LD_PRELOAD": "evil.so",
        },
        InjectOptions(allow=["LD_PRELOAD"]),
        set(),
    )
    assert env == {"APP": "1", "LD_PRELOAD": "evil.so"}
    assert result.blocked == ["PYTHONPATH", "GIT_CONFIG_COUNT"]


def test_leaves_existing_variables_alone_unless_override_is_on() -> None:
    env = {"A": "mine"}
    inject(env, {"A": "theirs", "B": "1"}, InjectOptions(), set())
    assert env == {"A": "mine", "B": "1"}
    inject(env, {"A": "theirs"}, InjectOptions(override=True), set())
    assert env["A"] == "theirs"


def test_filters_with_only_exclude_and_prefix() -> None:
    values = {"APP_A": "1", "APP_B": "2", "OTHER": "3"}
    only: dict[str, str] = {}
    inject(only, values, InjectOptions(only=["APP_A", "OTHER"], exclude=["OTHER"]), set())
    assert only == {"APP_A": "1"}
    prefixed: dict[str, str] = {}
    inject(prefixed, values, InjectOptions(prefix="APP_"), set())
    assert prefixed == {"APP_A": "1", "APP_B": "2"}


def test_updates_and_removes_only_the_keys_it_set() -> None:
    env = {"MINE": "keep"}
    owned: set[str] = set()
    inject(env, {"A": "1", "B": "1"}, InjectOptions(), owned)
    inject(env, {"A": "2"}, InjectOptions(), owned)
    assert env == {"MINE": "keep", "A": "2"}
