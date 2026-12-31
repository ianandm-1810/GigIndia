from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta
from urllib.parse import urljoin

import bcrypt
from bson import ObjectId
from fastapi import APIRouter, Depends, Request

from auth import current_user, optional_user
from common import (
    USERNAME_PATTERN, body_json, clean, create_available_username, error,
    get_chat_access, hash_reset_token, is_oid, new_reset_token, normalize_http_url,
    normalize_social_links, normalize_username, now_utc, oid, response,
    trusted_cloudinary_media, token_for,
)
from providers import password_reset_template, proposal_accepted_template, send_email, send_whatsapp, whatsapp_text
from storage import get_database

router = APIRouter()
SAFE_USER = {"name": 1, "username": 1, "profilePhoto": 1}


def _email(value):
    return str(value or "").strip().lower()


async def _populate_user(db, value, fields):
    user_id = oid(value)
    if not user_id:
        return None
    result = await db.users.find_one({"_id": user_id}, {field: 1 for field in fields})
    return result


@router.post("/auth/register")
async def register(request: Request, db=Depends(get_database)):
    data = await body_json(request)
    name, email, password = str(data.get("name") or "").strip(), _email(data.get("email")), data.get("password")
    errors = []
    if len(name) < 2: errors.append({"type": "field", "msg": "Name must be at least 2 characters", "path": "name", "location": "body"})
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email): errors.append({"type": "field", "msg": "Valid email is required", "path": "email", "location": "body"})
    if not isinstance(password, str) or len(password) < 8 or not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password) or not re.search(r"[0-9]", password) or not re.search(r"[!@#$%^&*]", password):
        errors.append({"type": "field", "msg": "Password must be at least 8 characters and contain uppercase, lowercase, number, and special character", "path": "password", "location": "body"})
    if errors: return response({"errors": errors}, 400)
    if await db.users.find_one({"email": email}, {"_id": 1}): return error("User already exists", 400)
    username = normalize_username(data.get("username")) if data.get("username") else await create_available_username(db.users, name)
    if not USERNAME_PATTERN.fullmatch(username): return error("Username must be 3–24 characters using letters, numbers, _ or -, and start and end with a letter or number", 400)
    if await db.users.find_one({"username": username}, {"_id": 1}): return error("That username is already taken. Choose another one.", 409)
    user_id = ObjectId()
    now = now_utc()
    document = {"_id": user_id, "name": name, "username": username, "email": email,
        "password": bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=10)).decode(),
        "role": data.get("role") if data.get("role") in {"student", "client"} else "student",
        "college": str(data.get("college") or "").strip(), "whatsappNumber": str(data.get("whatsappNumber") or "").strip(),
        "companyName": "", "skills": [], "bio": "", "socialLinks": {"github": "", "linkedin": "", "instagram": "", "discord": ""},
        "portfolioLink": "", "profilePhoto": "", "portfolio": [], "rating": 0, "totalReviews": 0,
        "totalEarnings": 0, "isVerified": False, "isSuspended": False, "isRemoved": False,
        "razorpayAccountId": "", "createdAt": now, "updatedAt": now}
    await db.users.insert_one(document)
    return response({"_id": user_id, "name": name, "username": username, "email": email, "role": document["role"], "token": token_for(user_id)}, 201)


@router.post("/auth/login")
async def login(request: Request, db=Depends(get_database)):
    data = await body_json(request)
    email, password = _email(data.get("email")), data.get("password")
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email): return response({"errors": [{"msg": "Valid email is required", "path": "email", "location": "body"}]}, 400)
    if not isinstance(password, str) or not password: return response({"errors": [{"msg": "Password is required", "path": "password", "location": "body"}]}, 400)
    user = await db.users.find_one({"email": email})
    if not user: return error("Invalid email or password", 401)
    if user.get("isRemoved"): return error("This account has been removed from GIG INDIA", 403)
    if user.get("isSuspended"): return error("This account is suspended. Contact GIG INDIA support.", 403)
    try: matches = bcrypt.checkpw(password.encode(), user["password"].encode())
    except (ValueError, KeyError): matches = False
    if not matches: return error("Invalid email or password", 401)
    username = user.get("username") or await create_available_username(db.users, user.get("name"), user["_id"])
    if not user.get("username"): await db.users.update_one({"_id": user["_id"]}, {"$set": {"username": username, "updatedAt": now_utc()}})
    return response({"_id": user["_id"], "name": user.get("name"), "username": username, "email": email, "role": user.get("role", "student"), "token": token_for(user["_id"])})


