"""Running the app's schema without letting a secret value into an error.

A schema is a pydantic model class (``model_validate``), a pydantic
``TypeAdapter`` (``validate_python``), or any callable taking the values.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from dopbase.errors import DopbaseIssue, DopbaseValidationError

T_co = TypeVar("T_co", covariant=True)


class ModelLike(Protocol[T_co]):
    def model_validate(self, obj: Any, /) -> T_co: ...


class AdapterLike(Protocol[T_co]):
    def validate_python(self, obj: Any, /) -> T_co: ...


Schema = ModelLike[T_co] | AdapterLike[T_co] | Callable[[dict[str, str]], T_co]


def call_schema(schema: object, raw: dict[str, str]) -> Any:
    """The schema's output, or an awaitable of it for an async callable."""
    validate = getattr(schema, "model_validate", None) or getattr(schema, "validate_python", None)
    if callable(validate):
        return validate(dict(raw))
    if callable(schema):
        return schema(dict(raw))
    raise TypeError("schema must be a pydantic model, a TypeAdapter or a callable.")


def issues_from(error: BaseException) -> list[DopbaseIssue]:
    """Key names and messages only.

    A pydantic error keeps the input it refused, and a plain exception's
    message may quote it, so neither travels as is.
    """
    if isinstance(error, DopbaseValidationError):
        return list(error.issues)
    errors = getattr(error, "errors", None)
    if callable(errors):
        try:
            details = errors(include_input=False, include_url=False, include_context=False)
        except TypeError:
            details = errors()
        if isinstance(details, list):
            return [_issue(detail) for detail in details if isinstance(detail, dict)]
    if isinstance(error, KeyError) and error.args and isinstance(error.args[0], str):
        return [DopbaseIssue("is missing", key=error.args[0])]
    return [DopbaseIssue(f"the schema raised {type(error).__name__}")]


def _issue(detail: dict[str, Any]) -> DopbaseIssue:
    location = detail.get("loc") or ()
    first = location[0] if isinstance(location, tuple | list) and location else None
    message = str(detail.get("msg", "is invalid"))
    return DopbaseIssue(message, key=first if isinstance(first, str) else None)


def schema_message(environment: str, issues: list[DopbaseIssue]) -> str:
    """One line per issue, so a long list stays readable. Never includes values."""
    one = len(issues) == 1
    lines = [
        f'{len(issues)} {"secret" if one else "secrets"} in "{environment}" '
        f"{'doesn' if one else 'don'}'t match your schema:",
        *(f"  - {f'{issue.key}: ' if issue.key else ''}{issue.message}" for issue in issues),
        f"Fix {'it' if one else 'them'} in Dopbase, or change the schema.",
    ]
    return "\n".join(lines)
