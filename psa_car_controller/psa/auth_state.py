"""Whether psacc is still logged in to psa, so an expired login is shouted about instead of failing quietly.

Two logins can expire independently:
- the api one (oauth refresh token): psa answers invalid_grant once it's revoked or too old, and only
  a new login on the config page brings it back;
- the remote one (the mqtt token got with the otp): without it no command reaches the car.

Every change is told to the listeners once (the event stream, the log), not on each failed call.
"""
import logging
import threading
from datetime import datetime, timezone
from typing import Dict, NamedTuple, Optional

logger = logging.getLogger(__name__)

UNKNOWN = "unknown"  # nothing tried yet (startup)
OK = "ok"
EXPIRED = "expired"  # the api login: psa refuses the refresh token
REMOTE_EXPIRED = "remote_expired"  # the api works, the remote (otp) login doesn't

API = "api"
REMOTE = "remote"

LOGIN_PATH = "/config_login"
OTP_PATH = "/config_otp"


def _now():
    return datetime.now(timezone.utc)


class Login(NamedTuple):
    ok: bool
    reason: Optional[str]
    since: datetime

    def failed(self) -> bool:
        return not self.ok


class AuthState:
    def __init__(self):
        self._lock = threading.Lock()
        self._listeners = []
        # None until known
        self._logins: Dict[str, Optional[Login]] = {API: None, REMOTE: None}

    def add_listener(self, listener):
        """Call listener(state_dict) on every change of the state."""
        with self._lock:
            self._listeners.append(listener)

    def set_ok(self, login: str):
        self._set(login, True, None)

    def set_failed(self, login: str, reason: str):
        self._set(login, False, reason)

    def is_expired(self, login: str = API) -> bool:
        with self._lock:
            value = self._logins[login]
        return value is not None and value.failed()

    def _set(self, login, ok, reason):
        with self._lock:
            previous = self._logins[login]
            if previous is not None and previous.ok == ok:
                return  # unchanged: the first failure's reason and date are kept
            self._logins[login] = Login(ok, reason, _now())
            state = self._to_dict()
            listeners = list(self._listeners)
        if ok:
            logger.info("PSA %s login works again", login)
        elif login == API:
            logger.error("PSA LOGIN EXPIRED (%s): nothing is read from the car until you log in again on the "
                         "config page (%s)", reason, LOGIN_PATH)
        else:
            logger.error("PSA REMOTE LOGIN EXPIRED (%s): commands can't reach the car until you redo the otp "
                         "setup on the config page (%s)", reason, OTP_PATH)
        for listener in listeners:
            try:
                listener(state)
            except Exception:  # pylint: disable=broad-except
                logger.exception("auth state listener failed")

    def to_dict(self) -> dict:
        with self._lock:
            return self._to_dict()

    def _to_dict(self) -> dict:
        api = self._logins[API]
        remote = self._logins[REMOTE]
        failed: Optional[Login] = None
        path = None
        if api is not None and api.failed():
            state, failed, path = EXPIRED, api, LOGIN_PATH
        elif remote is not None and remote.failed():
            state, failed, path = REMOTE_EXPIRED, remote, OTP_PATH
        elif api is None:
            state = UNKNOWN
        else:
            state = OK
        return {"state": state,
                "reason": failed.reason if failed is not None else None,
                "since": failed.since.isoformat() if failed is not None else None,
                "login_path": path,
                "api": self._login_dict(api),
                "remote": self._login_dict(remote)}

    @staticmethod
    def _login_dict(value: Optional[Login]):
        if value is None:
            return {"ok": None, "reason": None, "since": None}
        return {"ok": value.ok, "reason": value.reason, "since": value.since.isoformat()}