@router.get("/auth/me")
async def me(user=Depends(current_user), db=Depends(get_database)):
    result = await db.users.find_one({"_id": user["_id"]}, {"password": 0, "resetPasswordToken": 0, "resetPasswordExpire": 0})
    if result and not result.get("username"):
        result["username"] = await create_available_username(db.users, result.get("name"), result["_id"])
        await db.users.update_one({"_id": result["_id"]}, {"$set": {"username": result["username"]}})
    return response(result)


@router.get("/auth/username-availability")
async def username_availability(username: str = "", user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Only students can edit student usernames", 403)
    value = normalize_username(username)
    if not USERNAME_PATTERN.fullmatch(value): return response({"available": False, "message": "Use 3–24 letters, numbers, _ or -; begin and end with a letter or number."})
    existing = await db.users.find_one({"username": value, "_id": {"$ne": user["_id"]}}, {"_id": 1})
    return response({"available": existing is None, "username": value})


@router.put("/auth/profile")
async def update_profile(request: Request, user=Depends(current_user), db=Depends(get_database)):
    body = await body_json(request); updates = {}
    if "username" in body:
        if user.get("role") != "student": return error("Only students can edit their username", 403)
        value = normalize_username(body["username"])
        if not USERNAME_PATTERN.fullmatch(value): return error("Username must be 3–24 characters using letters, numbers, _ or -, and start and end with a letter or number", 400)
        if await db.users.find_one({"username": value, "_id": {"$ne": user["_id"]}}, {"_id": 1}): return error("That username is already taken. Choose another one.", 409)
        updates["username"] = value
    if "bio" in body:
        if not isinstance(body["bio"], str) or len(body["bio"].strip()) > 500: return error("About text must be 500 characters or fewer", 400)
        updates["bio"] = body["bio"].strip()
    if "portfolioLink" in body:
        if not isinstance(body["portfolioLink"], str) or len(body["portfolioLink"]) > 2048: return error("Portfolio link must be 2048 characters or fewer", 400)
        url = normalize_http_url(body["portfolioLink"])
        if url is None: return error("Enter a valid http or https portfolio link", 400)
        updates["portfolioLink"] = url
    if "socialLinks" in body:
        links, problem = normalize_social_links(body["socialLinks"])
        if problem: return error(problem, 400)
        updates["socialLinks"] = links
    if "skills" in body:
        skills = body["skills"]
        if user.get("role") != "student": return error("Only students can edit skills", 403)
        if not isinstance(skills, list) or len(skills) > 20 or any(not isinstance(x, str) or len(x.strip()) > 40 for x in skills): return error("Add up to 20 skills, each 40 characters or fewer", 400)
        updates["skills"] = list(dict.fromkeys(x.strip() for x in skills if x.strip()))
    if "companyName" in body:
        if user.get("role") != "client": return error("Only clients can edit their company or organization name", 403)
        if not isinstance(body["companyName"], str) or len(body["companyName"].strip()) > 160: return error("Company / organization name must be 160 characters or fewer", 400)
        updates["companyName"] = body["companyName"].strip()
    updates["updatedAt"] = now_utc()
    try:
        result = await db.users.find_one_and_update({"_id": user["_id"]}, {"$set": updates}, return_document=True)
    except Exception as exc:
        if getattr(exc, "code", None) == 11000: return error("That username is already taken. Choose another one.", 409)
        raise
    result.pop("password", None); result.pop("resetPasswordToken", None); result.pop("resetPasswordExpire", None)
    return response(result)


@router.post("/auth/forgot-password")
async def forgot_password(request: Request, db=Depends(get_database)):
    body = await body_json(request); email = _email(body.get("email"))
    user = await db.users.find_one({"email": email})
    if not user: return error("No user with that email", 404)
    raw = new_reset_token(); expires = now_utc() + timedelta(minutes=10)
    await db.users.update_one({"_id": user["_id"]}, {"$set": {"resetPasswordToken": hash_reset_token(raw), "resetPasswordExpire": expires, "updatedAt": now_utc()}})
    client_url = str(os.getenv("CLIENT_URL", "http://localhost:5173")).rstrip("/")
    try:
        await send_email(email, "GIG INDIA Password Reset", password_reset_template(f"{client_url}/reset-password/{raw}"))
    except Exception as exc:
        await db.users.update_one({"_id": user["_id"], "resetPasswordToken": hash_reset_token(raw)}, {"$unset": {"resetPasswordToken": "", "resetPasswordExpire": ""}})
        return error(str(exc), 503)
    return response({"message": "Password reset email sent"})


@router.put("/auth/reset-password/{token}")
async def reset_password(token: str, request: Request, db=Depends(get_database)):
    body = await body_json(request); password = body.get("password")
    if not isinstance(password, str) or len(password) < 8 or not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password) or not re.search(r"[0-9]", password) or not re.search(r"[!@#$%^&*]", password): return error("Password must be at least 8 characters and contain uppercase, lowercase, number, and special character", 400)
    result = await db.users.update_one({"resetPasswordToken": hash_reset_token(token), "resetPasswordExpire": {"$gt": now_utc()}}, {"$set": {"password": bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=10)).decode(), "updatedAt": now_utc()}, "$unset": {"resetPasswordToken": "", "resetPasswordExpire": ""}})
    if not result.modified_count: return error("Invalid or expired token", 400)
    return response({"message": "Password reset successful"})


