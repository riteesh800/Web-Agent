"""
Authentication, Gmail/Password Validation, Session Cookies, and Real Google OAuth 2.0 (PKCE).

Designed to run identically in local development and stateless multi-lambda Vercel deployments.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import time
import urllib.parse
import uuid
from typing import Any, Dict, Optional, Tuple

import httpx

from core_config.environment_loader import ConfigRegistry, is_serverless_environment
from core_config.history_db import UserDatabase


SESSION_COOKIE_NAME = "web_agent_session"
OAUTH_STATE_COOKIE_NAME = "web_agent_oauth_state"
SESSION_MAX_AGE_S = 30 * 24 * 3600
OAUTH_STATE_MAX_AGE_S = 600
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 600

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

_EMAIL_REGEX = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$"
)
_GMAIL_BASE_REGEX = re.compile(r"^[a-z0-9.]+$")
_COMMON_TYPO_DOMAINS = {
    "gmial.com": "gmail.com",
    "gmai.com": "gmail.com",
    "gmal.com": "gmail.com",
    "gmaill.com": "gmail.com",
    "gnail.com": "gmail.com",
    "gamil.com": "gmail.com",
    "gmail.con": "gmail.com",
    "gmail.cm": "gmail.com",
    "gmail.co": "gmail.com",
    "yaho.com": "yahoo.com",
    "yhoo.com": "yahoo.com",
    "outllok.com": "outlook.com",
    "hotmal.com": "hotmail.com",
}
_DISPOSABLE_OR_INVALID_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "test.com",
    "fake.com",
    "localhost",
    "local",
    "invalid",
    "mailinator.com",
    "tempmail.com",
    "10minutemail.com",
    "guerrillamail.com",
    "yopmail.com",
    "throwawaymail.com",
    "trashmail.com",
}


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(token_part: str) -> bytes:
    padding = "=" * ((4 - len(token_part) % 4) % 4)
    return base64.urlsafe_b64decode(token_part + padding)


_EPHEMERAL_SESSION_SECRET: Optional[bytes] = None


def _get_signing_secret() -> bytes:
    global _EPHEMERAL_SESSION_SECRET
    ConfigRegistry.sync_environment()
    explicit = (
        ConfigRegistry.lookup_secret("WEB_AGENT_SESSION_SECRET", "AUTH_SECRET")
        or ConfigRegistry.lookup_secret("SESSION_SECRET")
    )
    if explicit:
        return hashlib.sha256(explicit.encode("utf-8")).digest()

    # Derive a stable secret from server-only infrastructure secrets (avoid volatile AI keys locally).
    oauth_secret = ConfigRegistry.lookup_secret("GOOGLE_OAUTH_CLIENT_SECRET") or ""
    supa_secret = ConfigRegistry.lookup_secret("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY") or ""
    serverless_api = (
        (ConfigRegistry.lookup_secret("GOOGLE_API_KEY", "GEMINI_API_KEY") or "")
        if is_serverless_environment()
        else ""
    )
    if oauth_secret or supa_secret or serverless_api:
        seed_parts = [
            oauth_secret,
            supa_secret,
            serverless_api,
            "web-agent-stateless-session-v1",
        ]
        return hashlib.sha256("|".join(seed_parts).encode("utf-8")).digest()

    if _EPHEMERAL_SESSION_SECRET is None:
        _EPHEMERAL_SESSION_SECRET = secrets.token_bytes(32)
    return _EPHEMERAL_SESSION_SECRET


def sign_token(payload: Dict[str, Any]) -> str:
    encoded = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(_get_signing_secret(), encoded.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded}.{_b64url_encode(sig)}"


def verify_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    raw = (token or "").strip()
    if not raw or "." not in raw:
        return None
    try:
        encoded, sig_b64 = raw.rsplit(".", 1)
        expected_sig = hmac.new(_get_signing_secret(), encoded.encode("ascii"), hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        data = json.loads(_b64url_decode(encoded).decode("utf-8"))
        if not isinstance(data, dict):
            return None
        exp = data.get("exp")
        if exp is not None and time.time() > float(exp):
            return None
        return data
    except Exception:
        return None


def _domain_resolves(domain: str) -> bool:
    try:
        socket.getaddrinfo(domain, None)
        return True
    except socket.gaierror as err:
        # EAI_NONAME / NXDOMAIN reliably indicates invalid/non-existent domain.
        err_no = getattr(err, "errno", 0)
        if err_no in {getattr(socket, "EAI_NONAME", -2), getattr(socket, "EAI_NODATA", -5), 11001, 11004}:
            return False
        # Transient network outage: defer to syntax/blocklist validation.
        return True
    except Exception:
        return True


def validate_and_normalize_email(raw_email: str, *, check_dns: bool = True) -> str:
    """Validate syntax, Gmail username constraints, typo domains, and fake domains."""
    cleaned = (raw_email or "").strip().lower()
    if not cleaned:
        raise ValueError("Gmail / Email address is required.")
    if len(cleaned) > 254 or any(ch.isspace() for ch in cleaned):
        raise ValueError("Please enter a valid Gmail or email address without spaces.")
    if not _EMAIL_REGEX.match(cleaned):
        raise ValueError("Please enter a valid email address (for example: yourname@gmail.com).")

    local, domain = cleaned.rsplit("@", 1)
    if len(local) > 64:
        raise ValueError("Email username part is too long.")

    if domain in _COMMON_TYPO_DOMAINS:
        suggested = _COMMON_TYPO_DOMAINS[domain]
        raise ValueError(f"Check your email domain '{domain}' — did you mean '@{suggested}'?")

    tld = domain.rsplit(".", 1)[-1]
    if domain in _DISPOSABLE_OR_INVALID_DOMAINS or tld in {"invalid", "local", "localhost", "test", "example"} or len(tld) < 2:
        raise ValueError("Disposable or placeholder email domains are not allowed. Use a real Gmail or email address.")

    if domain in {"gmail.com", "googlemail.com"}:
        base_local = local.split("+", 1)[0]
        if not (6 <= len(base_local) <= 30):
            raise ValueError("Gmail usernames must be between 6 and 30 characters long (excluding +alias).")
        if not _GMAIL_BASE_REGEX.match(base_local):
            raise ValueError("Gmail addresses may only contain letters (a-z), numbers (0-9), and periods (.).")
        if base_local.startswith(".") or base_local.endswith(".") or ".." in base_local:
            raise ValueError("Gmail usernames cannot begin/end with a period or contain consecutive periods ('..').")
        return f"{local}@{domain}"

    if check_dns and not _domain_resolves(domain):
        raise ValueError(f"Email domain '{domain}' could not be verified. Please enter a real Gmail or email address.")

    return f"{local}@{domain}"


def validate_name(raw_name: str) -> str:
    cleaned = re.sub(r"\s+", " ", (raw_name or "").strip())
    if len(cleaned) < 2:
        raise ValueError("Please enter your name (at least 2 characters).")
    if len(cleaned) > 80:
        raise ValueError("Name must be 80 characters or fewer.")
    return cleaned


def validate_password_strength(password: str, *, email: str = "", name: str = "") -> str:
    raw = password or ""
    if len(raw) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if len(raw) > 128:
        raise ValueError("Password must be 128 characters or fewer.")
    if not re.search(r"[A-Za-z]", raw) or not re.search(r"[0-9!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>/?~`]", raw):
        raise ValueError("Password must contain at least one letter and at least one number or symbol.")
    lower_pw = raw.lower()
    if email:
        local = email.split("@", 1)[0].lower()
        if len(local) >= 4 and lower_pw == local:
            raise ValueError("Password cannot be the same as your email username.")
    if name and len(name.strip()) >= 4 and lower_pw == name.strip().lower():
        raise ValueError("Password cannot be the same as your name.")
    return raw


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    pw_bytes = password.encode("utf-8")
    if hasattr(hashlib, "scrypt"):
        digest = hashlib.scrypt(pw_bytes, salt=salt, n=16384, r=8, p=1, dklen=32)
        return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"
    digest = hashlib.pbkdf2_hmac("sha256", pw_bytes, salt, 600_000)
    return f"pbkdf2_sha256$600000${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: Optional[str]) -> bool:
    if not password or not stored_hash:
        return False
    try:
        parts = stored_hash.split("$")
        algo = parts[0]
        if algo == "scrypt" and len(parts) == 6:
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt = bytes.fromhex(parts[4])
            expected = bytes.fromhex(parts[5])
            actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
            return hmac.compare_digest(actual, expected)
        if algo == "pbkdf2_sha256" and len(parts) == 4:
            iterations = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected = bytes.fromhex(parts[3])
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, dklen=len(expected))
            return hmac.compare_digest(actual, expected)
    except Exception:
        return False
    return False


def _get_key_encryption_secret() -> bytes:
    """Derive a stable encryption secret independent of volatile AI provider keys."""
    ConfigRegistry.sync_environment()
    explicit = (
        ConfigRegistry.lookup_secret("WEB_AGENT_KEYS_ENCRYPTION_SECRET", "WEB_AGENT_SESSION_SECRET")
        or ConfigRegistry.lookup_secret("AUTH_SECRET", "SESSION_SECRET")
    )
    if explicit:
        return hashlib.sha256(f"keys-v1|{explicit}".encode("utf-8")).digest()

    supa_secret = ConfigRegistry.lookup_secret("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY") or ""
    oauth_secret = ConfigRegistry.lookup_secret("GOOGLE_OAUTH_CLIENT_SECRET") or ""
    if supa_secret or oauth_secret:
        return hashlib.sha256(f"keys-v1|{supa_secret}|{oauth_secret}".encode("utf-8")).digest()

    return hashlib.sha256(b"keys-v1|" + _get_signing_secret()).digest()


def _keystream_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < len(data):
        block = hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(b ^ k for b, k in zip(data, out[: len(data)]))


def encrypt_user_api_key(plain_key: str) -> str:
    """Encrypt a user's personal API key with authenticated CTR-HMAC (enc:v1:...)."""
    raw = (plain_key or "").strip().encode("utf-8")
    if not raw:
        raise ValueError("API key cannot be empty.")
    master = _get_key_encryption_secret()
    enc_key = hashlib.sha256(b"enc|" + master).digest()
    mac_key = hashlib.sha256(b"mac|" + master).digest()
    nonce = os.urandom(16)
    ct = _keystream_xor(enc_key, nonce, raw)
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    return f"enc:v1:{_b64url_encode(nonce)}:{_b64url_encode(ct)}:{_b64url_encode(tag)}"


