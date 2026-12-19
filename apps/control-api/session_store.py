"""Persistent Session state and the Session state machine.

The state machine follows the Phase B design:

    STOPPED -> PROVISIONING -> BOOTSTRAPPING -> READY_WAIT_INGEST
             -> LIVE <-> DEGRADED -> HOLDING -> STOPPING -> FINISHED
                ^          ^           |
                +----------+-----------+

Any active state can fail into FAILED_CLEANUP (reaper still owns provider
resources) and then FAILED once cleanup completed. STOPPING is terminal for
new work; cleanup must finish before FINISHED.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
import uuid
import fcntl
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from state_safety import load_json_authority, mark_initialized, was_initialized
from media_control_delivery import (
    classify_audio_observation,
    normalize_audio_observation,
)


SESSION_STATES = {
    "STOPPED",
    "PROVISIONING",
    "BOOTSTRAPPING",
    "READY_WAIT_INGEST",
    "LIVE",
    "DEGRADED",
    "HOLDING",
    "STOPPING",
    "FINISHED",
    "FAILED_CLEANUP",
    "FAILED",
}

ACTIVE_STATES = {
    "PROVISIONING",
    "BOOTSTRAPPING",
    "READY_WAIT_INGEST",
    "LIVE",
    "DEGRADED",
    "HOLDING",
}

TERMINAL_STATES = {"STOPPED", "FINISHED", "FAILED"}
CAPACITY_STATES = ACTIVE_STATES | {"STOPPING", "FAILED_CLEANUP"}
SESSION_EVENT_LIMIT = 1000
# irlight#93: user-api events are owner-controlled input. Without a separate
# cap, mass posting evicts the internal audit trail (session.failed etc.) from
# the shared retention window. Cap user-authored events so the newest
# SESSION_EVENT_LIMIT - USER_EVENT_RETENTION_LIMIT internal events always
# survive regardless of user posting volume.
USER_EVENT_RETENTION_LIMIT = 200

def _enforce_event_retention(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Trim the event log without letting user posts evict the internal audit.

    irlight#93: user-api events are capped at USER_EVENT_RETENTION_LIMIT by
    dropping the oldest user-authored events first. Only afterwards is the
    overall SESSION_EVENT_LIMIT window applied. Because the user cap is
    strictly smaller than the window, the newest
    SESSION_EVENT_LIMIT - USER_EVENT_RETENTION_LIMIT non-user events are
    guaranteed to survive any volume of user posting. Sequence numbers stay
    monotonic; evicted entries surface as gaps through earliest_sequence in
    the pagination contract, which already exposes them.
    """
    user_positions = [
        index
        for index, entry in enumerate(events)
        if isinstance(entry, dict) and entry.get("origin") == "user-api"
    ]
    excess = len(user_positions) - USER_EVENT_RETENTION_LIMIT
    if excess > 0:
        drop = frozenset(user_positions[:excess])
        events = [entry for index, entry in enumerate(events) if index not in drop]
    return events[-SESSION_EVENT_LIMIT:]

MEDIA_CONTROL_AUDIO_DESIRED_MODES = frozenset({"LIVE", "MUTED"})
MEDIA_CONTROL_AUDIO_ACTUAL_MODES = frozenset(
    {"LIVE", "MUTED", "SILENT_FALLBACK", "APPLYING", "FAILED"}
)
# Issue #94: video desired is the operator's final state. ``AUTO`` delegates
# the live/standby choice to the existing input-health rules; ``FORCE_STANDBY``
# is an explicit manual pin the operator must clear themselves.
MEDIA_CONTROL_VIDEO_DESIRED_MODES = frozenset({"AUTO", "FORCE_STANDBY"})
# ``UNKNOWN`` is reserved for states the Node cannot yet confirm (follow-up
# slices); it is accepted by validation so persisted records stay readable.
MEDIA_CONTROL_VIDEO_ACTUAL_MODES = frozenset(
    {"LIVE", "STANDBY", "APPLYING", "UNKNOWN", "FAILED"}
)
MEDIA_CONTROL_VIDEO_STANDBY_REASONS = frozenset({"USER_REQUEST"})
UNUSABLE_MEDIA_REASONS = {"VIDEO_TIMEOUT", "AUDIO_TIMEOUT"}
FORMAT_REJECTION_REASONS = {
    "VIDEO_CODEC_UNSUPPORTED",
    "AUDIO_CODEC_UNSUPPORTED",
    "RESOLUTION_UNSUPPORTED",
    "AUDIO_CHANNELS_UNSUPPORTED",
}
SESSION_REQUIRED_TIMESTAMPS = frozenset({"created_at", "updated_at"})
SESSION_OPTIONAL_TIMESTAMPS = frozenset(
    {
        "relay_client_updated_at",
        "node_registered_at",
        "node_last_heartbeat_at",
        "provisioning_started_at",
        "ready_at",
        "first_ingest_at",
        "last_ingest_at",
        "hold_deadline_at",
        "recovery_candidate_since",
        "absolute_deadline_at",
    }
)
SESSION_TIMESTAMP_FIELDS = SESSION_REQUIRED_TIMESTAMPS | SESSION_OPTIONAL_TIMESTAMPS

TRANSITIONS: dict[str, set[str]] = {
    "STOPPED": {"PROVISIONING"},
    "PROVISIONING": {"BOOTSTRAPPING", "STOPPING", "FAILED_CLEANUP"},
    "BOOTSTRAPPING": {"READY_WAIT_INGEST", "STOPPING", "FAILED_CLEANUP"},
    "READY_WAIT_INGEST": {"LIVE", "DEGRADED", "STOPPING", "FAILED_CLEANUP"},
    "LIVE": {"DEGRADED", "HOLDING", "STOPPING", "FAILED_CLEANUP"},
    "DEGRADED": {"LIVE", "HOLDING", "STOPPING", "FAILED_CLEANUP"},
    "HOLDING": {"LIVE", "DEGRADED", "STOPPING", "FAILED_CLEANUP"},
    "STOPPING": {"FINISHED", "FAILED_CLEANUP"},
    "FAILED_CLEANUP": {"FAILED", "STOPPING"},
    "FINISHED": set(),
    "FAILED": set(),
}


class InvalidTransition(RuntimeError):
    pass


class EntitlementExceeded(RuntimeError):
    """Raised when a user has no free concurrent-session entitlement slot."""

    pass


class SessionStateError(RuntimeError):
    """Raised when persisted Session state cannot be trusted."""

    pass


class MediaControlIdempotencyConflict(RuntimeError):
    """Raised when an Idempotency-Key was used for a different command."""

    pass


class MediaControlVersionConflict(RuntimeError):
    """Raised when expected_version does not match the current command version."""

    def __init__(self, current: dict[str, Any]) -> None:
        super().__init__("media-control version conflict")
        self.current = current


class MediaControlNotRunning(RuntimeError):
    """Raised when a media-control command targets a terminated Session."""

    pass


class ProvisioningInProgress(RuntimeError):
    """Raised when another worker owns the Session provisioning lease."""

    pass


class OrphanCleanupInProgress(RuntimeError):
    """Raised when provider cleanup owns a Session ID tombstone."""

    pass


def _reject_non_finite_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number {value} is not allowed")