@router.delete("/auth/delete-account")
async def delete_account(request: Request, user=Depends(current_user), db=Depends(get_database)):
    body = await body_json(request); stored = await db.users.find_one({"_id": user["_id"]}, {"password": 1})
    try: matches = stored and bcrypt.checkpw(str(body.get("password") or "").encode(), stored["password"].encode())
    except ValueError: matches = False
    if not matches: return error("Incorrect password", 401)
    await db.users.delete_one({"_id": user["_id"]})
    return response({"message": "Account deleted successfully"})


@router.get("/gigs")
async def list_gigs(request: Request, db=Depends(get_database)):
    q = request.query_params
    filter: dict = {"isRemoved": {"$ne": True}}
    if q.get("includeClosed") != "true": filter["status"] = "open"
    if q.get("category"): filter["category"] = q["category"]
    budget = {}
    try:
        if q.get("minBudget"): budget["$gte"] = float(q["minBudget"])
        if q.get("maxBudget"): budget["$lte"] = float(q["maxBudget"])
    except ValueError: return error("Budget filter must be a number", 400)
    if budget: filter["budget"] = budget
    docs = await db.gigs.find(filter).sort([("status", 1), ("createdAt", -1)]).to_list(length=1000)
    for gig in docs:
        gig["client"] = await _populate_user(db, gig.get("client"), ["name", "companyName", "college"])
    return response(docs)


