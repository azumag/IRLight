# Per-Session Media Control — video (Issue #94, CP-side contract)

`PUT /v1/sessions/{session_id}/media-control/video` is the final-state video
command for one Session. It is a PUT of the desired final mode, never a toggle,
so API retries cannot accidentally invert the operator's intent.

`FORCE_STANDBY` pins the Session to the standby screen when the operator needs
to keep something off the broadcast without ending the Session — a location, a
bystander, or personal information that must not be shown. The pin persists
across browser, Control Plane, Node, and continuity restarts and reconnects,
and is never carried into a new Session. Only an explicit `AUTO` command from
the operator clears it.

This slice lands the Control Plane authority-side contract only: persisted
desired/actual state, standby reason, command versioning, idempotency, conflict
detection, and the audit event. Media Node delivery of the desired mode, the
applied/failed acknowledgement, input-health-driven standby
(`INGEST_UNAVAILABLE`), and the UI distinctions are follow-up work under
Issue #94.

## Request

- owner-authenticated Session access and CSRF, same boundary as the other
  mutating Session endpoints;
- `Idempotency-Key` header is required (200 chars maximum);
- JSON body `{"mode": "AUTO" | "FORCE_STANDBY", "expected_version": int >= 0}`;
  `expected_version` must equal the persisted command version so a stale UI
  cannot overwrite a newer command.

## Response

```json
{
  "desired_mode": "FORCE_STANDBY",
  "actual_mode": "APPLYING",
  "standby_reason": "USER_REQUEST",
  "version": 1,
  "command_id": "4c7a...."
}
```

`desired_mode` is the last accepted command (`AUTO` or `FORCE_STANDBY`).
`actual_mode` is the last state confirmed applied by the Media Node (`LIVE`,
`STANDBY`, `APPLYING`, `UNKNOWN`, or `FAILED`). Until Node delivery lands, any
accepted command whose desired outcome differs from the confirmed actual mode
is reported as `APPLYING`; nothing claims the standby switch has already taken
effect. `standby_reason` is `USER_REQUEST` while the pin is operator-set and
`null` after an `AUTO` command. Returning to `AUTO` never force-publishes
unhealthy input: once Node delivery exists, input-health standby continues
under its own reason and the CP does not overwrite the actual state to pretend
otherwise.

Video and audio are independent channels. A video command never mutates the
audio desired state, so an operator returning the video to `AUTO` does not
unmute audio they chose to keep muted (and vice versa).

## Conflicts and rejections

- HTTP 409 `{"code": "VERSION_CONFLICT", "current_version": N, "current_mode": M}`
  when `expected_version` is stale — this is how concurrent pin/unpin races
  from multiple terminals are rejected; the response carries the current
  version so the caller can re-fetch and retry with an explicit decision;
- HTTP 409 `{"code": "IDEMPOTENCY_CONFLICT"}` when the `Idempotency-Key` was
  already accepted for a different mode;
- HTTP 409 `{"code": "SESSION_NOT_RUNNING"}` for terminal Sessions
  (`STOPPED`, `FINISHED`, `FAILED`). Session stop and lifetime expiry always
  outrank the pin because the Session itself is gone;
- HTTP 400 when `Idempotency-Key` is missing; HTTP 422 for a malformed body;
- HTTP 404 for a Session that does not exist or is not owned by the caller.

A replay of the exact same accepted command (same `Idempotency-Key` and mode)
returns the recorded response without bumping `version` or appending another
event.

## Persistence and audit

The state lives in the Session authority record under
`media_control.video` (`desired_mode`, `actual_mode`, `standby_reason`,
`version`, `command_id`, `idempotency_key`, `updated_at`). Records written
before this slice lack the `video` key; they load unchanged and the default
(`AUTO` / `LIVE`) is backfilled only when the first video command is accepted.
Loading validates the shape, mode and reason enums, version, key length, and
timestamp; malformed state fails closed like any other authority record.
Every accepted command appends a `media_control.video.requested` internal
event with the command id, desired mode, version, and operator user id inside
the same authority transaction, so the audit trail cannot lose a command that
the state machine accepted.
