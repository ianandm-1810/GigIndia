from __future__ import annotations

import hashlib
import hmac
import math
import os
import re

from bson import ObjectId
from fastapi import APIRouter, Depends, Request

from auth import current_user
from common import body_json, clean, contains_blocked_chat_language, contains_personal_contact_details, get_chat_access, is_oid, normalize_username, now_utc, oid, pagination, response, error, trusted_cloudinary_media
from payments import PaymentFailure, get_razorpay_config, paise, razorpay_request
from providers import send_support_email, send_whatsapp, whatsapp_text
from storage import get_database

router = APIRouter()
MEMBER_FIELDS = ["name", "username", "profilePhoto"]


async def _user(db, value, fields):
    if not value: return None
    return await db.users.find_one({"_id": value if isinstance(value, ObjectId) else oid(value)}, {key: 1 for key in fields})


@router.get("/messages/{gig_id}")
async def gig_messages(gig_id: str, request: Request, user=Depends(current_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig id", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if user["_id"] not in [gig.get("client"), gig.get("assignedTo")]: return error("Not authorized to view this chat", 403)
    access = get_chat_access(gig)
    if not access["available"]: return response({"message": "This project chat closed 15 days after the gig was closed", "chatAccessUntil": access["expiresAt"]}, 410)
    try: limit = min(100, max(1, int(request.query_params.get("limit", 50))))
    except ValueError: limit = 50
    docs = await db.messages.find({"gig": gig["_id"]}).sort("createdAt", -1).limit(limit).to_list(length=limit)
    docs.reverse()
    for item in docs: item["sender"] = await _user(db, item.get("sender"), ["name", "profilePhoto"])
    return response(docs)


@router.get("/student-chats/search")
async def search_students(username: str = "", user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Student-to-student chat is available to student accounts", 403)
    query = normalize_username(username)
    if len(query) < 2 or len(query) > 24: return response({"users": []})
    docs = await db.users.find({"role": "student", "_id": {"$ne": user["_id"]}, "username": {"$regex": "^" + re.escape(query)}, "isSuspended": {"$ne": True}, "isRemoved": {"$ne": True}}, {key: 1 for key in MEMBER_FIELDS}).sort("username", 1).limit(10).to_list(length=10)
    return response({"users": docs})


@router.get("/student-chats")
async def list_student_chats(user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Student-to-student chat is available to student accounts", 403)
    docs = await db.studentconversations.find({"members": user["_id"]}).sort("updatedAt", -1).to_list(length=1000)
    for item in docs: item["members"] = [await _user(db, member, MEMBER_FIELDS) for member in item.get("members", [])]
    return response({"conversations": docs})


@router.post("/student-chats/requests")
async def request_student_chat(request: Request, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Student-to-student chat is available to student accounts", 403)
    username = normalize_username((await body_json(request)).get("username"))
    from common import USERNAME_PATTERN
    if not USERNAME_PATTERN.fullmatch(username): return error("Enter a valid student username", 400)
    recipient = await db.users.find_one({"username": username, "role": "student", "isSuspended": {"$ne": True}, "isRemoved": {"$ne": True}}, {key: 1 for key in MEMBER_FIELDS})
    if not recipient: return error("No active student account was found for that username", 404)
    if recipient["_id"] == user["_id"]: return error("You cannot send a chat request to yourself", 400)
    member_ids = sorted([user["_id"], recipient["_id"]], key=str); member_key = ":".join(map(str, member_ids))
    conversation = await db.studentconversations.find_one({"memberKey": member_key})
    if conversation and conversation.get("status") == "blocked": return error("This student chat is blocked by an admin", 403)
    if conversation and conversation.get("status") == "accepted": return response({"message": "This chat is already available", "conversation": conversation})
    if conversation and conversation.get("status") == "pending":
        message = "A request from this student is waiting for your response" if conversation.get("recipient") == user["_id"] else "Your chat request is already waiting for a response"
        return response({"message": message, "conversation": conversation})
    now = now_utc()
    if conversation:
        await db.studentconversations.update_one({"_id": conversation["_id"]}, {"$set": {"members": member_ids, "requester": user["_id"], "recipient": recipient["_id"], "status": "pending", "statusChangedAt": now, "statusChangedBy": user["_id"], "updatedAt": now}})
        conversation.update({"members": member_ids, "requester": user["_id"], "recipient": recipient["_id"], "status": "pending", "statusChangedAt": now, "statusChangedBy": user["_id"], "updatedAt": now})
    else:
        conversation = {"_id": ObjectId(), "members": member_ids, "memberKey": member_key, "requester": user["_id"], "recipient": recipient["_id"], "status": "pending", "statusChangedAt": now, "statusChangedBy": user["_id"], "createdAt": now, "updatedAt": now}
        try: await db.studentconversations.insert_one(conversation)
        except Exception as exc:
            if getattr(exc, "code", None) == 11000: return error("A chat request between these students already exists", 409)
            raise
    sio = getattr(request.app.state, "sio", None)
    if sio: await sio.emit("studentChatRequest", room=f"user:{recipient['_id']}")
    return response({"message": "Chat request sent", "conversation": conversation}, 201)


@router.patch("/student-chats/{conversation_id}/respond")
async def respond_student_chat(conversation_id: str, request: Request, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Student-to-student chat is available to student accounts", 403)
    if not is_oid(conversation_id): return error("Invalid chat request", 400)
    action = (await body_json(request)).get("action")
    if action not in {"accept", "reject"}: return error("Choose accept or reject", 400)
    now = now_utc(); conv = await db.studentconversations.find_one_and_update({"_id": oid(conversation_id), "recipient": user["_id"], "status": "pending"}, {"$set": {"status": "accepted" if action == "accept" else "rejected", "statusChangedAt": now, "statusChangedBy": user["_id"], "updatedAt": now}}, return_document=True)
    if not conv: return error("This pending chat request was not found", 404)
    conv["members"] = [await _user(db, m, MEMBER_FIELDS) for m in conv.get("members", [])]
    sio = getattr(request.app.state, "sio", None)
    if sio: await sio.emit("studentChatStatus", room=f"user:{conv['requester']}")
    return response({"message": "Student chat accepted" if action == "accept" else "Chat request declined", "conversation": conv})


@router.get("/student-chats/{conversation_id}/messages")
async def student_chat_messages(conversation_id: str, request: Request, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Student-to-student chat is available to student accounts", 403)
    if not is_oid(conversation_id): return error("Invalid conversation", 400)
    conv = await db.studentconversations.find_one({"_id": oid(conversation_id), "members": user["_id"], "status": "accepted"})
    if not conv: return error("Only accepted members can open this student chat", 403)
    page, limit, skip = pagination(dict(request.query_params), 50, 100)
    total = await db.messages.count_documents({"conversation": conv["_id"]})
    docs = await db.messages.find({"conversation": conv["_id"]}).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit)
    docs.reverse()
    for item in docs: item["sender"] = await _user(db, item.get("sender"), MEMBER_FIELDS)
    conv["members"] = [await _user(db, m, MEMBER_FIELDS) for m in conv.get("members", [])]
    return response({"conversation": conv, "messages": docs, "page": page, "limit": limit, "total": total})


@router.post("/student-chats/{conversation_id}/messages")
async def post_student_chat_message(conversation_id: str, request: Request, user=Depends(current_user), db=Depends(get_database)):
    if user.get("role") != "student": return error("Student-to-student chat is available to student accounts", 403)
    if not is_oid(conversation_id): return error("Invalid conversation", 400)
    body = await body_json(request); message = str(body.get("message") or "").strip(); file_url = str(body.get("fileUrl") or ""); media_type = str(body.get("mediaType") or "")
    if len(message) > 2000: return error("Message must be 2000 characters or fewer", 400)
    if not message and not file_url: return error("Write a message or attach an image / video", 400)
    if contains_blocked_chat_language(message): return error("Please remove abusive or inappropriate language before sending this message.", 400)
    if contains_personal_contact_details(message): return error("For your privacy, phone numbers and email addresses cannot be shared in student chats.", 400)
    if file_url and not trusted_cloudinary_media(file_url, media_type): return error("Only images and videos uploaded through GIG INDIA can be shared", 400)
    if not file_url and media_type: return error("Upload an image or video before sending it", 400)
    conv = await db.studentconversations.find_one({"_id": oid(conversation_id), "members": user["_id"], "status": "accepted"})
    if not conv: return error("Only accepted members can send messages in this student chat", 403)
    receiver = next((member for member in conv["members"] if member != user["_id"]), None); now = now_utc()
    saved = {"_id": ObjectId(), "conversation": conv["_id"], "sender": user["_id"], "receiver": receiver, "message": message, "fileUrl": file_url, "mediaType": media_type, "isRead": False, "createdAt": now, "updatedAt": now}
    await db.messages.insert_one(saved); await db.studentconversations.update_one({"_id": conv["_id"]}, {"$set": {"updatedAt": now}})
    saved["sender"] = await _user(db, user["_id"], MEMBER_FIELDS)
    sio = getattr(request.app.state, "sio", None)
    if sio: await sio.emit("studentChatMessage", clean(saved), room=f"student-chat:{conv['_id']}")
    return response(saved, 201)


@router.get("/reviews/user/{user_id}")
async def user_reviews(user_id: str, request: Request, db=Depends(get_database)):
    if not is_oid(user_id): return error("Invalid user ID", 400)
    page, limit, skip = pagination(dict(request.query_params), 20, 50); filt = {"reviewee": oid(user_id)}
    total = await db.reviews.count_documents(filt); docs = await db.reviews.find(filt).sort("createdAt", -1).skip(skip).limit(limit).to_list(length=limit)
    for item in docs:
        item["reviewer"] = await _user(db, item.get("reviewer"), ["name", "college", "profilePhoto"]); item["gig"] = await db.gigs.find_one({"_id": item.get("gig")}, {"title": 1})
    return response({"reviews": docs, "page": page, "limit": limit, "total": total})


@router.get("/reviews/gig/{gig_id}")
async def gig_reviews(gig_id: str, db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    docs = await db.reviews.find({"gig": oid(gig_id)}).sort("createdAt", 1).to_list(length=1000)
    for item in docs:
        item["reviewer"] = await _user(db, item.get("reviewer"), ["name", "college", "profilePhoto"]); item["reviewee"] = await _user(db, item.get("reviewee"), ["name", "college", "profilePhoto", "rating"])
    return response(docs)


@router.post("/reviews/{gig_id}")
async def create_review(gig_id: str, request: Request, user=Depends(current_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    body = await body_json(request)
    try:
        rating_value = float(body.get("rating")); rating = int(rating_value) if rating_value.is_integer() else 0
    except (ValueError, TypeError): rating = 0
    comment = body.get("comment", "")
    if not 1 <= rating <= 5: return error("Rating must be a whole number from 1 to 5", 400)
    if not isinstance(comment, str) or len(comment.strip()) > 1000: return error("Review comment must be 1000 characters or fewer", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)}); payment = await db.payments.find_one({"gig": oid(gig_id), "status": "released"})
    if not gig: return error("Gig not found", 404)
    if gig.get("status") != "completed" or gig.get("paymentStatus") != "released" or not payment: return error("Reviews are available after the work is completed and its payment is released", 409)
    if gig.get("client") == user["_id"]: reviewee = gig.get("assignedTo")
    elif gig.get("assignedTo") == user["_id"]: reviewee = gig.get("client")
    else: return error("Only the client and assigned student can review this gig", 403)
    now = now_utc(); review = {"_id": ObjectId(), "gig": gig["_id"], "reviewer": user["_id"], "reviewee": reviewee, "rating": rating, "comment": comment.strip(), "createdAt": now, "updatedAt": now}
    try: await db.reviews.insert_one(review)
    except Exception as exc:
        if getattr(exc, "code", None) == 11000: return error("You have already reviewed this gig", 409)
        raise
    summary = await db.reviews.aggregate([{"$match": {"reviewee": reviewee}}, {"$group": {"_id": "$reviewee", "rating": {"$avg": "$rating"}, "totalReviews": {"$sum": 1}}}]).to_list(length=1)
    if summary: await db.users.update_one({"_id": reviewee}, {"$set": {"rating": math.floor(summary[0]["rating"] * 10 + 0.5) / 10, "totalReviews": summary[0]["totalReviews"]}})
    return response({"message": "Review submitted", "review": review}, 201)


@router.post("/support")
async def support(request: Request):
    body = await body_json(request); name = str(body.get("name") or "").strip(); email = str(body.get("email") or "").strip().lower(); role = body.get("role"); topic = body.get("topic"); message = str(body.get("message") or "").strip()
    problems = []
    if not 2 <= len(name) <= 100: problems.append({"msg": "Name must be between 2 and 100 characters", "path": "name", "location": "body"})
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email): problems.append({"msg": "Enter a valid email address", "path": "email", "location": "body"})
    if role not in {"student", "client"}: problems.append({"msg": "Choose student or client", "path": "role", "location": "body"})
    if topic not in {"Account access", "Gig or proposal", "Private chat", "Other"}: problems.append({"msg": "Choose a support topic", "path": "topic", "location": "body"})
    if not 15 <= len(message) <= 4000: problems.append({"msg": "Message must be between 15 and 4000 characters", "path": "message", "location": "body"})
    if problems: return response({"message": "Please check the form and try again", "errors": problems}, 400)
    try: await send_support_email({"name": name, "email": email, "role": role, "topic": topic, "message": message})
    except Exception: return error("Email support is temporarily unavailable. Please try again later.", 503)
    return response({"message": "Your message has been sent to GIG INDIA Support"}, 202)


@router.get("/payments/mine")
async def my_payments(user=Depends(current_user), db=Depends(get_database)):
    filt = {"student": user["_id"]} if user.get("role") == "student" else {"client": user["_id"]} if user.get("role") == "client" else None
    if filt is None: return error("Payment history is available to students and clients", 403)
    docs = await db.payments.find(filt, {"gig": 1, "totalAmount": 1, "platformFee": 1, "studentAmount": 1, "status": 1, "mode": 1, "razorpayPaymentId": 1, "createdAt": 1, "paidAt": 1, "clientClosedAt": 1, "releasedAt": 1, "refundedAt": 1}).sort("createdAt", -1).to_list(length=1000)
    for item in docs: item["gig"] = await db.gigs.find_one({"_id": item.get("gig")}, {"title": 1, "category": 1, "status": 1})
    return response(docs)


@router.post("/payments/create-order")
async def create_payment_order(request: Request, user=Depends(current_user), db=Depends(get_database)):
    body = await body_json(request); gig_id = body.get("gigId")
    if not is_oid(gig_id): return error("A valid gigId is required", 400)
    if user.get("role") != "client": return error("Only clients can pay for a gig", 403)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if gig.get("client") != user["_id"]: return error("Only this gig's client can pay", 403)
    if not gig.get("assignedTo") or gig.get("status") != "submitted" or gig.get("paymentStatus") != "pending": return error("The assigned student must submit the work before the client can pay", 409)
    student = await db.users.find_one({"_id": gig["assignedTo"]}, {"role": 1})
    if not student or student.get("role") != "student": return error("The assigned student account is unavailable", 409)
    mode, key_id, _ = get_razorpay_config()
    existing = await db.payments.find_one({"gig": gig["_id"], "status": {"$nin": ["released", "refunded"]}})
    if existing:
        if existing.get("status") == "created":
            if existing.get("mode", "live") != mode: return error("This order belongs to a different Razorpay mode. Do not retry it in the current environment.", 409)
            return response({"orderId": existing["razorpayOrderId"], "amount": round(existing["totalAmount"] * 100), "currency": "INR", "keyId": key_id, "mode": mode})
        return error(f"This gig already has a payment in {existing.get('status')} status", 409)
    total = float(gig.get("agreedAmount") or gig.get("budget") or 0)
    if not math.isfinite(total) or total <= 0: return error("Gig budget is invalid", 400)
    order = await razorpay_request("POST", "/orders", {"amount": paise(total), "currency": "INR", "receipt": f"gig_{gig['_id']}", "partial_payment": False, "notes": {"gigId": str(gig["_id"])}})
    now = now_utc(); fee = math.floor(total * 0.10 + 0.5); payment = {"_id": ObjectId(), "gig": gig["_id"], "client": user["_id"], "student": gig["assignedTo"], "totalAmount": total, "platformFee": fee, "studentAmount": total-fee, "razorpayOrderId": order["id"], "razorpayPaymentId": "", "paidAt": None, "clientClosedAt": None, "razorpayTransferId": "", "razorpayRefundId": "", "status": "created", "mode": mode, "autoReleaseAt": None, "adminHold": False, "adminHoldReason": "", "adminHeldBy": None, "adminHeldAt": None, "adminHoldClearedAt": None, "releasedAt": None, "refundedAt": None, "statusBeforeProcessing": "", "operationStartedAt": None, "createdAt": now, "updatedAt": now}
    await db.payments.insert_one(payment); await db.gigs.update_one({"_id": gig["_id"]}, {"$set": {"razorpayOrderId": order["id"], "updatedAt": now}})
    return response({"orderId": order["id"], "amount": order.get("amount", paise(total)), "currency": order.get("currency", "INR"), "keyId": key_id, "mode": mode})


@router.post("/payments/verify")
async def verify_payment(request: Request, user=Depends(current_user), db=Depends(get_database)):
    body = await body_json(request); order_id = body.get("razorpayOrderId"); payment_id = body.get("razorpayPaymentId"); signature = body.get("razorpaySignature")
    if not all(isinstance(x, str) and x for x in (order_id, payment_id, signature)): return error("Razorpay order, payment, and signature are required", 400)
    mode, _, secret = get_razorpay_config(); payment = await db.payments.find_one({"razorpayOrderId": order_id})
    if not payment: return error("Payment order not found", 404)
    if payment.get("client") != user["_id"]: return error("Only the client who created the order can verify it", 403)
    if payment.get("razorpayPaymentId") and payment["razorpayPaymentId"] != payment_id: return error("This order already has a different captured payment recorded. Contact GIG INDIA support before retrying.", 409)
    if payment.get("mode", "live") != mode: return error("This payment belongs to a different Razorpay mode. Use the matching environment to continue.", 409)
    expected = hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature): return error("Invalid payment signature", 400)
    if payment.get("status") == "escrowed": return response({"mode": mode, "message": "Payment is already recorded. The client must close the project before an admin can approve payout."})
    if payment.get("status") not in {"created", "paid"}: return error(f"Payment cannot be verified in {payment.get('status')} status", 409)
    gateway = await razorpay_request("GET", f"/payments/{payment_id}")
    if gateway.get("order_id") != order_id or gateway.get("amount") != paise(payment["totalAmount"]): return error("Razorpay payment does not match this order", 400)
    if gateway.get("status") != "captured": return error("Payment is not captured yet. Do not submit work until it is captured.", 409)
    now = now_utc(); await db.payments.update_one({"_id": payment["_id"]}, {"$set": {"razorpayPaymentId": payment_id, "paidAt": now, "status": "paid", "autoReleaseAt": None, "updatedAt": now}}); await db.gigs.update_one({"_id": payment["gig"]}, {"$set": {"paymentStatus": "paid", "updatedAt": now}})
    gig = await db.gigs.find_one({"_id": payment["gig"]}); client = await db.users.find_one({"_id": payment["client"]}, {"whatsappNumber": 1})
    if client and client.get("whatsappNumber") and gig: await send_whatsapp(client["whatsappNumber"], whatsapp_text("paymentEscrowed", gig.get("title", ""), payment["totalAmount"]))
    message = "Test payment recorded. No real money moved; payout will be simulated after the client closes the project and an admin approves it." if mode == "test" else "Payment received in the GIG INDIA Razorpay account. The client can now close the project; an admin must approve the student payout."
    return response({"mode": mode, "message": message})


@router.post("/payments/close/{gig_id}")
async def close_project(gig_id: str, user=Depends(current_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if gig.get("client") != user["_id"]: return error("Only this gig's client can close the project", 403)
    if gig.get("status") != "submitted" or gig.get("paymentStatus") not in {"paid", "escrowed"}: return error("The student must submit work and the client payment must be recorded before closing the project", 409)
    now = now_utc(); payment = await db.payments.find_one_and_update({"gig": gig["_id"], "status": {"$in": ["paid", "escrowed"]}, "clientClosedAt": None}, {"$set": {"clientClosedAt": now, "autoReleaseAt": None, "updatedAt": now}}, return_document=True)
    if not payment: return error("The payment is already closed or awaiting admin review", 409)
    closed = await db.gigs.find_one_and_update({"_id": gig["_id"], "client": user["_id"], "status": "submitted", "paymentStatus": {"$in": ["paid", "escrowed"]}}, {"$set": {"status": "pending-admin-approval", "clientClosedAt": now, "closedAt": now, "updatedAt": now}}, return_document=True)
    if not closed:
        await db.payments.update_one({"_id": payment["_id"], "clientClosedAt": now}, {"$set": {"clientClosedAt": None}})
        return error("Project status changed. Refresh the page and try again.", 409)
    return response({"mode": payment.get("mode", "live"), "message": "Project closed. GIG INDIA admin approval is now required before the student's 90% payout is released.", "studentAmount": payment["studentAmount"], "platformFee": payment["platformFee"], "gig": closed})


@router.post("/payments/dispute/{gig_id}")
async def dispute_payment(gig_id: str, request: Request, user=Depends(current_user), db=Depends(get_database)):
    if not is_oid(gig_id): return error("Invalid gig ID", 400)
    reason = (await body_json(request)).get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 2000: return error("A dispute reason of 1–2000 characters is required", 400)
    gig = await db.gigs.find_one({"_id": oid(gig_id)})
    if not gig: return error("Gig not found", 404)
    if user["_id"] not in [gig.get("client"), gig.get("assignedTo")]: return error("Only the client or assigned student can dispute this gig", 403)
    if gig.get("status") != "submitted" or gig.get("paymentStatus") not in {"paid", "escrowed"}: return error("Only submitted work with a recorded payment can be disputed", 409)
    payment = await db.payments.find_one_and_update({"gig": gig["_id"], "status": {"$in": ["paid", "escrowed"]}}, {"$set": {"status": "disputed", "autoReleaseAt": None, "updatedAt": now_utc()}}, return_document=True)
    if not payment: return error("Payment is no longer available to dispute", 409)
    now = now_utc(); await db.gigs.update_one({"_id": gig["_id"]}, {"$set": {"status": "disputed", "disputedAt": now, "disputeReason": reason.strip(), "updatedAt": now}})
    return response({"message": "Dispute opened; payout is paused for admin review", "gigId": gig["_id"]}, 201)

