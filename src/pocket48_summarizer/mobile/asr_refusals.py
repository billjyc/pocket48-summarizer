"""Shared allowlist of documented DashScope refusals that prove no ASR task was created.

Only these exact (HTTP status, provider code) pairs, received as a complete JSON error body
without a task id, prove the submission was not accepted by the provider. Automated submit
also treats structured pre-send transport failures (ProviderRequestNotSentError: DNS,
connect/timeout/pool/protocol before dispatch) as definite non-acceptance. Everything else -
other 4xx, 429, 5xx, read/write timeouts or errors after dispatch, remote protocol errors,
unparsable bodies, or any body carrying a task id - stays ``remote_outcome_unknown``. The
automatic submit path and audited manual reconciliation share this single allowlist so they
cannot drift apart.
"""

from __future__ import annotations

import re

from ..errors import ProviderRejectedError, ProviderRequestNotSentError

DEFINITE_ASR_REJECTIONS = frozenset(
    {
        (400, "InvalidParameter"),
        (401, "InvalidApiKey"),
        (403, "AccessDenied"),
        (403, "AccessDenied.Unpurchased"),
        (403, "AllocationQuota.FreeTierOnly"),
        (404, "ModelNotFound"),
    }
)


def is_definite_refusal(http_status: int, provider_code: str) -> bool:
    """True only for a documented provider refusal that cannot have created a task."""
    return (http_status, provider_code) in DEFINITE_ASR_REJECTIONS


def definite_rejection(exc: BaseException) -> str | None:
    """Return an audit code when exc proves the ASR submission was not accepted."""
    if isinstance(exc, ProviderRequestNotSentError):
        # Structured transport evidence: DNS/connect/pool failure before any bytes were sent.
        return "rejected:not_sent"
    if not isinstance(exc, ProviderRejectedError) or exc.task_id_present:
        return None
    if not is_definite_refusal(exc.http_status, exc.provider_code):
        return None
    code = re.sub(r"[^A-Za-z0-9._-]", "", exc.provider_code)[:60]
    return f"rejected:{exc.http_status}:{code}"