def _validated_timestamp(value: object, *, error: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SessionStateError(error)
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise SessionStateError(error) from None
    if not math.isfinite(number) or number < 0.0:
        raise SessionStateError(error)
    return number


def _validated_now(*, context: str = "Session writer clock") -> float:
    return _validated_timestamp(time.time(), error=f"{context} is invalid")


def _validated_derived_timestamp(
    base: float,
    offset: object,
    *,
    context: str,
) -> float:
    try:
        candidate = base + offset  # type: ignore[operator]
    except (OverflowError, TypeError, ValueError):
        raise SessionStateError(f"{context} is invalid") from None
    return _validated_timestamp(candidate, error=f"{context} is invalid")


def _validate_timestamp_changes(changes: dict[str, Any], *, context: str) -> None:
    for field in SESSION_TIMESTAMP_FIELDS:
        if field not in changes:
            continue
        value = changes[field]
        if value is None:
            if field in SESSION_REQUIRED_TIMESTAMPS:
                raise SessionStateError(f"{context} has invalid {field}")
            continue
        _validated_timestamp(value, error=f"{context} has invalid {field}")


def _require_nonempty_string(
    record: dict[str, Any], field: str, *, context: str
) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value:
        raise SessionStateError(f"{context} has invalid {field}")
    return value


def _require_finite_number(
    record: dict[str, Any], field: str, *, context: str, optional: bool = False
) -> float | None:
    value = record.get(field)
    if value is None and optional:
        return None
    return _validated_timestamp(value, error=f"{context} has invalid {field}")


def _require_bool(
    record: dict[str, Any], field: str, *, context: str, optional: bool = False
) -> bool | None:
    if field not in record and optional:
        return None
    value = record.get(field)
    if not isinstance(value, bool):
        raise SessionStateError(f"{context} has invalid {field}")
    return value


def _require_nonnegative_int(
    record: dict[str, Any], field: str, *, context: str, optional: bool = False
) -> int | None:
    if field not in record and optional:
        return None
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SessionStateError(f"{context} has invalid {field}")
    return value


def new_session_id() -> str:
    return str(uuid.uuid4())


def _default_media_control(now: float) -> dict[str, Any]:
    """Initial per-Session media-control state (Issue #15 command contract).

    ``desired_mode`` is the last accepted operator command; ``actual_mode`` is
    the last state confirmed applied by the Media Node. The two are kept
    separate so an accepted-but-unapplied command is reported as ``APPLYING``
    instead of pretending the Node already switched.
    """

    return {
        "audio": {
            "desired_mode": "LIVE",
            "actual_mode": "LIVE",
            "version": 0,
            "command_id": None,
            "idempotency_key": None,
            "updated_at": now,
        },
        "video": {
            "desired_mode": "AUTO",
            "actual_mode": "LIVE",
            "standby_reason": None,
            "version": 0,
            "command_id": None,
            "idempotency_key": None,
            "updated_at": now,
        },
    }


def new_session(
    *,
    user_id: str,
    environment: str = "dev",
    egress_mode: str = "DIRECT_PUSH",
    absolute_deadline_hours: float | None = None,
) -> dict[str, Any]:
    now = _validated_now(context="Session creation clock")
    absolute_deadline_at = None
    if absolute_deadline_hours:
        try:
            deadline_offset = absolute_deadline_hours * 3600
        except (OverflowError, TypeError, ValueError):
            raise SessionStateError("Session absolute deadline is invalid") from None
        absolute_deadline_at = _validated_derived_timestamp(
            now,
            deadline_offset,
            context="Session absolute deadline",
        )
    return {
        "session_id": new_session_id(),
        "user_id": user_id,
        "environment": environment,
        "egress_mode": egress_mode,
        "status": "STOPPED",
        "relay_client_status": None,
        "relay_client_connected": False,
        "relay_client_reader_count": 0,
        "relay_client_last_reason": None,
        "relay_client_updated_at": None,
        "idempotency_key": None,
        "prepare_request": None,
        "version": 0,
        "destination_id": None,
        "provider": None,
        "provider_volume_id": None,
        "provider_server_id": None,
        "provider_public_ipv4": None,
        "node_id": None,
        "node_boot_id": None,
        "node_registered_at": None,
        "node_last_heartbeat_at": None,
        "provisioning_started_at": None,
        "provisioning_operation_id": None,
        "provisioning_in_progress": False,
        "provisioning_cancel_requested": False,
        "ready_at": None,
        "first_ingest_at": None,
        "last_ingest_at": None,
        "hold_deadline_at": None,
        "recovery_candidate_since": None,
        "recovery_candidate_source_id": None,
        "absolute_deadline_at": absolute_deadline_at,
        "entitlement_id": None,
        "entitlement_reserved": False,
        "cleanup_pending": False,
        "failure_reason": None,
        "events": [],
        "next_event_seq": 1,
        "media_control": _default_media_control(now),
        "created_at": now,
        "updated_at": now,
    }


class SessionStore:
    """JSON-file persisted session store with process-safe transactions."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str] | None = None,
        *,
        recovery_stable_seconds: float | None = None,
    ) -> None:
        self.state_dir = Path(state_dir or os.getenv("STATE_DIR", "/state"))
        self.path = self.state_dir / "sessions.json"
        self.lock_path = self.state_dir / ".sessions.lock"
        self.lock = threading.Lock()
        if recovery_stable_seconds is None:
            try:
                recovery_stable_seconds = float(
                    os.getenv("RECOVERY_STABLE_SECONDS", "3.0")
                )
            except ValueError:
                recovery_stable_seconds = 3.0
        self.recovery_stable_seconds = max(0.0, recovery_stable_seconds)
        self._sessions: dict[str, dict[str, Any]] = {}
        self._orphan_cleanup_leases: dict[str, dict[str, Any]] = {}
        self._authoritative = False
        with self._state_lock(exclusive=False):
            pass

    @contextmanager
    def _state_lock(self, *, exclusive: bool):
        """Reload state while holding both thread and cross-process locks."""
        with self.lock:
            try:
                self.state_dir.mkdir(parents=True, exist_ok=True)
                with self.lock_path.open("a+", encoding="utf-8") as handle:
                    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                    fcntl.flock(handle.fileno(), operation)
                    try:
                        self._load()
                        yield
                    finally:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except SessionStateError:
                raise
            except OSError as exc:
                raise SessionStateError(
                    f"cannot lock Session state {self.path}: {exc}"
                ) from exc

    def _load(self) -> None:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                raw = load_json_authority(
                    handle,
                    parse_constant=_reject_non_finite_json_constant,
                )
        except FileNotFoundError:
            if was_initialized(self.path):
                raise SessionStateError(
                    f"Session state {self.path} disappeared after initialization"
                )
            self._sessions = {}
            self._orphan_cleanup_leases = {}
            self._authoritative = False
            return
        except (ValueError, OSError) as exc:
            raise SessionStateError(
                f"cannot read Session state {self.path}: {exc}"
            ) from exc

        if not isinstance(raw, dict) or not isinstance(raw.get("sessions"), dict):
            raise SessionStateError(f"invalid Session state payload in {self.path}")
        sessions = raw["sessions"]
        self._validate_sessions(sessions)
        leases = raw.get("orphan_cleanup_leases", {})
        if not isinstance(leases, dict):
            raise SessionStateError(f"invalid cleanup lease state in {self.path}")
        self._validate_cleanup_leases(leases)
        self._sessions = dict(sessions)
        self._orphan_cleanup_leases = dict(leases)
        mark_initialized(self.path)
        self._authoritative = True

    @staticmethod
    def _validate_sessions(sessions: dict[Any, Any]) -> None:
        optional_booleans = (
            "entitlement_reserved",
            "provisioning_in_progress",
            "provisioning_cancel_requested",
            "relay_client_connected",
        )

        for session_id, record in sessions.items():
            if (
                not isinstance(session_id, str)
                or not session_id
                or not isinstance(record, dict)
            ):
                raise SessionStateError("invalid Session state record")

            stored_id = _require_nonempty_string(
                record, "session_id", context="Session state record"
            )
            _require_nonempty_string(record, "user_id", context="Session state record")
            status = _require_nonempty_string(
                record, "status", context="Session state record"
            )
            if stored_id != session_id:
                raise SessionStateError(
                    "Session state record session_id does not match its key"
                )
            if status not in SESSION_STATES:
                raise SessionStateError("Session state record has unknown status")

            _require_nonnegative_int(
                record, "version", context="Session state record"
            )
            _require_bool(record, "cleanup_pending", context="Session state record")
            for field in SESSION_REQUIRED_TIMESTAMPS:
                _require_finite_number(record, field, context="Session state record")
            for field in SESSION_OPTIONAL_TIMESTAMPS:
                if field in record:
                    _require_finite_number(
                        record,
                        field,
                        context="Session state record",
                        optional=True,
                    )
            for field in optional_booleans:
                if field in record:
                    _require_bool(
                        record, field, context="Session state record", optional=True
                    )
            if "relay_client_reader_count" in record:
                _require_nonnegative_int(
                    record,
                    "relay_client_reader_count",
                    context="Session state record",
                    optional=True,
                )
            next_event_seq: int | None = None
            if "next_event_seq" in record:
                next_event_seq = _require_nonnegative_int(
                    record,
                    "next_event_seq",
                    context="Session state record",
                    optional=True,
                )
                if next_event_seq == 0:
                    raise SessionStateError(
                        "Session state record has invalid next_event_seq"
                    )

            events = record.get("events", [])
            if not isinstance(events, list):
                raise SessionStateError("Session state record has invalid events")
            previous_event_sequence = 0
            for event in events:
                if not isinstance(event, dict):
                    raise SessionStateError("Session state record has invalid event")
                event_sequence = _require_nonnegative_int(
                    event, "sequence", context="Session event"
                )
                if event_sequence == 0 or event_sequence <= previous_event_sequence:
                    raise SessionStateError("Session event sequence is not strictly increasing")
                previous_event_sequence = event_sequence

                _require_nonempty_string(event, "type", context="Session event")
                _require_nonempty_string(event, "origin", context="Session event")
                _require_finite_number(event, "occurred_at", context="Session event")

                reason_code = event.get("reason_code")
                if reason_code is not None and not isinstance(reason_code, str):
                    raise SessionStateError("Session event has invalid reason_code")
                if not isinstance(event.get("payload"), dict):
                    raise SessionStateError("Session event has invalid payload")

            if (
                next_event_seq is not None
                and previous_event_sequence > 0
                and next_event_seq <= previous_event_sequence
            ):
                raise SessionStateError(
                    "Session state record next_event_seq does not advance retained events"
                )

            media_control = record.get("media_control")
            if media_control is not None:
                if not isinstance(media_control, dict):
                    raise SessionStateError(
                        "Session state record has invalid media_control"
                    )
                audio = media_control.get("audio")
                if not isinstance(audio, dict):
                    raise SessionStateError(
                        "Session state record has invalid media_control audio"
                    )
                desired_mode = _require_nonempty_string(
                    audio,
                    "desired_mode",
                    context="Session media-control audio",
                )
                if desired_mode not in MEDIA_CONTROL_AUDIO_DESIRED_MODES:
                    raise SessionStateError(
                        "Session media-control audio has unknown desired_mode"
                    )
                actual_mode = _require_nonempty_string(
                    audio,
                    "actual_mode",
                    context="Session media-control audio",
                )
                if actual_mode not in MEDIA_CONTROL_AUDIO_ACTUAL_MODES:
                    raise SessionStateError(
                        "Session media-control audio has unknown actual_mode"
                    )
                _require_nonnegative_int(
                    audio,
                    "version",
                    context="Session media-control audio",
                )
                command_id = audio.get("command_id")
                if command_id is not None and not isinstance(command_id, str):
                    raise SessionStateError(
                        "Session media-control audio has invalid command_id"
                    )
                idempotency_key = audio.get("idempotency_key")
                if idempotency_key is not None and (
                    not isinstance(idempotency_key, str)
                    or not idempotency_key
                    or len(idempotency_key) > 200
                ):
                    raise SessionStateError(
                        "Session media-control audio has invalid idempotency_key"
                    )
                _require_finite_number(
                    audio,
                    "updated_at",
                    context="Session media-control audio",
                )
                # Issue #94: video is optional for backwards compatibility with
                # records written before the video slice existed; it is
                # backfilled on first command. When present it must be valid.
                video = media_control.get("video")
                if video is not None:
                    if not isinstance(video, dict):
                        raise SessionStateError(
                            "Session state record has invalid media_control video"
                        )
                    desired_mode = _require_nonempty_string(
                        video,
                        "desired_mode",
                        context="Session media-control video",
                    )
                    if desired_mode not in MEDIA_CONTROL_VIDEO_DESIRED_MODES:
                        raise SessionStateError(
                            "Session media-control video has unknown desired_mode"
                        )
                    actual_mode = _require_nonempty_string(
                        video,
                        "actual_mode",
                        context="Session media-control video",
                    )
                    if actual_mode not in MEDIA_CONTROL_VIDEO_ACTUAL_MODES:
                        raise SessionStateError(
                            "Session media-control video has unknown actual_mode"
                        )
                    standby_reason = video.get("standby_reason")
                    if standby_reason is not None and (
                        not isinstance(standby_reason, str)
                        or standby_reason not in MEDIA_CONTROL_VIDEO_STANDBY_REASONS
                    ):
                        raise SessionStateError(
                            "Session media-control video has unknown standby_reason"
                        )
                    _require_nonnegative_int(
                        video,
                        "version",
                        context="Session media-control video",
                    )
                    command_id = video.get("command_id")
                    if command_id is not None and not isinstance(command_id, str):
                        raise SessionStateError(
                            "Session media-control video has invalid command_id"
                        )
                    idempotency_key = video.get("idempotency_key")
                    if idempotency_key is not None and (
                        not isinstance(idempotency_key, str)
                        or not idempotency_key
                        or len(idempotency_key) > 200
                    ):
                        raise SessionStateError(
                            "Session media-control video has invalid idempotency_key"
                        )
                    _require_finite_number(
                        video,
                        "updated_at",
                        context="Session media-control video",
                    )

    @staticmethod
    def _validate_cleanup_leases(leases: dict[Any, Any]) -> None:
        for session_id, lease in leases.items():
            if (
                not isinstance(session_id, str)
                or not session_id
                or not isinstance(lease, dict)
            ):
                raise SessionStateError("invalid cleanup lease state record")
            _require_nonempty_string(lease, "lease_id", context="cleanup lease record")
            scope = _require_nonempty_string(
                lease, "scope", context="cleanup lease record"
            )
            if scope not in {"orphan", "session"}:
                raise SessionStateError("cleanup lease record has unknown scope")
            created_at = _require_finite_number(
                lease, "created_at", context="cleanup lease record"
            )
            expires_at = _require_finite_number(
                lease, "expires_at", context="cleanup lease record"
            )
            assert created_at is not None and expires_at is not None
            if expires_at <= created_at:
                raise SessionStateError("cleanup lease record has invalid expiry")

            if scope == "orphan":
                _require_nonempty_string(
                    lease, "resource_id", context="cleanup lease record"
                )
                _require_nonempty_string(
                    lease, "resource_kind", context="cleanup lease record"
                )
                continue

            expected_states = lease.get("expected_states")
            if (
                not isinstance(expected_states, list)
                or not expected_states
                or any(
                    not isinstance(state, str) or state not in SESSION_STATES
                    for state in expected_states
                )
            ):
                raise SessionStateError(
                    "cleanup lease record has invalid expected_states"
                )

    def _persist(self) -> None:
        self._validate_sessions(self._sessions)
        self._validate_cleanup_leases(self._orphan_cleanup_leases)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                try:
                    json.dump(
                        {
                            "sessions": self._sessions,
                            "orphan_cleanup_leases": self._orphan_cleanup_leases,
                        },
                        handle,
                        ensure_ascii=False,
                        sort_keys=True,
                        allow_nan=False,
                    )
                except (TypeError, ValueError) as exc:
                    raise SessionStateError(
                        "Session state cannot be serialized"
                    ) from exc
                handle.flush()
                os.fsync(handle.fileno())
            # A missing sessions.json must never look like a pristine store
            # after an attempted authoritative commit. Arm the durable fuse
            # before publishing the payload, matching state_safety's contract.
            mark_initialized(self.path)
            os.replace(temporary, self.path)
            directory_fd = os.open(self.state_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            self._authoritative = True
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    @staticmethod
    def _next_event_sequence(session: dict[str, Any]) -> int:
        try:
            configured = int(session.get("next_event_seq", 0))
        except (TypeError, ValueError):
            configured = 0
        if configured > 0:
            return configured
        maximum = 0
        for event in session.get("events", []):
            if not isinstance(event, dict):
                continue
            try:
                maximum = max(maximum, int(event.get("sequence", 0)))
            except (TypeError, ValueError):
                continue
        return maximum + 1

    @staticmethod
    def _clear_recovery_candidate(session: dict[str, Any]) -> None:
        session["recovery_candidate_since"] = None
        session["recovery_candidate_source_id"] = None

    def _recovery_candidate_ready(
        self,
        session: dict[str, Any],
        *,
        source_id: object,
        current: float,
    ) -> bool:
        candidate_since_raw = session.get("recovery_candidate_since")
        candidate_source = session.get("recovery_candidate_source_id")
        try:
            candidate_since = (
                float(candidate_since_raw) if candidate_since_raw is not None else None
            )
        except (TypeError, ValueError):
            candidate_since = None

        if candidate_since is None or candidate_source != source_id or current < candidate_since:
            session["recovery_candidate_since"] = current
            session["recovery_candidate_source_id"] = source_id
            return self.recovery_stable_seconds <= 0.0

        return current - candidate_since >= self.recovery_stable_seconds

    def _append_event_locked(
        self,
        session: dict[str, Any],
        *,
        event_type: str,
        reason_code: str | None,
        payload: dict[str, Any],
        origin: str,
        occurred_at: float,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        occurred_at = _validated_timestamp(
            occurred_at,
            error="Session event has invalid occurred_at",
        )
        sequence = self._next_event_sequence(session)
        event = {
            "sequence": sequence,
            "type": event_type[:100],
            "reason_code": reason_code[:100] if reason_code else None,
            "payload": payload,
            "occurred_at": occurred_at,
            "origin": origin[:50],
        }
        if idempotency_key is not None:
            event["idempotency_key"] = idempotency_key[:200]
        events = list(session.get("events", []))
        events.append(event)
        session["events"] = _enforce_event_retention(events)
        session["next_event_seq"] = sequence + 1
        return dict(event)

    def create(self, session_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        with self._state_lock(exclusive=True):
            session = new_session(**kwargs)
            if session_id is not None:
                self._reject_active_cleanup_lease_locked(session_id)
                if session_id in self._sessions:
                    return dict(self._sessions[session_id])
                session["session_id"] = session_id
            self._sessions[session["session_id"]] = session
            self._persist()
            return dict(session)

    def reserve_prepare_slot(
        self,
        session_id: str,
        *,
        user_id: str,
        environment: str,
        entitlement_id: str,
        max_concurrent_sessions: int,
    ) -> dict[str, Any]:
        if max_concurrent_sessions < 1:
            raise EntitlementExceeded("concurrent session entitlement is disabled")

        with self._state_lock(exclusive=True):
            self._reject_active_cleanup_lease_locked(session_id)
            existing = self._sessions.get(session_id)
            if existing is not None and existing.get("user_id") != user_id:
                raise KeyError(session_id)
            if existing is not None and existing.get("status") in {"FINISHED", "FAILED"}:
                return dict(existing)
            if existing is not None and (
                existing.get("entitlement_reserved")
                or existing.get("status") in CAPACITY_STATES
            ):
                updated_at = _validated_now(context="Session reservation clock")
                existing["entitlement_id"] = entitlement_id
                existing["entitlement_reserved"] = True
                existing["updated_at"] = updated_at
                self._persist()
                return dict(existing)

            occupied = 0
            for other_id, session in self._sessions.items():
                if other_id == session_id or session.get("user_id") != user_id:
                    continue
                if session.get("entitlement_reserved") or session.get("status") in CAPACITY_STATES:
                    occupied += 1
            if occupied >= max_concurrent_sessions:
                raise EntitlementExceeded(
                    f"concurrent session limit exceeded ({occupied}/{max_concurrent_sessions})"
                )

            is_new = existing is None
            if existing is None:
                existing = new_session(
                    user_id=user_id,
                    environment=environment,
                    absolute_deadline_hours=12.0,
                )
                existing["session_id"] = session_id
            updated_at = _validated_now(context="Session reservation clock")
            existing["entitlement_id"] = entitlement_id
            existing["entitlement_reserved"] = True
            existing["updated_at"] = updated_at
            if is_new:
                self._sessions[session_id] = existing
            self._persist()
            return dict(existing)

    def begin_prepare(
        self,
        session_id: str,
        *,
        user_id: str,
        environment: str,
        entitlement_id: str,
        max_concurrent_sessions: int,
        destination_id: str | None,
        egress_mode: str,
        idempotency_key: str,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically bind a prepare request, configuration and capacity slot.

        Returns ``(session, replay)``. Once bound, neither a concurrent request
        nor a later Idempotency-Key can mutate the Session's transport target.
        """
        if max_concurrent_sessions < 1:
            raise EntitlementExceeded("concurrent session entitlement is disabled")
        request = {
            "environment": environment,
            "destination_id": destination_id,
            "egress_mode": egress_mode,
        }
        with self._state_lock(exclusive=True):
            self._reject_active_cleanup_lease_locked(session_id)
            existing = self._sessions.get(session_id)
            if existing is not None and existing.get("user_id") != user_id:
                raise KeyError(session_id)
            if existing is not None and existing.get("status") in {"FINISHED", "FAILED"}:
                raise InvalidTransition(
                    f"session {session_id} is {existing.get('status')}"
                )

            if existing is not None and existing.get("idempotency_key") is not None:
                configured = existing.get("prepare_request")
                if not isinstance(configured, dict):
                    configured = {
                        "environment": existing.get("environment"),
                        "destination_id": existing.get("destination_id"),
                        "egress_mode": existing.get("egress_mode", "DIRECT_PUSH"),
                    }
                if configured != request:
                    if configured.get("egress_mode") != egress_mode:
                        raise InvalidTransition("egress mode cannot be changed")
                    if configured.get("destination_id") != destination_id:
                        raise InvalidTransition("destination cannot be changed")
                    raise InvalidTransition("environment cannot be changed")
                if existing.get("idempotency_key") != idempotency_key:
                    raise InvalidTransition(
                        "session is already bound to another Idempotency-Key"
                    )
                return dict(existing), True

            occupied = 0
            for other_id, session in self._sessions.items():
                if other_id == session_id or session.get("user_id") != user_id:
                    continue
                if session.get("entitlement_reserved") or session.get("status") in CAPACITY_STATES:
                    occupied += 1
            if occupied >= max_concurrent_sessions:
                raise EntitlementExceeded(
                    f"concurrent session limit exceeded ({occupied}/{max_concurrent_sessions})"
                )

            is_new = existing is None
            if existing is None:
                existing = new_session(
                    user_id=user_id,
                    environment=environment,
                    egress_mode=egress_mode,
                    absolute_deadline_hours=12.0,
                )
                existing["session_id"] = session_id
            updated_at = _validated_now(context="Session prepare clock")
            existing.update(
                {
                    "environment": environment,
                    "destination_id": destination_id,
                    "egress_mode": egress_mode,
                    "prepare_request": request,
                    "idempotency_key": idempotency_key,
                    "entitlement_id": entitlement_id,
                    "entitlement_reserved": True,
                    "updated_at": updated_at,
                }
            )
            if is_new:
                self._sessions[session_id] = existing
            self._persist()
            return dict(existing), False

    def get_prepare_replay(
        self,
        session_id: str,
        *,
        user_id: str,
        environment: str,
        destination_id: str | None,
        egress_mode: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        """Return an exact committed replay without external revalidation."""
        request = {
            "environment": environment,
            "destination_id": destination_id,
            "egress_mode": egress_mode,
        }
        with self._state_lock(exclusive=False):
            existing = self._sessions.get(session_id)
            if existing is None:
                return None
            if existing.get("user_id") != user_id:
                raise KeyError(session_id)
            if existing.get("idempotency_key") != idempotency_key:
                return None
            configured = existing.get("prepare_request")
            if not isinstance(configured, dict):
                configured = {
                    "environment": existing.get("environment"),
                    "destination_id": existing.get("destination_id"),
                    "egress_mode": existing.get("egress_mode", "DIRECT_PUSH"),
                }
            if configured != request:
                raise InvalidTransition(
                    "Idempotency-Key was already used with different prepare parameters"
                )
            return dict(existing)

    def get(self, session_id: str) -> dict[str, Any] | None:
        with self._state_lock(exclusive=False):
            value = self._sessions.get(session_id)
            return dict(value) if value else None

    def list(self) -> list[dict[str, Any]]:
        with self._state_lock(exclusive=False):
            return [dict(value) for value in self._sessions.values()]

    def authoritative_snapshot(self) -> list[dict[str, Any]]:
        """Return one trusted snapshot or refuse provider-wide decisions."""
        with self._state_lock(exclusive=False):
            if not self._authoritative:
                raise SessionStateError(
                    f"Session state {self.path} is missing or uninitialized"
                )
            return [dict(value) for value in self._sessions.values()]

    def find_by_provider_server_id(
        self,
        provider_server_id: str,
        *,
        states: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        with self._state_lock(exclusive=False):
            return [
                dict(session)
                for session in self._sessions.values()
                if session.get("provider_server_id") == provider_server_id
                and (states is None or session.get("status") in states)
            ]

    def update(self, session_id: str, **changes: Any) -> dict[str, Any]:
        _validate_timestamp_changes(changes, context="Session update")
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            updated_at = _validated_now(context="Session update clock")
            session.update(changes)
            session["updated_at"] = updated_at
            self._persist()
            return dict(session)

    def claim_provisioning(
        self,
        session_id: str,
        *,
        operation_id: str,
        started_at: float,
    ) -> dict[str, Any]:
        """Atomically acquire the single provisioning lease for a Session."""
        started_at = _validated_timestamp(
            started_at,
            error="Session provisioning has invalid started_at",
        )
        with self._state_lock(exclusive=True):
            self._reject_active_cleanup_lease_locked(session_id)
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            current = str(session.get("status"))
            existing = session.get("provisioning_operation_id")
            if current not in {"STOPPED", "PROVISIONING", "BOOTSTRAPPING"}:
                raise InvalidTransition(f"cannot provision Session in {current}")
            if existing and existing != operation_id:
                raise ProvisioningInProgress(
                    f"session {session_id} is already being provisioned"
                )
            updated_at = _validated_now(context="Session provisioning clock")
            session.update(
                {
                    "status": "PROVISIONING",
                    "provisioning_operation_id": operation_id,
                    "provisioning_in_progress": True,
                    "provisioning_cancel_requested": False,
                    "provisioning_started_at": started_at,
                    "cleanup_pending": False,
                    "updated_at": updated_at,
                }
            )
            self._persist()
            return dict(session)

    def _active_cleanup_lease_locked(
        self, session_id: str, *, current: float | None = None
    ) -> dict[str, Any] | None:
        lease = self._orphan_cleanup_leases.get(session_id)
        if lease is None:
            return None
        now = (
            _validated_now(context="Session cleanup lease clock")
            if current is None
            else _validated_timestamp(
                current,
                error="Session cleanup lease clock is invalid",
            )
        )
        expires_at = _validated_timestamp(
            lease.get("expires_at"),
            error="cleanup lease record has invalid expires_at",
        )
        if expires_at <= now:
            return None
        return lease

    def _reject_active_cleanup_lease_locked(self, session_id: str) -> None:
        if self._active_cleanup_lease_locked(session_id) is not None:
            raise OrphanCleanupInProgress(
                f"provider cleanup is in progress for Session {session_id}"
            )

    @staticmethod
    def _matches_fields(
        session: dict[str, Any], expected_fields: dict[str, Any] | None
    ) -> bool:
        return all(
            session.get(field) == expected
            for field, expected in (expected_fields or {}).items()
        )

    def claim_orphan_cleanup(
        self,
        session_id: str,
        *,
        resource_id: str,
        resource_kind: str,
        lease_seconds: float = 900.0,
    ) -> str | None:
        """Tombstone a Session ID so provisioning cannot race a provider delete."""
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is not None and str(session.get("status")) not in TERMINAL_STATES:
                return None
            if self._active_cleanup_lease_locked(session_id) is not None:
                return None
            now = _validated_now(context="Orphan cleanup lease clock")
            try:
                lease_offset = max(1.0, lease_seconds)
            except (TypeError, ValueError):
                raise SessionStateError("Orphan cleanup lease expiry is invalid") from None
            expires_at = _validated_derived_timestamp(
                now,
                lease_offset,
                context="Orphan cleanup lease expiry",
            )
            lease_id = str(uuid.uuid4())
            self._orphan_cleanup_leases[session_id] = {
                "lease_id": lease_id,
                "scope": "orphan",
                "resource_id": resource_id,
                "resource_kind": resource_kind,
                "created_at": now,
                "expires_at": expires_at,
            }
            self._persist()
            return lease_id

    def orphan_cleanup_still_owned(self, session_id: str, lease_id: str) -> bool:
        with self._state_lock(exclusive=False):
            session = self._sessions.get(session_id)
            lease = self._active_cleanup_lease_locked(session_id)
            return bool(
                lease is not None
                and lease.get("lease_id") == lease_id
                and lease.get("scope", "orphan") == "orphan"
                and (session is None or str(session.get("status")) in TERMINAL_STATES)
            )

    def release_orphan_cleanup(self, session_id: str, lease_id: str) -> None:
        with self._state_lock(exclusive=True):
            lease = self._orphan_cleanup_leases.get(session_id)
            if lease is None or lease.get("lease_id") != lease_id:
                return
            self._orphan_cleanup_leases.pop(session_id, None)
            self._persist()

    def claim_session_cleanup(
        self,
        session_id: str,
        *,
        expected_states: set[str] | None = None,
        lease_seconds: float = 900.0,
    ) -> str | None:
        """Serialize destructive cleanup for one non-terminal Session."""
        allowed = expected_states or {"STOPPING", "FAILED_CLEANUP"}
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None or str(session.get("status")) not in allowed:
                return None
            if self._active_cleanup_lease_locked(session_id) is not None:
                return None
            now = _validated_now(context="Session cleanup lease clock")
            try:
                lease_offset = max(1.0, lease_seconds)
            except (TypeError, ValueError):
                raise SessionStateError("Session cleanup lease expiry is invalid") from None
            expires_at = _validated_derived_timestamp(
                now,
                lease_offset,
                context="Session cleanup lease expiry",
            )
            lease_id = str(uuid.uuid4())
            self._orphan_cleanup_leases[session_id] = {
                "lease_id": lease_id,
                "scope": "session",
                "expected_states": sorted(allowed),
                "created_at": now,
                "expires_at": expires_at,
            }
            self._persist()
            return lease_id

    def session_cleanup_still_owned(self, session_id: str, lease_id: str) -> bool:
        with self._state_lock(exclusive=False):
            session = self._sessions.get(session_id)
            lease = self._active_cleanup_lease_locked(session_id)
            expected_states = set(lease.get("expected_states", [])) if lease else set()
            return bool(
                session is not None
                and lease is not None
                and lease.get("lease_id") == lease_id
                and lease.get("scope") == "session"
                and str(session.get("status")) in expected_states
            )

    def release_session_cleanup(self, session_id: str, lease_id: str) -> None:
        with self._state_lock(exclusive=True):
            lease = self._orphan_cleanup_leases.get(session_id)
            if (
                lease is None
                or lease.get("lease_id") != lease_id
                or lease.get("scope") != "session"
            ):
                return
            self._orphan_cleanup_leases.pop(session_id, None)
            self._persist()

    def provisioning_checkpoint(
        self,
        session_id: str,
        *,
        operation_id: str,
        next_state: str | None = None,
        complete: bool = False,
        **changes: Any,
    ) -> dict[str, Any]:
        """Persist provider IDs and advance only while the lease is owned."""
        _validate_timestamp_changes(changes, context="Session provisioning checkpoint")
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            if session.get("provisioning_operation_id") != operation_id:
                raise ProvisioningInProgress(
                    f"provisioning lease for {session_id} is no longer owned"
                )

            updated_at = _validated_now(context="Session provisioning checkpoint clock")
            session.update(changes)
            current = str(session.get("status"))
            cancelled = bool(session.get("provisioning_cancel_requested")) or current in {
                "STOPPING",
                "FAILED_CLEANUP",
                "FINISHED",
                "FAILED",
            }
            if next_state is not None and not cancelled:
                allowed = TRANSITIONS.get(current, set())
                if next_state not in allowed:
                    raise InvalidTransition(f"{current} -> {next_state} not allowed")
                session["status"] = next_state
                self._clear_recovery_candidate(session)
            if complete and not cancelled:
                session["provisioning_operation_id"] = None
                session["provisioning_in_progress"] = False
                session["provisioning_cancel_requested"] = False
            session["updated_at"] = updated_at
            self._persist()
            return dict(session)

    def request_stop(self, session_id: str) -> dict[str, Any]:
        """Atomically request cancellation before any resource cleanup."""
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            current = str(session.get("status"))
            if current in TERMINAL_STATES:
                return dict(session)
            if current not in ACTIVE_STATES | {"STOPPING", "FAILED_CLEANUP"}:
                raise InvalidTransition(f"cannot stop Session in {current}")
            updated_at = _validated_now(context="Session stop clock")
            session.update(
                {
                    "status": "STOPPING",
                    "provisioning_cancel_requested": True,
                    "cleanup_pending": True,
                    "updated_at": updated_at,
                }
            )
            self._clear_recovery_candidate(session)
            self._persist()
            return dict(session)

    def request_stop_if_current(
        self,
        session_id: str,
        *,
        expected_status: str,
        expected_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Request STOPPING only if the reaper snapshot is still current."""
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if (
                session is None
                or str(session.get("status")) != expected_status
                or not self._matches_fields(session, expected_fields)
            ):
                return None
            updated_at = _validated_now(context="Session stop clock")
            session.update(
                {
                    "status": "STOPPING",
                    "provisioning_cancel_requested": True,
                    "cleanup_pending": True,
                    "updated_at": updated_at,
                }
            )
            self._clear_recovery_candidate(session)
            self._persist()
            return dict(session)

    def append_event(
        self,
        session_id: str,
        *,
        event_type: str,
        reason_code: str | None = None,
        payload: dict[str, Any] | None = None,
        origin: str = "control-api",
        occurred_at: float | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Append one event, deduplicating user retries by idempotency key.

        When ``idempotency_key`` is given, a retry of the same POST (client
        timeout, double submit) returns the already recorded event unchanged
        instead of duplicating the row. The key is scoped to this session and
        origin, and its memory lives with the event row itself: once
        retention evicts the original event the key may be reused, which is
        consistent with the documented bounded-retention contract.
        """
        current = (
            _validated_now(context="Session event clock")
            if occurred_at is None
            else _validated_timestamp(
                occurred_at,
                error="Session event has invalid occurred_at",
            )
        )
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            if idempotency_key is not None:
                for existing in session.get("events", []):
                    if (existing.get("origin") == origin
                            and existing.get("idempotency_key") == idempotency_key):
                        replay = dict(existing)
                        replay["deduplicated"] = True
                        return replay
            event = self._append_event_locked(
                session,
                event_type=event_type,
                reason_code=reason_code,
                payload=dict(payload or {}),
                origin=origin,
                occurred_at=current,
                idempotency_key=idempotency_key,
            )
            session["updated_at"] = current
            self._persist()
            return event

    def set_audio_desired(
        self,
        session_id: str,
        *,
        mode: str,
        expected_version: int,
        idempotency_key: str,
        operator: str,
        occurred_at: float | None = None,
    ) -> dict[str, Any]:
        """Accept a final-state audio command for one Session (Issue #15).

        This is a PUT of the desired final state, not a toggle. The same
        ``Idempotency-Key`` replays the recorded response without bumping the
        version; the same key with a different mode conflicts. A stale
        ``expected_version`` conflicts with the current version. Accepted
        commands are recorded as a ``media_control.audio.requested`` internal
        event inside the same authority transaction. ``actual_mode`` becomes
        ``APPLYING`` whenever the new desired differs from the last confirmed
        state; Node delivery and the applied/failed acknowledgement are
        follow-up work under Issue #15.
        """

        if mode not in MEDIA_CONTROL_AUDIO_DESIRED_MODES:
            raise ValueError("audio mode must be LIVE or MUTED")
        if isinstance(expected_version, bool) or not isinstance(
            expected_version, int
        ) or expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer")
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > 200
        ):
            raise ValueError("Idempotency-Key is required and must be <= 200 chars")

        current = (
            _validated_now(context="Session media-control clock")
            if occurred_at is None
            else _validated_timestamp(
                occurred_at,
                error="Session media-control command has invalid occurred_at",
            )
        )
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            if session.get("status") in TERMINAL_STATES:
                raise MediaControlNotRunning("session is not running")

            media_control = session.get("media_control")
            if not isinstance(media_control, dict):
                media_control = _default_media_control(current)
                session["media_control"] = media_control
            audio = media_control.get("audio")
            if not isinstance(audio, dict):
                audio = _default_media_control(current)["audio"]
                media_control["audio"] = audio

            response = {
                "desired_mode": audio["desired_mode"],
                "actual_mode": audio["actual_mode"],
                "version": audio["version"],
                "command_id": audio["command_id"],
            }
            if audio["idempotency_key"] == idempotency_key:
                if audio["desired_mode"] != mode:
                    raise MediaControlIdempotencyConflict(
                        "Idempotency-Key was already used for another mode"
                    )
                return response
            if expected_version != audio["version"]:
                raise MediaControlVersionConflict(response)

            audio["desired_mode"] = mode
            audio["version"] += 1
            audio["command_id"] = str(uuid.uuid4())
            audio["idempotency_key"] = idempotency_key
            audio["updated_at"] = current
            if audio["actual_mode"] != mode:
                audio["actual_mode"] = "APPLYING"
            session["updated_at"] = current
            self._append_event_locked(
                session,
                event_type="media_control.audio.requested",
                reason_code=None,
                payload={
                    "command_id": audio["command_id"],
                    "desired_mode": mode,
                    "version": audio["version"],
                    "operator_user_id": operator,
                },
                origin="control-api",
                occurred_at=current,
            )
            self._persist()
            return {
                "desired_mode": mode,
                "actual_mode": audio["actual_mode"],
                "version": audio["version"],
                "command_id": audio["command_id"],
            }

    def set_video_desired(
        self,
        session_id: str,
        *,
        mode: str,
        expected_version: int,
        idempotency_key: str,
        operator: str,
        occurred_at: float | None = None,
    ) -> dict[str, Any]:
        """Accept a final-state video command for one Session (Issue #94).

        Same command contract as audio (#15): a PUT of the desired final
        state, not a toggle. ``FORCE_STANDBY`` pins the Session to the standby
        screen until the operator explicitly returns to ``AUTO``; restarting
        or reconnecting any component must not clear the pin, so the desired
        state is persisted inside the same authority transaction as the
        ``media_control.video.requested`` internal event. ``standby_reason``
        becomes ``USER_REQUEST`` while pinned and is cleared on ``AUTO``;
        input-health reasons (``INGEST_UNAVAILABLE``) are written by the
        Node-side application slice, not here. ``actual_mode`` becomes
        ``APPLYING`` whenever the new desired differs from the last confirmed
        state, so an accepted-but-unapplied command is never reported as if
        the Node already switched. Video and audio are independent channels:
        neither command mutates the other channel's desired state.
        """

        if mode not in MEDIA_CONTROL_VIDEO_DESIRED_MODES:
            raise ValueError("video mode must be AUTO or FORCE_STANDBY")
        if isinstance(expected_version, bool) or not isinstance(
            expected_version, int
        ) or expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer")
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > 200
        ):
            raise ValueError("Idempotency-Key is required and must be <= 200 chars")

        current = (
            _validated_now(context="Session media-control clock")
            if occurred_at is None
            else _validated_timestamp(
                occurred_at,
                error="Session media-control command has invalid occurred_at",
            )
        )
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            if session.get("status") in TERMINAL_STATES:
                raise MediaControlNotRunning("session is not running")

            media_control = session.get("media_control")
            if not isinstance(media_control, dict):
                media_control = _default_media_control(current)
                session["media_control"] = media_control
            video = media_control.get("video")
            if not isinstance(video, dict):
                video = _default_media_control(current)["video"]
                media_control["video"] = video

            response = {
                "desired_mode": video["desired_mode"],
                "actual_mode": video["actual_mode"],
                "standby_reason": video.get("standby_reason"),
                "version": video["version"],
                "command_id": video["command_id"],
            }
            if video["idempotency_key"] == idempotency_key:
                if video["desired_mode"] != mode:
                    raise MediaControlIdempotencyConflict(
                        "Idempotency-Key was already used for another mode"
                    )
                return response
            if expected_version != video["version"]:
                raise MediaControlVersionConflict(response)

            video["desired_mode"] = mode
            video["version"] += 1
            video["command_id"] = str(uuid.uuid4())
            video["idempotency_key"] = idempotency_key
            video["updated_at"] = current
            # 手動固定の理由は利用者の明示操作だけが立てる。AUTO へ戻すときは
            # 手動理由を必ず解除する（入力健全性に由来する STANDBY 継続は
            # Node 側スライスが actual と理由を別途確認する）。
            video["standby_reason"] = (
                "USER_REQUEST" if mode == "FORCE_STANDBY" else None
            )
            expected_actual = "STANDBY" if mode == "FORCE_STANDBY" else "LIVE"
            if video["actual_mode"] != expected_actual:
                video["actual_mode"] = "APPLYING"
            session["updated_at"] = current
            self._append_event_locked(
                session,
                event_type="media_control.video.requested",
                reason_code=None,
                payload={
                    "command_id": video["command_id"],
                    "desired_mode": mode,
                    "version": video["version"],
                    "operator_user_id": operator,
                },
                origin="control-api",
                occurred_at=current,
            )
            self._persist()
            return {
                "desired_mode": mode,
                "actual_mode": video["actual_mode"],
                "standby_reason": video["standby_reason"],
                "version": video["version"],
                "command_id": video["command_id"],
            }

    def apply_media_control_audio_observation(
        self,
        session_id: str,
        *,
        node_id: str,
        observation: dict[str, Any],
        occurred_at: float | None = None,
    ) -> str:
        """Apply a Node audio-control ACK inside one authority transaction.

        Classification happens inside the exclusive lock so a heartbeat that
        was in flight while the operator issued a newer command can never roll
        the confirmed state backward. Only a ``matched`` observation — same
        version and same command id as the persisted command — may confirm the
        actual mode, and ``media_control.audio.applied`` is recorded once per
        confirmed transition. Reordering, duplication, or loss of heartbeats
        is safe: stale/future/mismatched observations are classified but never
        mutate authority.
        """

        current = (
            _validated_now(context="Session media-control observation clock")
            if occurred_at is None
            else _validated_timestamp(
                occurred_at,
                error="Session media-control observation has invalid occurred_at",
            )
        )
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            if session.get("node_id") != node_id:
                raise RuntimeError("node is not assigned to session")
            if session.get("status") not in ACTIVE_STATES:
                return "inactive"
            media_control = session.get("media_control")
            if not isinstance(media_control, dict):
                media_control = _default_media_control(current)
                session["media_control"] = media_control
            elif not isinstance(media_control.get("audio"), dict):
                media_control["audio"] = _default_media_control(current)["audio"]
            classification = classify_audio_observation(session, observation)
            if classification != "matched":
                return classification
            normalized = normalize_audio_observation(observation)
            audio = media_control["audio"]
            observed_mode = normalized["actual_mode"]
            if audio["actual_mode"] == observed_mode:
                # No transition to confirm; heartbeats are frequent, so the
                # repeat ACK must not rewrite authority every time.
                return "matched"
            audio["actual_mode"] = observed_mode
            session["updated_at"] = current
            self._append_event_locked(
                session,
                event_type="media_control.audio.applied",
                reason_code=None,
                payload={
                    "command_id": audio["command_id"],
                    "actual_mode": observed_mode,
                    "version": audio["version"],
                    "node_id": node_id,
                },
                origin="node-agent",
                occurred_at=current,
            )
            self._persist()
            return "matched"

    def bind_node(
        self,
        session_id: str,
        *,
        node_id: str,
        boot_id: str,
        provider_server_id: str,
        registered_at: float | None = None,
    ) -> dict[str, Any]:
        current = (
            _validated_now(context="Session node registration clock")
            if registered_at is None
            else _validated_timestamp(
                registered_at,
                error="Session node registration timestamp is invalid",
            )
        )
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            if session.get("provider_server_id") != provider_server_id:
                raise RuntimeError("node provider server does not match session")
            if session.get("status") not in ACTIVE_STATES:
                raise RuntimeError(f"session {session_id} is not active")
            session["node_id"] = node_id
            session["node_boot_id"] = boot_id
            session["node_registered_at"] = current
            session["node_last_heartbeat_at"] = None
            session["updated_at"] = current
            self._persist()
            return dict(session)

    def record_node_heartbeat(
        self,
        session_id: str,
        *,
        node_id: str,
        boot_id: str,
        observed_at: float,
        node_ready: bool = False,
    ) -> bool:
        """Persist the heartbeat generation used by reaper CAS decisions."""
        observed_at = _validated_timestamp(
            observed_at,
            error="Session heartbeat timestamp is invalid",
        )
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if (
                session is None
                or session.get("status") not in ACTIVE_STATES
                or session.get("node_id") != node_id
                or session.get("node_boot_id") != boot_id
            ):
                return False
            previous = session.get("node_last_heartbeat_at")
            try:
                if previous is not None and float(previous) > observed_at:
                    return False
            except (TypeError, ValueError):
                return False
            session["node_last_heartbeat_at"] = observed_at
            if node_ready and session.get("status") == "BOOTSTRAPPING":
                session["status"] = "READY_WAIT_INGEST"
                session["ready_at"] = observed_at
            # Do not touch updated_at: HOLDING timeout recovery uses it only
            # as a legacy interval baseline.
            self._persist()
            return True

    def update_if_current(
        self,
        session_id: str,
        *,
        expected_status: str,
        expected_fields: dict[str, Any],
        event: dict[str, Any] | None = None,
        **changes: Any,
    ) -> dict[str, Any] | None:
        """Apply an update (and optional audit event) against one snapshot."""
        _validate_timestamp_changes(changes, context="Session conditional update")
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if (
                session is None
                or str(session.get("status")) != expected_status
                or not self._matches_fields(session, expected_fields)
            ):
                return None
            current = _validated_now(context="Session conditional update clock")
            event_occurred_at: float | None = None
            if event is not None:
                event_occurred_at = _validated_timestamp(
                    event.get("occurred_at", current),
                    error="Session event has invalid occurred_at",
                )
            session.update(changes)
            if event is not None:
                assert event_occurred_at is not None
                self._append_event_locked(
                    session,
                    event_type=str(event.get("event_type", "session.updated")),
                    reason_code=(
                        str(event["reason_code"])
                        if event.get("reason_code") is not None
                        else None
                    ),
                    payload=dict(event.get("payload", {})),
                    origin=str(event.get("origin", "control-api")),
                    occurred_at=event_occurred_at,
                )
                current = event_occurred_at
            session["updated_at"] = current
            self._persist()
            return dict(session)

    def apply_ingest_observation(
        self,
        session_id: str,
        *,
        node_id: str,
        event_types: list[str],
        observation: dict[str, Any],
        occurred_at: float | None = None,
    ) -> dict[str, Any]:
        """Atomically append Node ingest events and update Session lifecycle."""
        current = (
            _validated_now(context="Session ingest observation clock")
            if occurred_at is None
            else _validated_timestamp(
                occurred_at,
                error="Session ingest observation timestamp is invalid",
            )
        )
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            if session.get("node_id") not in {None, node_id}:
                raise RuntimeError("node is not assigned to session")
            if session.get("status") not in ACTIVE_STATES:
                return dict(session)

            payload = {
                "node_id": node_id,
                "status": observation.get("status"),
                "path": observation.get("path"),
                "online": bool(observation.get("online", False)),
                "source_type": observation.get("source_type"),
                "source_id": observation.get("source_id"),
                "bitrate_bps": observation.get("bitrate_bps"),
                "max_bitrate_bps": observation.get("max_bitrate_bps"),
                "tracks": observation.get("tracks", []),
                "quality": observation.get("quality"),
                "reasons": observation.get("reasons", []),
                "warnings": observation.get("warnings", []),
                "enforced": observation.get("enforced", False),
                "observed_at": observation.get("observed_at"),
            }
            for event_type in event_types:
                reasons = payload.get("reasons") or []
                reason_code = (
                    str(reasons[0])[:100]
                    if event_type in {"ingest.rejected", "ingest.degraded"} and reasons
                    else None
                )
                self._append_event_locked(
                    session,
                    event_type=event_type,
                    reason_code=reason_code,
                    payload=dict(payload),
                    origin="node-agent",
                    occurred_at=current,
                )

            online = bool(observation.get("online", False))
            ingest_status = str(observation.get("status", ""))
            state = str(session.get("status", ""))
            reasons = [str(reason)[:100] for reason in (payload.get("reasons") or [])]
            degraded_reason = reasons[0] if reasons else None
            unusable_reason = next(
                (reason for reason in reasons if reason in UNUSABLE_MEDIA_REASONS),
                None,
            )
            format_changed = any(reason in FORMAT_REJECTION_REASONS for reason in reasons)

            target_state: str | None = None
            lifecycle_event: str | None = None
            lifecycle_reason: str | None = None

            if state == "HOLDING":
                recovery_target: str | None = None
                recovery_reason: str | None = None
                if online and ingest_status in {"ACCEPTED", "WARNING"}:
                    recovery_target = "LIVE"
                elif online and ingest_status == "DEGRADED" and not unusable_reason:
                    recovery_target = "DEGRADED"
                    recovery_reason = degraded_reason

                if recovery_target is None:
                    self._clear_recovery_candidate(session)
                elif self._recovery_candidate_ready(
                    session,
                    source_id=payload.get("source_id"),
                    current=current,
                ):
                    target_state = recovery_target
                    lifecycle_event = "session.recovered"
                    lifecycle_reason = recovery_reason
            elif online and ingest_status == "DEGRADED" and state in {
                "READY_WAIT_INGEST",
                "LIVE",
                "DEGRADED",
            }:
                if unusable_reason and state in {"LIVE", "DEGRADED"}:
                    target_state = "HOLDING"
                    lifecycle_event = "session.holding"
                    lifecycle_reason = unusable_reason
                elif not unusable_reason:
                    target_state = "DEGRADED"
                    lifecycle_event = "session.degraded"
                    lifecycle_reason = degraded_reason
            elif online and ingest_status == "REJECTED" and state in {"LIVE", "DEGRADED"}:
                target_state = "HOLDING"
                lifecycle_event = "session.holding"
                lifecycle_reason = (
                    "FORMAT_CHANGED"
                    if format_changed
                    else degraded_reason or "INGEST_REJECTED"
                )
            elif online and ingest_status in {"ACCEPTED", "WARNING"} and state in {
                "READY_WAIT_INGEST",
                "DEGRADED",
            }:
                target_state = "LIVE"
                lifecycle_event = (
                    "session.live" if state == "READY_WAIT_INGEST" else "session.recovered"
                )
            elif not online and state in {"LIVE", "DEGRADED"}:
                target_state = "HOLDING"
                lifecycle_event = "session.holding"
                lifecycle_reason = "INGEST_DISCONNECTED"

            if target_state is not None and target_state != state:
                session["status"] = target_state
                self._clear_recovery_candidate(session)
                if target_state == "HOLDING":
                    session["last_ingest_at"] = current
                elif online:
                    if session.get("first_ingest_at") is None:
                        session["first_ingest_at"] = current
                    session["last_ingest_at"] = current
                    session["hold_deadline_at"] = None
                else:
                    session["last_ingest_at"] = current

                lifecycle_payload = dict(payload)
                lifecycle_payload["from_state"] = state
                lifecycle_payload["to_state"] = target_state
                assert lifecycle_event is not None
                self._append_event_locked(
                    session,
                    event_type=lifecycle_event,
                    reason_code=lifecycle_reason,
                    payload=lifecycle_payload,
                    origin="node-agent",
                    occurred_at=current,
                )
            elif state != "HOLDING":
                self._clear_recovery_candidate(session)

            session["node_id"] = node_id
            session["updated_at"] = current
            self._persist()
            return dict(session)

    def apply_relay_client_observation(
        self,
        session_id: str,
        *,
        node_id: str,
        event_types: list[str],
        observation: dict[str, Any],
    ) -> dict[str, Any]:
        """Audit relay client changes and persist the safe aggregate state."""
        current = _validated_now(context="Session relay observation clock")
        observed_at_raw = observation.get("observed_at")
        observed_at = (
            None
            if observed_at_raw is None
            else _validated_timestamp(
                observed_at_raw,
                error="Session relay observation timestamp is invalid",
            )
        )
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            if session.get("node_id") not in {None, node_id}:
                raise RuntimeError("node is not assigned to session")
            if session.get("status") not in ACTIVE_STATES:
                return dict(session)

            payload = {
                "node_id": node_id,
                "status": observation.get("status"),
                "connected": bool(observation.get("connected", False)),
                "reader_count": max(0, int(observation.get("reader_count", 0) or 0)),
                "reason_code": observation.get("reason_code"),
                "observed_at": observed_at,
            }
            for event_type in event_types:
                self._append_event_locked(
                    session,
                    event_type=event_type,
                    reason_code=(
                        str(payload["reason_code"])[:100]
                        if payload["reason_code"]
                        else None
                    ),
                    payload=payload,
                    origin="node-agent",
                    occurred_at=current,
                )
            session.update(
                {
                    "relay_client_status": payload["status"],
                    "relay_client_connected": payload["connected"],
                    "relay_client_reader_count": payload["reader_count"],
                    "relay_client_last_reason": payload["reason_code"],
                    "relay_client_updated_at": observed_at,
                    "node_id": node_id,
                    "updated_at": current,
                }
            )
            self._persist()
            return dict(session)

    def transition(
        self,
        session_id: str,
        new_state: str,
        *,
        allow_from: set[str] | None = None,
        **changes: Any,
    ) -> dict[str, Any]:
        if new_state not in SESSION_STATES:
            raise InvalidTransition(f"unknown state: {new_state}")
        _validate_timestamp_changes(changes, context="Session transition")
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            current = str(session.get("status"))
            if allow_from is not None:
                if current not in allow_from:
                    raise InvalidTransition(f"{current} -> {new_state} not allowed")
            else:
                allowed = TRANSITIONS.get(current, set())
                if new_state not in allowed:
                    raise InvalidTransition(f"{current} -> {new_state} not allowed")
            updated_at = _validated_now(context="Session transition clock")
            session.update(changes)
            session["status"] = new_state
            self._clear_recovery_candidate(session)
            if new_state in {"FINISHED", "FAILED"}:
                session["entitlement_reserved"] = False
            session["updated_at"] = updated_at
            self._persist()
            return dict(session)

    def transition_if_current(
        self,
        session_id: str,
        new_state: str,
        *,
        allow_from: set[str],
        expected_fields: dict[str, Any],
        **changes: Any,
    ) -> dict[str, Any] | None:
        """Transition only if all fields from a reaper snapshot still match."""
        if new_state not in SESSION_STATES:
            raise InvalidTransition(f"unknown state: {new_state}")
        _validate_timestamp_changes(changes, context="Session conditional transition")
        with self._state_lock(exclusive=True):
            session = self._sessions.get(session_id)
            if (
                session is None
                or str(session.get("status")) not in allow_from
                or not self._matches_fields(session, expected_fields)
            ):
                return None
            updated_at = _validated_now(context="Session transition clock")
            session.update(changes)
            session["status"] = new_state
            self._clear_recovery_candidate(session)
            if new_state in {"FINISHED", "FAILED"}:
                session["entitlement_reserved"] = False
            session["updated_at"] = updated_at
            self._persist()
            return dict(session)

    def sessions_in_states(self, states: set[str]) -> list[dict[str, Any]]:
        with self._state_lock(exclusive=False):
            return [
                dict(session)
                for session in self._sessions.values()
                if session.get("status") in states
            ]

    @property
    def is_authoritative(self) -> bool:
        """Whether an existing, valid persisted state file was loaded."""
        with self._state_lock(exclusive=False):
            return self._authoritative
