"""Adobe Analytics 2.0 HTTP client. The only module that talks to Adobe."""

from __future__ import annotations

import copy
import logging
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from ahd.api.auth import (
    TEMPORARY_ERRORS,
    adobe_text,
    get_token,
    header_for,
    retry_after,
    sign_in,
)
from ahd.api.reports import INVALID_RESPONSE
from ahd.config import Credentials
from ahd.text import inert

log = logging.getLogger(__name__)

BASE = "https://analytics.adobe.io/api"


@dataclass(frozen=True)
class Waits:
    """How many more tries to make after one kind of error, and the longest single wait."""

    retries: int
    cap: float

    def delay(self, retry: int) -> float:
        """The wait before retry number `retry`, counted from 0. The step doubles from 1 second
        up to the cap. The wait is half the step plus a random part up to the other half. The
        random part spreads the workers out, and the fixed half sets the shortest total wait."""
        step = min(self.cap, 2.0**retry)
        return step / 2 + random.uniform(0, step / 2)

    def total(self) -> tuple[float, float]:
        """The shortest and the longest wait in all, before the last try."""
        steps = [min(self.cap, 2.0**n) for n in range(self.retries)]
        return sum(steps) / 2, float(sum(steps))


# A rate limit (HTTP 429) or Adobe's temporary error 403025 means that Adobe is busy. Waits of
# about 1, 2, 4, 8, 16 and 30 seconds, 30.5 to 61 seconds in all, outlast a short rate limit.
BUSY = Waits(retries=6, cap=30.0)
# A server error (HTTP 5xx) or a network error. Waits of about 1, 2 and 4 seconds, 3.5 to 7
# seconds in all, so that an Adobe outage or a missing network shows within seconds.
FAILED = Waits(retries=3, cap=4.0)
# RETRY_AFTER_CAP, from auth.py, is the longest wait that a Retry-After header can ask for.
# A longer one waits this long. The totals above hold only when Adobe sends no Retry-After
# header. With one, each wait can be as long as 2 minutes. The 6 waits of BUSY can then take
# 12 minutes, and the 3 waits of FAILED 6 minutes. Each kind has its own limit, so one request
# can wait as long as 18 minutes, and each try can also take as long as TIMEOUT allows.
# Seconds to wait for a connection, and then for the answer. The slowest report in the live
# timing runs took 34 seconds. A computer with no network fails the connection within seconds.
TIMEOUT = (10, 120)
# Open connections kept for each host. requests keeps 10 by default, but `ahd run --workers`
# allows 16. A worker without a kept connection would open a new one for each request.
# test_client.py checks that this is not below the most workers the command allows.
MAX_CONNECTIONS = 16
# Adobe's "temporarily unavailable" code. It comes with HTTP 403 but clears on a retry.
TEMPORARY_403 = "403025"
NOT_JSON = "Adobe sent an answer that could not be read as JSON."
# Network errors that are worth another try, the same as for the sign-in. ChunkedEncodingError
# means the connection dropped while the answer was being read.
RETRIED_ERRORS = TEMPORARY_ERRORS
# The note on the error of a sign-in that the client makes again, e.g., after HTTP 401. The
# first sign-in worked, so ahd check does not take such an error for missing access.
SIGN_IN_AGAIN = "The client could not sign in again."


class ApiError(Exception):
    """An Adobe API failure. Never carries header values."""

    def __init__(self, status: int, message: str, error_code: str | None = None):
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.message = message

    def __str__(self) -> str:
        # The code and the message come from Adobe, so each passes through inert().
        code = f" [{inert(self.error_code)}]" if self.error_code else ""
        return f"Adobe API error {self.status}{code}: {inert(self.message)}"


def unreadable(what: str) -> ApiError:
    """The error for an answer that is valid JSON but not in the form the tool reads.

    what names the answer in plain words, e.g., "the list of metrics".
    """
    return ApiError(
        200,
        f"Adobe sent an answer for {what} in a form that the tool could not read. Running "
        "again may fix this.",
        INVALID_RESPONSE,
    )


class Stopped(Exception):
    """The client was told to stop, e.g., after Ctrl-C, so the request was not sent."""


def _json_or_none(resp: Any) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


def _error_fields(body: Any) -> tuple[str, str] | None:
    if not isinstance(body, dict):
        return None
    code = body.get("errorCode") or body.get("error_code")
    if not code:
        return None
    msg = body.get("errorDescription") or body.get("message") or ""
    return str(code), str(msg)