def decrypt_user_api_key(stored_value: str) -> str:
    """Decrypt an enc:v1:... user API key (or return legacy plaintext if unprefixed)."""
    raw = (stored_value or "").strip()
    if not raw:
        return ""
    if not raw.startswith("enc:v1:"):
        return raw
    parts = raw.split(":")
    if len(parts) != 5:
        raise ValueError("Malformed encrypted API key payload.")
    nonce = _b64url_decode(parts[2])
    ct = _b64url_decode(parts[3])
    actual_tag = _b64url_decode(parts[4])
    master = _get_key_encryption_secret()
    enc_key = hashlib.sha256(b"enc|" + master).digest()
    mac_key = hashlib.sha256(b"mac|" + master).digest()
    expected_tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(expected_tag, actual_tag):
        raise ValueError("Encrypted API key integrity check failed.")
    return _keystream_xor(enc_key, nonce, ct).decode("utf-8")


def hash_user_api_key(user_id: str, provider: str, plain_key: str) -> str:
    return hashlib.sha256(f"{user_id}|{provider}|{plain_key}".encode("utf-8")).hexdigest()


def mask_api_key(plain_key: str) -> str:
    cleaned = (plain_key or "").strip()
    if len(cleaned) <= 8:
        return "••••" + cleaned[-2:] if len(cleaned) >= 4 else "••••••"
    return f"{cleaned[:4]}••••{cleaned[-4:]}"


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _parse_iso_utc(raw: Optional[str]) -> Optional[dt.datetime]:
    if not raw:
        return None
    try:
        cleaned = str(raw).strip().replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except Exception:
        return None


