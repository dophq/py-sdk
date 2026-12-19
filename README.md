# Dopbase SDK for Python

[![CI](https://github.com/dophq/py-sdk/actions/workflows/ci.yml/badge.svg)](https://github.com/dophq/py-sdk/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/dopbase-sdk.svg)](https://pypi.org/project/dopbase-sdk/)
[![Python versions](https://img.shields.io/pypi/pyversions/dopbase-sdk.svg)](https://pypi.org/project/dopbase-sdk/)
[![License](https://img.shields.io/pypi/l/dopbase-sdk.svg)](https://github.com/dophq/py-sdk/blob/main/LICENSE)

Load secrets and environment variables at runtime in Python servers, workers
and serverless functions. Sync and asyncio APIs, fully typed.

This is the official Python SDK for [Dopbase](https://dopbase.com), the
[open-source](https://github.com/dophq/dopbase), self-hosted secrets manager
that ships as a single binary. It uses a runner token to load a Dopbase
environment's secrets and environment variables into your app at runtime, so no
`.env` file travels with your code.

The SDK keeps the values in memory and uses a conditional request to check for
changes. It also keeps an encrypted copy, so a cold start or a Dopbase outage
doesn't take the app down. See
[how Dopbase works](https://dopbase.com/how-it-works) for the server side.

It runs on CPython 3.11+ on Linux, macOS and Windows, in containers, on AWS
Lambda, Google Cloud Run and Functions, Azure Functions, and Vercel and Netlify
Functions. The only dependency is
[`cryptography`](https://pypi.org/project/cryptography/), for the encrypted
copy.

## Install

```bash
pip install dopbase-sdk
```

Or with another tool:

```bash
uv add dopbase-sdk
poetry add dopbase-sdk
```

The package is `dopbase-sdk` on PyPI and `dopbase` in code.

## Quick start

Create a [runner token](https://docs.dopbase.com/reference/glossary) for the
environment in the Dopbase Admin UI or with
[`dopbase token create`](https://docs.dopbase.com/cli/commands), then set two
env vars:

```bash
DOPBASE_SERVER=acme.dopbase.dev
DOPBASE_TOKEN=dbs_...
```

No server yet? Follow the
[quick start](https://docs.dopbase.com/guide/quick-start) to run one, or use
[Dopbase Cloud](https://docs.dopbase.com/cloud/).

```python
from dopbase import DopbaseSDK

env = DopbaseSDK().load()

env.get("DATABASE_URL")
```

The token decides which environment you get, so the SDK needs nothing else.
Create the SDK once at module level. `load()` does the network work, and calling
it again is cheap.

With asyncio, use `AsyncDopbaseSDK`. It has the same options and methods, and
`load()`, `refresh()` and `aclose()` are coroutines:

```python
from dopbase import AsyncDopbaseSDK

env = AsyncDopbaseSDK()


async def main() -> None:
    await env.load()
    print(env.get("DATABASE_URL"))
```

### Typed and validated values (pydantic)

Pass a pydantic model, a `TypeAdapter`, or any callable that takes the dict of
values and returns what you want back:

```python
from dopbase import DopbaseSDK
from pydantic import BaseModel, HttpUrl


class Settings(BaseModel):
    DATABASE_URL: HttpUrl
    PORT: int = 3000


env = DopbaseSDK(schema=Settings).load()
env.get("PORT")  # int
env.get_all().PORT  # the Settings instance
```

If the values don't match, the first `load()` raises a
`DopbaseValidationError` that names the keys. It never includes the values,
even when pydantic would have. `AsyncDopbaseSDK` also accepts an async
callable.

### React to secret changes without a restart

```python
def reconnect(values, changes):
    pool.reconnect(values["DATABASE_URL"])


env.on_change(["DATABASE_URL"], reconnect)

env.on_change(lambda values, changes: print("secrets changed:", changes.keys))
```

`changes` has `added`, `changed` and `removed`, which hold key names only.
Both calls return a function that unsubscribes.

`DopbaseSDK` runs listeners on its background polling thread, so keep them
short and thread-safe. `AsyncDopbaseSDK` runs them on the event loop, and a
listener there can be `async def`.

### Load secrets into os.environ

For code that reads `os.environ` directly, inject the values at the top of the
entry file:

```python
from dopbase import DopbaseSDK

DopbaseSDK().load(inject=True)
```

Or do it without touching the code. `python -m dopbase` loads the secrets, then
runs your script or module in the same process:

```bash
python -m dopbase app.py
python -m dopbase -m gunicorn myapp.wsgi
```

You can also put `import dopbase.register` as the first import of the entry
file. If the secrets can't be loaded, the app doesn't start.

Injection leaves variables that are already set alone unless you pass
`override=True`. It never sets `PATH`, `HOME`, `PS1`, `PS2`, or names starting
with `DOPBASE_`, `XDG_` or `LC_`. Names that make a program load extra code
(`PYTHONPATH`, `LD_PRELOAD`, `NODE_OPTIONS`, `GIT_SSH_COMMAND` and a few
others) are skipped with a warning unless you list them in `allow`. After
loading, `DOPBASE_TOKEN` is removed from `os.environ`, so child processes and
libraries can't read it. Another SDK in the same process still finds it, so an
app started with `python -m dopbase` can create its own.

Pass `InjectOptions` for more control:

```python
from dopbase import DopbaseSDK, InjectOptions

DopbaseSDK().load(inject=InjectOptions(prefix="APP_", sync=True))
```

| Inject option     | Effect                                    |
| ----------------- | ----------------------------------------- |
| `override`        | Replace variables that are already set    |
| `only`, `exclude` | Inject only these keys, or never these    |
| `prefix`          | Inject only keys that start with this     |
| `allow`           | Code-loading names to inject anyway       |
| `keep_token`      | Leave `DOPBASE_TOKEN` in `os.environ`     |
| `sync`            | Write later changes into `os.environ` too |

With `sync=True`, `DopbaseSDK` writes those changes from its polling thread.

### Migrate from python-dotenv

python-dotenv reads a `.env` file from disk. This SDK reads the same values from
your Dopbase server, so they stay out of the repo and the image. Moving over
takes one line:

| python-dotenv                          | dopbase                               |
| -------------------------------------- | ------------------------------------- |
| `load_dotenv()`                        | `DopbaseSDK().load(inject=True)`      |
| `python -m dotenv run -- python app.py` | `python -m dopbase app.py`           |
| A `.env` file next to the app          | `DOPBASE_SERVER` and `DOPBASE_TOKEN`  |

Code that reads `os.environ` keeps working. If you already have a `.env` file,
[import it into Dopbase](https://docs.dopbase.com/guide/import-env) first. For
the background on `.env` files and their limits, see
[dotenv explained](https://dopbase.com/blog/dotenv-explained) and
[the .env file format](https://dopbase.com/blog/env-file-format).

## Configuration

| Env var             | Option  | Meaning                                                                                                                                         |
| ------------------- | ------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `DOPBASE_SERVER`    | `host`  | The server, such as `acme.dopbase.dev`                                                                                                          |
| `DOPBASE_TOKEN`     | `token` | A runner token: `dbs_` followed by 43 characters                                                                                                |
| `DOPBASE_ENV`       | `env`   | Optional. The environment you expect (`env_…` or `project/env`). If the token belongs to another one, the server refuses before reading a value |
| `DOPBASE_CACHE_DIR` |         | Where the encrypted copy is kept. Defaults to a per-user folder in the temp dir                                                                 |

`DOPBASE_SERVER` takes a bare host (`acme.dopbase.dev` means
`https://acme.dopbase.dev`) or a URL with a base path such as
`https://example.com/dopbase`. Plain `http://` is allowed only for `localhost`,
`127.0.0.1` and `[::1]`. The Dopbase CLI reads the same variable. The SDK
ignores `DOPBASE_HOST`, which a Dopbase server uses for the address it listens
on, and `DOPBASE_URL`, the CLI's name for it before Dopbase 0.2.4.

How projects and environments fit together is covered in
[Projects, environments, and secrets](https://docs.dopbase.com/guide/projects-environments-secrets),
and the CLI's names for them in
[Target projects and environments](https://docs.dopbase.com/cli/environment-targeting).

Options are keyword arguments, and they win over env vars.

| Option      | Default                     | Notes                                                                                |
| ----------- | --------------------------- | ------------------------------------------------------------------------------------ |
| `refresh`   | `"auto"`                    | `"once"`, `"poll"` or `"ttl"`. See below                                             |
| `interval`  | `"5m"`                      | How often `"poll"` checks. Minimum `"15s"`                                           |
| `ttl`       | `"60s"`                     | How long `"ttl"` trusts values before checking again                                 |
| `max_stale` | `"10m"`, or `ttl` if longer | How stale `"ttl"` lets values get before `load()` waits for fresh ones               |
| `timeout`   | `"5s"`                      | For the whole request, body included                                                 |
| `retries`   | `2`                         | After a network error, 5xx, 408 or 429. At most 5                                    |
| `schema`    |                             | A pydantic model, a `TypeAdapter` or a callable                                      |
| `defaults`  |                             | Values for keys the server doesn't return                                            |
| `fallback`  | `True`: a file, `"7d"`      | `False` turns the stored copy off. Also takes a `CacheStore` or `FallbackOptions`    |
| `transport` | `urllib`                    | A function from `HttpRequest` to `HttpResponse`. `AsyncDopbaseSDK` takes async ones too. `HttpRequest.timeout` is in seconds, as urllib expects |
| `logger`    | `logging.getLogger("dopbase")` | Anything with `debug` and `warning`. `DEBUG=dopbase` prints debug logs to stderr |

Durations are milliseconds, as in the Node SDK, so `ttl=60_000` is a minute.
They can also be a `timedelta` or a string such as `"500ms"`, `"30s"`, `"5m"`,
`"1h"` or `"7d"`. Strings are easier to read, and `ttl=60` is 60 milliseconds,
not a minute.

The default transport uses the standard library, so it honours `HTTPS_PROXY`,
`HTTP_PROXY` and `NO_PROXY` the way `urllib` does.

## Refresh and secret rotation

Every check sends the last ETag as `If-None-Match`. While nothing has changed,
Dopbase answers `304 Not Modified` without decrypting anything or writing an
[audit event](https://docs.dopbase.com/reference/audit-events), so frequent
checks are cheap. Each real change costs one full
response.

| `refresh` | What happens                                                                       | Picked by `"auto"` on                     |
| --------- | ---------------------------------------------------------------------------------- | ----------------------------------------- |
| `"once"`  | One fetch at the first `load()`                                                    |                                           |
| `"poll"`  | A check every `interval` in the background. The timer doesn't keep Python running | Long-running servers, workers, containers |
| `"ttl"`   | Values are trusted for `ttl`, then the next `load()` checks                        | Serverless functions                      |

`DopbaseSDK` polls on a daemon thread and `AsyncDopbaseSDK` on the event loop
that called `load()`. After `os.fork()`, as in gunicorn or uWSGI workers, each
child starts its own polling with the values it inherited.

In `"ttl"` mode, `load()` returns at once while the values are younger than
`ttl`. Between `ttl` and `max_stale`, it returns the old values and hands the
check to `wait_until`. Past `max_stale`, or with no `wait_until`, it waits for
the check. After a failed check it keeps the old values for one `ttl` before
checking again.

`wait_until` takes the check and runs it after `load()` returns. For
`DopbaseSDK`, pass something that takes a function and runs it later, such as
`executor.submit`. For `AsyncDopbaseSDK`, pass something that takes an async
function, such as Starlette's `BackgroundTasks.add_task`.

`refresh()` checks right away, whatever the mode. It raises if the check fails,
and also while the server's current values fail the schema.

## Frameworks and platforms

`DopbaseSDK()` finds `DOPBASE_SERVER` and `DOPBASE_TOKEN` everywhere below.
It decides between `"poll"` and `"ttl"` from the platform's own env vars.

| Platform                                                    | Default refresh | Copy kept between cold starts        |
| ----------------------------------------------------------- | --------------- | ------------------------------------ |
| Servers, workers, containers                                | `poll`          | Encrypted file                       |
| AWS Lambda, Vercel, Netlify, Cloud Run, Cloud Functions, Azure Functions | `ttl` | Encrypted file in the temp dir |

The Dopbase server must be reachable over HTTPS from wherever the code runs.
If your containers get their values from a Compose file today, see
[Docker Compose env files](https://dopbase.com/blog/docker-compose-env-file)
for how `.env`, `env_file` and `--env-file` differ.

### Django

Load in `settings.py`, before anything reads the values:

```python
from dopbase import DopbaseSDK

env = DopbaseSDK().load()

SECRET_KEY = env.require("DJANGO_SECRET_KEY")
DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": env.get("DB_NAME")}}
```

Settings are read once, so a changed secret takes effect after a restart. Read
values through `env.get()` at the point of use for anything that should change
without one.

### Flask

```python
from dopbase import DopbaseSDK
from flask import Flask

env = DopbaseSDK().load()
app = Flask(__name__)


@app.get("/flags")
def flags():
    return {"checkout": env.get("CHECKOUT_FLAG")}
```

### FastAPI

```python
from contextlib import asynccontextmanager

from dopbase import AsyncDopbaseSDK
from fastapi import FastAPI

env = AsyncDopbaseSDK()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await env.load()
    yield
    await env.aclose()


app = FastAPI(lifespan=lifespan)


@app.get("/flags")
async def flags():
    return {"checkout": env.get("CHECKOUT_FLAG")}
```

### AWS Lambda

```python
from dopbase import DopbaseSDK

env = DopbaseSDK()


def handler(event, context):
    env.load()
    return {"statusCode": 200, "body": env.get("GREETING")}
```

Warm invocations read from memory. Lambda has no `wait_until`, so once `ttl`
has passed, the next `load()` waits for the check, which is usually a 304.

## Error handling and offline fallback

| Situation                                                            | What the SDK does                                                                                                                                                                                 |
| -------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Network error, timeout, 5xx, 408 or 429                              | Retries with backoff. If it still fails, keeps serving the values it has. On a cold start it uses the encrypted copy if it's younger than `fallback`'s `max_age`, and `snapshot().stale` is `True` |
| Token missing, revoked or expired (401), or not a runner token (403) | Never falls back. The first `load()` raises `DopbaseAuthError`. A running SDK keeps its values, reports the error and stops checking                                                               |
| `env` names another environment                                      | `DopbaseScopeError`                                                                                                                                                                               |
| Server too old to have `/api/v1/runtime/secrets`                     | `DopbaseUnsupportedServerError`                                                                                                                                                                   |
| New values fail the schema                                           | The first `load()` raises. Later, the old values stay, the error is reported once, `snapshot().stale` is `True`, and `refresh()` raises until the server has values that pass                     |
| No network and no stored copy                                        | `load()` raises, so the app fails at startup instead of running without secrets                                                                                                                   |

Background failures go to `on_error` listeners, or to the logger if there are
none. They never crash the process.

```python
env.on_error(lambda error: print(error.code, error.request_id, error.message))

env.snapshot()
# SnapshotInfo(project, project_id, environment, environment_id, revision,
#              fetched_at, source='live' | 'store', stale)
```

Every error extends `DopbaseError` and has a `code`, and, when it came from a
response, a `status` and the server's `request_id`.

A `DopbaseNetworkError` says why the request failed in its `code`. All of them
except `ABORTED` are retried and can fall back to the stored copy. The original
exception is in `__cause__`.

| `code`               | Meaning                                                                     |
| -------------------- | --------------------------------------------------------------------------- |
| `TLS_ERROR`          | The server's certificate isn't trusted, has expired, or is for another host |
| `CONNECTION_REFUSED` | Nothing is listening at `DOPBASE_SERVER`                                    |
| `DNS_ERROR`          | The host name doesn't resolve                                               |
| `CONNECTION_RESET`   | The connection closed before the server answered                            |
| `TIMEOUT`            | No answer within `timeout`                                                  |
| `ABORTED`            | The SDK was closed while the request was running                            |
| `NETWORK_ERROR`      | Anything else. The message includes the reason                              |

For a local server with a self-signed certificate, use `http://localhost:<port>`
(plain HTTP is allowed for localhost), or trust the certificate with
`SSL_CERT_FILE`. For problems on the server itself, see
[Troubleshooting the server and CLI](https://docs.dopbase.com/reference/troubleshooting).

## Security

- Error messages, logs, `repr()` and `str()` never show a secret value or the
  token. The token appears as `dbs_***`. The SDK refuses to be pickled, so the
  token can't end up in a pickle.
- The stored copy is encrypted with AES-256-GCM. The key is derived from the
  token and the host with HKDF, so another token can't read it. The folder is
  readable by its owner only (mode 0700), each file is mode 0600, and the SDK
  refuses a folder that someone else owns or can write to.
- The stored copy uses the same format as the Node SDK, so both can share
  `DOPBASE_CACHE_DIR`.
- Redirects are refused, and HTTPS is required except on localhost.
- Responses are checked the way
  [`dopbase run`](https://docs.dopbase.com/guide/run-an-application) checks
  them: at most 1000 entries and 4 MiB, no empty or duplicate keys, no `=` or
  NUL in keys.

The server side is described in the
[Dopbase security model](https://docs.dopbase.com/reference/security), and
audits and scans are published as
[public security updates](https://docs.dopbase.com/security/).

## Testing your app

`dopbase.testing` serves values from memory through the real response handling,
schema and change events:

```python
from dopbase.testing import TestDopbaseSDK

env = TestDopbaseSDK(values={"FLAG": "off"}).load()
env.set({"FLAG": "on"})  # on_change listeners have run when this returns
```

`TestAsyncDopbaseSDK` does the same for asyncio, with `await env.set(...)`.

## API reference

- `get(key)` returns the value, or `None`.
- `require(key)` raises `DopbaseError` with code `KEY_MISSING` if the key isn't
  set.
- `has(key)` tells you whether a key is set.
- `get_all()` returns every value as a read-only mapping, or the schema's
  output.
- `close()` stops background checks. `with DopbaseSDK() as env:` and
  `async with AsyncDopbaseSDK() as env:` close it for you.

## FAQ

### Can Dopbase replace python-dotenv?

Yes, for any app that can reach your Dopbase server. `python -m dopbase app.py`
fills `os.environ` the way `load_dotenv()` does. The values come from the
server at startup, and no `.env` file is deployed with the app.

### What happens when the Dopbase server is down?

A running app keeps the values it has. On a cold start the SDK reads its
encrypted copy, as long as the copy is younger than `max_age` (7 days by
default). A revoked or expired token never falls back.

### Do I have to restart the app after a secret changes?

No. Long-running servers check every 5 minutes by default, and serverless
functions check again once the 60-second `ttl` has passed. `on_change`
listeners run when a value changes. Values you copied elsewhere at startup,
such as Django settings, keep the old value until a restart.

### Does it work with gunicorn and other forking servers?

Yes. Load in the master or in each worker. After a fork, each worker starts its
own polling.

### Does it support asyncio?

Yes. `AsyncDopbaseSDK` does its network and file work off the event loop and
accepts async transports, schemas, listeners and `wait_until`.

## Requirements

A Dopbase server with the runtime gate (`GET /api/v1/runtime/secrets`) and a
runner token. To set one up, follow the
[quick start](https://docs.dopbase.com/guide/quick-start) or the
[self-hosted](https://docs.dopbase.com/self-hosting/) guide, or read
[Self-hosted vs Cloud](https://docs.dopbase.com/cloud/self-hosted-vs-cloud) to
pick one. Python 3.11 or later.

## Learn more

- [Dopbase](https://dopbase.com), the self-hosted secrets manager this SDK reads from, and
  [how it works](https://dopbase.com/how-it-works)
- [Dopbase server on GitHub](https://github.com/dophq/dopbase)
- [Dopbase documentation](https://docs.dopbase.com/), the
  [quick start](https://docs.dopbase.com/guide/quick-start) and the
  [REST API reference](https://docs.dopbase.com/reference/api)
- The SDKs for [Node.js](https://github.com/dophq/node-sdk) and
  [Go](https://github.com/dophq/go-sdk)
- [A secrets manager for AI coding agents](https://dopbase.com/ai-agents) and
  [can AI coding agents read your .env file?](https://dopbase.com/blog/coding-agent-can-read-env)
- The [Dopbase blog](https://dopbase.com/blog), for example
  [the best open-source self-hosted secrets managers](https://dopbase.com/blog/best-open-source-self-hosted-secrets-manager),
  [sharing env variables with a team](https://dopbase.com/blog/share-env-variables-with-team),
  [managing .env secrets across projects](https://dopbase.com/blog/manage-env-secrets-multiple-projects) and
  [why development shouldn't use production secrets](https://dopbase.com/blog/development-should-not-have-production-secrets)
- [Changelog](https://github.com/dophq/py-sdk/blob/main/CHANGELOG.md)
- [Contributing](https://github.com/dophq/py-sdk/blob/main/CONTRIBUTING.md) and the
  [security policy](https://github.com/dophq/py-sdk/blob/main/SECURITY.md)
- [Issues and feature requests](https://github.com/dophq/py-sdk/issues)

## License

Apache-2.0
