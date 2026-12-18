"""Process-wide log hygiene: no signed URLs, query strings, bearer tokens or keys in logs.

install() is idempotent. It quiets HTTP client and OSS SDK request logging and attaches a
filter to every root handler that rewrites the final rendered message, including exception
text, so a stray URL or credential in any library message is masked before it is written.
"""

from __future__ import annotations

import logging
import re

QUIET = ("httpx", "httpcore", "oss2", "urllib3")
MASK = "[REDACTED]"

_URL = re.compile(r"(https?://[^\s\"'<>?#]+)[?#][^\s\"'<>]*", re.IGNORECASE)
_RULES = (
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{6,}"), r"\1" + MASK),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)[^\s,;\"']+"), r"\1" + MASK),
    (
        re.compile(
            r"(?i)((?:signature|ossaccesskeyid|security-token|x-oss-[a-z-]+|x-amz-[a-z-]+|"
            r"access_?token|api_?key|password|secret)[\"']?\s*[:=]\s*[\"']?)[^\s&,;\"'}]+"
        ),
        r"\1" + MASK,
    ),
    (re.compile(r"\bLTAI[A-Za-z0-9]{12,}\b"), MASK),
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"), MASK),
)


def scrub(text: str) -> str:
    text = _URL.sub(lambda m: m.group(1) + "?" + MASK, text)
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # never let a bad format string drop the record silently
            message = str(record.msg)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        record.msg = scrub(message)
        record.args = None
        if record.exc_text:
            record.exc_text = scrub(record.exc_text)
        return True


_FILTER = RedactingFilter()


def install(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=level)
    for handler in root.handlers:
        if _FILTER not in handler.filters:
            handler.addFilter(_FILTER)
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)
