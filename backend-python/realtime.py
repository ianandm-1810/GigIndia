from __future__ import annotations

from bson import ObjectId
from bson.errors import InvalidId
from socketio.exceptions import ConnectionRefusedError

from common import clean, contains_blocked_chat_language, contains_personal_contact_details, decode_token, get_chat_access, oid, trusted_cloudinary_media, now_utc
from storage import get_database


def install_socket_handlers(sio):
    @sio.event
    async def connect(sid, environ, auth):
        try:
            token = (auth or {}).get("token")
            if not token: raise ValueError("no token")
            decoded = decode_token(token)
            user_id = ObjectId(decoded["id"])
            db = get_database()
            user = await db.users.find_one({"_id": user_id}, {"password": 0, "resetPasswordToken": 0, "resetPasswordExpire": 0})
            if not user or user.get("isRemoved"): raise ValueError("user missing")
            if user.get("isSuspended"): raise ValueError("suspended")
            await sio.save_session(sid, {"user": user})
            await sio.enter_room(sid, f"user:{user_id}")
            return True
        except Exception as exc:
            message = "This account is suspended" if str(exc) == "suspended" else "User not found" if str(exc) == "user missing" else "Not authorized, token failed"
            raise ConnectionRefusedError(message)

    async def get_session_user(sid):
        session = await sio.get_session(sid)
        return session.get("user") if session else None

    async def get_gig_access(gig_id, user_id):
        db = get_database(); current = await db.users.find_one({"_id": user_id}, {"isSuspended": 1, "isRemoved": 1})
        if not current or current.get("isSuspended") or current.get("isRemoved"): return None
        gig = await db.gigs.find_one({"_id": oid(str(gig_id))})
        if not gig: return None
        is_client = gig.get("client") == user_id; is_student = gig.get("assignedTo") == user_id
        if not is_client and not is_student: return None
        return gig, is_client, get_chat_access(gig)

    @sio.on("joinRoom")
    async def join_room(sid, gig_id):
        user = await get_session_user(sid)
        result = await get_gig_access(str(gig_id), user["_id"])
        if not result: return {"ok": False, "message": "Is gig ke chat mein aapko access nahi hai"}
        if not result[2]["available"]: return {"ok": False, "message": "This project chat closed 15 days after the gig was closed", "chatAccessUntil": result[2]["expiresAt"]}
        await sio.enter_room(sid, str(gig_id))
        return {"ok": True, "chatAccess": result[2]}

    @sio.on("sendMessage")
    async def send_message(sid, data):
        try:
            user = await get_session_user(sid); data = data if isinstance(data, dict) else {}
            gig_id = str(data.get("gigId") or ""); message = data.get("message", ""); file_url = data.get("fileUrl", ""); media_type = data.get("mediaType", "")
            if not isinstance(message, str): return {"ok": False, "message": "Message must be plain text"}
            message = message.strip()
            if not message and not file_url: return {"ok": False, "message": "Message khaali hai"}
            if len(message) > 2000: return {"ok": False, "message": "Message bahut lamba hai"}
            if contains_blocked_chat_language(message): return {"ok": False, "message": "Please remove abusive or inappropriate language before sending this message."}
            if contains_personal_contact_details(message): return {"ok": False, "message": "For your privacy, phone numbers and email addresses cannot be shared in chat."}
            if file_url and media_type not in {"image", "video"}: return {"ok": False, "message": "Only uploaded images or videos can be shared here"}
            if not file_url and media_type: return {"ok": False, "message": "Upload an image or video before sending it"}
            if file_url and not trusted_cloudinary_media(file_url, media_type): return {"ok": False, "message": "This media link was not uploaded through GIG INDIA"}
            result = await get_gig_access(gig_id, user["_id"])
            if not result: return {"ok": False, "message": "Is gig ke chat mein aapko access nahi hai"}
            gig, is_client, access = result
            rooms = sio.rooms(sid)
            if gig_id not in rooms: return {"ok": False, "message": "Join this project chat before sending a message"}
            if not access["available"]: return {"ok": False, "message": "This project chat closed 15 days after the gig was closed", "chatAccessUntil": access["expiresAt"]}
            if not gig.get("assignedTo"): return {"ok": False, "message": "Gig abhi kisi student ko assign nahi hua"}
            now = now_utc(); saved = {"_id": ObjectId(), "gig": gig["_id"], "conversation": None, "sender": user["_id"], "receiver": gig["assignedTo"] if is_client else gig["client"], "message": message, "fileUrl": file_url, "mediaType": media_type, "isRead": False, "createdAt": now, "updatedAt": now}
            await get_database().messages.insert_one(saved)
            await sio.emit("receiveMessage", clean(saved), room=gig_id)
            return {"ok": True}
        except Exception:
            return {"ok": False, "message": "Message bhej nahi paye"}

    @sio.on("joinStudentChat")
    async def join_student_chat(sid, conversation_id):
        user = await get_session_user(sid)
        if user.get("role") != "student": return {"ok": False, "message": "Student accounts only"}
        conversation = await get_database().studentconversations.find_one({"_id": oid(str(conversation_id)), "members": user["_id"], "status": "accepted"})
        if not conversation: return {"ok": False, "message": "This accepted student chat is not available to your account"}
        await sio.enter_room(sid, f"student-chat:{conversation['_id']}")
        return {"ok": True}

    @sio.on("typing")
    async def typing(sid, data):
        user = await get_session_user(sid); gig_id = str((data or {}).get("gigId", ""))
        if gig_id not in sio.rooms(sid): return
        result = await get_gig_access(gig_id, user["_id"])
        if result and result[2]["available"]: await sio.emit("userTyping", clean({"gigId": gig_id, "userId": user["_id"]}), room=gig_id, skip_sid=sid)

