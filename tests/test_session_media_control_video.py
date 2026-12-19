from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "provider"))
sys.path.insert(0, str(ROOT / "apps" / "control-api"))

from fastapi import HTTPException  # noqa: E402
import session_api  # noqa: E402
from session_store import (  # noqa: E402
    MediaControlIdempotencyConflict,
    MediaControlNotRunning,
    MediaControlVersionConflict,
    SessionStateError,
    SessionStore,
    new_session,
)


def _store_with_session(
    state_dir: str,
    *,
    status: str = "LIVE",
    mutate_record=None,
) -> tuple[SessionStore, str]:
    record = new_session(user_id="user-1", environment="dev")
    record["session_id"] = "session-1"
    record["status"] = status
    if mutate_record is not None:
        mutate_record(record)
    Path(state_dir, "sessions.json").write_text(
        json.dumps(
            {"sessions": {"session-1": record}, "orphan_cleanup_leases": {}}
        ),
        encoding="utf-8",
    )
    return SessionStore(state_dir), "session-1"


def _pin(store: SessionStore, session_id: str) -> dict:
    return store.set_video_desired(
        session_id,
        mode="FORCE_STANDBY",
        expected_version=0,
        idempotency_key="key-1",
        operator="user-1",
        occurred_at=1700000000.0,
    )