# Adobe's published limit for the Analytics 2.0 API: 120 requests a minute for each user,
# counted as 12 requests in any 6 seconds. A request over the limit gets HTTP 429.
PACE_LIMIT = 12
PACE_WINDOW = 6.0


class Pacer:
    """Starts at most `limit` requests in any `window` seconds, across all threads.

    With 8 workers and answers that take under 4 seconds, e.g., answers that Adobe saved from
    an earlier run, the workers would start more than 12 requests in 6 seconds without it.
    """

    def __init__(
        self,
        limit: int = PACE_LIMIT,
        window: float = PACE_WINDOW,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        stop: threading.Event | None = None,
    ):
        self.limit = limit
        self.window = window
        self._clock = clock
        self._sleep = sleep
        # When this is set, wait() returns at once. The client then stops the request.
        self._stop = stop
        self._starts: deque[float] = deque()
        # A thread that must wait keeps the lock while it sleeps. The other threads then wait
        # behind it, in turn.
        self._lock = threading.Lock()

    def wait(self) -> None:
        """Return when another request may start, and count it."""
        with self._lock:
            while True:
                if self._stop is not None and self._stop.is_set():
                    return
                now = self._clock()
                while self._starts and now - self._starts[0] >= self.window:
                    self._starts.popleft()
                if len(self._starts) < self.limit:
                    self._starts.append(now)
                    return
                delay = self.window - (now - self._starts[0])
                log.debug("%d requests in %.0fs, waiting %.1fs", self.limit, self.window, delay)
                self._sleep(delay)


