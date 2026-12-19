# Contributing

Thanks for helping with the Dopbase Python SDK. Bugs and feature requests go in
[issues](https://github.com/dophq/py-sdk/issues). Report security problems
privately, as [SECURITY.md](SECURITY.md) explains.

## Set up

You need [uv](https://docs.astral.sh/uv/). It installs the Python version and
the dev tools from `uv.lock`:

```bash
uv sync
```

## Checks

CI runs these on every pull request, and they should pass before you open one:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest --cov
```

Coverage below 90% fails the run. To check the built package the way CI does:

```bash
uv build
uv run --no-project python scripts/smoke.py dist/dopbase_sdk-0.1.0-py3-none-any.whl
```

The smoke test installs the wheel into a clean virtualenv and runs it against a
stand-in server, so it catches a file missing from the wheel or a dependency
that isn't declared.

## Layout

```text
src/dopbase/
  __init__.py      the public API: import everything from `dopbase`
  __main__.py      python -m dopbase
  errors.py        error classes, public
  stores.py        CacheStore, FileStore and MemoryStore, public
  testing.py       TestDopbaseSDK and TestAsyncDopbaseSDK, public
  register.py      import dopbase.register, public
  _version.py      the version, read by the build and the release workflow
  _client/         DopbaseSDK, AsyncDopbaseSDK and the state they share
  _config/         options, durations, env vars and platform detection
  _http/           requests to the runtime gate and checks on the response
  _cache/          the encrypted copy and its Node-compatible format
  _environ/        writing values into os.environ
tests/             mirrors src/dopbase, with helpers.py for shared fakes
scripts/smoke.py   checks a built wheel
```

Folders and modules that start with `_` are internal and can change in any
release. Anything users should import is exported from `dopbase/__init__.py`
or lives in one of the public modules above.

The SDK follows the [Node SDK](https://github.com/dophq/node-sdk): the same
server protocol, error codes, defaults and cache format. A change to how the
SDK behaves usually belongs in both.

## Tests

Put a test next to the code it covers: `src/dopbase/_http/transport.py` is
tested in `tests/http/test_transport.py`. Use the fakes in `tests/helpers.py`
for the server, the clock and the poll timer, not real sleeps. A test should
fail when the behaviour it names breaks, so check that by breaking the code
once before you commit the test.

## Changelog

Add a line to `CHANGELOG.md` under the next version for anything users would
notice. Follow the format of the entries already there.

## Releasing

Maintainers release from `main`:

1. Set `__version__` in `src/dopbase/_version.py`, and add a `## <version> -
   <date>` section to `CHANGELOG.md`.
2. Merge that to `main`.
3. Tag the merge commit with the bare version and push the tag:

   ```bash
   git tag 0.2.0
   git push origin 0.2.0
   ```

`release.yml` then runs CI, checks that the tag matches `_version.py`, is on
`main` and has a changelog section, builds and smoke-tests the package,
publishes it to PyPI and opens a GitHub release with the changelog section.

PyPI uses trusted publishing, so there is no API token to store. The first
release needs a one-time setup on PyPI: add a pending publisher for the
project `dopbase-sdk`, the repository `dophq/py-sdk`, the workflow
`release.yml` and the environment `pypi`. Then create the `pypi` environment
in the repository settings.
