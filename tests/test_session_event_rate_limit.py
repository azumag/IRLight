from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "provider"))
sys.path.insert(0, str(ROOT / "apps" / "control-api"))

from fastapi import HTTPException  # noqa: E402
from session_api import SessionEventRequest, add_session_event  # noqa: E402
from session_event_policy import USER_EVENT_RATE_LIMITED_CODE  # noqa: E402
from session_event_rate_limit import (  # noqa: E402
    DEFAULT_BURST_LIMIT,
    DEFAULT_SUSTAINED_LIMIT,
    UserEventRateLimitExceeded,
    enforce_user_event_rate_limit,
    reset_user_event_rate_limit_state,
)


class UserEventRateLimitUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        reset_user_event_rate_limit_state()

    def tearDown(self) -> None:
        reset_user_event_rate_limit_state()

    def test_burst_window_admits_up_to_limit_then_rejects(self) -> None:
        for _ in range(DEFAULT_BURST_LIMIT):
            enforce_user_event_rate_limit("owner-1", "session-1", now=1000.0)
        with self.assertRaises(UserEventRateLimitExceeded) as raised:
            enforce_user_event_rate_limit("owner-1", "session-1", now=1000.0)
        self.assertGreaterEqual(raised.exception.retry_after_seconds, 1)

    def test_distinct_sessions_have_independent_budgets(self) -> None:
        for _ in range(DEFAULT_BURST_LIMIT):
            enforce_user_event_rate_limit("owner-1", "session-1", now=1000.0)
        enforce_user_event_rate_limit("owner-1", "session-2", now=1000.0)

    def test_distinct_owners_have_independent_budgets(self) -> None:
        for _ in range(DEFAULT_BURST_LIMIT):
            enforce_user_event_rate_limit("owner-1", "session-1", now=1000.0)
        enforce_user_event_rate_limit("owner-2", "session-1", now=1000.0)

    def test_key_recovers_after_burst_window_elapses(self) -> None:
        for _ in range(DEFAULT_BURST_LIMIT):
            enforce_user_event_rate_limit("owner-1", "session-1", now=1000.0)
        enforce_user_event_rate_limit("owner-1", "session-1", now=1000.0 + 61.0)

    def test_sustained_window_rejects_repeated_bursts(self) -> None:
        # Each 61-second-spaced burst fits inside the burst allowance (30 per
        # 60 seconds), so only the sustained window can reject the 121st post.
        base = 1000.0
        for burst_index in range(4):
            now = base + burst_index * 61.0
            for _ in range(DEFAULT_BURST_LIMIT):
                enforce_user_event_rate_limit("owner-1", "session-1", now=now)
        with self.assertRaises(UserEventRateLimitExceeded):
            enforce_user_event_rate_limit("owner-1", "session-1", now=base + 4 * 61.0)
        self.assertEqual(DEFAULT_BURST_LIMIT * 4, DEFAULT_SUSTAINED_LIMIT)

    def test_rejected_post_does_not_consume_budget(self) -> None:
        for _ in range(DEFAULT_BURST_LIMIT):
            enforce_user_event_rate_limit("owner-1", "session-1", now=1000.0)
        with self.assertRaises(UserEventRateLimitExceeded):
            enforce_user_event_rate_limit("owner-1", "session-1", now=1000.0)
        # After the burst window elapses a full burst is admitted again.
        later = 1000.0 + 61.0
        for _ in range(DEFAULT_BURST_LIMIT):
            enforce_user_event_rate_limit("owner-1", "session-1", now=later)
        with self.assertRaises(UserEventRateLimitExceeded):
            enforce_user_event_rate_limit("owner-1", "session-1", now=later)


class UserEventRateLimitApiTest(unittest.TestCase):
    def setUp(self) -> None:
        reset_user_event_rate_limit_state()

    def tearDown(self) -> None:
        reset_user_event_rate_limit_state()

    def _post_event(self) -> None:
        store = Mock()
        store.append_event.return_value = {"sequence": 1}
        request = SessionEventRequest(type="user.note", payload={"note": "x"})
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            add_session_event("s", request, {"id": "owner-1"}, None)

    def test_control_api_image_packages_rate_limit_module(self) -> None:
        dockerfile = (ROOT / "apps" / "control-api" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        self.assertIn("apps/control-api/session_event_rate_limit.py", dockerfile)

    def test_exhausted_budget_returns_429_before_store_append(self) -> None:
        store = Mock()
        store.append_event.return_value = {"sequence": 1}
        request = SessionEventRequest(type="user.note", payload={"note": "x"})
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            for _ in range(DEFAULT_BURST_LIMIT):
                add_session_event("s", request, {"id": "owner-1"}, None)
            with self.assertRaises(HTTPException) as raised:
                add_session_event("s", request, {"id": "owner-1"}, None)

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(
            raised.exception.detail, {"code": USER_EVENT_RATE_LIMITED_CODE}
        )
        self.assertIn("Retry-After", raised.exception.headers)
        self.assertEqual(store.append_event.call_count, DEFAULT_BURST_LIMIT)

    def test_rate_limit_applies_per_owner_not_per_session_alone(self) -> None:
        # A second owner posting to a different session id shape is unaffected.
        store = Mock()
        store.append_event.return_value = {"sequence": 1}
        request = SessionEventRequest(type="user.note", payload={"note": "x"})
        with (
            patch("session_api._owned_session", return_value={"session_id": "s"}),
            patch("session_api._session_store", return_value=store),
        ):
            for _ in range(DEFAULT_BURST_LIMIT):
                add_session_event("s", request, {"id": "owner-1"}, None)
            # other owner still admitted
            add_session_event("s", request, {"id": "owner-2"}, None)


if __name__ == "__main__":
    unittest.main()