def public_user_dict(user_row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": user_row.get("id"),
        "name": user_row.get("name") or "",
        "email": user_row.get("email") or "",
        "avatar_url": user_row.get("avatar_url") or "",
        "auth_provider": user_row.get("auth_provider") or "password",
        "email_verified": bool(user_row.get("email_verified")),
    }


def create_session_cookie_value(user_row: Dict[str, Any]) -> str:
    now = int(time.time())
    return sign_token({
        "uid": user_row["id"],
        "email": user_row.get("email", ""),
        "name": user_row.get("name", ""),
        "avatar_url": user_row.get("avatar_url") or "",
        "auth_provider": user_row.get("auth_provider") or "password",
        "email_verified": bool(user_row.get("email_verified")),
        "iat": now,
        "exp": now + SESSION_MAX_AGE_S,
        "ver": 1,
    })


def resolve_user_from_request(request: Any) -> Optional[Dict[str, Any]]:
    cookies = getattr(request, "cookies", None) or {}
    raw_token = cookies.get(SESSION_COOKIE_NAME)
    payload = verify_token(raw_token)
    if not payload or not payload.get("uid"):
        return None
    uid = str(payload["uid"])
    db_user = UserDatabase.get_by_id(uid)
    if db_user:
        return public_user_dict(db_user)
    # In rare cross-instance local cache race before DB hydrate, validate minimal token claims safely:
    if payload.get("email"):
        return {
            "id": uid,
            "name": str(payload.get("name") or ""),
            "email": str(payload.get("email") or ""),
            "avatar_url": str(payload.get("avatar_url") or ""),
            "auth_provider": str(payload.get("auth_provider") or "password"),
            "email_verified": bool(payload.get("email_verified")),
        }
    return None


