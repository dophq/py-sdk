"""The exceptions the SDK raises. Messages never contain secret values or the token."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "DopbaseAuthError",
    "DopbaseConfigError",
    "DopbaseError",
    "DopbaseIssue",
    "DopbaseNetworkError",
    "DopbaseScopeError",
    "DopbaseServerError",
    "DopbaseUnsupportedServerError",
    "DopbaseValidationError",
]


class DopbaseError(Exception):
    """Base class for every error the SDK raises.

    ``code`` is stable: the server's error code, or one of the SDK's own.
    ``status`` and ``request_id`` are set only when the error came from a
    response; quote ``request_id`` when reporting a problem.
    """

    code: str
    status: int | None
    request_id: str | None

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.request_id = request_id

    @property
    def message(self) -> str:
        return str(self)

    def __repr__(self) -> str:
        # Left out when unset, so a printed error doesn't show `status=None`.
        fields = [repr(str(self)), f"code={self.code!r}"]
        if self.status is not None:
            fields.append(f"status={self.status}")
        if self.request_id is not None:
            fields.append(f"request_id={self.request_id!r}")
        return f"{type(self).__name__}({', '.join(fields)})"


class DopbaseConfigError(DopbaseError):
    """Missing or invalid host, token or options."""

    def __init__(self, message: str, code: str = "CONFIG_INVALID") -> None:
        super().__init__(message, code=code)


class DopbaseAuthError(DopbaseError):
    """The token is missing, revoked, expired, or isn't a runner token.

    Never falls back to a stored copy.
    """


class DopbaseScopeError(DopbaseError):
    """The token belongs to a different environment than ``env`` names."""


class DopbaseNetworkError(DopbaseError):
    """The server couldn't be reached, or didn't answer in time."""


class DopbaseServerError(DopbaseError):
    """The server answered with a 5xx, 408 or 429."""

    retry_after: float | None = None


@dataclass(frozen=True, slots=True)
class DopbaseIssue:
    message: str
    key: str | None = None
    """The secret's key, when the issue is about one key."""


class DopbaseValidationError(DopbaseError):
    """The response, or the values checked against ``schema``, didn't pass validation."""

    issues: tuple[DopbaseIssue, ...]

    def __init__(
        self,
        message: str,
        issues: list[DopbaseIssue] | tuple[DopbaseIssue, ...],
        *,
        code: str = "VALIDATION_FAILED",
        request_id: str | None = None,
    ) -> None:
        super().__init__(message, code=code, request_id=request_id)
        self.issues = tuple(issues)


class DopbaseUnsupportedServerError(DopbaseError):
    """The server has no ``/api/v1/runtime/secrets`` route, so it's older than this SDK supports."""


def is_availability_error(error: BaseException) -> bool:
    """Errors worth retrying, and worth falling back to a stored copy for."""
    return isinstance(error, DopbaseNetworkError | DopbaseServerError)


def is_access_error(error: BaseException) -> bool:
    """Errors that mean the token must stop pulling secrets."""
    return isinstance(error, DopbaseAuthError | DopbaseScopeError)
