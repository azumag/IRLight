from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "provider"))
sys.path.insert(0, str(ROOT / "apps" / "control-api"))

import node_internal  # noqa: E402
from media_control_delivery import MediaControlDeliveryError  # noqa: E402
from node_internal import HeartbeatRequest  # noqa: E402
from session_store import SessionStore, new_session  # noqa: E402


def _store_with_bound_session(
    state_dir: str,
    *,
    status: str = "LIVE",
) -> tuple[SessionStore, str]:
    record = new_session(user_id="user-1", environment="dev")
    record["session_id"] = "session-1"
    record["status"] = status
    record["node_id"] = "node-0001"
    record["node_boot_id"] = "boot-1"
    Path(state_dir, "sessions.json").write_text(
        json.dumps(
            {"sessions": {"session-1": record}, "orphan_cleanup_leases": {}}
        ),
        encoding="utf-8",
    )
    return SessionStore(state_dir), "session-1"


def _observation(
    *,
    actual_mode: str = "MUTED",
    control_version: int,
    command_id: str | None,
) -> dict[str, object]:
    return {
        "actual_mode": actual_mode,
        "control_version": control_version,
        "command_id": command_id,
        "observed_at": 100.0,
    }


class ApplyMediaControlAudioObservationTest(unittest.TestCase):
    def _commanded_store(
        self, state_dir: str, *, status: str = "LIVE"
    ) -> tuple[SessionStore, str]:
        store, session_id = _store_with_bound_session(state_dir, status=status)
        store.set_audio_desired(
            session_id,
            mode="MUTED",
            expected_version=0,
            idempotency_key="key-1",
            operator="user-1",
            occurred_at=50.0,
        )
        return store, session_id

    def test_matched_ack_confirms_actual_and_records_event_once(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = self._commanded_store(state_dir)
            session = store.get(session_id)
            command_id = session["media_control"]["audio"]["command_id"]
            self.assertEqual(
                session["media_control"]["audio"]["actual_mode"], "APPLYING"
            )

            result = store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(control_version=1, command_id=command_id),
                occurred_at=60.0,
            )
            self.assertEqual(result, "matched")
            session = store.get(session_id)
            self.assertEqual(session["media_control"]["audio"]["actual_mode"], "MUTED")
            applied = [
                event
                for event in session["events"]
                if event["type"] == "media_control.audio.applied"
            ]
            self.assertEqual(len(applied), 1)
            self.assertEqual(applied[0]["origin"], "node-agent")
            self.assertEqual(applied[0]["payload"]["command_id"], command_id)
            self.assertEqual(applied[0]["payload"]["actual_mode"], "MUTED")
            self.assertEqual(applied[0]["payload"]["version"], 1)
            self.assertEqual(applied[0]["payload"]["node_id"], "node-0001")

            repeated = store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(control_version=1, command_id=command_id),
                occurred_at=61.0,
            )
            self.assertEqual(repeated, "matched")
            session = store.get(session_id)
            applied = [
                event
                for event in session["events"]
                if event["type"] == "media_control.audio.applied"
            ]
            self.assertEqual(len(applied), 1)

    def test_version_zero_default_command_matches_without_any_operator_command(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_bound_session(state_dir)
            result = store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(
                    actual_mode="LIVE", control_version=0, command_id=None
                ),
                occurred_at=60.0,
            )
            self.assertEqual(result, "matched")
            session = store.get(session_id)
            # LIVE was already the confirmed actual: no transition, no event.
            self.assertFalse(
                any(
                    event["type"] == "media_control.audio.applied"
                    for event in session["events"]
                )
            )

    def test_stale_observation_never_rolls_state_back(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = self._commanded_store(state_dir)
            session = store.get(session_id)
            command_id = session["media_control"]["audio"]["command_id"]
            store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(control_version=1, command_id=command_id),
                occurred_at=60.0,
            )
            # Operator returns audio to LIVE: version 2.
            store.set_audio_desired(
                session_id,
                mode="LIVE",
                expected_version=1,
                idempotency_key="key-2",
                operator="user-1",
                occurred_at=62.0,
            )
            # A heartbeat in flight since before the new command still ACKs v1.
            result = store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(control_version=1, command_id=command_id),
                occurred_at=63.0,
            )
            self.assertEqual(result, "stale")
            session = store.get(session_id)
            self.assertEqual(
                session["media_control"]["audio"]["actual_mode"], "APPLYING"
            )
            self.assertEqual(session["media_control"]["audio"]["desired_mode"], "LIVE")

    def test_future_and_mismatched_observations_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = self._commanded_store(state_dir)
            future = store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(
                    control_version=2, command_id=str(uuid.uuid4())
                ),
                occurred_at=60.0,
            )
            self.assertEqual(future, "future")
            mismatch = store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(
                    control_version=1, command_id=str(uuid.uuid4())
                ),
                occurred_at=60.0,
            )
            self.assertEqual(mismatch, "command_mismatch")
            session = store.get(session_id)
            self.assertEqual(
                session["media_control"]["audio"]["actual_mode"], "APPLYING"
            )
            self.assertFalse(
                any(
                    event["type"] == "media_control.audio.applied"
                    for event in session["events"]
                )
            )

    def test_silent_fallback_is_recorded_as_confirmed_actual(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = self._commanded_store(state_dir)
            session = store.get(session_id)
            command_id = session["media_control"]["audio"]["command_id"]
            store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(
                    actual_mode="SILENT_FALLBACK",
                    control_version=1,
                    command_id=command_id,
                ),
                occurred_at=60.0,
            )
            session = store.get(session_id)
            self.assertEqual(
                session["media_control"]["audio"]["actual_mode"], "SILENT_FALLBACK"
            )

    def test_wrong_node_and_unknown_session_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = self._commanded_store(state_dir)
            with self.assertRaises(RuntimeError):
                store.apply_media_control_audio_observation(
                    session_id,
                    node_id="node-9999",
                    observation=_observation(control_version=0, command_id=None),
                    occurred_at=60.0,
                )
            with self.assertRaises(KeyError):
                store.apply_media_control_audio_observation(
                    "session-unknown",
                    node_id="node-0001",
                    observation=_observation(control_version=0, command_id=None),
                    occurred_at=60.0,
                )

    def test_terminal_session_is_inactive_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_bound_session(state_dir, status="STOPPED")
            result = store.apply_media_control_audio_observation(
                session_id,
                node_id="node-0001",
                observation=_observation(control_version=0, command_id=None),
                occurred_at=60.0,
            )
            self.assertEqual(result, "inactive")

    def test_malformed_observation_raises(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = self._commanded_store(state_dir)
            with self.assertRaises(MediaControlDeliveryError):
                store.apply_media_control_audio_observation(
                    session_id,
                    node_id="node-0001",
                    observation={"actual_mode": "LOUD", "control_version": 1},
                    occurred_at=60.0,
                )


class _WiringStore:
    """Minimal SessionStore double recording media-control observation calls."""

    def __init__(self, session: dict[str, object] | None) -> None:
        self.session = session
        self.observations: list[dict[str, object]] = []

    def record_node_heartbeat(self, _session_id: str, **kwargs: object) -> bool:
        return True

    def get(self, _session_id: str) -> dict[str, object] | None:
        return self.session

    def apply_media_control_audio_observation(
        self, _session_id: str, **kwargs: object
    ) -> str:
        self.observations.append(dict(kwargs))
        return "matched"


def _heartbeat_request(media_control: object) -> HeartbeatRequest:
    return HeartbeatRequest(
        status="READY",
        media_health="running",
        media_control=media_control,
    )


class HeartbeatMediaControlWiringTest(unittest.TestCase):
    def _authority(self, tmp: str, *, session_assigned: bool = True) -> None:
        node = {
            "node_id": "node-0001",
            "status": "READY",
            "desired_state": "RUNNING",
            "session_assigned": session_assigned,
            "session_id": "session-1",
            "provider_server_id": "provider-1",
            "boot_id": "boot-1",
            "agent_version": "test",
            "absolute_deadline": 10_000.0,
            "last_heartbeat_at": None,
            "created_at": 0.0,
            "access_token_sha256": "0" * 64,
        }
        Path(tmp, "nodes.json").write_text(
            json.dumps({"nodes": {"node-0001": node}, "next_node_seq": 2, "tokens": {}}),
            encoding="utf-8",
        )

    def _run_heartbeat(self, tmp: str, store: _WiringStore, media_control):
        self._authority(tmp)
        session = {
            "media_control": {
                "audio": {
                    "desired_mode": "MUTED",
                    "actual_mode": "APPLYING",
                    "version": 3,
                    "command_id": str(uuid.uuid4()),
                    "idempotency_key": "key-1",
                    "updated_at": 50.0,
                }
            },
            "status": "LIVE",
            "node_id": "node-0001",
        }
        store.session = session
        with (
            patch.dict(os.environ, {"NODE_STATE_DIR": tmp}),
            patch.object(node_internal, "default_store", return_value=store),
            patch.object(node_internal, "_require_node_access", lambda *a, **k: None),
            patch.object(node_internal, "apply_pipeline_health", lambda *a, **k: None),
        ):
            return node_internal._heartbeat_locked(
                "node-0001", _heartbeat_request(media_control), "token"
            )

    def test_response_carries_current_command_for_assigned_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _WiringStore(None)
            response = self._run_heartbeat(tmp, store, None)
            self.assertIn("media_control", response)
            audio = response["media_control"]["audio"]
            self.assertEqual(audio["desired_mode"], "MUTED")
            self.assertEqual(audio["version"], 3)

    def test_valid_observation_reaches_store_inside_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _WiringStore(None)
            command_id = str(uuid.uuid4())
            observation = {
                "actual_mode": "MUTED",
                "control_version": 3,
                "command_id": command_id,
                "observed_at": 100.0,
            }
            self._run_heartbeat(tmp, store, {"audio": observation})
            self.assertEqual(len(store.observations), 1)
            self.assertEqual(
                store.observations[0]["observation"]["command_id"], command_id
            )
            self.assertEqual(store.observations[0]["node_id"], "node-0001")

    def test_malformed_observation_neither_confirms_nor_breaks_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _WiringStore(None)
            response = self._run_heartbeat(
                tmp, store, {"audio": {"actual_mode": "LOUD"}}
            )
            self.assertEqual(response["desired_state"], "RUNNING")
            self.assertEqual(store.observations, [])
            authority = json.loads(Path(tmp, "nodes.json").read_text(encoding="utf-8"))
            node = authority["nodes"]["node-0001"]
            self.assertIn("media_control_session_event_error", node)

    def test_unassigned_node_gets_no_media_control_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._authority(tmp, session_assigned=False)
            store = _WiringStore(None)
            with (
                patch.dict(os.environ, {"NODE_STATE_DIR": tmp}),
                patch.object(node_internal, "default_store", return_value=store),
                patch.object(node_internal, "_require_node_access", lambda *a, **k: None),
                patch.object(node_internal, "apply_pipeline_health", lambda *a, **k: None),
            ):
                response = node_internal._heartbeat_locked(
                    "node-0001", _heartbeat_request(None), "token"
                )
            self.assertNotIn("media_control", response)


if __name__ == "__main__":
    unittest.main()