class SessionMediaControlVideoStoreTest(unittest.TestCase):
    def test_new_session_has_auto_desired_and_live_actual(self) -> None:
        record = new_session(user_id="user-1", environment="dev")
        video = record["media_control"]["video"]
        self.assertEqual(video["desired_mode"], "AUTO")
        self.assertEqual(video["actual_mode"], "LIVE")
        self.assertIsNone(video["standby_reason"])
        self.assertEqual(video["version"], 0)
        self.assertIsNone(video["command_id"])
        self.assertIsNone(video["idempotency_key"])

    def test_accepted_pin_bumps_version_marks_applying_and_records_reason(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            result = _pin(store, session_id)

        self.assertEqual(result["desired_mode"], "FORCE_STANDBY")
        self.assertEqual(result["actual_mode"], "APPLYING")
        self.assertEqual(result["standby_reason"], "USER_REQUEST")
        self.assertEqual(result["version"], 1)
        self.assertIsInstance(result["command_id"], str)
        self.assertTrue(result["command_id"])

    def test_accepted_command_records_requested_event(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            result = _pin(store, session_id)
            events = store.get(session_id)["events"]

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "media_control.video.requested")
        self.assertEqual(events[0]["origin"], "control-api")
        self.assertEqual(
            events[0]["payload"],
            {
                "command_id": result["command_id"],
                "desired_mode": "FORCE_STANDBY",
                "version": 1,
                "operator_user_id": "user-1",
            },
        )

    def test_replayed_idempotency_key_returns_recorded_response(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            first = _pin(store, session_id)
            replayed = store.set_video_desired(
                session_id,
                mode="FORCE_STANDBY",
                expected_version=999,
                idempotency_key="key-1",
                operator="user-1",
                occurred_at=1700000001.0,
            )

        # 冪等リプレイは記録済み応答を返し、version を進めない。
        self.assertEqual(replayed, first)
        self.assertEqual(replayed["version"], 1)

    def test_same_key_with_different_mode_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            _pin(store, session_id)
            with self.assertRaises(MediaControlIdempotencyConflict):
                store.set_video_desired(
                    session_id,
                    mode="AUTO",
                    expected_version=1,
                    idempotency_key="key-1",
                    operator="user-1",
                    occurred_at=1700000001.0,
                )

    def test_stale_expected_version_conflicts_with_current_state(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            _pin(store, session_id)
            with self.assertRaises(MediaControlVersionConflict) as ctx:
                store.set_video_desired(
                    session_id,
                    mode="AUTO",
                    expected_version=0,
                    idempotency_key="key-2",
                    operator="user-1",
                    occurred_at=1700000001.0,
                )

        self.assertEqual(ctx.exception.current["version"], 1)
        self.assertEqual(ctx.exception.current["desired_mode"], "FORCE_STANDBY")

    def test_terminal_session_rejects_command(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir, status="STOPPED")
            with self.assertRaises(MediaControlNotRunning):
                _pin(store, session_id)

    def test_return_to_auto_clears_user_reason_and_marks_applying(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            _pin(store, session_id)
            # Node が STANDBY 適用済みという前提を直接書き込む。
            video = store.get(session_id)["media_control"]["video"]
            video["actual_mode"] = "STANDBY"
            store._persist()
            result = store.set_video_desired(
                session_id,
                mode="AUTO",
                expected_version=1,
                idempotency_key="key-2",
                operator="user-1",
                occurred_at=1700000002.0,
            )

        # AUTO 解除は USER_REQUEST の理由を必ず畳む。actual は確認できるまで
        # APPLYING のまま（入力不健全なら STANDBY にとどまる判断は Node 側）。
        self.assertEqual(result["desired_mode"], "AUTO")
        self.assertIsNone(result["standby_reason"])
        self.assertEqual(result["actual_mode"], "APPLYING")
        self.assertEqual(result["version"], 2)

    def test_desired_matching_last_actual_keeps_actual(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            # 初期状態 (AUTO/LIVE) で AUTO を受理しても actual は LIVE のまま。
            result = store.set_video_desired(
                session_id,
                mode="AUTO",
                expected_version=0,
                idempotency_key="key-1",
                operator="user-1",
                occurred_at=1700000000.0,
            )

        self.assertEqual(result["actual_mode"], "LIVE")
        self.assertEqual(result["version"], 1)

    def test_pin_survives_store_reload(self) -> None:
        # Issue #94: 再起動・再接続で手動固定を解除しない。永続化した pin が
        # リロード後も desired/standby_reason とも残ることを固定する。
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            _pin(store, session_id)
            reloaded = SessionStore(state_dir)
            video = reloaded.get(session_id)["media_control"]["video"]

        self.assertEqual(video["desired_mode"], "FORCE_STANDBY")
        self.assertEqual(video["standby_reason"], "USER_REQUEST")
        self.assertEqual(video["actual_mode"], "APPLYING")
        self.assertEqual(video["version"], 1)
        self.assertEqual(video["idempotency_key"], "key-1")

    def test_legacy_record_without_video_is_backfilled(self) -> None:
        def strip(record: dict[str, object]) -> None:
            # video スライス以前のレコードは audio だけを持つ。
            del record["media_control"]["video"]

        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(
                state_dir, mutate_record=strip
            )
            result = _pin(store, session_id)

        self.assertEqual(result["desired_mode"], "FORCE_STANDBY")
        self.assertEqual(result["version"], 1)

    def test_legacy_record_without_video_loads_without_error(self) -> None:
        # 永続化済みの旧レコード（video キーなし）は validation を通り、
        # 読み込めること。コマンドを受けたときだけ backfill する。
        def strip(record: dict[str, object]) -> None:
            del record["media_control"]["video"]

        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(
                state_dir, mutate_record=strip
            )
            self.assertNotIn("video", store.get(session_id)["media_control"])

    def test_malformed_persisted_video_fails_closed(self) -> None:
        base_audio = {
            "desired_mode": "LIVE",
            "actual_mode": "LIVE",
            "version": 0,
            "command_id": None,
            "idempotency_key": None,
            "updated_at": 1.0,
        }
        valid_video = {
            "desired_mode": "AUTO",
            "actual_mode": "LIVE",
            "standby_reason": None,
            "version": 0,
            "command_id": None,
            "idempotency_key": None,
            "updated_at": 1.0,
        }
        malformed_videos = (
            "FORCE_STANDBY",
            {**valid_video, "desired_mode": "PAUSE"},
            {**valid_video, "actual_mode": "PAUSE"},
            {**valid_video, "standby_reason": "BORED"},
            {**valid_video, "version": -1},
            {**valid_video, "updated_at": float("nan")},
            {**valid_video, "idempotency_key": "k" * 201},
        )
        for video in malformed_videos:
            with self.subTest(video=video):
                def corrupt(record: dict[str, object]) -> None:
                    record["media_control"] = {
                        "audio": dict(base_audio),
                        "video": video,
                    }

                with tempfile.TemporaryDirectory() as state_dir:
                    with self.assertRaises(SessionStateError):
                        _store_with_session(state_dir, mutate_record=corrupt)

    def test_invalid_arguments_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            for kwargs in (
                {"mode": "PAUSE"},
                {"expected_version": -1},
                {"expected_version": 1.5},
                {"idempotency_key": ""},
                {"idempotency_key": "k" * 201},
            ):
                with self.subTest(kwargs=kwargs):
                    call = {
                        "mode": "FORCE_STANDBY",
                        "expected_version": 0,
                        "idempotency_key": "key-1",
                        "operator": "user-1",
                        "occurred_at": 1700000000.0,
                    }
                    call.update(kwargs)
                    with self.assertRaises(ValueError):
                        store.set_video_desired(session_id, **call)

    def test_video_command_does_not_touch_audio_channel(self) -> None:
        # Issue #94: 映像の固定/解除で音声の desired を勝手に変更しない。
        with tempfile.TemporaryDirectory() as state_dir:
            store, session_id = _store_with_session(state_dir)
            store.set_audio_desired(
                session_id,
                mode="MUTED",
                expected_version=0,
                idempotency_key="audio-key",
                operator="user-1",
                occurred_at=1700000000.0,
            )
            _pin(store, session_id)
            audio = store.get(session_id)["media_control"]["audio"]

        self.assertEqual(audio["desired_mode"], "MUTED")
        self.assertEqual(audio["version"], 1)


class SessionMediaControlVideoApiTest(unittest.TestCase):
    def _command(self, **kwargs) -> session_api.MediaControlVideoRequest:
        fields = {"mode": "FORCE_STANDBY", "expected_version": 0}
        fields.update(kwargs)
        return session_api.MediaControlVideoRequest(**fields)

    def test_missing_idempotency_key_is_rejected(self) -> None:
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
        ):
            with self.assertRaises(HTTPException) as ctx:
                session_api.set_session_video(
                    "s", self._command(), {"id": "user-1"}, None, None
                )
        self.assertEqual(ctx.exception.status_code, 400)

    def test_version_conflict_maps_to_409_with_current_state(self) -> None:
        store = Mock()
        store.set_video_desired.side_effect = MediaControlVersionConflict(
            {"version": 3, "desired_mode": "FORCE_STANDBY"}
        )
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            with self.assertRaises(HTTPException) as ctx:
                session_api.set_session_video(
                    "s", self._command(), {"id": "user-1"}, None, "key-1"
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["code"], "VERSION_CONFLICT")
        self.assertEqual(ctx.exception.detail["current_version"], 3)
        self.assertEqual(ctx.exception.detail["current_mode"], "FORCE_STANDBY")

    def test_not_running_maps_to_409(self) -> None:
        store = Mock()
        store.set_video_desired.side_effect = MediaControlNotRunning("stopped")
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            with self.assertRaises(HTTPException) as ctx:
                session_api.set_session_video(
                    "s", self._command(), {"id": "user-1"}, None, "key-1"
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["code"], "SESSION_NOT_RUNNING")

    def test_idempotency_conflict_maps_to_409(self) -> None:
        store = Mock()
        store.set_video_desired.side_effect = MediaControlIdempotencyConflict("x")
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            with self.assertRaises(HTTPException) as ctx:
                session_api.set_session_video(
                    "s", self._command(), {"id": "user-1"}, None, "key-1"
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["code"], "IDEMPOTENCY_CONFLICT")

    def test_valid_command_reaches_store(self) -> None:
        store = Mock()
        store.set_video_desired.return_value = {
            "desired_mode": "FORCE_STANDBY",
            "actual_mode": "APPLYING",
            "standby_reason": "USER_REQUEST",
            "version": 1,
            "command_id": "cmd-1",
        }
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            result = session_api.set_session_video(
                "s", self._command(), {"id": "user-1"}, None, "key-1"
            )

        self.assertEqual(result["desired_mode"], "FORCE_STANDBY")
        store.set_video_desired.assert_called_once_with(
            "s",
            mode="FORCE_STANDBY",
            expected_version=0,
            idempotency_key="key-1",
            operator="user-1",
        )


if __name__ == "__main__":
    unittest.main()
