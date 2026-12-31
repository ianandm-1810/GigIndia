from __future__ import annotations

import hashlib
import os
import re
import secrets
import time
import unicodedata
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse, urlunparse

import jwt
from bson import ObjectId
from bson.errors import InvalidId
from fastapi import Request
from fastapi.responses import JSONResponse

JWT_SECRET = os.getenv("JWT_SECRET", "")
USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,22}[a-z0-9]$")
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
SOCIAL_HOSTS = {
    "github": {"github.com", "www.github.com"},
    "linkedin": {"linkedin.com", "www.linkedin.com"},
    "instagram": {"instagram.com", "www.instagram.com"},
    "discord": {"discord.com", "www.discord.com", "discord.gg", "discordapp.com", "www.discordapp.com"},
}
BLOCKED_TERMS = [
    "ass", "asshole", "bastard", "behenchod", "bhenchod", "betichod", "bhosda",
    "bhosdi", "bhosdike", "bsdk", "chodu", "chod", "chut", "chutiya", "chutiye",
    "cock", "cunt", "dick", "dickhead", "fag", "faggot", "fuck", "fucker",
    "fucking", "gaand", "gaandu", "gandu", "harami", "laude", "lawde", "lodu",
    "lund", "madarchod", "maderchod", "motherfucker", "nigger", "nigga", "pussy",
    "randi", "retard", "shit", "shitty", "slut", "whore",
]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def oid(value: Any) -> ObjectId | None:
    if isinstance(value, ObjectId):
        return value
    if not isinstance(value, str) or not ObjectId.is_valid(value):
        return None
    try:
        return ObjectId(value)
    except InvalidId:
        return None


def is_oid(value: Any) -> bool:
    return oid(value) is not None


def clean(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if isinstance(value, dict):
        return {str(key): clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    return value


def response(data: Any, status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(content=clean(data), status_code=status, headers=headers)


def error(message: str, status: int, **extra: Any) -> JSONResponse:
    return response({"message": message, **extra}, status)


async def body_json(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def token_for(user_id: ObjectId | str) -> str:
    if not JWT_SECRET:
        raise RuntimeError("JWT_SECRET is not configured")
    now = int(time.time())
    return jwt.encode(
        {"id": str(user_id), "iat": now, "exp": now + 30 * 24 * 60 * 60},
        JWT_SECRET,
        algorithm="HS256",
    )


def decode_token(token: str) -> dict[str, Any]:
    if not JWT_SECRET:
        raise jwt.InvalidTokenError("JWT_SECRET is not configured")
    value = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    if not isinstance(value, dict) or not value.get("id"):
        raise jwt.InvalidTokenError("Invalid token payload")
    return value


def hash_reset_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_reset_token() -> str:
    return secrets.token_hex(32)


def normalize_username(value: Any) -> str:
    return str(value or "").strip().removeprefix("@").lower()


def username_base(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).lower()
    text = re.sub(r"[\u0300-\u036f]", "", text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:24].rstrip("-")
    return text if len(text) >= 3 else "student"


async def create_available_username(users, preferred: Any, excluded_id: ObjectId | None = None) -> str:
    requested = normalize_username(preferred)
    base = requested if USERNAME_PATTERN.fullmatch(requested) else username_base(preferred)
    query: dict[str, Any] = {}
    if excluded_id:
        query["_id"] = {"$ne": excluded_id}
    for suffix in range(1, 100000):
        suffix_text = "" if suffix == 1 else f"-{suffix}"
        candidate = f"{base[:24 - len(suffix_text)]}{suffix_text}"
        if USERNAME_PATTERN.fullmatch(candidate):
            query["username"] = candidate
            if await users.count_documents(query, limit=1) == 0:
                return candidate
    raise RuntimeError("Could not find an available username")


def normalize_http_url(value: Any) -> str | None:
    trimmed = str(value or "").strip()
    if not trimmed:
        return ""
    candidate = trimmed if re.match(r"^https?://", trimmed, re.I) else f"https://{trimmed}"
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return urlunparse(parsed)


def normalize_social_links(value: Any) -> tuple[dict[str, str] | None, str | None]:
    if not isinstance(value, dict):
        return None, "Social links must be provided as an object"
    links: dict[str, str] = {}
    for key, hosts in SOCIAL_HOSTS.items():
        link = normalize_http_url(value.get(key, ""))
        if link is None:
            return None, f"Enter a valid {key} URL"
        if link:
            host = (urlparse(link).hostname or "").lower()
            if host not in hosts:
                return None, f"The {key} link must use an official {key} domain"
        links[key] = link
    return links, None


def pagination(query: dict[str, Any], default_limit: int = 25, maximum: int = 100) -> tuple[int, int, int]:
    try:
        page = max(1, int(query.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        limit = min(maximum, max(1, int(query.get("limit", default_limit))))
    except (TypeError, ValueError):
        limit = default_limit
    return page, limit, (page - 1) * limit


def get_chat_access(gig: dict[str, Any], at: datetime | None = None) -> dict[str, Any]:
    retention_days = 15
    closed_statuses = {"pending-admin-approval", "payout-processing", "completed", "cancelled"}
    if gig.get("status") not in closed_statuses:
        return {"available": True, "expiresAt": None, "retentionDays": retention_days}
    closed_at = gig.get("clientClosedAt") or gig.get("closedAt") or gig.get("completedAt") or gig.get("updatedAt")
    if not isinstance(closed_at, datetime):
        return {"available": False, "expiresAt": None, "retentionDays": retention_days}
    if closed_at.tzinfo is None:
        closed_at = closed_at.replace(tzinfo=timezone.utc)
    expires_at = closed_at + timedelta(days=retention_days)
    return {
        "available": expires_at > (at or now_utc()),
        "expiresAt": clean(expires_at),
        "retentionDays": retention_days,
    }


def contains_blocked_chat_language(message: Any) -> bool:
    if not isinstance(message, str) or not message.strip():
        return False
    normalized = re.sub(r"[\u0300-\u036f]", "", message.casefold())
    normalized = normalized.translate(str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a"}))
    for term in BLOCKED_TERMS:
        separated = r"[^a-z0-9]*?".join(map(re.escape, term))
        if re.search(rf"(?:^|[^a-z0-9]){separated}(?:$|[^a-z0-9])", normalized, re.I):
            return True
    return False


def contains_personal_contact_details(message: Any) -> bool:
    text = str(message or "")
    return bool(
        re.search(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text, re.I)
        or re.search(r"(?=(?:\D*\d){10,})\+?\d[\d\s().-]{8,}\d", text)
    )


def trusted_cloudinary_media(url: Any, media_type: str) -> bool:
    cloud_name = os.getenv("CLOUDINARY_CLOUD_NAME", "")
    if not cloud_name or not isinstance(url, str) or media_type not in {"image", "video"}:
        return False
    return url.startswith(f"https://res.cloudinary.com/{cloud_name}/{media_type}/upload/")


async def populated(collection, value: Any, fields: list[str] | None = None) -> dict[str, Any] | None:
    ref_id = oid(value)
    if not ref_id:
        return None
    projection = {field: 1 for field in fields} if fields else None
    return await collection.find_one({"_id": ref_id}, projection)


class MemoryRateLimiter:
    def __init__(self) -> None:
        self.events: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def allow(self, key: str, identity: str, maximum: int, window_seconds: int) -> bool:
        now = time.monotonic()
        queue = self.events[(key, identity)]
        while queue and queue[0] <= now - window_seconds:
            queue.popleft()
        if len(queue) >= maximum:
            return False
        queue.append(now)
        return True
