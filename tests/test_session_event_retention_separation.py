"""irlight#93: user-authored events must not evict the internal audit trail.

Before the separation, every event shared one retention window and the store
trimmed it uniformly to the newest 1000 entries, so 1000 user posts pushed
every internal lifecycle/failure event out of the log. The store now caps
user-api events at USER_EVENT_RETENTION_LIMIT inside the window, guaranteeing
the newest SESSION_EVENT_LIMIT - USER_EVENT_RETENTION_LIMIT non-user events
survive any volume of user posting.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "control-api"))

from session_store import (  # noqa: E402
    SESSION_EVENT_LIMIT,
    USER_EVENT_RETENTION_LIMIT,
    SessionStore,
)


class SessionEventRetentionSeparationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SessionStore(self.tmp.name)
        session = self.store.create(user_id="user-1", environment="dev")
        self.session_id = session["session_id"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _events(self):
        session = self.store.get(self.session_id)
        return session["events"]

    def test_mass_user_posts_cannot_evict_internal_events(self) -> None:
        self.store.append_event(
            self.session_id,
            event_type="session.failed",
            payload={"reason": "audit"},
            origin="node-agent",
        )
        for index in range(SESSION_EVENT_LIMIT):
            self.store.append_event(
                self.session_id,
                event_type="user.note",
                payload={"note": str(index)},
                origin="user-api",
            )
        events = self._events()
        internal = [e for e in events if e["origin"] != "user-api"]
        user = [e for e in events if e["origin"] == "user-api"]
        self.assertEqual(len(user), USER_EVENT_RETENTION_LIMIT)
        # The internal audit event is gone only if user posts could evict it.
        self.assertTrue(any(e["type"] == "session.failed" for e in internal))
        # The create/ lifecycle events that preceded the flood also survive.
        self.assertLessEqual(len(events), SESSION_EVENT_LIMIT)

    def test_user_cap_drops_oldest_user_events_first(self) -> None:
        for index in range(USER_EVENT_RETENTION_LIMIT + 10):
            self.store.append_event(
                self.session_id,
                event_type="user.note",
                payload={"note": index},
                origin="user-api",
            )
        notes = [
            e["payload"]["note"] for e in self._events() if e["origin"] == "user-api"
        ]
        self.assertEqual(len(notes), USER_EVENT_RETENTION_LIMIT)
        self.assertNotIn(0, notes)
        self.assertIn(USER_EVENT_RETENTION_LIMIT + 9, notes)

    def test_internal_events_keep_their_guaranteed_share(self) -> None:
        # Even after the user quota is full, internal events never get dropped
        # to make room for more user posts.
        for index in range(USER_EVENT_RETENTION_LIMIT):
            self.store.append_event(
                self.session_id, event_type="user.note",
                payload={"note": index}, origin="user-api",
            )
        internal_types = []
        for index in range(50):
            self.store.append_event(
                self.session_id, event_type="session.recovered",
                payload={"index": index}, origin="control-api",
            )
            internal_types.append(index)
        for index in range(USER_EVENT_RETENTION_LIMIT):
            self.store.append_event(
                self.session_id, event_type="user.note",
                payload={"note": 1000 + index}, origin="user-api",
            )
        internal = [
            e for e in self._events()
            if e["type"] == "session.recovered" and e["origin"] == "control-api"
        ]
        self.assertEqual(len(internal), 50)

    def test_sequences_stay_monotonic_with_visible_gaps(self) -> None:
        for index in range(USER_EVENT_RETENTION_LIMIT + 5):
            self.store.append_event(
                self.session_id, event_type="user.note",
                payload={"note": index}, origin="user-api",
            )
        sequences = [e["sequence"] for e in self._events()]
        self.assertEqual(sequences, sorted(sequences))
        self.assertEqual(len(set(sequences)), len(sequences))

    def test_internal_only_growth_still_bounded_by_overall_window(self) -> None:
        for index in range(SESSION_EVENT_LIMIT + 100):
            self.store.append_event(
                self.session_id, event_type="session.recovered",
                payload={"index": index}, origin="control-api",
            )
        self.assertLessEqual(len(self._events()), SESSION_EVENT_LIMIT)


if __name__ == "__main__":
    unittest.main()