@router.get("/gigs/mine")
async def client_gigs(user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "client": return error("Only clients can view their own gigs", 403)
    docs = await db.gigs.find({"client": user["_id"]}).sort("createdAt", -1).to_list(length=1000)
    output = []
    for gig in docs:
        if gig.get("assignedTo"): gig["assignedTo"] = await _populate_user(db, gig["assignedTo"], ["name", "username", "college", "rating"])
        proposals = await db.proposals.find({"gig": gig["_id"]}).sort("createdAt", -1).to_list(length=1000)
        summary = {"total": len(proposals), "pending": 0, "accepted": 0, "rejected": 0, "withdrawn": 0, "latest": []}
        for item in proposals:
            if item.get("status") in summary: summary[item["status"]] += 1
            if len(summary["latest"]) < 3:
                item["student"] = await _populate_user(db, item.get("student"), ["name", "username", "college", "rating"])
                summary["latest"].append({key: item.get(key) for key in ("_id", "student", "proposedAmount", "deliveryDays", "status", "createdAt")})
        gig["chatAccess"] = get_chat_access(gig); gig["proposalSummary"] = summary
        output.append(gig)
    return response(output)


@router.get("/gigs/student/mine")
async def student_gigs(user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Only students can view their application history", 403)
    proposals = await db.proposals.find({"student": user["_id"]}).sort("createdAt", -1).to_list(length=2000)
    assigned = await db.gigs.find({"assignedTo": user["_id"]}, {"_id": 1}).to_list(length=1000)
    ids = list(dict.fromkeys([p["gig"] for p in proposals] + [g["_id"] for g in assigned]))
    projection = {key: 1 for key in ("title", "description", "category", "budget", "agreedAmount", "deadline", "client", "assignedTo", "status", "paymentStatus", "isRemoved", "createdAt", "updatedAt", "submittedAt", "completedAt", "closedAt", "submissionLink")}
    gigs = {g["_id"]: g for g in await db.gigs.find({"_id": {"$in": ids}}, projection).sort([("updatedAt", -1), ("createdAt", -1)]).to_list(length=2000)}
    out = []
    for p in proposals:
        gig = gigs.get(p["gig"])
        if not gig: continue
        gig["chatAccess"] = get_chat_access(gig)
        gig["client"] = await _populate_user(db, gig.get("client"), ["name", "college"])
        gig["assignedTo"] = await _populate_user(db, gig.get("assignedTo"), ["name", "college"])
        out.append({"_id": p["_id"], "gig": gig, "proposal": {k: p.get(k) for k in ("_id", "status", "proposedAmount", "deliveryDays", "createdAt", "unappliedAt")}})
    proposal_gig_ids = {p["gig"] for p in proposals}
    for item in assigned:
        gig = gigs.get(item["_id"])
        if gig and item["_id"] not in proposal_gig_ids:
            gig["chatAccess"] = get_chat_access(gig); gig["client"] = await _populate_user(db, gig.get("client"), ["name", "college"]); gig["assignedTo"] = await _populate_user(db, gig.get("assignedTo"), ["name", "college"])
            out.append({"_id": item["_id"], "gig": gig, "proposal": None})
    return response(out)


@router.post("/gigs")
async def create_gig(request: Request, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "client": return error("Only clients can post gigs", 403)
    body = await body_json(request); attachments = body.get("attachments", [])
    if not isinstance(attachments, list) or len(attachments) > 5 or any(not trusted_cloudinary_media(x, "image") for x in attachments): return error("Add up to five gig images uploaded through GIG INDIA", 400)
    if body.get("category") not in {"design", "video", "coding", "writing", "social-media", "data-entry", "other"}: return error("Invalid gig category", 400)
    try: budget = float(body.get("budget")); deadline = datetime.fromisoformat(str(body.get("deadline")).replace("Z", "+00:00"))
    except Exception: return error("Budget and deadline are required", 400)
    if len(str(body.get("title") or "").strip()) < 1 or len(str(body.get("description") or "")) > 2000 or budget < 100: return error("Enter a title, description up to 2000 characters, and a budget of at least 100", 400)
    now = now_utc(); gig = {"_id": ObjectId(), "title": str(body["title"]).strip(), "description": body["description"], "category": body["category"], "budget": budget, "agreedAmount": None, "deadline": deadline, "client": user["_id"], "assignedTo": None, "status": "open", "attachments": attachments, "isRemoved": False, "removedAt": None, "removedBy": None, "submissionNote": "", "submissionLink": "", "submissionAttachments": [], "submittedAt": None, "completedAt": None, "closedAt": None, "clientClosedAt": None, "disputedAt": None, "disputeReason": "", "disputeResolution": "", "disputeResolutionNote": "", "paymentStatus": "pending", "razorpayOrderId": "", "createdAt": now, "updatedAt": now}
    await db.gigs.insert_one(gig)
    return response(gig, 201)


@router.get("/gigs/{gig_id}/submission")
async def gig_submission(gig_id: str, user=Depends(current_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)}, {"client": 1, "assignedTo": 1, "status": 1, "submissionNote": 1, "submissionLink": 1, "submissionAttachments": 1, "submittedAt": 1, "disputeReason": 1, "disputeResolution": 1, "disputeResolutionNote": 1})
    if not gig: return error("Gig not found", 404)
    if user.get("role") != "admin" and user["_id"] not in [gig.get("client"), gig.get("assignedTo")]: return error("Only the client, assigned student, or an admin can view submitted work", 403)
    return response({"gigId": gig["_id"], **{k: gig.get(k) for k in ("status", "submissionNote", "submissionLink", "submissionAttachments", "submittedAt", "disputeReason", "disputeResolution", "disputeResolutionNote")}})


@router.get("/gigs/{gig_id}")
async def get_gig(gig_id: str, user=Depends(optional_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Gig not found", 404)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    for key in ("submissionNote", "submissionAttachments", "disputeReason", "disputeResolutionNote"): gig.pop(key, None)
    gig["client"] = await _populate_user(db, gig.get("client"), ["name", "companyName", "college", "rating", "bio", "socialLinks"])
    assigned_id = gig.get("assignedTo"); gig["assignedTo"] = await _populate_user(db, assigned_id, ["name", "username", "college", "rating"]) if assigned_id else None
    if gig.get("isRemoved"):
        applied = user and user.get("role") == "student" and await db.proposals.find_one({"gig": gig["_id"], "student": user["_id"]}, {"_id": 1})
        can_see = user and (user.get("role") == "admin" or user["_id"] == gig.get("client", {}).get("_id") or user["_id"] == assigned_id or applied)
        if not can_see: return error("Gig is no longer available", 404)
    gig["chatAccess"] = get_chat_access(gig)
    return response(gig)


@router.delete("/gigs/{gig_id}")
async def withdraw_gig(gig_id: str, user=Depends(current_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Gig not found", 404)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if gig.get("client") != user["_id"]: return error("Not authorized", 403)
    if gig.get("status") != "open": return error("Only an open listing can be withdrawn", 409)
    now = now_utc(); await db.gigs.update_one({"_id": gig["_id"]}, {"$set": {"status": "cancelled", "closedAt": now, "updatedAt": now}})
    await db.proposals.update_many({"gig": gig["_id"], "status": "pending"}, {"$set": {"status": "rejected", "updatedAt": now}})
    gig.update({"status": "cancelled", "closedAt": now, "updatedAt": now})
    return response({"message": "Gig withdrawn; its history has been preserved", "gig": gig})


@router.post("/gigs/{gig_id}/submit")
async def submit_gig(gig_id: str, request: Request, user=Depends(current_user), db=Depends(get_database)):
    body = await body_json(request); note = body.get("submissionNote", ""); link = body.get("submissionLink", ""); files = body.get("submissionAttachments", [])
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    if user.get("role") != "student": return error("Only the assigned student can submit work", 403)
    if not isinstance(note, str) or len(note.strip()) > 2000: return error("Submission note must be 2000 characters or fewer", 400)
    if not isinstance(link, str) or len(link.strip()) > 2048: return error("Submission link must be 2048 characters or fewer", 400)
    if link.strip() and normalize_http_url(link) is None: return error("Enter a valid http or https delivery link", 400)
    if not isinstance(files, list) or len(files) > 10 or any(not isinstance(x, str) or len(x) > 2048 for x in files): return error("Submission attachments must be an array of up to 10 URLs", 400)
    if not note.strip() and not link.strip() and not files: return error("Add a delivery link, note, or work attachment", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if gig.get("assignedTo") != user["_id"]:
        accepted = await db.proposals.find_one({"gig": gig["_id"], "student": user["_id"], "status": "accepted"})
        if not accepted or gig.get("assignedTo") is not None: return error("Your proposal has not been accepted for this gig. Only the selected student can submit work.", 403)
        res = await db.gigs.find_one_and_update({"_id": gig["_id"], "assignedTo": None, "status": {"$in": ["open", "in-progress"]}, "paymentStatus": "pending"}, {"$set": {"assignedTo": user["_id"], "status": "in-progress", "agreedAmount": accepted.get("proposedAmount"), "updatedAt": now_utc()}}, return_document=True)
        if not res: return error("The gig assignment changed. Refresh the page and check with the client before submitting.", 409)
        gig = res
    if gig.get("status") != "in-progress": return error(f"This gig is currently {gig.get('status')}; work can only be submitted while it is in progress.", 409)
    if gig.get("paymentStatus") != "pending": return error("This gig already has a recorded payment or a closed project and cannot accept another submission.", 409)
    now = now_utc(); changed = await db.gigs.find_one_and_update({"_id": gig["_id"], "assignedTo": user["_id"], "status": "in-progress", "paymentStatus": "pending"}, {"$set": {"status": "submitted", "submissionNote": note.strip(), "submissionLink": link.strip(), "submissionAttachments": files, "submittedAt": now, "updatedAt": now}}, return_document=True)
    if not changed: return error("The gig changed while you were submitting. Refresh the page and try again.", 409)
    return response({"message": "Work submitted. The client can review your description and delivery link, then pay and close the project.", "gig": changed})


@router.get("/proposals/my/{gig_id}")
async def my_proposal(gig_id: str, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Only students can view their proposal", 403)
    proposal = await db.proposals.find_one({"gig": oid(gig_id), "student": user["_id"]}, sort=[("createdAt", -1)])
    return response({"proposal": proposal})


@router.post("/proposals/{gig_id}")
async def send_proposal(gig_id: str, request: Request, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Only students can send proposals", 403)
    if not is_oid(gig_id): return error("Gig not found", 404)
    body = await body_json(request); gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if gig.get("status") != "open" or gig.get("isRemoved"): return error("Gig is no longer open", 400)
    if gig.get("client") == user["_id"]: return error("You cannot propose on your own gig", 400)
    existing = await db.proposals.find_one({"gig": gig["_id"], "student": user["_id"], "status": {"$ne": "withdrawn"}})
    if existing: return error("You already sent a proposal", 400)
    try: amount = float(body.get("proposedAmount")); days = int(body.get("deliveryDays")); cover = body.get("coverLetter")
    except (ValueError, TypeError): return error("Enter a cover letter, proposed amount, and delivery days", 400)
    if not isinstance(cover, str) or not cover.strip() or len(cover) > 1000 or amount < 100 or days < 1: return error("Proposal details are invalid", 400)
    now = now_utc(); proposal = {"_id": ObjectId(), "gig": gig["_id"], "student": user["_id"], "coverLetter": cover, "proposedAmount": amount, "deliveryDays": days, "status": "pending", "unappliedAt": None, "createdAt": now, "updatedAt": now}
    await db.proposals.insert_one(proposal)
    client = await db.users.find_one({"_id": gig["client"]}, {"whatsappNumber": 1})
    if client and client.get("whatsappNumber"): await send_whatsapp(client["whatsappNumber"], whatsapp_text("proposalReceived", gig.get("title", "")))
    return response(proposal, 201)


@router.get("/proposals/{gig_id}")
async def list_proposals(gig_id: str, user=Depends(current_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Gig not found", 404)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if gig.get("client") != user["_id"]: return error("Not authorized", 403)
    values = await db.proposals.find({"gig": gig["_id"]}).to_list(length=1000)
    for item in values: item["student"] = await _populate_user(db, item.get("student"), ["name", "username", "college", "rating", "totalReviews", "profilePhoto"])
    return response(values)


@router.get("/proposals/{gig_id}/student/{username}")
async def student_profile_for_client(gig_id: str, username: str, user=Depends(current_user), db=Depends(get_database)):
    gig = await db.gigs.find_one({"_id": oid(gig_id)}) if is_oid(gig_id) else None
    student = await db.users.find_one({"username": normalize_username(username), "role": "student", "isRemoved": {"$ne": True}})
    if not gig or not student: return error("Student or gig not found", 404)
    if gig.get("client") != user["_id"]: return error("Not authorized", 403)
    proposal = await db.proposals.find_one({"gig": gig["_id"], "student": student["_id"], "status": "accepted"})
    if not proposal: return error("A student's full profile is available after you accept their proposal", 403)
    if gig.get("assignedTo") and gig["assignedTo"] != student["_id"]: return error("Another student is assigned to this gig. Refresh the gig page and review the current assignment.", 409)
    if not gig.get("assignedTo") and gig.get("status") in {"open", "in-progress"}:
        await db.gigs.update_one({"_id": gig["_id"], "client": user["_id"], "assignedTo": None, "status": gig["status"]}, {"$set": {"assignedTo": student["_id"], "status": "in-progress", "agreedAmount": proposal.get("proposedAmount"), "updatedAt": now_utc()}})
    student.pop("password", None); student.pop("resetPasswordToken", None); student.pop("resetPasswordExpire", None)
    return response({"gig": {"_id": gig["_id"], "title": gig.get("title")}, "student": student})


@router.delete("/proposals/{proposal_id}")
async def withdraw_proposal(proposal_id: str, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Only students can withdraw their proposal", 403)
    if not is_oid(proposal_id): return error("Proposal not found", 404)
    now = now_utc(); proposal = await db.proposals.find_one_and_update({"_id": oid(proposal_id), "student": user["_id"], "status": "pending"}, {"$set": {"status": "withdrawn", "unappliedAt": now, "updatedAt": now}}, return_document=True)
    if not proposal:
        old = await db.proposals.find_one({"_id": oid(proposal_id)})
        if not old: return error("Proposal not found", 404)
        if old.get("student") != user["_id"]: return error("You can withdraw only your own proposal", 403)
        return error("Only a pending proposal can be withdrawn", 409)
    return response({"message": "Proposal withdrawn", "proposal": proposal})


@router.put("/proposals/{proposal_id}/accept")
async def accept_proposal(proposal_id: str, user=Depends(current_user), db=Depends(get_database)):
    if not is_oid(proposal_id): return error("Proposal not found", 404)
    proposal = await db.proposals.find_one({"_id": oid(proposal_id)})
    if not proposal: return error("Proposal not found", 404)
    gig = await db.gigs.find_one({"_id": proposal["gig"]})
    if not gig: return error("Gig not found", 404)
    if gig.get("client") != user["_id"]: return error("Not authorized", 403)
    if proposal.get("status") != "pending" or gig.get("status") != "open" or gig.get("isRemoved"): return error("This gig or proposal is no longer available for acceptance", 409)
    now = now_utc(); changed = await db.proposals.find_one_and_update({"_id": proposal["_id"], "status": "pending"}, {"$set": {"status": "accepted", "updatedAt": now}}, return_document=True)
    if not changed: return error("This proposal is no longer pending", 409)
    await db.gigs.update_one({"_id": gig["_id"], "status": "open"}, {"$set": {"status": "in-progress", "assignedTo": proposal["student"], "agreedAmount": proposal["proposedAmount"], "updatedAt": now}})
    await db.proposals.update_many({"gig": gig["_id"], "_id": {"$ne": proposal["_id"]}, "status": "pending"}, {"$set": {"status": "rejected", "updatedAt": now}})
    student = await db.users.find_one({"_id": proposal["student"]}, {"email": 1, "whatsappNumber": 1})
    if student:
        if student.get("whatsappNumber"): await send_whatsapp(student["whatsappNumber"], whatsapp_text("proposalAccepted", gig.get("title", "")))
        try: await send_email(student["email"], "Your GIG INDIA proposal was accepted", proposal_accepted_template(gig.get("title", ""), f"{os.getenv('CLIENT_URL', 'http://localhost:5173').rstrip('/')}/chat/{gig['_id']}"))
        except Exception: pass
    return response({"message": "Proposal accepted", "proposal": changed})

