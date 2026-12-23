"""Durable, ordered outbox for operational alert delivery.

Both the main ops monitor and the independent dead-man check use this module
so FIRING/RECOVERY events share one state machine:

* every event has a unique ``event_id`` and per-key monotonic ``sequence``;
* only the oldest unresolved event for a key may be sent, so a RECOVERY can
  never overtake an older FIRING (other keys remain independent);
* delivery state is explicit: ``pending`` -> ``sending`` -> ``retry_wait`` ->
  ``delivered`` or ``dead_letter``;
* state is persisted before each network send so a crashed process leaves an
  interrupted ``sending`` event recoverable on restart;
* dead letters retain the full payload and are recoverable through a bounded
  cooldown or an explicit operator requeue, without collapsing them into
  "delivered" state;
* retries use bounded exponential backoff and a maximum attempt count.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path
from typing import Any, Callable, Iterator

OUTBOX_VERSION = 2
STATE_PENDING = "pending"
STATE_SENDING = "sending"
STATE_RETRY_WAIT = "retry_wait"
STATE_DELIVERED = "delivered"
STATE_DEAD_LETTER = "dead_letter"
OUTBOX_STATES = (
    STATE_PENDING,
    STATE_SENDING,
    STATE_RETRY_WAIT,
    STATE_DELIVERED,
    STATE_DEAD_LETTER,
)


@contextlib.contextmanager
def state_lock(state_file: Path) -> Iterator[Path]:
    """Cross-process exclusive lock for one alert outbox state file.

    Lock file is ``<state_file>.lock`` in the same directory (mode 0600).
    ``fcntl.flock`` is automatically released by the kernel when the process
    exits or crashes, so a killed timer/manual command cannot leave a stale
    lock. If a root operator creates the lock for a service-owned state file,
    ownership is aligned with the state file/parent so the service account can
    still acquire it later.
    """

    state_file = Path(state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_file.with_name(state_file.name + ".lock")
    descriptor = os.open(
        lock_path, os.O_RDWR | os.O_CREAT, 0o600
    )
    try:
        if os.geteuid() == 0:
            target = state_file if state_file.exists() else state_file.parent
            with contextlib.suppress(OSError):
                target_stat = target.stat()
                lock_stat = os.fstat(descriptor)
                if lock_stat.st_uid == 0 and target_stat.st_uid != 0:
                    os.fchown(
                        descriptor, target_stat.st_uid, target_stat.st_gid
                    )
            with contextlib.suppress(OSError):
                os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield lock_path
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(descriptor)


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return default


def _backoff_ms(
    attempts: int,
    base_seconds: int,
    max_seconds: int | None,
) -> int:
    base = max(0, int(base_seconds))
    if base == 0:
        return 0
    exponent = max(0, attempts - 1)
    delay = base * (2**exponent)
    if max_seconds is not None:
        delay = min(max(0, int(max_seconds)), delay)
    return delay * 1000


def normalize_outbox(
    state: dict[str, Any],
    pending_key: str,
    dead_key: str,
    now_ms: int,
) -> None:
    """Normalize legacy/new outbox items in-place and assign safe sequences.

    Existing JSON state from the v1 monitor/deadman formats is accepted without
    destructive migration: missing ``event_id``/``sequence``/``status`` fields
    are derived in chronological order and persisted on the next save.
    """

    pending = state.get(pending_key)
    if not isinstance(pending, list):
        pending = []
        state[pending_key] = pending
    dead = state.get(dead_key)
    if not isinstance(dead, list):
        dead = []
        state[dead_key] = dead
    pending[:] = [item for item in pending if isinstance(item, dict)]
    dead[:] = [item for item in dead if isinstance(item, dict)]

    raw_sequences = state.get("outbox_sequences")
    if not isinstance(raw_sequences, dict):
        raw_sequences = {}
    sequences: dict[str, int] = {}
    for key, value in raw_sequences.items():
        if isinstance(key, str) and key:
            parsed = _as_int(value, 0)
            if parsed > 0:
                sequences[key] = parsed

    entries: list[tuple[int, int, dict[str, Any]]] = []
    for index, item in enumerate(pending):
        entries.append((0, index, item))
    for index, item in enumerate(dead):
        entries.append((1, index, item))

    for kind, _index, item in entries:
        key = item.get("key")
        if not isinstance(key, str) or not key:
            key = "unknown"
            item["key"] = key
        event = item.get("event")
        if not isinstance(event, str) or not event:
            event = "firing" if kind == 0 else "unknown"
            item["event"] = event
        if kind == 0:
            created = _as_int(
                item.get("created_ms"),
                _as_int(item.get("first_seen_ms"), now_ms),
            )
            item["created_ms"] = created
            item["first_seen_ms"] = _as_int(
                item.get("first_seen_ms"), created
            )
            attempts = max(0, _as_int(item.get("attempts"), 0))
            item["attempts"] = attempts
            next_attempt = _as_int(
                item.get("next_attempt_ms"), now_ms
            )
            if next_attempt <= 0:
                next_attempt = now_ms
            status = item.get("status")
            if status not in (
                STATE_PENDING,
                STATE_SENDING,
                STATE_RETRY_WAIT,
                STATE_DEAD_LETTER,
            ):
                status = (
                    STATE_RETRY_WAIT
                    if attempts > 0 and next_attempt > now_ms
                    else STATE_PENDING
                )
            if status == STATE_SENDING:
                # The previous process stopped after persisting "sending" but
                # before recording an outcome. Keep it recoverable rather than
                # dropping or treating it as delivered.
                status = STATE_RETRY_WAIT
                if not item.get("last_error"):
                    item["last_error"] = "interrupted_while_sending"
                if next_attempt <= now_ms:
                    next_attempt = now_ms
            item["next_attempt_ms"] = next_attempt
            item["status"] = status
            item.setdefault("last_error", "")
            item.setdefault("last_attempt_ms", None)
            item.setdefault("delivered_ms", None)
            item.setdefault("dead_lettered_ms", None)
            item.setdefault("dead_letter_next_attempt_ms", None)
            item.setdefault("requeue_count", 0)
        else:
            failed = _as_int(
                item.get("failed_at_ms"),
                _as_int(
                    item.get("dead_lettered_ms"),
                    _as_int(
                        item.get("created_ms"),
                        _as_int(item.get("first_seen_ms"), now_ms),
                    ),
                ),
            )
            item["created_ms"] = _as_int(
                item.get("created_ms"), failed
            )
            item["first_seen_ms"] = _as_int(
                item.get("first_seen_ms"), failed
            )
            item["failed_at_ms"] = _as_int(
                item.get("failed_at_ms"), failed
            )
            item["dead_lettered_ms"] = _as_int(
                item.get("dead_lettered_ms"), failed
            )
            item["attempts"] = max(0, _as_int(item.get("attempts"), 0))
            item["next_attempt_ms"] = _as_int(
                item.get("next_attempt_ms"), failed
            )
            item.setdefault("last_attempt_ms", failed)
            item.setdefault("last_error", "")
            item.setdefault("delivered_ms", None)
            item.setdefault("requeue_count", 0)
            item.setdefault("dead_letter_next_attempt_ms", None)
            payload = item.get("payload")
            if isinstance(payload, dict):
                item.setdefault("recoverable", True)
            else:
                item["recoverable"] = False
            item["status"] = STATE_DEAD_LETTER

    # Preserve valid sequences, then assign missing sequences chronologically.
    used: dict[str, set[int]] = {}
    for _kind, _index, item in entries:
        key = str(item["key"])
        seq = item.get("sequence")
        if type(seq) is int and seq > 0 and seq not in used.setdefault(key, set()):
            used[key].add(seq)
            sequences[key] = max(sequences.get(key, 0), seq)
        else:
            item["sequence"] = None
    ordered = sorted(
        entries,
        key=lambda pair: (
            _as_int(
                pair[2].get("created_ms"),
                _as_int(pair[2].get("failed_at_ms"), now_ms),
            ),
            0 if pair[0] == 0 else 1,
            pair[1],
        ),
    )
    for _kind, _index, item in ordered:
        key = str(item["key"])
        seq = item.get("sequence")
        if seq is None:
            seq = max(sequences.get(key, 0), max(used.get(key, {0}))) + 1
            item["sequence"] = seq
        used.setdefault(key, set()).add(int(seq))
        sequences[key] = max(sequences.get(key, 0), int(seq))
        if not isinstance(item.get("event_id"), str) or not item.get(
            "event_id"
        ):
            item["event_id"] = f"{key}:{seq}:{item['event']}"
        payload = item.get("payload")
        if isinstance(payload, dict):
            payload.setdefault("event_id", item["event_id"])
    state["outbox_sequences"] = sequences
    state["outbox_version"] = OUTBOX_VERSION


def restore_pending_sending_after_crash(
    pending: list[dict[str, Any]],
) -> int:
    """Convert any still-``sending`` items into retryable state."""

    recovered = 0
    for item in pending:
        if item.get("status") != STATE_SENDING:
            continue
        item["status"] = STATE_RETRY_WAIT
        if not item.get("last_error"):
            item["last_error"] = "interrupted_while_sending"
        recovered += 1
    return recovered


def allocate_sequence(state: dict[str, Any], key: str) -> int:
    sequences = state.get("outbox_sequences")
    if not isinstance(sequences, dict):
        sequences = {}
        state["outbox_sequences"] = sequences
    sequence = _as_int(sequences.get(key), 0) + 1
    sequences[key] = sequence
    return sequence


def create_event(
    state: dict[str, Any],
    *,
    key: str,
    event: str,
    payload: dict[str, Any],
    now_ms: int,
    first_seen_ms: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sequence = allocate_sequence(state, key)
    event_id = f"{key}:{sequence}:{event}"
    event_payload = dict(payload) if isinstance(payload, dict) else payload
    if isinstance(event_payload, dict):
        event_payload["event_id"] = event_id
    item: dict[str, Any] = {
        "event_id": event_id,
        "key": key,
        "event": event,
        "sequence": sequence,
        "first_seen_ms": (
            now_ms if first_seen_ms is None else int(first_seen_ms)
        ),
        "status": STATE_PENDING,
        "payload": event_payload,
        "attempts": 0,
        "created_ms": int(now_ms),
        "next_attempt_ms": int(now_ms),
        "last_attempt_ms": None,
        "last_error": "",
        "delivered_ms": None,
        "dead_lettered_ms": None,
        "dead_letter_next_attempt_ms": None,
        "requeue_count": 0,
    }
    if extra:
        for field, value in extra.items():
            if field not in item:
                item[field] = value
    return item


def has_unresolved_event(
    pending: list[dict[str, Any]],
    dead_letters: list[dict[str, Any]],
    key: str,
    event: str | None = None,
) -> bool:
    for item in pending:
        if item.get("key") != key:
            continue
        if item.get("status") in (
            STATE_DELIVERED,
            STATE_DEAD_LETTER,
        ):
            continue
        if event is None or item.get("event") == event:
            return True
    for item in dead_letters:
        if item.get("key") != key or item.get("status") != STATE_DEAD_LETTER:
            continue
        if not item.get("recoverable", isinstance(item.get("payload"), dict)):
            continue
        if event is None or item.get("event") == event:
            return True
    return False


def outbox_state_counts(
    pending: list[dict[str, Any]],
    dead_letters: list[dict[str, Any]],
    *,
    delivered_count: int = 0,
) -> dict[str, int]:
    counts = {state: 0 for state in OUTBOX_STATES}
    counts[STATE_DELIVERED] = int(delivered_count)
    for item in pending:
        status = str(item.get("status") or STATE_PENDING)
        if status not in counts:
            status = STATE_PENDING
        counts[status] += 1
    for item in dead_letters:
        if item.get("status") in (STATE_DEAD_LETTER, None):
            counts[STATE_DEAD_LETTER] += 1
    return counts


def requeue_due_dead_letters(
    pending: list[dict[str, Any]],
    dead_letters: list[dict[str, Any]],
    now_ms: int,
    *,
    retry_interval_seconds: int,
    force: bool = False,
) -> int:
    """Move recoverable dead letters back to pending.

    Automatic requeue waits for ``dead_letter_next_attempt_ms`` (or the
    configured interval after ``dead_lettered_ms``). Explicit operator requeue
    (``force=True``) bypasses only the cooldown, not ordering/idempotency.
    """

    kept: list[dict[str, Any]] = []
    requeued = 0
    interval_ms = max(0, int(retry_interval_seconds)) * 1000
    for entry in dead_letters:
        if entry.get("status") != STATE_DEAD_LETTER:
            kept.append(entry)
            continue
        payload = entry.get("payload")
        recoverable = bool(entry.get("recoverable")) and isinstance(
            payload, dict
        )
        if not recoverable:
            kept.append(entry)
            continue
        due_ms = entry.get("dead_letter_next_attempt_ms")
        if type(due_ms) is not int:
            due_ms = (
                _as_int(entry.get("dead_lettered_ms"), now_ms) + interval_ms
            )
        if not force and now_ms < due_ms:
            kept.append(entry)
            continue
        item = dict(entry)
        item["status"] = STATE_PENDING
        item["attempts"] = 0
        item["next_attempt_ms"] = now_ms
        item["last_error"] = ""
        item["dead_letter_next_attempt_ms"] = None
        item["requeue_count"] = _as_int(entry.get("requeue_count"), 0) + 1
        pending.append(item)
        requeued += 1
    dead_letters[:] = kept
    return requeued


def dispatch_outbox(
    pending: list[dict[str, Any]],
    dead_letters: list[dict[str, Any]],
    *,
    now_ms: int,
    sender: Callable[[dict[str, Any]], tuple[bool, str]],
    persist: Callable[[], None] | None,
    max_attempts: int,
    retry_base_seconds: int,
    retry_max_seconds: int | None,
    dead_letter_retry_seconds: int = 3600,
    webhook_configured: bool = True,
    dry_run: bool = False,
    requeue_dead_letters: bool = False,
    on_delivered: Callable[[dict[str, Any], int], None] | None = None,
    on_failure: Callable[
        [dict[str, Any], str, int, bool], None
    ]
    | None = None,
    on_not_configured: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Dispatch due events in per-key sequence order.

    The function mutates ``pending``/``dead_letters`` in place so callers keep
    their state container references. ``persist`` is called after pre-send
    state (``sending``) and after each outcome so a process restart cannot lose
    an in-flight event.
    """

    result: dict[str, Any] = {
        "delivered": [],
        "delivery_failures": 0,
        "dead_letters": 0,
        "not_configured": 0,
        "dry_run_pending": 0,
        "requeued_dead_letters": 0,
        "outbox_states": {},
    }

    def save() -> None:
        if persist is not None:
            persist()

    result["requeued_dead_letters"] = requeue_due_dead_letters(
        pending,
        dead_letters,
        now_ms,
        retry_interval_seconds=dead_letter_retry_seconds,
        force=requeue_dead_letters,
    )
    if result["requeued_dead_letters"]:
        save()

    if not webhook_configured:
        for item in list(pending):
            if item.get("status") not in (
                STATE_DELIVERED,
                STATE_DEAD_LETTER,
            ):
                if on_not_configured is not None:
                    on_not_configured(item)
                result["not_configured"] += 1
        result["outbox_states"] = outbox_state_counts(
            pending, dead_letters
        )
        return result

    if dry_run:
        for item in pending:
            if item.get("status") not in (
                STATE_DELIVERED,
                STATE_DEAD_LETTER,
            ):
                result["dry_run_pending"] += 1
        result["outbox_states"] = outbox_state_counts(
            pending, dead_letters
        )
        return result

    keys = sorted(
        {
            str(item.get("key"))
            for item in [*pending, *dead_letters]
            if item.get("key")
        }
    )
    max_attempts = max(1, int(max_attempts))

    def key_events(key: str) -> list[tuple[int, int, dict[str, Any]]]:
        events: list[tuple[int, int, dict[str, Any]]] = []
        for index, item in enumerate(pending):
            if item.get("key") != key:
                continue
            if item.get("status") in (
                STATE_DELIVERED,
                STATE_DEAD_LETTER,
            ):
                continue
            events.append((0, index, item))
        for index, item in enumerate(dead_letters):
            if item.get("key") != key:
                continue
            if item.get("status") != STATE_DEAD_LETTER:
                continue
            if not item.get("recoverable", isinstance(item.get("payload"), dict)):
                continue
            events.append((1, index, item))
        events.sort(
            key=lambda pair: (
                _as_int(pair[2].get("sequence"), 0),
                _as_int(pair[2].get("created_ms"), now_ms),
                str(pair[2].get("event_id") or ""),
            )
        )
        return events

    def remove_pending(item: dict[str, Any]) -> None:
        event_id = item.get("event_id")
        for index, candidate in enumerate(pending):
            if candidate is item or (
                event_id and candidate.get("event_id") == event_id
            ):
                del pending[index]
                return

    def append_dead_letter(
        item: dict[str, Any], error: str, attempts: int
    ) -> None:
        dead = dict(item)
        dead["status"] = STATE_DEAD_LETTER
        dead["last_error"] = error
        dead["attempts"] = attempts
        dead["failed_at_ms"] = now_ms
        dead["dead_lettered_ms"] = now_ms
        interval_ms = max(0, int(dead_letter_retry_seconds)) * 1000
        dead["dead_letter_next_attempt_ms"] = (
            now_ms + interval_ms if interval_ms > 0 else None
        )
        payload = dead.get("payload")
        dead["recoverable"] = isinstance(payload, dict)
        if isinstance(payload, dict):
            dead["severity"] = payload.get("severity")
        # Never silently drop an undelivered event from the dead-letter set.
        # Dead letters are removed only after explicit/automatic requeue and
        # successful delivery or operator reconciliation.
        dead_letters.append(dead)

    for key in keys:
        # A key with a recoverable dead letter is blocked until that older
        # event is requeued; newer events for the same key never overtake it.
        for _ in range(1000):
            events = key_events(key)
            if not events:
                break
            source, _index, item = events[0]
            if source == 1:
                break
            status = item.get("status")
            if status == STATE_SENDING:
                item["status"] = STATE_RETRY_WAIT
                if not item.get("last_error"):
                    item["last_error"] = "interrupted_while_sending"
            if _as_int(item.get("next_attempt_ms"), now_ms) > now_ms:
                item["status"] = STATE_RETRY_WAIT
                break
            attempts_before = _as_int(item.get("attempts"), 0)
            if attempts_before >= max_attempts:
                error = str(
                    item.get("last_error") or "max_attempts_reached"
                )
                remove_pending(item)
                append_dead_letter(item, error, attempts_before)
                item["status"] = STATE_DEAD_LETTER
                item["dead_lettered_ms"] = now_ms
                item["failed_at_ms"] = now_ms
                result["dead_letters"] += 1
                if on_failure is not None:
                    on_failure(item, error, attempts_before, True)
                save()
                break

            attempts = attempts_before + 1
            previous = dict(item)
            item["attempts"] = attempts
            item["status"] = STATE_SENDING
            item["last_attempt_ms"] = now_ms
            item["last_error"] = ""
            item["next_attempt_ms"] = now_ms + _backoff_ms(
                attempts, retry_base_seconds, retry_max_seconds
            )
            try:
                save()
            except Exception:
                item.clear()
                item.update(previous)
                raise
            try:
                delivered, error = sender(item.get("payload") or {})
            except Exception:
                delivered, error = False, "sender_exception"
            error = str(error or "")[:200]

            if delivered:
                remove_pending(item)
                delivered_item = dict(item)
                delivered_item["status"] = STATE_DELIVERED
                delivered_item["delivered_ms"] = now_ms
                delivered_item["last_error"] = ""
                result["delivered"].append(delivered_item)
                if on_delivered is not None:
                    on_delivered(delivered_item, now_ms)
                save()
                continue

            item["last_error"] = error
            item["last_attempt_ms"] = now_ms
            result["delivery_failures"] += 1
            if attempts >= max_attempts:
                remove_pending(item)
                append_dead_letter(item, error, attempts)
                item["status"] = STATE_DEAD_LETTER
                item["dead_lettered_ms"] = now_ms
                item["failed_at_ms"] = now_ms
                result["dead_letters"] += 1
                if on_failure is not None:
                    on_failure(item, error, attempts, True)
                save()
                break
            item["status"] = STATE_RETRY_WAIT
            delay_ms = _backoff_ms(
                attempts, retry_base_seconds, retry_max_seconds
            )
            item["next_attempt_ms"] = now_ms + delay_ms
            if on_failure is not None:
                on_failure(item, error, attempts, False)
            save()
            break

    result["outbox_states"] = outbox_state_counts(
        pending,
        dead_letters,
        delivered_count=len(result["delivered"]),
    )
    return result
