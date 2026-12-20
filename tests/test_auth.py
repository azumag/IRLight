from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "control-api"))

# Point the store at a throwaway STATE_DIR before importing.
_TMP = tempfile.mkdtemp(prefix="irlight-auth-")
os.environ["STATE_DIR"] = _TMP

from auth_store import (  # noqa: E402
    AUTH_SESSIONS_PATH,
    AuthError,
    AuthStateError,
    EmailAlreadyRegistered,
    InvalidCredentials,
    PBKDF2_ITERATIONS,
    USERS_PATH,
    _hash_password,
    _verify_password,
    atomic_write_json,
    authenticate_user,
    create_session,
    ensure_auth_state,
    get_session_user,
    get_user,
    register_user,
    revoke_session,
)
from state_safety import initialization_marker  # noqa: E402


class AuthStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        for path in (USERS_PATH, AUTH_SESSIONS_PATH):
            if path.exists():
                path.unlink()
            initialization_marker(path).unlink(missing_ok=True)
        ensure_auth_state()

    def _register(
        self, email: str = "alice@example.com", password: str = "correct-horse"
    ) -> dict[str, object]:
        return register_user(email=email, password=password, display_name="Alice")

    def test_register_returns_no_password_hash(self) -> None:
        user = self._register()
        self.assertNotIn("password_hash", user)
        self.assertEqual(user["email"], "alice@example.com")
        self.assertEqual(user["display_name"], "Alice")
        self.assertEqual(user["role"], "user")

    def test_register_normalizes_email_case_and_whitespace(self) -> None:
        self._register(email="  Alice@Example.com  ")
        with self.assertRaises(EmailAlreadyRegistered):
            self._register(email="alice@example.com")

    def test_concurrent_duplicate_registration_has_one_winner(self) -> None:
        users: list[dict[str, object]] = []
        failures: list[BaseException] = []

        def run() -> None:
            try:
                users.append(self._register())
            except BaseException as exc:  # pragma: no cover - asserted below
                failures.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        self.assertEqual(len(users), 1)
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], EmailAlreadyRegistered)

    def test_corrupt_user_state_fails_closed(self) -> None:
        USERS_PATH.write_text("[]", encoding="utf-8")
        with self.assertRaises(AuthStateError):
            get_user("user-a")

    def test_initialized_user_state_deletion_fails_closed(self) -> None:
        self._register()
        USERS_PATH.unlink()
        with self.assertRaises(AuthStateError):
            self._register(email="bob@example.com")

    def test_user_record_missing_required_field_fails_closed(self) -> None:
        user = self._register()
        state = json.loads(USERS_PATH.read_text(encoding="utf-8"))
        state["users"][str(user["id"])].pop("password_hash")
        USERS_PATH.write_text(json.dumps(state), encoding="utf-8")

        with self.assertRaises(AuthStateError):
            get_user(str(user["id"]))

    def test_user_email_index_mismatch_fails_closed(self) -> None:
        user = self._register()
        state = json.loads(USERS_PATH.read_text(encoding="utf-8"))
        state["email_index"]["alice@example.com"] = "other-user"
        USERS_PATH.write_text(json.dumps(state), encoding="utf-8")

        with self.assertRaises(AuthStateError):
            get_user(str(user["id"]))

    def test_user_email_must_match_registration_writer_shape(self) -> None:
        user = self._register()
        original = json.loads(USERS_PATH.read_text(encoding="utf-8"))

        for bad_email in ("@example.com", "alice@"):
            with self.subTest(bad_email=bad_email):
                state = json.loads(json.dumps(original))
                user_id = str(user["id"])
                state["users"][user_id]["email"] = bad_email
                state["email_index"] = {bad_email: user_id}
                damaged = json.dumps(state, sort_keys=True)
                USERS_PATH.write_text(damaged, encoding="utf-8")

                with self.assertRaisesRegex(AuthStateError, "invalid email"):
                    get_user(user_id)

                self.assertEqual(USERS_PATH.read_text(encoding="utf-8"), damaged)

    def test_user_timestamp_rejects_bool_and_non_finite_value(self) -> None:
        user = self._register()
        original = json.loads(USERS_PATH.read_text(encoding="utf-8"))
        for bad_value in (True, None, "123", float("inf")):
            with self.subTest(bad_value=bad_value):
                state = json.loads(json.dumps(original))
                state["users"][str(user["id"])]["updated_at"] = bad_value
                USERS_PATH.write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaises(AuthStateError):
                    get_user(str(user["id"]))

    def test_user_updated_at_cannot_precede_created_at(self) -> None:
        user = self._register()
        state = json.loads(USERS_PATH.read_text(encoding="utf-8"))
        record = state["users"][str(user["id"])]
        record["created_at"] = 200.0
        record["updated_at"] = 100.0
        damaged = json.dumps(state, sort_keys=True)
        USERS_PATH.write_text(damaged, encoding="utf-8")

        with self.assertRaisesRegex(AuthStateError, "invalid updated_at"):
            get_user(str(user["id"]))

        self.assertEqual(USERS_PATH.read_text(encoding="utf-8"), damaged)

    def test_user_equal_created_and_updated_at_remains_valid(self) -> None:
        user = self._register()
        state = json.loads(USERS_PATH.read_text(encoding="utf-8"))
        record = state["users"][str(user["id"])]
        record["created_at"] = 123.0
        record["updated_at"] = 123.0
        USERS_PATH.write_text(json.dumps(state), encoding="utf-8")

        resolved = get_user(str(user["id"]))
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["created_at"], 123.0)
        self.assertEqual(resolved["updated_at"], 123.0)

    def test_register_rejects_invalid_email(self) -> None:
        with self.assertRaises(AuthError):
            self._register(email="not-an-email")

    def test_register_rejects_short_password(self) -> None:
        with self.assertRaises(AuthError):
            self._register(password="short")

    def test_authenticate_success(self) -> None:
        self._register()
        user = authenticate_user(email="alice@example.com", password="correct-horse")
        self.assertEqual(user["email"], "alice@example.com")

    def test_authenticate_wrong_password_rejected(self) -> None:
        self._register()
        with self.assertRaises(InvalidCredentials):
            authenticate_user(email="alice@example.com", password="wrong-password")

    def test_authenticate_unknown_email_rejected(self) -> None:
        with self.assertRaises(InvalidCredentials):
            authenticate_user(email="nobody@example.com", password="whatever1")

    def test_password_work_is_bounded_for_login_and_duplicate_registration(self) -> None:
        self._register()
        digest = b"\x01" * 32
        cases = (
            (
                "known email",
                lambda: authenticate_user(
                    email="alice@example.com", password="wrong-password"
                ),
                InvalidCredentials,
            ),
            (
                "unknown email",
                lambda: authenticate_user(
                    email="nobody@example.com", password="correct-horse"
                ),
                InvalidCredentials,
            ),
            ("duplicate registration", self._register, EmailAlreadyRegistered),
        )
        with patch("auth_store.hashlib.pbkdf2_hmac", return_value=digest) as pbkdf2:
            for name, callback, expected_exception in cases:
                with self.subTest(case=name):
                    pbkdf2.reset_mock()
                    with self.assertRaises(expected_exception):
                        callback()
                    self.assertEqual(pbkdf2.call_count, 1)

    def test_password_hash_uses_a_random_salt(self) -> None:
        first = _hash_password("correct-horse")
        second = _hash_password("correct-horse")
        self.assertNotEqual(first, second)
        self.assertTrue(_verify_password("correct-horse", first))
        self.assertTrue(_verify_password("correct-horse", second))
        self.assertFalse(_verify_password("wrong", first))

    def test_password_hash_rejects_unbounded_work_factor_before_pbkdf2(self) -> None:
        user = self._register()
        state = json.loads(USERS_PATH.read_text(encoding="utf-8"))
        record = state["users"][str(user["id"])]
        algorithm, _iterations, salt_hex, digest_hex = record["password_hash"].split("$")
        record["password_hash"] = (
            f"{algorithm}${PBKDF2_ITERATIONS * 1000}${salt_hex}${digest_hex}"
        )
        USERS_PATH.write_text(json.dumps(state), encoding="utf-8")

        with patch("auth_store.hashlib.pbkdf2_hmac") as pbkdf2:
            with self.assertRaises(AuthStateError):
                authenticate_user(email="alice@example.com", password="correct-horse")
        pbkdf2.assert_not_called()

    def test_verify_password_rejects_noncanonical_parameters_without_pbkdf2(self) -> None:
        valid = _hash_password("correct-horse", salt=b"\x01" * 16)
        algorithm, _iterations, salt_hex, digest_hex = valid.split("$")
        unsupported = f"{algorithm}$999999999${salt_hex}${digest_hex}"
        oversized_salt = (
            f"{algorithm}${PBKDF2_ITERATIONS}${salt_hex * 2}${digest_hex}"
        )

        with patch("auth_store.hashlib.pbkdf2_hmac") as pbkdf2:
            self.assertFalse(_verify_password("correct-horse", unsupported))
            self.assertFalse(_verify_password("correct-horse", oversized_salt))
        pbkdf2.assert_not_called()

    def test_create_and_resolve_session(self) -> None:
        user = self._register()
        session = create_session(str(user["id"]))
        resolved = get_session_user(session["token"])
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["user"]["id"], user["id"])
        self.assertEqual(resolved["csrf_token"], session["csrf_token"])

    def test_unknown_token_resolves_to_none(self) -> None:
        self.assertIsNone(get_session_user("not-a-real-token"))

    def test_expired_session_resolves_to_none(self) -> None:
        user = self._register()
        session = create_session(str(user["id"]), ttl_seconds=-1)
        self.assertIsNone(get_session_user(session["token"]))

    def test_session_expiring_exactly_now_is_expired(self) -> None:
        user = self._register()
        with patch("auth_store.time.time", return_value=1_000.0):
            session = create_session(str(user["id"]), ttl_seconds=0)
            self.assertIsNone(get_session_user(session["token"]))

    def test_auth_session_token_hash_must_match_writer_format(self) -> None:
        user = self._register()
        session = create_session(str(user["id"]))
        state = json.loads(AUTH_SESSIONS_PATH.read_text(encoding="utf-8"))
        token_hash, record = next(iter(state["sessions"].items()))
        self.assertEqual(len(token_hash), 64)
        self.assertTrue(all(char in "0123456789abcdef" for char in token_hash))

        for bad_hash in (
            "token-hash",
            "0" * 63,
            "0" * 65,
            "G" + "0" * 63,
            "A" + "0" * 63,
        ):
            with self.subTest(bad_hash=bad_hash):
                AUTH_SESSIONS_PATH.write_text(
                    json.dumps({"sessions": {bad_hash: record}}), encoding="utf-8"
                )
                with self.assertRaisesRegex(AuthStateError, "invalid token hash"):
                    get_session_user(session["token"])

    def test_auth_session_csrf_token_must_match_writer_format(self) -> None:
        user = self._register()
        session = create_session(str(user["id"]))
        state = json.loads(AUTH_SESSIONS_PATH.read_text(encoding="utf-8"))
        token_hash, record = next(iter(state["sessions"].items()))
        csrf_token = record["csrf_token"]
        allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        self.assertEqual(len(csrf_token), 32)
        self.assertTrue(all(char in allowed for char in csrf_token))

        for bad_csrf in (
            "A" * 31,
            "A" * 33,
            "A" * 31 + "=",
            "A" * 31 + ".",
            "あ" * 32,
        ):
            with self.subTest(bad_csrf=bad_csrf):
                broken = dict(record)
                broken["csrf_token"] = bad_csrf
                AUTH_SESSIONS_PATH.write_text(
                    json.dumps({"sessions": {token_hash: broken}}), encoding="utf-8"
                )
                with self.assertRaisesRegex(AuthStateError, "invalid csrf_token"):
                    get_session_user(session["token"])

    def test_auth_session_json_rejects_non_finite_constants(self) -> None:
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                AUTH_SESSIONS_PATH.write_text(
                    '{"sessions":{"0000000000000000000000000000000000000000000000000000000000000000":{"user_id":"user-a",'
                    '"csrf_token":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","created_at":1.0,'
                    f'"expires_at":{constant}}}}}',
                    encoding="utf-8",
                )
                with self.assertRaises(AuthStateError):
                    get_session_user("unused-token")

    def test_auth_session_record_rejects_invalid_expiry_types(self) -> None:
        for bad_value in (True, None, "123"):
            with self.subTest(bad_value=bad_value):
                AUTH_SESSIONS_PATH.write_text(
                    json.dumps(
                        {
                            "sessions": {
                                "0000000000000000000000000000000000000000000000000000000000000000": {
                                    "user_id": "user-a",
                                    "csrf_token": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                                    "created_at": 1.0,
                                    "expires_at": bad_value,
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                with self.assertRaises(AuthStateError):
                    get_session_user("unused-token")

    def test_auth_session_missing_csrf_token_fails_closed(self) -> None:
        AUTH_SESSIONS_PATH.write_text(
            json.dumps(
                {
                    "sessions": {
                        "0000000000000000000000000000000000000000000000000000000000000000": {
                            "user_id": "user-a",
                            "created_at": 1.0,
                            "expires_at": 2.0,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(AuthStateError):
            get_session_user("unused-token")

    def test_atomic_write_rejects_non_finite_json_without_replacing_state(self) -> None:
        before = USERS_PATH.read_text(encoding="utf-8")
        with self.assertRaises(AuthStateError):
            atomic_write_json(USERS_PATH, {"value": float("nan")})
        self.assertEqual(USERS_PATH.read_text(encoding="utf-8"), before)

    def test_revoked_session_resolves_to_none(self) -> None:
        user = self._register()
        session = create_session(str(user["id"]))
        revoke_session(session["token"])
        self.assertIsNone(get_session_user(session["token"]))

    def test_each_session_gets_a_distinct_token_and_csrf_token(self) -> None:
        user = self._register()
        first = create_session(str(user["id"]))
        second = create_session(str(user["id"]))
        self.assertNotEqual(first["token"], second["token"])
        self.assertNotEqual(first["csrf_token"], second["csrf_token"])

    def test_get_user_returns_public_fields_only(self) -> None:
        user = self._register()
        fetched = get_user(str(user["id"]))
        self.assertIsNotNone(fetched)
        self.assertNotIn("password_hash", fetched)


if __name__ == "__main__":
    unittest.main()
