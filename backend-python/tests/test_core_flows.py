from __future__ import annotations

import re
import hmac
import hashlib
import os
import unittest
from bson import ObjectId
from fastapi.testclient import TestClient
from unittest.mock import patch

import api_core
import api_social
import common
import main
import payments
from storage import get_database


def matches(document, query):
    for key, expected in query.items():
        if key == "$or":
            if not any(matches(document, option) for option in expected):
                return False
            continue
        actual = document.get(key)
        if isinstance(expected, dict):
            for operator, value in expected.items():
                if operator == "$ne" and actual == value:
                    return False
                if operator == "$in" and actual not in value:
                    return False
                if operator == "$gt" and not (actual is not None and actual > value):
                    return False
                if operator == "$regex" and (not isinstance(actual, str) or not re.search(value, actual)):
                    return False
        elif isinstance(actual, list):
            if expected not in actual:
                return False
        elif actual != expected:
            return False
    return True


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, specification, direction=None):
        specs = specification if isinstance(specification, list) else [(specification, direction or 1)]
        for key, order in reversed(specs):
            self.rows.sort(key=lambda item: item.get(key) or "", reverse=order < 0)
        return self

    def skip(self, count):
        self.rows = self.rows[count:]
        return self

    def limit(self, count):
        self.rows = self.rows[:count]
        return self

    async def to_list(self, length=None):
        return self.rows[:length] if length else self.rows


class Collection:
    def __init__(self):
        self.rows = []

    async def find_one(self, query, projection=None, sort=None):
        rows = [item for item in self.rows if matches(item, query)]
        if sort:
            rows = Cursor(rows).sort(sort).rows
        if not rows:
            return None
        result = dict(rows[0])
        if projection:
            excluded = {key for key, value in projection.items() if value == 0}
            included = {key for key, value in projection.items() if value == 1}
            if included:
                result = {key: result[key] for key in included | {"_id"} if key in result}
            for key in excluded:
                result.pop(key, None)
        return result

    def find(self, query, projection=None):
        rows = [dict(item) for item in self.rows if matches(item, query)]
        if projection:
            included = {key for key, value in projection.items() if value == 1}
            if included:
                rows = [{key: item[key] for key in included | {"_id"} if key in item} for item in rows]
        return Cursor(rows)

    async def count_documents(self, query, limit=None):
        total = sum(matches(item, query) for item in self.rows)
        return min(total, limit) if limit else total

    async def insert_one(self, document):
        self.rows.append(document)

    def _apply(self, document, update):
        for key, value in update.get("$set", {}).items():
            document[key] = value
        for key in update.get("$unset", {}):
            document.pop(key, None)
        for key, value in update.get("$push", {}).items():
            document.setdefault(key, []).append(value)
        for key, value in update.get("$pull", {}).items():
            document[key] = [item for item in document.get(key, []) if item != value]
        for key, value in update.get("$inc", {}).items():
            document[key] = document.get(key, 0) + value

    async def update_one(self, query, update):
        for item in self.rows:
            if matches(item, query):
                self._apply(item, update)
                return type("Result", (), {"modified_count": 1})()
        return type("Result", (), {"modified_count": 0})()

    async def update_many(self, query, update):
        count = 0
        for item in self.rows:
            if matches(item, query):
                self._apply(item, update)
                count += 1
        return type("Result", (), {"modified_count": count})()

    async def find_one_and_update(self, query, update, return_document=True):
        for item in self.rows:
            if matches(item, query):
                self._apply(item, update)
                return dict(item)
        return None

    def aggregate(self, _pipeline):
        return Cursor([])


class FakeDatabase:
    def __init__(self):
        self.users = Collection()
        self.gigs = Collection()
        self.proposals = Collection()
        self.payments = Collection()
        self.messages = Collection()
        self.reviews = Collection()
        self.studentconversations = Collection()