def is_https_request(request: Any) -> bool:
    proto = ""
    headers = getattr(request, "headers", None)
    if headers:
        proto = str(headers.get("x-forwarded-proto") or "").lower()
    if not proto:
        url = getattr(request, "url", None)
        proto = str(getattr(url, "scheme", "") or "").lower()
    return proto == "https"


def set_session_cookie(response: Any, request: Any, user_row: Dict[str, Any]) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_cookie_value(user_row),
        max_age=SESSION_MAX_AGE_S,
        path="/",
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )


def clear_session_cookie(response: Any, request: Any) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )


def signup_with_email_password(*, name: str, email: str, password: str, check_dns: bool = True) -> Tuple[Dict[str, Any], int]:
    clean_name = validate_name(name)
    clean_email = validate_and_normalize_email(email, check_dns=check_dns)
    clean_pw = validate_password_strength(password, email=clean_email, name=clean_name)

    existing = UserDatabase.get_by_email(clean_email)
    if existing:
        if existing.get("google_sub") and not existing.get("password_hash"):
            return {
                "status": "error",
                "code": "GOOGLE_ACCOUNT_EXISTS",
                "error": "This Gmail already uses Google Sign-In. Click 'Continue with Google' to access your account.",
            }, 409
        return {
            "status": "error",
            "code": "EMAIL_EXISTS",
            "error": "An account with this email already exists. Please sign in instead.",
        }, 409

    now_iso = _utc_now_iso()
    user_row = {
        "id": f"usr_{uuid.uuid4().hex}",
        "email": clean_email,
        "name": clean_name,
        "password_hash": hash_password(clean_pw),
        "google_sub": None,
        "auth_provider": "password",
        "email_verified": False,
        "avatar_url": None,
        "failed_login_count": 0,
        "locked_until": None,
        "created_at": now_iso,
        "last_login_at": now_iso,
    }
    created = UserDatabase.create_user(user_row)
    return {"status": "ok", "user": public_user_dict(created)}, 201


