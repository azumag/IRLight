"""irlight#93: user event POST retries are deduplicated by Idempotency-Key.

A client retry after a timeout or a double submit must not duplicate the same
user note in the session event log. The optional ``Idempotency-Key`` header is
scoped to (session, origin) and its memory lives with the event row: once
retention evicts the original event, the key may be reused, consistent with
the bounded-retention contract.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "provider"))
sys.path.insert(0, str(ROOT / "apps" / "control-api"))

from fastapi import HTTPException  # noqa: E402
from session_api import SessionEventRequest, add_session_event  # noqa: E402
from session_store import USER_EVENT_RETENTION_LIMIT, SessionStore  # noqa: E402


class UserEventIdempotencyStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SessionStore(self.tmp.name)
        session = self.store.create(user_id="user-1", environment="dev")
        self.session_id = session["session_id"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _post(self, key=None, note="hello"):
        return self.store.append_event(
            self.session_id,
            event_type="user.note",
            payload={"note": note},
            origin="user-api",
            idempotency_key=key,
        )

    def test_same_key_replays_original_event_without_duplicating(self) -> None:
        first = self._post(key="retry-1")
        replay = self._post(key="retry-1", note="edited retry body")

        self.assertEqual(replay["sequence"], first["sequence"])
        self.assertTrue(replay["deduplicated"])
        events = self.store.get(self.session_id)["events"]
        self.assertEqual(len(events), 1)
        # The stored row keeps the original payload, not the retry's body.
        self.assertEqual(events[0]["payload"], {"note": "hello"})
        self.assertEqual(events[0]["idempotency_key"], "retry-1")

    def test_different_keys_append_separate_events(self) -> None:
        first = self._post(key="k1")
        second = self._post(key="k2")
        self.assertNotEqual(first["sequence"], second["sequence"])
        self.assertEqual(len(self.store.get(self.session_id)["events"]), 2)

    def test_missing_key_always_appends(self) -> None:
        self._post()
        self._post()
        self.assertEqual(len(self.store.get(self.session_id)["events"]), 2)

    def test_key_is_scoped_per_origin(self) -> None:
        self._post(key="shared-key")
        internal = self.store.append_event(
            self.session_id,
            event_type="session.note",
            payload={"note": "internal"},
            origin="control-api",
            idempotency_key="shared-key",
        )
        self.assertNotIn("deduplicated", internal)
        self.assertEqual(len(self.store.get(self.session_id)["events"]), 2)

    def test_key_may_be_reused_after_retention_evicts_the_original(self) -> None:
        first = self._post(key="evictable")
        self.assertFalse(first.get("deduplicated", False))
        for index in range(USER_EVENT_RETENTION_LIMIT + 5):
            self.store.append_event(
                self.session_id,
                event_type="user.note",
                payload={"note": f"filler-{index}"},
                origin="user-api",
            )
        reused = self._post(key="evictable")
        self.assertNotIn("deduplicated", reused)

    def test_key_scoped_per_session(self) -> None:
        other = self.store.create(user_id="user-1", environment="dev")
        self._post(key="same-key")
        other_event = self.store.append_event(
            other["session_id"],
            event_type="user.note",
            payload={"note": "other session"},
            origin="user-api",
            idempotency_key="same-key",
        )
        self.assertNotIn("deduplicated", other_event)


class UserEventIdempotencyApiTest(unittest.TestCase):
    def test_header_is_forwarded_to_store(self) -> None:
        store = Mock()
        store.append_event.return_value = {"sequence": 1}
        request = SessionEventRequest(type="user.note", payload={"note": "x"})
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            add_session_event("s", request, {"id": "owner"}, None, "retry-key-1")

        kwargs = store.append_event.call_args.kwargs
        self.assertEqual(kwargs["idempotency_key"], "retry-key-1")

    def test_missing_header_passes_none(self) -> None:
        store = Mock()
        store.append_event.return_value = {"sequence": 1}
        request = SessionEventRequest(type="user.note", payload={"note": "x"})
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            add_session_event("s", request, {"id": "owner"}, None)

        self.assertIsNone(store.append_event.call_args.kwargs["idempotency_key"])

    def test_overlong_key_is_rejected_before_store(self) -> None:
        store = Mock()
        request = SessionEventRequest(type="user.note", payload={"note": "x"})
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
            self.assertRaises(HTTPException) as raised,
        ):
            add_session_event("s", request, {"id": "owner"}, None, "k" * 201)

        self.assertEqual(raised.exception.status_code, 400)
        store.append_event.assert_not_called()


if __name__ == "__main__":
    unittest.main()