class CoreFlowTests(unittest.TestCase):
    def setUp(self):
        self.original_overrides = main.app.dependency_overrides.copy()
        self.original_secret = common.JWT_SECRET
        self.original_whatsapp = api_core.send_whatsapp
        self.original_email = api_core.send_email
        self.db = FakeDatabase()
        common.JWT_SECRET = "local-test-secret-do-not-use-in-production"
        api_core.send_whatsapp = self.noop_provider
        api_core.send_email = self.noop_provider
        main.app.dependency_overrides[get_database] = lambda: self.db
        self.http = TestClient(main.app)

    async def noop_provider(self, *_args, **_kwargs):
        return None

    def tearDown(self):
        self.http.close()
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(self.original_overrides)
        common.JWT_SECRET = self.original_secret
        api_core.send_whatsapp = self.original_whatsapp
        api_core.send_email = self.original_email

    def test_register_login_gig_proposal_assignment_and_submission(self):
        password = "StrongPass9!"
        client_register = self.http.post("/api/auth/register", json={
            "name": "Project Client", "email": "client@example.com", "password": password, "role": "client", "college": "Example College"
        })
        student_register = self.http.post("/api/auth/register", json={
            "name": "Project Student", "email": "student@example.com", "password": password, "role": "student", "college": "Example College"
        })
        self.assertEqual(client_register.status_code, 201)
        self.assertEqual(student_register.status_code, 201)

        login = self.http.post("/api/auth/login", json={"email": "CLIENT@example.com", "password": password})
        self.assertEqual(login.status_code, 200)
        client_token = login.json()["token"]
        student_token = student_register.json()["token"]
        self.assertEqual(self.http.get("/api/auth/me", headers={"Authorization": f"Bearer {student_token}"}).status_code, 200)

        posted = self.http.post("/api/gigs", headers={"Authorization": f"Bearer {client_token}"}, json={
            "title": "Build an API", "description": "Build a small Python API and explain the code.",
            "category": "coding", "budget": 5000, "deadline": "2026-11-10", "attachments": []
        })
        self.assertEqual(posted.status_code, 201, posted.text)
        gig_id = posted.json()["_id"]

        application = self.http.post(f"/api/proposals/{gig_id}", headers={"Authorization": f"Bearer {student_token}"}, json={
            "coverLetter": "I can build and explain this API.", "proposedAmount": 4500, "deliveryDays": 5
        })
        self.assertEqual(application.status_code, 201, application.text)
        proposal_id = application.json()["_id"]

        accepted = self.http.put(f"/api/proposals/{proposal_id}/accept", headers={"Authorization": f"Bearer {client_token}"})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(self.db.gigs.rows[0]["assignedTo"], ObjectId(student_register.json()["_id"]))

        submitted = self.http.post(f"/api/gigs/{gig_id}/submit", headers={"Authorization": f"Bearer {student_token}"}, json={
            "submissionNote": "The API is ready.", "submissionLink": "https://example.com/delivery", "submissionAttachments": []
        })
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["gig"]["status"], "submitted")

        secret = "test-razorpay-secret"
        original_payment_database = payments.get_database
        original_razorpay_request = api_social.razorpay_request
        original_social_whatsapp = api_social.send_whatsapp
        payments.get_database = lambda: self.db
        api_social.send_whatsapp = self.noop_provider
        async def fake_razorpay(method, path, _payload=None):
            if method == "POST" and path == "/orders":
                return {"id": "order_test_1", "amount": 450000, "currency": "INR"}
            if method == "GET" and path == "/payments/pay_test_1":
                return {"order_id": "order_test_1", "amount": 450000, "status": "captured"}
            raise AssertionError(f"Unexpected mocked Razorpay call: {method} {path}")
        api_social.razorpay_request = fake_razorpay
        try:
            with patch.dict(os.environ, {"PAYMENT_MODE": "test", "RAZORPAY_KEY_ID": "rzp_test_example", "RAZORPAY_KEY_SECRET": secret}):
                order = self.http.post("/api/payments/create-order", headers={"Authorization": f"Bearer {client_token}"}, json={"gigId": gig_id})
                self.assertEqual(order.status_code, 200, order.text)
                self.assertEqual(order.json()["mode"], "test")
                signature = hmac.new(secret.encode(), b"order_test_1|pay_test_1", hashlib.sha256).hexdigest()
                verified = self.http.post("/api/payments/verify", headers={"Authorization": f"Bearer {client_token}"}, json={
                    "razorpayOrderId": "order_test_1", "razorpayPaymentId": "pay_test_1", "razorpaySignature": signature
                })
                self.assertEqual(verified.status_code, 200, verified.text)
                closed = self.http.post(f"/api/payments/close/{gig_id}", headers={"Authorization": f"Bearer {client_token}"})
                self.assertEqual(closed.status_code, 200, closed.text)

                admin_id = ObjectId()
                self.db.users.rows.append({"_id": admin_id, "name": "Admin", "email": "admin@example.com", "role": "admin", "isRemoved": False})
                admin_token = common.token_for(admin_id)
                payment_id = self.db.payments.rows[0]["_id"]
                approved = self.http.post(f"/api/admin/payments/{payment_id}/approve", headers={"Authorization": f"Bearer {admin_token}"})
                self.assertEqual(approved.status_code, 200, approved.text)
                self.assertEqual(approved.json()["status"], "released")
                self.assertEqual(self.db.gigs.rows[0]["status"], "completed")
        finally:
            payments.get_database = original_payment_database
            api_social.razorpay_request = original_razorpay_request
            api_social.send_whatsapp = original_social_whatsapp


if __name__ == "__main__":
    unittest.main()
