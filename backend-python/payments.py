from __future__ import annotations

import logging
import math
import os
from datetime import timedelta
from typing import Any

import httpx
from bson import ObjectId
from pymongo import ReturnDocument

from common import now_utc, oid
from providers import send_whatsapp, whatsapp_text
from storage import get_database

logger = logging.getLogger("gigindia.payments")


class PaymentFailure(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def get_razorpay_config() -> tuple[str, str, str]:
    mode = os.getenv("PAYMENT_MODE", "test").strip()
    if mode not in {"test", "live"}:
        raise PaymentFailure("PAYMENT_MODE must be set to test or live", 503)
    key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    expected_prefix = "rzp_test_" if mode == "test" else "rzp_live_"
    if not key_id.startswith(expected_prefix) or not key_secret:
        raise PaymentFailure(f"Configure a Razorpay {mode} Key ID and secret before using payments", 503)
    return mode, key_id, key_secret


def assert_payment_mode(payment: dict[str, Any]) -> str:
    mode, _, _ = get_razorpay_config()
    recorded_mode = payment.get("mode") or "live"
    if recorded_mode != mode:
        raise PaymentFailure(
            f"This {recorded_mode} payment cannot be processed while Razorpay is configured for {mode} mode",
            409,
        )
    return mode


async def razorpay_request(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    _, key_id, key_secret = get_razorpay_config()
    async with httpx.AsyncClient(base_url="https://api.razorpay.com/v1", auth=(key_id, key_secret), timeout=20) as client:
        result = await client.request(method, path, json=payload)
    if not result.is_success:
        status_code = 502 if result.status_code >= 500 else 400
        logger.error("Razorpay request failed: %s %s (HTTP %s)", method, path, result.status_code)
        raise PaymentFailure("Payment could not be processed. Please retry or contact support.", status_code)
    if not result.content:
        return {}
    try:
        data = result.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def paise(amount: Any) -> int:
    return math.floor(float(amount) * 100 + 0.5)


async def refresh_student_earnings(student_id: ObjectId) -> None:
    db = get_database()
    summary = await db.payments.aggregate([
        {"$match": {"student": student_id, "status": "released", "mode": {"$ne": "test"}}},
        {"$group": {"_id": "$student", "total": {"$sum": "$studentAmount"}}},
    ]).to_list(length=1)
    await db.users.update_one({"_id": student_id}, {"$set": {"totalEarnings": summary[0]["total"] if summary else 0}})


async def finalize_release(payment: dict[str, Any]) -> dict[str, Any] | None:
    db = get_database()
    released_at = now_utc()
    gig_before = await db.gigs.find_one({"_id": payment["gig"]}, {"closedAt": 1, "clientClosedAt": 1, "completedAt": 1})
    next_payment = await db.payments.find_one_and_update(
        {"_id": payment["_id"], "status": "releasing"},
        {"$set": {
            "status": "released",
            "releasedAt": released_at,
            "autoReleaseAt": None,
            "adminHold": False,
            "adminHoldClearedAt": released_at if payment.get("adminHold") else payment.get("adminHoldClearedAt"),
            "statusBeforeProcessing": "",
            "operationStartedAt": None,
            "updatedAt": released_at,
        }},
        return_document=ReturnDocument.AFTER,
    )
    if not next_payment:
        return None
    closed_at = payment.get("clientClosedAt") or (gig_before or {}).get("clientClosedAt") or (gig_before or {}).get("closedAt") or released_at
    await db.gigs.update_one(
        {"_id": payment["gig"]},
        {"$set": {
            "status": "completed",
            "paymentStatus": "released",
            "completedAt": released_at,
            "closedAt": closed_at,
            "updatedAt": released_at,
        }},
    )
    await refresh_student_earnings(payment["student"])
    student = await db.users.find_one({"_id": payment["student"]}, {"whatsappNumber": 1})
    if payment.get("mode") != "test" and student and student.get("whatsappNumber"):
        await send_whatsapp(student.get("whatsappNumber"), whatsapp_text("paymentReceived", payment.get("studentAmount", 0)))
    return next_payment


async def release_held_payment(payment_id: ObjectId, allow_disputed: bool = False, override_admin_hold: bool = False) -> dict[str, Any]:
    db = get_database()
    payment = await db.payments.find_one({"_id": payment_id})
    if not payment:
        raise PaymentFailure("Payment not found", 404)
    mode = assert_payment_mode(payment)
    if payment.get("adminHold") and not override_admin_hold:
        raise PaymentFailure("An admin has placed this payment on hold", 409)

    if payment.get("status") == "released":
        gig = await db.gigs.find_one({"_id": payment["gig"]}, {"closedAt": 1, "clientClosedAt": 1, "completedAt": 1})
        closed_at = payment.get("clientClosedAt") or (gig or {}).get("clientClosedAt") or (gig or {}).get("closedAt") or payment.get("releasedAt") or (gig or {}).get("completedAt") or now_utc()
        await db.gigs.update_one(
            {"_id": payment["gig"]},
            {"$set": {
                "status": "completed", "paymentStatus": "released",
                "completedAt": (gig or {}).get("completedAt") or payment.get("releasedAt") or closed_at,
                "closedAt": closed_at,
                "clientClosedAt": (gig or {}).get("clientClosedAt") or payment.get("clientClosedAt") or closed_at,
                "updatedAt": now_utc(),
            }},
        )
        await refresh_student_earnings(payment["student"])
        return {"payment": payment, "alreadyReleased": True, "payoutPending": False}

    eligible = {"paid", "escrowed", "disputed"} if allow_disputed else {"paid", "escrowed"}
    prior_status = payment.get("status")
    if prior_status not in eligible:
        raise PaymentFailure("Payment is not eligible for release", 409)
    claim_query: dict[str, Any] = {"_id": payment_id, "status": prior_status}
    if not override_admin_hold:
        claim_query["adminHold"] = {"$ne": True}
    claimed = await db.payments.find_one_and_update(
        claim_query,
        {"$set": {"status": "releasing", "statusBeforeProcessing": prior_status, "operationStartedAt": now_utc(), "updatedAt": now_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        latest = await db.payments.find_one({"_id": payment_id})
        if latest and latest.get("status") == "released":
            return {"payment": latest, "alreadyReleased": True, "payoutPending": False}
        raise PaymentFailure("Payment release is already being processed", 409)

    try:
        if mode == "test":
            released = await finalize_release(payment)
            if not released:
                raise RuntimeError("Test payout could not be recorded")
            return {"payment": released, "alreadyReleased": False, "payoutPending": False}

        if not payment.get("razorpayPaymentId"):
            raise PaymentFailure("Razorpay payment ID is missing; admin review is required", 409)
        student = await db.users.find_one({"_id": payment["student"]}, {"razorpayAccountId": 1, "role": 1})
        account_id = (student or {}).get("razorpayAccountId")
        if not student or student.get("role") != "student" or not account_id:
            raise PaymentFailure("The student needs an active Razorpay Route linked account before payout can be approved", 409)

        transfer = None
        if payment.get("razorpayTransferId"):
            transfer = await razorpay_request("GET", f"/transfers/{payment['razorpayTransferId']}")
            if transfer.get("status") == "failed" or transfer.get("transfer_status") == "failed":
                transfer = None
        if not transfer:
            transfer_collection = await razorpay_request("GET", f"/payments/{payment['razorpayPaymentId']}/transfers")
            transfers = transfer_collection.get("items") or []
            active = [item for item in transfers if item.get("status") != "failed" and item.get("transfer_status") != "failed"]
            transfer = next((
                item for item in active
                if item.get("recipient") == account_id and item.get("amount") == paise(payment["studentAmount"])
            ), None)
            if not transfer and active:
                raise PaymentFailure("A different Route transfer already exists for this payment; admin review is required", 409)
        if not transfer:
            created = await razorpay_request("POST", f"/payments/{payment['razorpayPaymentId']}/transfers", {
                "transfers": [{
                    "account": account_id,
                    "amount": paise(payment["studentAmount"]),
                    "currency": "INR",
                    "on_hold": False,
                    "notes": {"gigId": str(payment["gig"]), "paymentId": str(payment["_id"])},
                }]
            })
            created_items = created.get("items") or []
            transfer = next((item for item in created_items if item.get("recipient") == account_id), None) or (created_items[0] if created_items else None)
        elif transfer.get("recipient") != account_id or transfer.get("amount") != paise(payment["studentAmount"]):
            raise PaymentFailure("The existing Route transfer does not match the selected student and payout amount", 409)
        elif transfer.get("on_hold") is True:
            transfer = await razorpay_request("PATCH", f"/transfers/{transfer.get('id')}", {"on_hold": False})
        if not transfer or not transfer.get("id"):
            raise RuntimeError("Razorpay did not return a transfer ID for this payout")
        transfer_status = transfer.get("status") or transfer.get("transfer_status")
        if transfer_status == "failed":
            raise PaymentFailure("Razorpay could not create the transfer. Check the linked account and retry approval.", 502)

        await db.payments.update_one(
            {"_id": payment_id, "status": "releasing"},
            {"$set": {"razorpayTransferId": transfer["id"], "operationStartedAt": None, "updatedAt": now_utc()}},
        )
        await db.gigs.update_one({"_id": payment["gig"]}, {"$set": {"status": "payout-processing", "updatedAt": now_utc()}})
        if transfer_status == "processed":
            released = await finalize_release(payment)
            if not released:
                raise RuntimeError("Razorpay processed the payout but the payment record could not be updated")
            return {"payment": released, "alreadyReleased": False, "payoutPending": False}
        processing = await db.payments.find_one({"_id": payment_id})
        return {"payment": processing, "alreadyReleased": False, "payoutPending": True}
    except Exception:
        await db.payments.update_one(
            {"_id": payment_id, "status": "releasing"},
            {"$set": {"status": prior_status, "statusBeforeProcessing": "", "operationStartedAt": None, "updatedAt": now_utc()}},
        )
        if mode == "live":
            await db.gigs.update_one(
                {"_id": payment["gig"]},
                {"$set": {"status": "pending-admin-approval" if payment.get("clientClosedAt") else "disputed", "updatedAt": now_utc()}},
            )
        raise


async def refund_payment(payment_id: ObjectId, allowed_statuses: set[str] | None = None, reason: str = "GIG INDIA admin dispute resolution") -> dict[str, Any]:
    db = get_database()
    payment = await db.payments.find_one({"_id": payment_id})
    if not payment:
        raise PaymentFailure("Payment not found", 404)
    assert_payment_mode(payment)
    if payment.get("status") == "refunded":
        return {"payment": payment, "alreadyRefunded": True}
    allowed_statuses = allowed_statuses or {"disputed"}
    prior_status = payment.get("status")
    if prior_status not in allowed_statuses:
        raise PaymentFailure("Payment is not eligible for an admin refund", 409)
    if not payment.get("razorpayPaymentId"):
        raise PaymentFailure("Razorpay payment ID is missing", 409)
    claimed = await db.payments.find_one_and_update(
        {"_id": payment_id, "status": prior_status},
        {"$set": {"status": "refunding", "statusBeforeProcessing": prior_status, "operationStartedAt": now_utc(), "updatedAt": now_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        latest = await db.payments.find_one({"_id": payment_id})
        if latest and latest.get("status") == "refunded":
            return {"payment": latest, "alreadyRefunded": True}
        raise PaymentFailure("Payment refund is already being processed", 409)
    try:
        refund_list: dict[str, Any] = {"items": []}
        try:
            refund_list = await razorpay_request("GET", f"/payments/{payment['razorpayPaymentId']}/refunds?count=100")
        except Exception:
            pass
        refund = next((
            item for item in (refund_list.get("items") or [])
            if item.get("amount") == paise(payment["totalAmount"])
            and (item.get("notes") or {}).get("gigId") == str(payment["gig"])
        ), None)
        if not refund:
            refund = await razorpay_request("POST", f"/payments/{payment['razorpayPaymentId']}/refund", {
                "amount": paise(payment["totalAmount"]),
                "reverse_all": True,
                "notes": {"gigId": str(payment["gig"]), "reason": reason[:200]},
            })
        refunded_at = now_utc()
        saved = await db.payments.find_one_and_update(
            {"_id": payment_id, "status": "refunding"},
            {"$set": {
                "status": "refunded", "refundedAt": refunded_at, "razorpayRefundId": refund.get("id", ""),
                "autoReleaseAt": None, "adminHold": False,
                "adminHoldClearedAt": refunded_at if payment.get("adminHold") else payment.get("adminHoldClearedAt"),
                "statusBeforeProcessing": "", "operationStartedAt": None, "updatedAt": refunded_at,
            }},
            return_document=ReturnDocument.AFTER,
        )
        if not saved:
            raise RuntimeError("Razorpay refunded the payment but the payment record could not be updated")
        await db.gigs.update_one(
            {"_id": payment["gig"]},
            {"$set": {"status": "cancelled", "paymentStatus": "refunded", "closedAt": refunded_at, "updatedAt": refunded_at}},
        )
        return {"payment": saved, "alreadyRefunded": False}
    except Exception:
        await db.payments.update_one(
            {"_id": payment_id, "status": "refunding"},
            {"$set": {"status": prior_status, "statusBeforeProcessing": "", "operationStartedAt": None, "updatedAt": now_utc()}},
        )
        raise


async def recover_stale_payment_operations() -> None:
    db = get_database()
    cutoff = now_utc() - timedelta(minutes=5)
    cursor = db.payments.find({
        "status": {"$in": ["releasing", "refunding"]},
        "operationStartedAt": {"$lte": cutoff},
    }).limit(50)
    async for payment in cursor:
        try:
            mode = assert_payment_mode(payment)
            if payment.get("status") == "releasing":
                if mode == "test":
                    await finalize_release(payment)
                    continue
                transfer = None
                if payment.get("razorpayTransferId"):
                    transfer = await razorpay_request("GET", f"/transfers/{payment['razorpayTransferId']}")
                transfer_status = (transfer or {}).get("status") or (transfer or {}).get("transfer_status")
                if transfer_status == "processed":
                    await finalize_release(payment)
                    continue
                if transfer_status == "failed" or not transfer:
                    fallback = payment.get("statusBeforeProcessing") or "paid"
                    await db.payments.update_one(
                        {"_id": payment["_id"], "status": "releasing"},
                        {"$set": {"status": fallback, "statusBeforeProcessing": "", "operationStartedAt": None, "razorpayTransferId": "", "updatedAt": now_utc()}},
                    )
                    await db.gigs.update_one(
                        {"_id": payment["gig"]},
                        {"$set": {"status": "pending-admin-approval" if payment.get("clientClosedAt") else "disputed", "updatedAt": now_utc()}},
                    )
                    continue
                await db.payments.update_one({"_id": payment["_id"], "status": "releasing"}, {"$set": {"operationStartedAt": None}})
                continue
            if payment.get("status") == "refunding" and payment.get("razorpayPaymentId"):
                refunds = await razorpay_request("GET", f"/payments/{payment['razorpayPaymentId']}/refunds?count=100")
                refund = next((
                    item for item in (refunds.get("items") or [])
                    if item.get("amount") == paise(payment["totalAmount"])
                    and (item.get("notes") or {}).get("gigId") == str(payment["gig"])
                ), None)
                if refund:
                    refunded_at = now_utc()
                    updated = await db.payments.find_one_and_update(
                        {"_id": payment["_id"], "status": "refunding"},
                        {"$set": {
                            "status": "refunded", "refundedAt": refunded_at, "razorpayRefundId": refund.get("id", ""),
                            "autoReleaseAt": None, "adminHold": False,
                            "adminHoldClearedAt": refunded_at if payment.get("adminHold") else payment.get("adminHoldClearedAt"),
                            "statusBeforeProcessing": "", "operationStartedAt": None, "updatedAt": refunded_at,
                        }},
                        return_document=ReturnDocument.AFTER,
                    )
                    if updated:
                        await db.gigs.update_one(
                            {"_id": payment["gig"]},
                            {"$set": {"status": "cancelled", "paymentStatus": "refunded", "closedAt": refunded_at, "updatedAt": refunded_at}},
                        )
                    continue
            fallback = payment.get("statusBeforeProcessing") or "disputed"
            await db.payments.update_one(
                {"_id": payment["_id"], "status": payment.get("status"), "operationStartedAt": payment.get("operationStartedAt")},
                {"$set": {"status": fallback, "statusBeforeProcessing": "", "operationStartedAt": None, "updatedAt": now_utc()}},
            )
        except Exception as exc:
            logger.error("Stale payment operation recovery failed: %s", exc.__class__.__name__)


async def process_payment_maintenance() -> None:
    await recover_stale_payment_operations()
    db = get_database()
    cursor = db.payments.find({
        "status": "releasing",
        "$or": [{"mode": "live"}, {"mode": {"$exists": False}}],
        "razorpayTransferId": {"$exists": True, "$ne": ""},
    }).limit(50)
    async for payment in cursor:
        try:
            transfer = await razorpay_request("GET", f"/transfers/{payment['razorpayTransferId']}")
            status = transfer.get("status") or transfer.get("transfer_status")
            if status == "processed":
                await finalize_release(payment)
            elif status == "failed":
                fallback = payment.get("statusBeforeProcessing") or "paid"
                await db.payments.update_one(
                    {"_id": payment["_id"], "status": "releasing"},
                    {"$set": {"status": fallback, "statusBeforeProcessing": "", "operationStartedAt": None, "razorpayTransferId": "", "updatedAt": now_utc()}},
                )
                await db.gigs.update_one(
                    {"_id": payment["gig"]},
                    {"$set": {"status": "pending-admin-approval" if payment.get("clientClosedAt") else "disputed", "updatedAt": now_utc()}},
                )
        except Exception as exc:
            logger.error("Payout status check failed: %s", exc.__class__.__name__)
