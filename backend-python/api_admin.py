from __future__ import annotations

import asyncio
import os
import re

import cloudinary
import cloudinary.uploader
from bson import ObjectId
from fastapi import APIRouter, Depends, Request
from pymongo import ReturnDocument

from auth import admin_user
from common import USERNAME_PATTERN, body_json, get_chat_access, is_oid, normalize_http_url, normalize_social_links, normalize_username, now_utc, oid, pagination, response, error
from payments import PaymentFailure, refund_payment, release_held_payment
from storage import get_database

router = APIRouter()
STATUSES = ["open", "in-progress", "submitted", "pending-admin-approval", "payout-processing", "completed", "disputed", "cancelled"]
PAYMENT_STATUSES = ["created", "paid", "escrowed", "releasing", "refunding", "released", "refunded", "disputed"]


async def populated(db, value, fields):
    if not value: return None
    return await db.users.find_one({"_id": value}, {key: 1 for key in fields})


async def refresh_rating(db, user_id):
    result = await db.reviews.aggregate([{"$match": {"reviewee": user_id}}, {"$group": {"_id": "$reviewee", "rating": {"$avg": "$rating"}, "totalReviews": {"$sum": 1}}}]).to_list(length=1)
    rating = (int(result[0]["rating"] * 10 + 0.5) / 10) if result else 0
    await db.users.update_one({"_id": user_id}, {"$set": {"rating": rating, "totalReviews": result[0]["totalReviews"] if result else 0}})


async def disconnect_room(sio, room):
    if not sio: return
    for sid, _eio_sid in list(sio.manager.get_participants("/", room)):
        await sio.disconnect(sid, namespace="/")


@router.get("/admin/dashboard")
async def dashboard(_admin=Depends(admin_user), db=Depends(get_database)):
    users, students, clients, gigs, disputed = await __import__("asyncio").gather(db.users.count_documents({}), db.users.count_documents({"role": "student"}), db.users.count_documents({"role": "client"}), db.gigs.count_documents({}), db.gigs.count_documents({"status": "disputed"}))
    gig_stats = await db.gigs.aggregate([{"$group": {"_id": "$status", "count": {"$sum": 1}}}]).to_list(length=30)
    payment_stats = await db.payments.aggregate([{"$group": {"_id": "$status", "count": {"$sum": 1}, "total": {"$sum": "$totalAmount"}}}]).to_list(length=30)
    return response({"users": {"total": users, "students": students, "clients": clients}, "gigs": {"total": gigs, "disputed": disputed, "byStatus": {item["_id"]: item["count"] for item in gig_stats}}, "payments": {item["_id"]: {"count": item["count"], "totalAmount": item["total"]} for item in payment_stats}})


@router.get("/admin/users")
async def list_users(request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    q = dict(request.query_params); page, limit, skip = pagination(q, 25, 100); filt = {}
    if q.get("role") in {"student", "client", "admin"}: filt["role"] = q["role"]
    if q.get("status") == "suspended": filt.update({"isSuspended": True, "isRemoved": {"$ne": True}})
    if q.get("status") == "active": filt.update({"isSuspended": {"$ne": True}, "isRemoved": {"$ne": True}})
    if q.get("status") == "removed": filt["isRemoved"] = True
    search = str(q.get("search", "")).strip()[:100]
    if search: filt["$or"] = [{key: {"$regex": re.escape(search), "$options": "i"}} for key in ("name", "email", "college", "username", "whatsappNumber")]
    total = await db.users.count_documents(filt); users = await db.users.find(filt, {"password": 0, "resetPasswordToken": 0, "resetPasswordExpire": 0}).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit)
    return response({"users": users, "page": page, "limit": limit, "total": total})


