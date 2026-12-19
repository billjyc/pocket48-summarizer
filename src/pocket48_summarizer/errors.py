from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class AppError(Exception):
    code: str
    message: str
    retryable: bool = False

    def __str__(self) -> str:
        return self.message


class ConfigurationError(AppError):
    def __init__(self, message: str) -> None:
        super().__init__("configuration_error", message, False)


class ExternalServiceError(AppError):
    pass


@dataclass(slots=True)
class ProviderRejectedError(ExternalServiceError):
    """A provider answered with a complete non-2xx JSON error body.

    Keeps the HTTP status and the provider error code as structured data so callers can tell
    a documented refusal apart from an outcome they cannot know. Never carries the body.
    """

    http_status: int = 0
    provider_code: str = ""
    task_id_present: bool = False


class ProviderRequestNotSentError(ExternalServiceError):
    """The HTTP request was definitely never sent (DNS/connect/pool/protocol before send).

    This is structured evidence of non-acceptance: no remote task can have been created.
    Exceptions that may happen after bytes were written (read/write errors/timeouts,
    remote protocol errors, malformed responses) must stay ExternalServiceError/unknown.
    """