def login_with_email_password(*, email: str, password: str, check_dns: bool = True) -> Tuple[Dict[str, Any], int]:
    clean_email = validate_and_normalize_email(email, check_dns=check_dns)
    raw_pw = password or ""
    if not raw_pw:
        return {
            "status": "error",
            "code": "PASSWORD_REQUIRED",
            "error": "Please enter your password.",
        }, 400

    existing = UserDatabase.get_by_email(clean_email)
    if not existing:
        return {
            "status": "error",
            "code": "ACCOUNT_NOT_FOUND",
            "error": "No account found for this Gmail. Enter your name to create a new account.",
        }, 404

    if existing.get("google_sub") and not existing.get("password_hash"):
        return {
            "status": "error",
            "code": "GOOGLE_ACCOUNT_ONLY",
            "error": "This Gmail account uses Google Sign-In. Click 'Continue with Google' above to log in.",
        }, 409

    locked_dt = _parse_iso_utc(existing.get("locked_until"))
    now_utc = dt.datetime.now(dt.timezone.utc)
    if locked_dt and locked_dt > now_utc:
        remaining_s = max(1, int((locked_dt - now_utc).total_seconds()))
        mins = max(1, (remaining_s + 59) // 60)
        return {
            "status": "error",
            "code": "ACCOUNT_LOCKED",
            "error": f"Too many incorrect password attempts. Try again in {mins} minute(s) or use Continue with Google.",
        }, 429

    if not verify_password(raw_pw, existing.get("password_hash")):
        failures = int(existing.get("failed_login_count") or 0) + 1
        update_fields: Dict[str, Any] = {"failed_login_count": failures}
        if failures >= MAX_FAILED_LOGINS:
            lock_until = (now_utc + dt.timedelta(seconds=LOCKOUT_SECONDS)).isoformat()
            update_fields["locked_until"] = lock_until
        UserDatabase.update_user(existing["id"], update_fields)
        if failures >= MAX_FAILED_LOGINS:
            return {
                "status": "error",
                "code": "ACCOUNT_LOCKED",
                "error": "Too many failed attempts. Password login locked for 10 minutes — or click Continue with Google.",
            }, 429
        return {
            "status": "error",
            "code": "WRONG_PASSWORD",
            "error": "Incorrect password. Please try again.",
        }, 401

    updated = UserDatabase.update_user(
        existing["id"],
        {
            "failed_login_count": 0,
            "locked_until": None,
            "last_login_at": _utc_now_iso(),
        },
    ) or existing
    return {"status": "ok", "user": public_user_dict(updated)}, 200


# ---------------------------------------------------------------------------
# Real Google OAuth 2.0 (PKCE S256 + Real Account Chooser)
# ---------------------------------------------------------------------------
def get_google_oauth_config() -> Optional[Tuple[str, str]]:
    ConfigRegistry.sync_environment()
    client_id = ConfigRegistry.lookup_secret("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_CLIENT_ID")
    client_secret = ConfigRegistry.lookup_secret("GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        return None
    return client_id.strip(), client_secret.strip()


def is_google_oauth_configured() -> bool:
    return get_google_oauth_config() is not None


def get_request_origin(request: Any) -> str:
    explicit_base = (ConfigRegistry.lookup_secret("PUBLIC_BASE_URL", "APP_BASE_URL") or "").strip().rstrip("/")
    if explicit_base:
        return explicit_base

    headers = getattr(request, "headers", None) or {}
    proto = str(headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    host = str(headers.get("x-forwarded-host") or headers.get("host") or "").split(",")[0].strip()

    if not proto:
        url = getattr(request, "url", None)
        proto = str(getattr(url, "scheme", "http") or "http").lower()
    if not host:
        url = getattr(request, "url", None)
        host = str(getattr(url, "netloc", "127.0.0.1:5000") or "127.0.0.1:5000")
    return f"{proto}://{host}"


def build_google_oauth_start_params(request: Any, *, mode: str = "popup") -> Tuple[str, str]:
    """Return `(authorization_url, signed_state_cookie_value)` for real Google Account Picker."""
    cfg = get_google_oauth_config()
    if cfg is None:
        raise RuntimeError(
            "Google Sign-In is not configured yet on the server. Add GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET."
        )
    client_id, _ = cfg
    origin = get_request_origin(request)
    redirect_uri = f"{origin}/api/auth/google/callback"

    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = _b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())

    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "prompt": "select_account",
        "access_type": "online",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    })
    auth_url = f"{GOOGLE_AUTH_URL}?{query}"

    clean_mode = "redirect" if str(mode).lower() == "redirect" else "popup"
    state_cookie = sign_token({
        "state": state,
        "verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "mode": clean_mode,
        "exp": int(time.time()) + OAUTH_STATE_MAX_AGE_S,
    })
    return auth_url, state_cookie


def upsert_google_user(*, google_sub: str, email: str, name: str, avatar_url: str = "") -> Dict[str, Any]:
    """Create or log into a verified Google user account without overwriting password hashes."""
    clean_sub = (google_sub or "").strip()
    clean_email = (email or "").strip().lower()
    if not clean_sub or not clean_email:
        raise ValueError("Google response did not contain required sub and email.")

    clean_name = re.sub(r"\s+", " ", (name or "").strip())[:80] or clean_email.split("@", 1)[0]
    now_iso = _utc_now_iso()

    existing_by_sub = UserDatabase.get_by_google_sub(clean_sub)
    if existing_by_sub:
        updated = UserDatabase.update_user(
            existing_by_sub["id"],
            {
                "name": clean_name or existing_by_sub.get("name"),
                "avatar_url": avatar_url or existing_by_sub.get("avatar_url"),
                "email_verified": True,
                "failed_login_count": 0,
                "locked_until": None,
                "last_login_at": now_iso,
            },
        ) or existing_by_sub
        return public_user_dict(updated)

    existing_by_email = UserDatabase.get_by_email(clean_email)
    if existing_by_email:
        # Never preserve an unverified password hash when linking a verified Google account.
        has_verified_password = bool(existing_by_email.get("password_hash")) and bool(existing_by_email.get("email_verified"))
        provider = "both" if has_verified_password else "google"
        update_payload: Dict[str, Any] = {
            "google_sub": clean_sub,
            "auth_provider": provider,
            "email_verified": True,
            "avatar_url": avatar_url or existing_by_email.get("avatar_url"),
            "name": existing_by_email.get("name") or clean_name,
            "failed_login_count": 0,
            "locked_until": None,
            "last_login_at": now_iso,
        }
        if existing_by_email.get("password_hash") and not has_verified_password:
            update_payload["password_hash"] = None
        updated = UserDatabase.update_user(existing_by_email["id"], update_payload) or existing_by_email
        return public_user_dict(updated)

    new_row = {
        "id": f"usr_{uuid.uuid4().hex}",
        "email": clean_email,
        "name": clean_name,
        "password_hash": None,
        "google_sub": clean_sub,
        "auth_provider": "google",
        "email_verified": True,
        "avatar_url": avatar_url or None,
        "failed_login_count": 0,
        "locked_until": None,
        "created_at": now_iso,
        "last_login_at": now_iso,
    }
    created = UserDatabase.create_user(new_row)
    return public_user_dict(created)


