# Changelog

All notable changes to the Dopbase Python SDK are documented in this file.

## 0.1.0 - 2026-12-19

First release of the [Dopbase](https://dopbase.com) Python SDK, published on
PyPI as `dopbase-sdk`. It loads an environment's secrets from a Dopbase server
at runtime in Python servers, workers and serverless functions, and picks up
changes without a restart. It behaves like the
[Node SDK](https://github.com/dophq/node-sdk) 0.1.2.

### Added

- `DopbaseSDK` and `AsyncDopbaseSDK` load secrets from
  `GET /api/v1/runtime/secrets` with `DOPBASE_SERVER` and `DOPBASE_TOKEN`. Set
  `DOPBASE_ENV` to check that the token belongs to the environment you expect.
- Refresh modes `"once"`, `"poll"` and `"ttl"`. The default, `"auto"`, polls
  on servers and uses `ttl` on serverless. An unchanged environment costs a
  304. Polling restarts in each child after `os.fork()`. See
  [Refresh](README.md#refresh-and-secret-rotation).
- Durations such as `ttl` and `interval` take milliseconds, as in the Node SDK,
  or a `timedelta` or a string like `"30s"`.
- `get`, `get_all`, `has` and `require`, typed and validated by a pydantic
  model, a `TypeAdapter` or any callable, with `defaults` for missing keys.
- `on_change`, `on_error`, `snapshot()` and `refresh()`.
- An encrypted copy of the last good values (a file or your own `CacheStore`)
  for cold starts, network errors and 5xx responses. It uses the Node SDK's
  format. See
  [Offline fallback](README.md#error-handling-and-offline-fallback).
- `load(inject=True)`, `python -m dopbase app.py` and `import dopbase.register`
  fill `os.environ` as a python-dotenv replacement, block names such as
  `PYTHONPATH` and `LD_PRELOAD`, and remove `DOPBASE_TOKEN` afterwards.
- `dopbase.testing` with `TestDopbaseSDK` and `TestAsyncDopbaseSDK` for app
  tests without a server.
