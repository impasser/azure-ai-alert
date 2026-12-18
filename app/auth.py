import base64
import hashlib
import hmac
import json
import time
from typing import Optional

from fastapi import Cookie, HTTPException, status

from app import config

COOKIE_NAME = "azure_ai_alert_session"


def verify_credentials(username: str, password: str) -> bool:
    user_ok = hmac.compare_digest(username.encode("utf-8"), config.ADMIN_USERNAME.encode("utf-8"))
    pass_ok = hmac.compare_digest(password.encode("utf-8"), config.ADMIN_PASSWORD.encode("utf-8"))
    return user_ok and pass_ok


def create_session_token(username: str) -> str:
    payload = {
        "u": username,
        "exp": int(time.time()) + config.SESSION_MAX_AGE_SECONDS,
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
    sig = hmac.new(config.SECRET_KEY.encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def verify_session_token(token: Optional[str]) -> Optional[str]:
    if not token or "." not in token:
        return None
    try:
        raw, sig = token.rsplit(".", 1)
        expected_sig = hmac.new(config.SECRET_KEY.encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        username = payload.get("u")
        if not username or not hmac.compare_digest(username.encode("utf-8"), config.ADMIN_USERNAME.encode("utf-8")):
            return None
        return username
    except Exception:
        return None


def require_admin(session_cookie: Optional[str] = Cookie(default=None, alias=COOKIE_NAME)) -> str:
    username = verify_session_token(session_cookie)
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="尚未登入或登入已過期，請重新登入",
        )
    return username