async def complete_google_oauth_callback(request: Any) -> Tuple[Dict[str, Any], str]:
    """
    Validate Google callback parameters against signed PKCE state cookie,
    exchange authorization code server-side, verify Google identity, and upsert user.
    Returns `(user_dict, mode)`.
    """
    cfg = get_google_oauth_config()
    if cfg is None:
        raise ValueError("Google Sign-In is not configured on the server.")
    client_id, client_secret = cfg

    query = getattr(request, "query_params", None) or {}
    if query.get("error"):
        err_code = str(query.get("error"))
        if err_code == "access_denied":
            raise ValueError("Google Sign-In was cancelled.")
        raise ValueError(f"Google Sign-In failed: {err_code}")

    code = str(query.get("code") or "").strip()
    state_param = str(query.get("state") or "").strip()
    if not code or not state_param:
        raise ValueError("Missing authorization code or state from Google callback.")

    cookies = getattr(request, "cookies", None) or {}
    state_data = verify_token(cookies.get(OAUTH_STATE_COOKIE_NAME))
    if not state_data or not hmac.compare_digest(str(state_data.get("state") or ""), state_param):
        raise ValueError("Invalid or expired Google login session state. Please try again.")

    verifier = str(state_data.get("verifier") or "")
    redirect_uri = str(state_data.get("redirect_uri") or f"{get_request_origin(request)}/api/auth/google/callback")
    mode = str(state_data.get("mode") or "popup")

    async with httpx.AsyncClient(timeout=12.0) as client:
        token_resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": verifier,
            },
        )
        try:
            token_json = token_resp.json()
        except Exception as exc:
            raise ValueError(f"Google token exchange failed (HTTP {token_resp.status_code}).") from exc
        if not isinstance(token_json, dict):
            raise ValueError(f"Google token exchange returned invalid response (HTTP {token_resp.status_code}).")
        if token_resp.status_code >= 400 or token_json.get("error"):
            desc = token_json.get("error_description") or token_json.get("error") or f"HTTP {token_resp.status_code}"
            raise ValueError(f"Google token exchange failed: {desc}")

        id_token = token_json.get("id_token")
        access_token = token_json.get("access_token")
        profile: Dict[str, Any] = {}

        if id_token:
            info_resp = await client.get(GOOGLE_TOKENINFO_URL, params={"id_token": id_token})
            try:
                info_json = info_resp.json()
            except Exception:
                info_json = {}
            if info_resp.status_code == 200 and isinstance(info_json, dict) and info_json.get("aud") == client_id:
                profile = info_json

        if (not profile or not profile.get("email")) and access_token:
            ui_resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if ui_resp.status_code == 200:
                try:
                    ui_json = ui_resp.json()
                    if isinstance(ui_json, dict):
                        profile = ui_json
                except Exception:
                    pass

    email_verified = profile.get("email_verified") in (True, "true", "True", "1", 1)
    if not profile.get("sub") or not profile.get("email") or not email_verified:
        raise ValueError("Google account email is not verified.")

    user = upsert_google_user(
        google_sub=str(profile["sub"]),
        email=str(profile["email"]),
        name=str(profile.get("name") or ""),
        avatar_url=str(profile.get("picture") or ""),
    )
    return user, mode
