from __future__ import annotations

import jwt
from bson import ObjectId
from fastapi import Depends, HTTPException, Request

from common import decode_token
from storage import get_database


async def _resolve_user(request: Request, db, required: bool):
    authorization = request.headers.get("authorization", "")
    parts = authorization.split()
    token = parts[1] if len(parts) == 2 and parts[0].lower() == "bearer" else ""
    if not token:
        if required:
            raise HTTPException(status_code=401, detail="Not authorized, no token")
        return None
    try:
        decoded = decode_token(token)
        user_id = ObjectId(decoded["id"])
    except (jwt.InvalidTokenError, ValueError, TypeError):
        if required:
            raise HTTPException(status_code=401, detail="Not authorized, token failed")
        return None
    user = await db.users.find_one(
        {"_id": user_id},
        {"password": 0, "resetPasswordToken": 0, "resetPasswordExpire": 0},
    )
    if not user or user.get("isRemoved"):
        if required:
            raise HTTPException(status_code=401, detail="Account not found")
        return None
    if user.get("isSuspended"):
        if required:
            raise HTTPException(status_code=403, detail="This account is suspended")
        return None
    return user


async def current_user(request: Request, db=Depends(get_database)):
    return await _resolve_user(request, db, True)


async def optional_user(request: Request, db=Depends(get_database)):
    return await _resolve_user(request, db, False)


async def admin_user(user=Depends(current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access only")
    return user
