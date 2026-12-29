"""Account authentication, recoverable credentials and revocable sessions.

Password hashes use PBKDF2-HMAC-SHA256 with a per-user random salt. Session
bearers are HMAC-signed, stored only as hashes, and checked against persisted
revocation/expiry state on every request. Rate-limit keys and recovery codes are
HMACed so raw network identifiers and recovery credentials are never stored.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import Header, HTTPException, Request

from probatum.security.secrets import load_secret

ITERATIONS = 310_000
TOKEN_TTL_SECONDS = 60 * 60 * 12
RECOVERY_CODE_COUNT = 10


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class AuthManager:
    def __init__(self, store, legacy_token: str = "", secret: str | None = None):
        self.store, self.legacy_token = store, legacy_token
        supplied = secret or load_secret("PROBATUM_AUTH_SECRET")
        if not supplied and legacy_token:
            supplied = hashlib.sha256(("probatum-session:" + legacy_token).encode()).hexdigest()
        if len(supplied) < 32:
            raise RuntimeError("set PROBATUM_AUTH_SECRET to at least 32 characters for account sessions")
        self.secret = supplied.encode()
        self._dummy_salt = hashlib.sha256(b"Probatum login timing equalization v1").digest()[:16]
        self._dummy_hash = self._password_hash("not-a-real-password", self._dummy_salt)

    @staticmethod
    def _password_hash(password: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS, dklen=32)

    def _key_hash(self, dimension: str, value: str) -> str:
        return hmac.new(self.secret, f"probatum-auth:{dimension}:{value}".encode(), hashlib.sha256).hexdigest()

    def _check_limit(self, dimension: str, value: str, maximum: int, window_seconds: int):
        key = self._key_hash(dimension, value or "unknown")
        since = (datetime.now(timezone.utc) - timedelta(seconds=window_seconds)).isoformat()
        if not self.store.reserve_auth_attempt(dimension, key, maximum, since):
            raise HTTPException(429, "too many authentication attempts; try again later",
                                headers={"Retry-After": str(window_seconds)})
        return key

    def register(self, email: str, password: str, client_ip: str = "unknown", user_agent: str = "") -> tuple[dict, str, list[str]]:
        email = email.strip().casefold()
        ip_hash = self._check_limit("ip", f"register:{client_ip}", 5, 3600)
        email_hash = self._check_limit("email", f"register:{email}", 5, 86400)
        if len(email) > 254 or "@" not in email or email.startswith("@") or email.endswith("@"):
            self.store.record_auth_attempt("ip", ip_hash, "REGISTER")
            self.store.record_auth_attempt("email", email_hash, "REGISTER")
            raise ValueError("enter a valid email address")
        if len(password) < 12:
            self.store.record_auth_attempt("ip", ip_hash, "REGISTER")
            self.store.record_auth_attempt("email", email_hash, "REGISTER")
            raise ValueError("password must be at least 12 characters")
        salt = secrets.token_bytes(16)
        user_id = "usr_" + uuid.uuid4().hex
        try:
            user = self.store.create_user(user_id, email, _b64(salt), _b64(self._password_hash(password, salt)))
        except Exception as exc:
            self.store.record_auth_attempt("ip", ip_hash, "REGISTER")
            self.store.record_auth_attempt("email", email_hash, "REGISTER")
            if isinstance(exc, sqlite3.IntegrityError) and self.store.user_by_email(email):
                raise ValueError("an account with this email already exists") from None
            raise
        codes = self._new_recovery_codes(user_id)
        self.store.record_auth_attempt("ip", ip_hash, "REGISTER")
        self.store.record_auth_attempt("email", email_hash, "REGISTER")
        session = self.issue(user_id, client_ip=client_ip, user_agent=user_agent)
        self.store.record_security_event(f"tenant:{user_id}", user_id, "ACCOUNT_REGISTERED", "user", user_id, {})
        return user, session, codes

    def login(self, email: str, password: str, client_ip: str = "unknown", user_agent: str = "") -> tuple[dict, str]:
        normalized = email.strip().casefold()
        ip_hash = self._check_limit("ip", f"login:{client_ip}", 30, 900)
        # The tight limit is per email AND address, checked first, so one address
        # cannot use up the account-wide allowance and lock the owner out.
        self._check_limit("email", f"login:{normalized}|{client_ip}", 10, 900)
        email_hash = self._check_limit("email", f"login:{normalized}", 100, 900)
        row = self.store.user_by_email(normalized)
        if row and row["status"] == "ACTIVE":
            salt = _unb64(row["salt"])
            expected = _unb64(row["password_hash"])
        else:
            salt, expected = self._dummy_salt, self._dummy_hash
        actual = self._password_hash(password, salt)
        if not row or row["status"] != "ACTIVE" or not hmac.compare_digest(actual, expected):
            self.store.record_auth_attempt("ip", ip_hash, "FAILURE")
            self.store.record_auth_attempt("email", email_hash, "FAILURE")
            self.store.record_security_event(None, None, "LOGIN_FAILED", "account", None,
                                             {"email_key_hash": self._key_hash("email", normalized)})
            raise ValueError("email or password is incorrect")
        self.store.record_auth_attempt("ip", ip_hash, "SUCCESS")
        self.store.record_auth_attempt("email", email_hash, "SUCCESS")
        session = self.issue(row["id"], client_ip=client_ip, user_agent=user_agent)
        self.store.record_security_event(f"tenant:{row['id']}", row["id"], "ACCOUNT_LOGIN", "session", None, {})
        return self.store.user_by_id(row["id"]), session

    def _new_recovery_codes(self, user_id: str) -> list[str]:
        codes = [secrets.token_urlsafe(12).replace("-", "A").replace("_", "B") for _ in range(RECOVERY_CODE_COUNT)]
        hashes = [self._key_hash("recovery", code) for code in codes]
        self.store.store_recovery_code_hashes(user_id, hashes)
        return codes

    def rotate_recovery_codes(self, user_id: str, password: str) -> list[str]:
        attempt_key = self._check_limit("recovery", user_id, 10, 900)
        row = self.store.user_by_email_by_id_for_auth(user_id)
        if not row:
            self.store.record_auth_attempt("recovery", attempt_key, "FAILURE")
            raise ValueError("account credentials could not be verified")
        salt, expected = _unb64(row["salt"]), _unb64(row["password_hash"])
        if not hmac.compare_digest(self._password_hash(password, salt), expected):
            self.store.record_auth_attempt("recovery", attempt_key, "FAILURE")
            raise ValueError("account credentials could not be verified")
        self.store.record_auth_attempt("recovery", attempt_key, "SUCCESS")
        codes = self._new_recovery_codes(user_id)
        self.store.record_security_event(f"tenant:{user_id}", user_id, "RECOVERY_CODES_ROTATED", "user", user_id, {})
        return codes

    def verify_current_password(self, user_id: str, current_password: str) -> None:
        attempt_key = self._check_limit("recovery", user_id, 5, 900)
        row = self.store.user_by_email_by_id_for_auth(user_id)
        if not row:
            self.store.record_auth_attempt("recovery", attempt_key, "FAILURE")
            raise ValueError("account credentials could not be verified")
        valid = hmac.compare_digest(self._password_hash(current_password, _unb64(row["salt"])),
                                    _unb64(row["password_hash"]))
        self.store.record_auth_attempt("recovery", attempt_key, "SUCCESS" if valid else "FAILURE")
        if not valid:
            raise ValueError("account credentials could not be verified")

    def change_password(self, user_id: str, current_password: str, new_password: str) -> None:
        attempt_key = self._check_limit("recovery", user_id, 10, 900)
        row = self.store.user_by_email_by_id_for_auth(user_id)
        if not row:
            self.store.record_auth_attempt("recovery", attempt_key, "FAILURE")
            raise ValueError("account credentials could not be verified")
        if not hmac.compare_digest(self._password_hash(current_password, _unb64(row["salt"])), _unb64(row["password_hash"])):
            self.store.record_auth_attempt("recovery", attempt_key, "FAILURE")
            raise ValueError("account credentials could not be verified")
        self.store.record_auth_attempt("recovery", attempt_key, "SUCCESS")
        if len(new_password) < 12:
            raise ValueError("password must be at least 12 characters")
        salt = secrets.token_bytes(16)
        self.store.change_password(user_id, _b64(salt), _b64(self._password_hash(new_password, salt)))

    def recover(self, email: str, code: str, new_password: str, client_ip: str = "unknown") -> None:
        ip_hash = self._check_limit("ip", f"recover:{client_ip}", 10, 3600)
        normalized = email.strip().casefold()
        self._check_limit("recovery", f"{normalized}|{client_ip}", 5, 3600)
        email_hash = self._check_limit("recovery", normalized, 30, 3600)
        if len(new_password) >= 12 and code:
            salt = secrets.token_bytes(16)
            success = self.store.reset_password_with_recovery_code(
                email, self._key_hash("recovery", code.strip()), _b64(salt),
                _b64(self._password_hash(new_password, salt)))
        else:
            self._password_hash(new_password or "", self._dummy_salt)
            success = False
        self.store.record_auth_attempt("ip", ip_hash, "SUCCESS" if success else "FAILURE")
        self.store.record_auth_attempt("recovery", email_hash, "SUCCESS" if success else "FAILURE")
        if success:
            self.store.record_security_event(None, None, "PASSWORD_RECOVERY_COMPLETED", "account", None,
                                             {"email_key_hash": self._key_hash("recovery", normalized)})

    def issue(self, user_id: str, *, client_ip: str = "unknown", user_agent: str = "") -> str:
        now = int(time.time())
        session_id = uuid.uuid4().hex
        expires_at = now + TOKEN_TTL_SECONDS
        payload = {"sub": user_id, "sid": session_id, "iat": now, "exp": expires_at}
        body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        signature = _b64(hmac.new(self.secret, body.encode(), hashlib.sha256).digest())
        token = body + "." + signature
        ua_hash = hashlib.sha256(user_agent.encode()).hexdigest() if user_agent else None
        ip_hash = self._key_hash("session-ip", client_ip) if client_ip else None
        self.store.create_session(session_id, user_id, hashlib.sha256(token.encode()).hexdigest(),
                                  datetime.fromtimestamp(expires_at, timezone.utc).isoformat(), ua_hash, ip_hash)
        return token

    def verify(self, token: str) -> str:
        try:
            body, signature = token.split(".", 1)
            expected = hmac.new(self.secret, body.encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(_unb64(signature), expected):
                raise ValueError("invalid signature")
            payload = json.loads(_unb64(body))
            now = int(time.time())
            if int(payload["iat"]) > now + 30 or int(payload["exp"]) <= now or int(payload["exp"]) - int(payload["iat"]) > TOKEN_TTL_SECONDS:
                raise ValueError("invalid time bounds")
            session = self.store.get_session(str(payload["sid"]))
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            if (not session or session["revoked_at"] or session["user_id"] != str(payload["sub"])
                    or datetime.fromisoformat(session["expires_at"]).timestamp() <= now
                    or not hmac.compare_digest(session["token_hash"], token_hash)):
                raise ValueError("session not active")
            user = self.store.user_by_id(str(payload["sub"]))
            if not user or user["status"] != "ACTIVE":
                raise ValueError("account inactive")
            self.store.touch_session(str(payload["sid"]))
            return user["id"]
        except Exception:
            raise HTTPException(401, "invalid, revoked or expired session") from None

    def dependency(self):
        def authenticate(request: Request, authorization: str = Header("")):
            supplied = authorization.removeprefix("Bearer ").strip() if authorization.startswith("Bearer ") else ""
            if self.legacy_token and hmac.compare_digest(supplied.encode(), self.legacy_token.encode()):
                request.state.owner_id = "local-user"
                request.state.auth_mode = "legacy-demo-token"
                return
            request.state.owner_id = self.verify(supplied)
            payload_body = supplied.split(".", 1)[0]
            request.state.session_id = json.loads(_unb64(payload_body)).get("sid")
            request.state.auth_mode = "account-session"
        return authenticate


def owner_id(request: Request) -> str:
    value = getattr(request.state, "owner_id", None)
    if not value:
        raise HTTPException(401, "authentication required")
    return value
