from __future__ import annotations

import asyncio
import io
import os

import cloudinary
import cloudinary.uploader
from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile

from auth import current_user
from common import contains_blocked_chat_language, contains_personal_contact_details, get_chat_access, is_oid, now_utc, oid, response, error
from storage import get_database

router = APIRouter()
cloudinary.config(cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"), api_key=os.getenv("CLOUDINARY_API_KEY"), api_secret=os.getenv("CLOUDINARY_API_SECRET"), secure=True)
CHAT_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "video/mp4", "video/quicktime", "video/webm"}
GIG_TYPES = {"image/jpeg", "image/png", "image/webp"}


async def _upload(file: UploadFile, folder: str, resource_type: str, transformation=None):
    data = await file.read()
    kwargs = {"folder": folder, "resource_type": resource_type}
    if transformation: kwargs["transformation"] = transformation
    return await asyncio.to_thread(cloudinary.uploader.upload, io.BytesIO(data), **kwargs)


def _public_id(url: str):
    try:
        parts = url.split("/upload/", 1)[1].split("/")
        parts = parts[1:] if parts and parts[0].startswith("v") and parts[0][1:].isdigit() else parts
        return "/".join(parts).rsplit(".", 1)[0]
    except Exception: return ""


@router.post("/upload/profile-photo")
async def upload_profile_photo(photo: UploadFile | None = File(None), user=Depends(current_user), db=Depends(get_database)):
    if not photo: return error("No file uploaded", 400)
    if photo.content_type not in {"image/jpeg", "image/png"}: return error("Choose a JPG or PNG profile photo", 400)
    try: result = await _upload(photo, "gigindia/profiles", "image", [{"width": 400, "height": 400, "crop": "fill"}])
    except Exception: return error("Could not upload that image right now. Please try again.", 502)
    url = result.get("secure_url", ""); await db.users.update_one({"_id": user["_id"]}, {"$set": {"profilePhoto": url, "updatedAt": now_utc()}})
    updated = await db.users.find_one({"_id": user["_id"]}, {"password": 0, "resetPasswordToken": 0, "resetPasswordExpire": 0})
    return response({"message": "Profile photo uploaded", "profilePhoto": url, "user": updated})


@router.post("/upload/portfolio")
async def upload_portfolio(file: UploadFile | None = File(None), user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Only students can upload portfolio files", 403)
    if not file: return error("No file uploaded", 400)
    if file.content_type not in {"image/jpeg", "image/png", "application/pdf"}: return error("Choose a JPG, PNG, or PDF file", 400)
    try: result = await _upload(file, "gigindia/portfolio", "auto")
    except Exception: return error("Could not upload that file right now. Please try again.", 502)
    url = result.get("secure_url", ""); await db.users.update_one({"_id": user["_id"]}, {"$push": {"portfolio": url}, "$set": {"updatedAt": now_utc()}})
    updated = await db.users.find_one({"_id": user["_id"]}, {"password": 0, "resetPasswordToken": 0, "resetPasswordExpire": 0})
    return response({"message": "Portfolio file uploaded", "fileUrl": url, "user": updated})


@router.delete("/upload/portfolio")
async def delete_portfolio(request: Request, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Only students can remove portfolio files", 403)
    try: body = await request.json()
    except Exception: body = {}
    url = body.get("fileUrl") if isinstance(body, dict) else ""
    if not isinstance(url, str) or not url.startswith(f"https://res.cloudinary.com/{os.getenv('CLOUDINARY_CLOUD_NAME')}/"): return error("Portfolio file URL is invalid", 400)
    public_id = _public_id(url)
    if public_id: await asyncio.to_thread(cloudinary.uploader.destroy, public_id, resource_type="raw" if ".pdf" in url.lower() else "image")
    await db.users.update_one({"_id": user["_id"]}, {"$pull": {"portfolio": url}, "$set": {"updatedAt": now_utc()}})
    return response({"message": "File deleted"})


@router.post("/upload/chat-media")
async def upload_chat_media(file: UploadFile | None = File(None), gigId: str = Form(""), conversationId: str = Form(""), message: str = Form(""), user=Depends(current_user), db=Depends(get_database)):
    if not file: return error("Choose an image or video to share", 400)
    if bool(gigId) == bool(conversationId): return error("Provide one active chat room", 400)
    if file.content_type not in CHAT_TYPES: return error("Choose a supported image or video file", 400)
    data = await file.read(25 * 1024 * 1024 + 1)
    if len(data) > 25 * 1024 * 1024: return error("Chat media must be 25 MB or smaller", 413)
    await file.seek(0)
    if contains_blocked_chat_language(message): return error("Please remove abusive or inappropriate language before sending this message.", 400)
    if contains_personal_contact_details(message): return error("For your privacy, phone numbers and email addresses cannot be shared in chat.", 400)
    if conversationId:
        if not is_oid(conversationId): return error("Invalid student chat", 400)
        conv = await db.studentconversations.find_one({"_id": oid(conversationId), "members": user["_id"], "status": "accepted"})
        if not conv or user.get("role") != "student": return error("Only accepted student chat members can upload media", 403)
    else:
        if not is_oid(gigId): return error("Valid gigId is required", 400)
        gig = await db.gigs.find_one({"_id": oid(gigId)})
        if not gig: return error("Gig not found", 404)
        if not gig.get("assignedTo") or user["_id"] not in [gig.get("client"), gig.get("assignedTo")]: return error("Only the client and selected student can upload chat media", 403)
        access = get_chat_access(gig)
        if not access["available"]: return response({"message": "This project chat has expired", "chatAccessUntil": access["expiresAt"]}, 410)
    kind = "video" if file.content_type.startswith("video/") else "image"
    try: result = await _upload(file, "gigindia/chat", kind)
    except Exception: return error("Could not upload that media right now. Please try again.", 502)
    return response({"fileUrl": result.get("secure_url", ""), "mediaType": kind, "fileName": file.filename or ""}, 201)


@router.post("/upload/gig-image")
async def upload_gig_image(image: UploadFile | None = File(None), user=Depends(current_user)):
    if user.get("role") != "client": return error("Only clients can upload gig images", 403)
    if not image: return error("Choose an image to upload", 400)
    if image.content_type not in GIG_TYPES: return error("Choose a JPG, PNG, or WebP image", 400)
    data = await image.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024: return error("Gig images must be 8 MB or smaller", 413)
    await image.seek(0)
    try: result = await _upload(image, "gigindia/gigs", "image")
    except Exception: return error("Could not upload that image right now. Please try again.", 502)
    return response({"imageUrl": result.get("secure_url", "")}, 201)

