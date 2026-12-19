"""Per-owner rate limiting for user-posted session events.

``POST /v1/sessions/{id}/events`` accepts owner-authored annotations. Issue
irlight#93 separated retention so mass posting cannot evict the internal audit
trail; this module bounds the posting *rate* itself, so a scripted or broken
client cannot churn the event log, the state store, and the pagination feed at
arbitrary speed.

The limit is keyed by the authenticated owner together with the session, so
intense but legitimate annotation of one session never throttles the owner's
other sessions, and one session's traffic cannot consume another owner's
budget. Two sliding windows are enforced per key: a short burst window and a
longer sustained window. A post is admitted only when both windows still have
room; when a window is exhausted the caller receives a retry delay and the key
recovers on its own once the longest window elapses, so no operator action and
no manual unlock is needed.

The counters are process-local. The Control Plane image runs a single uvicorn
process (see the image ``CMD``), so one process is one enforcement point. The
state is admission only — never authority — and holds no payload, token, or
event content, only opaque owner/session key material that is already
authenticated. Because the retention separation of irlight#93 already bounds
the *damage* mass posting can do, a per-process counter is proportionate here:
unlike the authentication limiter, no cross-account lockout or expensive KDF
work is at stake, and a deployment that later scales out horizontally would
merely multiply a loss-limit that is already generous toward human use.

Tracked keys are bounded and expire with their longest window, so the table
cannot grow without limit even if an attacker cycles through many sessions.
"""

from __future__ import annotations

import math
import os
import threading
import time

DEFAULT_BURST_LIMIT = 30
DEFAULT_BURST_WINDOW_SECONDS = 60.0
DEFAULT_SUSTAINED_LIMIT = 120
DEFAULT_SUSTAINED_WINDOW_SECONDS = 600.0
MAX_POST_LIMIT = 10_000
MIN_WINDOW_SECONDS = 1.0
MAX_WINDOW_SECONDS = 24 * 60 * 60.0
MAX_TRACKED_KEYS = 4096


class UserEventRateLimitExceeded(RuntimeError):
    """A posting-rate window for this owner/session pair is exhausted."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("user event posting rate is limited")
        self.retry_after_seconds = int(retry_after_seconds)


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(os.getenv(name, str(default)), 10)
    except (TypeError, ValueError):
        return default
    if parsed < minimum or parsed > maximum:
        return default
    return parsed


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        parsed = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or parsed < minimum or parsed > maximum:
        return default
    return parsed


def burst_limit() -> int:
    return _env_int(
        "IRLIGHT_USER_EVENT_RATE_LIMIT_BURST_LIMIT", DEFAULT_BURST_LIMIT, 1, MAX_POST_LIMIT
    )


def burst_window_seconds() -> float:
    return _env_float(
        "IRLIGHT_USER_EVENT_RATE_LIMIT_BURST_WINDOW_SECONDS",
        DEFAULT_BURST_WINDOW_SECONDS,
        MIN_WINDOW_SECONDS,
        MAX_WINDOW_SECONDS,
    )


def sustained_limit() -> int:
    return _env_int(
        "IRLIGHT_USER_EVENT_RATE_LIMIT_SUSTAINED_LIMIT",
        DEFAULT_SUSTAINED_LIMIT,
        1,
        MAX_POST_LIMIT,
    )


def sustained_window_seconds() -> float:
    return _env_float(
        "IRLIGHT_USER_EVENT_RATE_LIMIT_SUSTAINED_WINDOW_SECONDS",
        DEFAULT_SUSTAINED_WINDOW_SECONDS,
        MIN_WINDOW_SECONDS,
        MAX_WINDOW_SECONDS,
    )


_lock = threading.Lock()
# key -> sorted list of posting timestamps (seconds, monotonic reference not
# required; any consistent clock source works because only differences matter)
_posts: dict[tuple[str, str], list[float]] = {}


def _windows() -> tuple[tuple[int, float], tuple[int, float]]:
    return (
        (burst_limit(), burst_window_seconds()),
        (sustained_limit(), sustained_window_seconds()),
    )


def _purge(key: tuple[str, str], now: float) -> None:
    posts = _posts.get(key)
    if posts is None:
        return
    longest = max(window for _, window in _windows())
    cutoff = now - longest
    kept = [stamp for stamp in posts if stamp > cutoff]
    if kept:
        _posts[key] = kept
    else:
        _posts.pop(key, None)


def _evict_overflow(now: float) -> None:
    """Bound the tracked-key table when unrelated keys fill it up."""

    if len(_posts) <= MAX_TRACKED_KEYS:
        return
    longest = max(window for _, window in _windows())
    cutoff = now - longest
    for key in [key for key, posts in _posts.items() if not posts or posts[-1] <= cutoff]:
        _posts.pop(key, None)
    if len(_posts) <= MAX_TRACKED_KEYS:
        return
    # Every remaining key is live; drop the least recently active ones. This
    # only weakens limiting for keys that a flood of *other* keys crowded out,
    # never for the flooding keys themselves.
    by_recency = sorted(_posts.items(), key=lambda item: item[1][-1] if item[1] else 0.0)
    for key, _ in by_recency[: len(_posts) - MAX_TRACKED_KEYS]:
        _posts.pop(key, None)


def enforce_user_event_rate_limit(
    user_id: str, session_id: str, now: float | None = None
) -> None:
    """Charge one user-event post or raise with a retry delay."""

    if now is None:
        now = time.monotonic()
    key = (str(user_id), str(session_id))
    with _lock:
        _purge(key, now)
        posts = _posts.setdefault(key, [])
        retry_after = 1
        admitted = True
        for limit, window in _windows():
            cutoff = now - window
            in_window = sum(1 for stamp in posts if stamp > cutoff)
            if in_window >= limit:
                admitted = False
                oldest_in_window = min(stamp for stamp in posts if stamp > cutoff)
                retry_after = max(
                    retry_after, int(math.ceil(oldest_in_window + window - now))
                )
        if not admitted:
            raise UserEventRateLimitExceeded(retry_after)
        posts.append(now)
        _evict_overflow(now)


def reset_user_event_rate_limit_state() -> None:
    """Drop all counters. Test-only hook; production code never calls this."""

    with _lock:
        _posts.clear()