@router.patch("/admin/users/{user_id}/suspension")
async def suspend_user(user_id: str, request: Request, admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(user_id): return error("Invalid user ID", 400)
    suspended = (await body_json(request)).get("suspended")
    if not isinstance(suspended, bool): return error("suspended must be true or false", 400)
    if oid(user_id) == admin["_id"]: return error("You cannot suspend your own admin account", 409)
    user = await db.users.find_one({"_id": oid(user_id)})
    if not user: return error("User not found", 404)
    if user.get("isRemoved"): return error("This account has already been removed", 409)
    if suspended and user.get("role") == "admin" and not user.get("isSuspended"):
        active = await db.users.count_documents({"role": "admin", "isSuspended": {"$ne": True}, "isRemoved": {"$ne": True}})
        if active <= 1: return error("The platform must keep at least one active admin", 409)
    await db.users.update_one({"_id": user["_id"]}, {"$set": {"isSuspended": suspended, "updatedAt": now_utc()}})
    sio = getattr(request.app.state, "sio", None)
    if suspended and sio:
        await disconnect_room(sio, f"user:{user['_id']}")
    return response({"message": "User suspended" if suspended else "User reactivated", "user": {"id": user["_id"], "name": user.get("name"), "email": user.get("email"), "role": user.get("role"), "isSuspended": suspended}})


@router.put("/admin/users/{user_id}")
async def update_user(user_id: str, request: Request, admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(user_id): return error("Invalid user ID", 400)
    body = await body_json(request); user = await db.users.find_one({"_id": oid(user_id)})
    if not user: return error("User not found", 404)
    if user.get("isRemoved"): return error("Removed accounts cannot be edited", 409)
    updates = {}
    if "name" in body:
        value = body["name"]
        if not isinstance(value, str) or not 2 <= len(value.strip()) <= 120: return error("Name must be 2–120 characters", 400)
        updates["name"] = value.strip()
    if "email" in body:
        value = str(body["email"] or "").strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value): return error("Enter a valid email address", 400)
        updates["email"] = value
    if "username" in body:
        value = normalize_username(body["username"])
        if not USERNAME_PATTERN.fullmatch(value): return error("Username must be 3–24 letters, numbers, _ or -", 400)
        updates["username"] = value
    if "role" in body:
        if body["role"] not in {"student", "client", "admin"}: return error("Role must be student, client, or admin", 400)
        if user["_id"] == admin["_id"] and body["role"] != "admin": return error("You cannot remove your own admin access", 409)
        if user.get("role") == "admin" and body["role"] != "admin" and not user.get("isSuspended") and await db.users.count_documents({"role": "admin", "isSuspended": {"$ne": True}, "isRemoved": {"$ne": True}}) <= 1: return error("The platform must keep at least one active admin", 409)
        updates["role"] = body["role"]
    for field, max_len, label in (("college", 160, "College / organization"), ("companyName", 160, "Company / organization"), ("whatsappNumber", 30, "WhatsApp number"), ("bio", 500, "About text")):
        if field in body:
            if not isinstance(body[field], str) or len(body[field].strip()) > max_len: return error(f"{label} must be {max_len} characters or fewer", 400)
            updates[field] = body[field].strip()
    if "skills" in body:
        values = body["skills"]
        if not isinstance(values, list) or len(values) > 20 or any(not isinstance(x, str) or len(x.strip()) > 40 for x in values): return error("Add up to 20 skills, each 40 characters or fewer", 400)
        updates["skills"] = list(dict.fromkeys(x.strip() for x in values if x.strip()))
    if "socialLinks" in body:
        links, message = normalize_social_links(body["socialLinks"])
        if message: return error(message, 400)
        updates["socialLinks"] = links
    for field in ("portfolioLink", "profilePhoto"):
        if field in body:
            url = normalize_http_url(body[field])
            if url is None or (isinstance(body[field], str) and len(body[field]) > 2048): return error("Enter a valid portfolio URL" if field == "portfolioLink" else "Enter a valid profile photo URL", 400)
            updates[field] = url
    if "portfolio" in body:
        values = body["portfolio"]
        if not isinstance(values, list) or len(values) > 30 or any(not isinstance(x, str) or len(x) > 2048 or normalize_http_url(x) is None for x in values): return error("Portfolio must contain up to 30 valid links", 400)
        updates["portfolio"] = [normalize_http_url(x) for x in values]
    if "isVerified" in body:
        if not isinstance(body["isVerified"], bool): return error("isVerified must be true or false", 400)
        updates["isVerified"] = body["isVerified"]
    updates["updatedAt"] = now_utc()
    try: await db.users.update_one({"_id": user["_id"]}, {"$set": updates})
    except Exception as exc:
        if getattr(exc, "code", None) == 11000: return error("That email or username is already in use", 409)
        raise
    updated = await db.users.find_one({"_id": user["_id"]}, {"password": 0, "resetPasswordToken": 0, "resetPasswordExpire": 0})
    return response({"message": "User profile updated", "user": updated})


@router.delete("/admin/users/{user_id}")
async def remove_user(user_id: str, request: Request, admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(user_id): return error("Invalid user ID", 400)
    if oid(user_id) == admin["_id"]: return error("You cannot remove the admin account you are currently using", 409)
    user = await db.users.find_one({"_id": oid(user_id)})
    if not user: return error("User not found", 404)
    if user.get("isRemoved"): return error("This account has already been removed", 409)
    if user.get("role") == "admin" and not user.get("isSuspended") and await db.users.count_documents({"role": "admin", "isSuspended": {"$ne": True}, "isRemoved": {"$ne": True}}) <= 1: return error("The platform must keep at least one active admin", 409)
    await db.users.update_one({"_id": user["_id"]}, {"$set": {"name": "Removed user", "email": f"removed-{user['_id']}@deleted.gigindia.invalid", "college": "", "companyName": "", "skills": [], "bio": "", "socialLinks": {"github": "", "linkedin": "", "instagram": "", "discord": ""}, "portfolioLink": "", "profilePhoto": "", "portfolio": [], "whatsappNumber": "", "isVerified": False, "isSuspended": True, "isRemoved": True, "removedAt": now_utc(), "updatedAt": now_utc()}, "$unset": {"username": ""}})
    await disconnect_room(getattr(request.app.state, "sio", None), f"user:{user['_id']}")
    return response({"message": "Account removed and personal profile details anonymized. Gig and payment records were preserved.", "userId": user["_id"]})


@router.patch("/admin/users/{user_id}/razorpay-account")
async def set_razorpay_account(user_id: str, request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(user_id): return error("Invalid user ID", 400)
    value = (await body_json(request)).get("razorpayAccountId")
    if not isinstance(value, str) or not re.fullmatch(r"acc_[A-Za-z0-9]+", value.strip()): return error("Provide the student's Razorpay Route linked-account ID (acc_...)", 400)
    result = await db.users.find_one_and_update({"_id": oid(user_id), "role": "student"}, {"$set": {"razorpayAccountId": value.strip(), "updatedAt": now_utc()}}, projection={"name": 1, "email": 1, "role": 1, "razorpayAccountId": 1}, return_document=ReturnDocument.AFTER)
    if not result: return error("Student not found", 404)
    return response({"message": "Razorpay Route linked-account ID saved", "user": result})


@router.get("/admin/gigs")
async def admin_gigs(request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    q = dict(request.query_params); page, limit, skip = pagination(q, 25, 100); filt = {}
    if q.get("status") == "removed": filt["isRemoved"] = True
    elif q.get("status") in STATUSES: filt.update({"status": q["status"], "isRemoved": {"$ne": True}})
    term = str(q.get("search", "")).strip()[:100]
    if term: filt["title"] = {"$regex": re.escape(term), "$options": "i"}
    total = await db.gigs.count_documents(filt); docs = await db.gigs.find(filt).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit)
    out = []
    for gig in docs:
        gig["client"] = await populated(db, gig.get("client"), ["name", "email", "companyName"]); gig["assignedTo"] = await populated(db, gig.get("assignedTo"), ["name", "email"])
        proposals = await db.proposals.find({"gig": gig["_id"]}).sort("createdAt", -1).to_list(length=1000); summary = {"total": len(proposals), "pending": 0, "accepted": 0, "rejected": 0, "withdrawn": 0, "latest": []}
        for proposal in proposals:
            if proposal.get("status") in summary: summary[proposal["status"]] += 1
            if len(summary["latest"]) < 3:
                proposal["student"] = await populated(db, proposal.get("student"), ["name", "email"]); summary["latest"].append(proposal)
        payments = await db.payments.find({"gig": gig["_id"]}).sort("createdAt", -1).to_list(length=1000)
        gig.update({"chatAccess": get_chat_access(gig), "proposalSummary": summary, "payment": payments[0] if payments else None, "paymentCount": len(payments), "messageCount": await db.messages.count_documents({"gig": gig["_id"]}), "reviewCount": await db.reviews.count_documents({"gig": gig["_id"]})})
        out.append(gig)
    return response({"gigs": out, "page": page, "limit": limit, "total": total})


@router.patch("/admin/gigs/{gig_id}/removal")
async def set_gig_removal(gig_id: str, request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    removed = (await body_json(request)).get("removed")
    if not isinstance(removed, bool): return error("removed must be true or false", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    now = now_utc(); await db.gigs.update_one({"_id": gig["_id"]}, {"$set": {"isRemoved": removed, "removedAt": now if removed else None, "removedBy": _admin["_id"] if removed else None, "updatedAt": now}})
    held = None
    if removed:
        held = await db.payments.find_one_and_update({"gig": gig["_id"], "status": {"$in": ["paid", "escrowed", "disputed"]}, "adminHold": {"$ne": True}}, {"$set": {"adminHold": True, "adminHoldReason": "Gig hidden by an admin; review before releasing funds", "adminHeldBy": _admin["_id"], "adminHeldAt": now, "adminHoldClearedAt": None, "updatedAt": now}}, return_document=ReturnDocument.AFTER)
    gig.update({"isRemoved": removed, "removedAt": now if removed else None, "removedBy": _admin["_id"] if removed else None})
    return response({"message": "Gig removed from public listings. Its history remains available to members and admins." if removed else "Gig restored to its previous listing state.", "gig": gig, "paymentHoldPlaced": bool(held)})


@router.delete("/admin/gigs/{gig_id}")
async def delete_gig_admin(gig_id: str, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if gig.get("status") not in {"open", "cancelled"} or gig.get("assignedTo") or gig.get("paymentStatus") != "pending" or gig.get("razorpayOrderId"): return error("This gig has work or payment activity. Remove it from public listings to preserve its history.", 409)
    counts = await asyncio.gather(db.proposals.count_documents({"gig": gig["_id"]}), db.payments.count_documents({"gig": gig["_id"]}), db.messages.count_documents({"gig": gig["_id"]}), db.reviews.count_documents({"gig": gig["_id"]}))
    if any(counts): return error("This gig has application, chat, review, or payment history. Remove it from public listings to preserve those records.", 409)
    cloud_name = os.getenv("CLOUDINARY_CLOUD_NAME", ""); ids = []
    for url in gig.get("attachments", []):
        prefix = f"https://res.cloudinary.com/{cloud_name}/image/upload/"
        if not cloud_name or not isinstance(url, str) or not url.startswith(prefix): return error("A gig image could not be safely identified for cleanup. Remove the listing to preserve its data.", 409)
        match = re.search(r"(?:^|/)v\d+/(gigindia/gigs/[^?#]+)", url[len(prefix):])
        if not match: return error("A gig image could not be safely identified for cleanup. Remove the listing to preserve its data.", 409)
        ids.append(re.sub(r"\.[a-z0-9]+$", "", match.group(1), flags=re.I))
    deleted = await db.gigs.find_one_and_delete({"_id": gig["_id"], "status": {"$in": ["open", "cancelled"]}, "assignedTo": None, "paymentStatus": "pending", "razorpayOrderId": {"$in": ["", None]}})
    if not deleted: return error("This gig changed while it was being deleted. Refresh the page and try again.", 409)
    cloudinary.config(cloud_name=cloud_name, api_key=os.getenv("CLOUDINARY_API_KEY"), api_secret=os.getenv("CLOUDINARY_API_SECRET"), secure=True)
    results = await asyncio.gather(*(asyncio.to_thread(cloudinary.uploader.destroy, public_id, resource_type="image") for public_id in ids), return_exceptions=True)
    failed = any(isinstance(x, Exception) for x in results)
    return response({"message": "Gig permanently deleted. An uploaded image could not be removed from storage." if failed else "Gig permanently deleted.", "mediaCleanupPending": failed})


@router.get("/admin/users/{user_id}/history")
async def user_history(user_id: str, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(user_id): return error("Invalid user ID", 400)
    user = await db.users.find_one({"_id": oid(user_id)}, {"name": 1, "username": 1, "role": 1, "createdAt": 1, "isRemoved": 1})
    if not user: return error("User not found", 404)
    posted, proposals, assigned, payments = await asyncio.gather(db.gigs.find({"client": user["_id"]}, {"title": 1, "status": 1, "paymentStatus": 1, "budget": 1, "createdAt": 1, "completedAt": 1, "closedAt": 1, "isRemoved": 1}).sort("createdAt", -1).limit(100).to_list(length=100), db.proposals.find({"student": user["_id"]}).sort("createdAt", -1).limit(100).to_list(length=100), db.gigs.find({"assignedTo": user["_id"]}).sort("updatedAt", -1).limit(100).to_list(length=100), db.payments.find({"$or": [{"client": user["_id"]}, {"student": user["_id"]}]}).sort("createdAt", -1).limit(100).to_list(length=100))
    for p in proposals:
        p["gig"] = await db.gigs.find_one({"_id": p.get("gig")}, {"title": 1, "status": 1, "paymentStatus": 1, "client": 1, "createdAt": 1, "completedAt": 1, "closedAt": 1, "isRemoved": 1})
        if p["gig"]: p["gig"]["client"] = await populated(db, p["gig"].get("client"), ["name", "username"])
    for gig in assigned: gig["client"] = await populated(db, gig.get("client"), ["name", "username"])
    for payment in payments: payment["gig"] = await db.gigs.find_one({"_id": payment.get("gig")}, {"title": 1, "status": 1})
    return response({"user": user, "postedGigs": posted, "proposals": proposals, "assignedGigs": assigned, "payments": payments})


@router.get("/admin/student-chats")
async def admin_student_chats(request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    q = dict(request.query_params); page, limit, skip = pagination(q, 25, 100); filt = {"status": q["status"]} if q.get("status") in {"pending", "accepted", "rejected", "blocked"} else {}
    total = await db.studentconversations.count_documents(filt); docs = await db.studentconversations.find(filt).sort("updatedAt", -1).skip(skip).limit(limit).to_list(length=limit)
    for conv in docs:
        conv["members"] = [await populated(db, x, ["name", "username", "role", "isSuspended", "isRemoved"]) for x in conv.get("members", [])]
        conv["requester"] = await populated(db, conv.get("requester"), ["name", "username", "role"]); conv["recipient"] = await populated(db, conv.get("recipient"), ["name", "username", "role"])
    return response({"conversations": docs, "page": page, "limit": limit, "total": total})


@router.patch("/admin/student-chats/{conversation_id}/status")
async def admin_chat_status(conversation_id: str, request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(conversation_id): return error("Invalid conversation ID", 400)
    status = (await body_json(request)).get("status")
    if status not in {"accepted", "rejected", "blocked"}: return error("Choose accepted, rejected, or blocked", 400)
    now = now_utc(); conv = await db.studentconversations.find_one_and_update({"_id": oid(conversation_id)}, {"$set": {"status": status, "statusChangedAt": now, "statusChangedBy": _admin["_id"], "updatedAt": now}}, return_document=ReturnDocument.AFTER)
    if not conv: return error("Student chat not found", 404)
    conv["members"] = [await populated(db, x, ["name", "username", "role"]) for x in conv.get("members", [])]
    sio = getattr(request.app.state, "sio", None)
    if sio:
        if status != "accepted": await disconnect_room(sio, f"student-chat:{conv['_id']}")
        for member in conv.get("members", []):
            if member: await sio.emit("studentChatStatus", room=f"user:{member['_id']}")
    return response({"message": f"Student chat {status} by admin", "conversation": conv})


@router.get("/admin/student-chats/{conversation_id}/messages")
async def admin_student_chat_messages(conversation_id: str, request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(conversation_id): return error("Invalid conversation ID", 400)
    conv = await db.studentconversations.find_one({"_id": oid(conversation_id)})
    if not conv: return error("Student chat not found", 404)
    page, limit, skip = pagination(dict(request.query_params), 50, 100); filt = {"conversation": conv["_id"]}
    total = await db.messages.count_documents(filt); docs = await db.messages.find(filt).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit); docs.reverse()
    conv["members"] = [await populated(db, x, ["name", "username", "role"]) for x in conv.get("members", [])]
    for item in docs: item["sender"] = await populated(db, item.get("sender"), ["name", "username", "role", "isRemoved"])
    return response({"conversation": conv, "messages": docs, "page": page, "limit": limit, "total": total})


@router.get("/admin/proposals")
async def admin_proposals(request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    q = dict(request.query_params); page, limit, skip = pagination(q, 25, 100); filt = {}
    if q.get("status") in {"pending", "accepted", "rejected", "withdrawn"}: filt["status"] = q["status"]
    for key in ("gigId", "studentId"):
        if is_oid(q.get(key)): filt["gig" if key == "gigId" else "student"] = oid(q[key])
    total = await db.proposals.count_documents(filt); docs = await db.proposals.find(filt).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit)
    for p in docs:
        p["gig"] = await db.gigs.find_one({"_id": p.get("gig")}, {"title": 1, "status": 1, "paymentStatus": 1, "client": 1, "assignedTo": 1})
        if p["gig"]: p["gig"]["client"] = await populated(db, p["gig"].get("client"), ["name", "email"])
        p["student"] = await populated(db, p.get("student"), ["name", "email", "college"])
    return response({"proposals": docs, "page": page, "limit": limit, "total": total})


@router.get("/admin/payments")
async def admin_payments(request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    q = dict(request.query_params); page, limit, skip = pagination(q, 25, 100); filt = {"status": q["status"]} if q.get("status") in PAYMENT_STATUSES else {}
    total = await db.payments.count_documents(filt); docs = await db.payments.find(filt).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit)
    for p in docs:
        p["gig"] = await db.gigs.find_one({"_id": p.get("gig")}, {"title": 1, "status": 1, "paymentStatus": 1, "clientClosedAt": 1, "submissionLink": 1, "submissionNote": 1})
        p["client"] = await populated(db, p.get("client"), ["name", "email"]); p["student"] = await populated(db, p.get("student"), ["name", "email", "razorpayAccountId"])
    return response({"payments": docs, "page": page, "limit": limit, "total": total})


@router.patch("/admin/payments/{payment_id}/hold")
async def payment_hold(payment_id: str, request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(payment_id): return error("Invalid payment ID", 400)
    body = await body_json(request); held = body.get("held"); reason = body.get("reason", "")
    if not isinstance(held, bool): return error("held must be true or false", 400)
    if not isinstance(reason, str) or len(reason.strip()) > 500: return error("Hold reason must be 500 characters or fewer", 400)
    if held and not reason.strip(): return error("Add a reason before placing a payment hold", 400)
    payment = await db.payments.find_one({"_id": oid(payment_id)})
    if not payment: return error("Payment not found", 404)
    if payment.get("status") not in {"paid", "escrowed", "disputed"}: return error("Only captured, escrowed, or disputed payments can be held", 409)
    now = now_utc(); fields = {"adminHold": held, "updatedAt": now}
    if held: fields.update({"adminHoldReason": reason.strip(), "adminHeldBy": _admin["_id"], "adminHeldAt": now, "adminHoldClearedAt": None})
    elif payment.get("adminHold"): fields["adminHoldClearedAt"] = now
    updated = await db.payments.find_one_and_update({"_id": payment["_id"], "status": {"$in": ["paid", "escrowed", "disputed"]}}, {"$set": fields}, return_document=ReturnDocument.AFTER)
    if not updated: return error("Payment status changed. Refresh and try again.", 409)
    return response({"message": "Admin hold placed. Payout approval is paused." if held else "Admin hold cleared. Payout can be approved after client closure.", "payment": updated})


@router.post("/admin/payments/{payment_id}/approve")
async def approve_payout(payment_id: str, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(payment_id): return error("Invalid payment ID", 400)
    payment = await db.payments.find_one({"_id": oid(payment_id)})
    if not payment: return error("Payment not found", 404)
    gig = await db.gigs.find_one({"_id": payment["gig"]})
    if not gig: return error("The gig linked to this payment was not found", 404)
    if gig.get("status") != "pending-admin-approval" or not payment.get("clientClosedAt"): return error("The client must close the project before admin payout approval", 409)
    if payment.get("status") not in {"paid", "escrowed"}: return error(f"This payment cannot be approved while it is {payment.get('status')}", 409)
    if payment.get("adminHold"): return error("Clear the admin hold before approving this payout", 409)
    try: result = await release_held_payment(payment["_id"])
    except PaymentFailure as exc: return error(str(exc), exc.status_code)
    except Exception: return error("Payout approval could not be processed. Refresh and review the payment record.", 500)
    p = result["payment"]; pending = bool(result.get("payoutPending")); already = bool(result.get("alreadyReleased"))
    message = "Payout approval accepted. Razorpay is processing the transfer; the project will move to completed when it confirms processing." if pending else "This payout was already processed" if already else "Test payout recorded; no real money moved" if p.get("mode") == "test" else "Razorpay confirmed the transfer was processed"
    return response({"mode": p.get("mode", "live"), "status": p.get("status"), "payoutPending": pending, "message": message, "studentAmount": p.get("studentAmount"), "platformFee": p.get("platformFee")})


@router.get("/admin/reviews")
async def admin_reviews(request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    q = dict(request.query_params); page, limit, skip = pagination(q, 25, 100); filt = {}
    if is_oid(q.get("userId")): filt["reviewee"] = oid(q["userId"])
    if is_oid(q.get("gigId")): filt["gig"] = oid(q["gigId"])
    total = await db.reviews.count_documents(filt); docs = await db.reviews.find(filt).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit)
    for r in docs:
        r["reviewer"] = await populated(db, r.get("reviewer"), ["name", "email"]); r["reviewee"] = await populated(db, r.get("reviewee"), ["name", "email", "rating", "totalReviews"]); r["gig"] = await db.gigs.find_one({"_id": r.get("gig")}, {"title": 1})
    return response({"reviews": docs, "page": page, "limit": limit, "total": total})


@router.get("/admin/disputes")
async def admin_disputes(_admin=Depends(admin_user), db=Depends(get_database)):
    docs = await db.payments.find({"status": "disputed"}).sort("updatedAt", 1).to_list(length=1000)
    for p in docs:
        p["gig"] = await db.gigs.find_one({"_id": p.get("gig")}, {"title": 1, "status": 1, "disputeReason": 1, "disputedAt": 1, "client": 1, "assignedTo": 1}); p["client"] = await populated(db, p.get("client"), ["name", "email"]); p["student"] = await populated(db, p.get("student"), ["name", "email"])
    return response({"disputes": docs})


@router.get("/admin/gigs/{gig_id}/messages")
async def admin_gig_messages(gig_id: str, request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)}, {"title": 1, "status": 1, "client": 1, "assignedTo": 1, "closedAt": 1, "completedAt": 1})
    if not gig: return error("Gig not found", 404)
    page, limit, skip = pagination(dict(request.query_params), 50, 100); filt = {"gig": gig["_id"]}; total = await db.messages.count_documents(filt); docs = await db.messages.find(filt).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit); docs.reverse()
    for m in docs: m["sender"] = await populated(db, m.get("sender"), ["name", "profilePhoto", "role", "isRemoved"])
    return response({"gig": gig, "messages": docs, "page": page, "limit": limit, "total": total, "chatAccess": get_chat_access(gig)})


@router.post("/admin/disputes/{gig_id}/resolve")
async def resolve_dispute(gig_id: str, request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    body = await body_json(request); resolution = body.get("resolution"); note = body.get("note", "")
    if resolution not in {"release", "refund"}: return error("resolution must be 'release' or 'refund'", 400)
    if not isinstance(note, str) or len(note.strip()) > 2000: return error("Resolution note must be 2000 characters or fewer", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)}); payment = await db.payments.find_one({"gig": oid(gig_id), "status": "disputed"})
    if not gig: return error("Gig not found", 404)
    if not payment or gig.get("status") != "disputed": return error("No open dispute exists for this gig", 409)
    try:
        result = await release_held_payment(payment["_id"], allow_disputed=True, override_admin_hold=True) if resolution == "release" else await refund_payment(payment["_id"], allowed_statuses={"disputed"}, reason=note.strip() or "GIG INDIA admin dispute resolution")
    except PaymentFailure as exc: return error(str(exc), exc.status_code)
    except Exception: return error("Dispute resolution failed. Check the payment provider and retry.", 500)
    await db.gigs.update_one({"_id": gig["_id"]}, {"$set": {"disputeResolution": resolution, "disputeResolutionNote": note.strip(), "updatedAt": now_utc()}})
    p = result["payment"]; message = ("Test dispute resolved; payout release simulated, no real money moved" if p.get("mode") == "test" else "Dispute resolved; held Route transfer released") if resolution == "release" else "Dispute resolved; customer refund requested"
    return response({"message": message, "resolution": resolution, "payment": p})


@router.post("/admin/payments/{gig_id}/refund")
async def admin_refund(gig_id: str, request: Request, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    reason = (await body_json(request)).get("reason")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 200: return error("A refund reason of 1–200 characters is required", 400)
    payment = await db.payments.find_one({"gig": oid(gig_id), "status": {"$in": ["paid", "escrowed"]}})
    if not payment: return error("No paid or held payment was found for this gig", 404)
    try: result = await refund_payment(payment["_id"], allowed_statuses={"paid", "escrowed"}, reason=reason.strip())
    except PaymentFailure as exc: return error(str(exc), exc.status_code)
    except Exception: return error("Refund failed. Check Razorpay and retry.", 500)
    return response({"message": "Customer refund requested through Razorpay", "payment": result["payment"]})


@router.delete("/admin/reviews/{review_id}")
async def delete_review(review_id: str, _admin=Depends(admin_user), db=Depends(get_database)):
    if not is_oid(review_id): return error("Invalid review ID", 400)
    review = await db.reviews.find_one_and_delete({"_id": oid(review_id)})
    if not review: return error("Review not found", 404)
    await refresh_rating(db, review["reviewee"])
    return response({"message": "Review removed and user rating recalculated"})