class AdobeClient:
    def __init__(
        self,
        session: Any,
        header: dict,
        company_id: str,
        relogin: Callable[[], dict],
        sleep: Callable[[float], object] | None = None,
        company_name: str = "",
        companies: int = 1,
        pacer: Pacer | None = None,
        stop: threading.Event | None = None,
        company_matches: int = 1,
    ):
        self._session = session
        self._pacer = pacer
        # Set by stop(). A wait between tries ends at once, and no new request is sent.
        self._stop = stop or threading.Event()
        self._header = dict(header)
        # Guards _header. The generation counts sign-ins, so that when several threads see an
        # expired token at once, only the first signs in again and the rest reuse its header.
        self._header_lock = threading.Lock()
        self._header_gen = 0
        # Sign-in tries so far, and the error of the last one that failed. A thread that saw
        # the old token while another thread's sign-in failed gets that error, so a failed
        # sign-in is not tried again by every waiting thread in turn.
        self._sign_ins = 0
        self._sign_in_error: BaseException | None = None
        self.company_id = company_id
        self.company_name = company_name
        self.companies = companies
        # How many login companies match the --company option. The first one is used.
        self.company_matches = company_matches
        self._relogin = relogin
        self._sleep = sleep or self._stop.wait

    def stop(self) -> None:
        """Send no more requests, from any thread. A request that is waiting for Adobe's
        answer still gets it, because a thread cannot be stopped from outside. Every later
        request raises Stopped, also one that was waiting to try again."""
        self._stop.set()

    def __repr__(self) -> str:
        return f"AdobeClient(company_id={self.company_id!r})"

    @classmethod
    def _from_parts(
        cls, session, header, company_id, relogin, sleep=None, pacer=None
    ) -> AdobeClient:
        return cls(session, header, company_id, relogin, sleep=sleep, pacer=pacer)

    @classmethod
    def connect(cls, creds: Credentials, company_id: str | None = None) -> AdobeClient:
        session = requests.Session()
        # The tool makes its own retries, so the adapter makes none.
        session.mount("https://", HTTPAdapter(pool_maxsize=MAX_CONNECTIONS, max_retries=0))
        first = sign_in(session, creds, company_id)
        stop = threading.Event()

        def relogin() -> dict:
            # stop.wait ends a wait between the sign-in tries at once after stop().
            return header_for(get_token(session, creds, wait=stop.wait), creds, first.company_id)

        return cls(
            session,
            first.header,
            first.company_id,
            relogin,
            company_name=first.company_name,
            companies=first.companies,
            company_matches=first.matches,
            pacer=Pacer(sleep=stop.wait, stop=stop),
            stop=stop,
        )

    def get(self, path: str, params: dict | None = None) -> Any:
        return self._request("GET", path, params=params)

    def post_report(self, body: dict) -> dict:
        return self._request("POST", "/reports", json=body)

    def _request(self, method: str, path: str, params=None, json=None) -> Any:
        url = f"{BASE}/{self.company_id}{path}"
        relogged = False
        # Retries so far for each kind of error. Each kind has its own limit.
        tries = {BUSY: 0, FAILED: 0}
        while True:
            if self._pacer is not None:
                self._pacer.wait()
            with self._header_lock:
                header, gen, sign_ins = self._header, self._header_gen, self._sign_ins
            # Checked after the lock, because another thread may hold it for a while to sign in
            # again. A thread that waited for it then sends nothing after stop().
            if self._stop.is_set():
                raise Stopped("The client was stopped.")
            try:
                resp = self._session.request(
                    method, url, headers=header, params=params, json=json, timeout=TIMEOUT
                )
            except RETRIED_ERRORS as e:
                if tries[FAILED] >= FAILED.retries:
                    raise
                delay = FAILED.delay(tries[FAILED])
                tries[FAILED] += 1
                self._wait(type(e).__name__, method, path, tries[FAILED], delay)
                continue
            status = resp.status_code
            if status == 401 and not relogged:
                relogged = True
                self._renew(gen, sign_ins)
                continue
            kind = self._temporary(resp)
            if kind is not None and tries[kind] < kind.retries:
                delay = retry_after(kind.delay(tries[kind]), resp.headers)
                tries[kind] += 1
                self._wait(f"HTTP {status}", method, path, tries[kind], delay)
                continue
            return self._finish(resp, header)

    def _wait(self, what: str, method: str, path: str, retry: int, delay: float) -> None:
        log.debug("%s from %s %s, retry %d in %.1fs", what, method, inert(path), retry, delay)
        self._sleep(delay)

    def _renew(self, seen_gen: int, seen_sign_ins: int) -> None:
        """Sign in again, unless another thread tried since this thread read the header.

        When that try worked, the next request uses its header. When it failed, this thread
        raises the same error. A request made after the failure tries again. After stop(), it
        raises Stopped and does not sign in.
        """
        with self._header_lock:
            if self._stop.is_set():
                raise Stopped("The client was stopped.")
            if self._header_gen != seen_gen:
                return
            if self._sign_ins != seen_sign_ins and self._sign_in_error is not None:
                # A copy, so that threads do not share one traceback.
                raise copy.copy(self._sign_in_error)
            self._sign_ins += 1
            try:
                header = dict(self._relogin())
            except BaseException as e:
                if self._stop.is_set() and isinstance(e, Exception):
                    # The waits between the sign-in tries end at stop(), so the sign-in may
                    # have failed only because of it. Ctrl-C itself is raised as it is.
                    raise Stopped("The client was stopped.") from None
                if isinstance(e, Exception):
                    e.add_note(SIGN_IN_AGAIN)
                self._sign_in_error = e
                raise
            self._sign_in_error = None
            self._header = header
            self._header_gen += 1

    @staticmethod
    def _temporary(resp: Any) -> Waits | None:
        """The kind of temporary error in this answer, or None when another try will not help."""
        status = resp.status_code
        if status == 429:
            return BUSY
        if status >= 500:
            return FAILED
        if status != 403:
            return None
        err = _error_fields(_json_or_none(resp))
        return BUSY if err is not None and err[0] == TEMPORARY_403 else None

    @staticmethod
    def _finish(resp: Any, header: dict) -> Any:
        """The body of the answer, or an ApiError. The error code and the message of the error
        come from Adobe. Each is cut to ADOBE_TEXT_LIMIT characters, after the token of the
        request is replaced with **** and its client ID is masked."""
        status = resp.status_code
        body = _json_or_none(resp)
        err = _error_fields(body)
        if err and (status == 200 or status >= 400):
            token = str(header.get("Authorization") or "").removeprefix("Bearer ")
            api_key = str(header.get("x-api-key") or "")
            code, message = (adobe_text(text, (token,), api_key) for text in err)
            raise ApiError(status, message or "Adobe returned an error", code)
        if status >= 400:
            raise ApiError(status, f"Adobe returned HTTP {status}")
        if not isinstance(body, (dict, list)):
            # e.g. an HTML page from a proxy, or a body cut off in the middle.
            raise ApiError(status, NOT_JSON, INVALID_RESPONSE)
        return body
