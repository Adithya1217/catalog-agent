"""Catalog checkout tests with a disposable SQLite DB and a scripted upstream."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import checkout
import demo_agent
import main
import payment
from models import AuditLog, Base, CatalogItem, CheckoutIntent, Mandate


KEY = {"X-API-Key": "local-catalog-test"}
AGENT = "demo-buyer-agent-01"
SERVICE = "http://127.0.0.1:8001"
ORDER = "956e6c37-8d70-4e63-a559-39524ba31e1e"


class CatalogCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        engine = create_engine("sqlite:///" + str(Path(self.temp.name) / "catalog.db"))
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(engine)
        Base.metadata.create_all(engine)
        with self.db() as db:
            seed = json.loads(Path("data/seed_data.json").read_text())
            db.add_all([CatalogItem(**item) for item in seed["catalog_items"]])
            db.add_all([Mandate(**mandate) for mandate in seed["mandates"]])
            db.commit()

        def get_db():
            with self.db() as db:
                yield db

        self.enterContext(patch.dict(main.app.dependency_overrides, {main.get_db: get_db}))
        self.enterContext(patch.dict(os.environ, {"API_KEY": KEY["X-API-Key"], "PAYMENTS_SERVICE_URL": SERVICE}))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.start = self.enterContext(patch.object(payment.PaymentsService, "request"))
        self.intent = {"checkout_id": str(uuid4()), "agent_id": AGENT, "mandate_id": 1, "item_id": 1, "quantity": 2}

    def post(self, **changes):
        return self.client.post("/payment", json={**self.intent, **changes}, headers=KEY)

    def status(self):
        return self.client.get(f"/payment/{self.intent['checkout_id']}", params={"agent_id": AGENT}, headers=KEY)

    def order(self, status, attempt=None):
        order = {"id": ORDER, "status": status, "customer_id": f"catalog-agent:{AGENT}:1",
                 "amount_paise": 9000, "currency": "INR"}
        if attempt is not None:
            order["latest_payment_attempt"] = {"status": attempt, "razorpay_order_id": "order_Test123" if attempt == "LINKED" else None}
        return 200, order

    def test_trusted_price_and_mandate_rejections(self):
        with self.db() as db:
            item = db.get(CatalogItem, 1)
            item.price, item.category = 0.01, "untrusted"
            db.commit()
        self.assertEqual(401, self.client.post("/payment", json=self.intent).status_code)
        with patch.dict(os.environ, {"API_KEY": ""}):
            self.assertEqual(503, self.post().status_code)
            self.assertEqual(503, self.status().status_code)
        for terms, expected in [
            ({"agreed_price": 0.01}, 422), ({"quantity": -1}, 422), ({"quantity": 10001}, 422),
            ({"requested_discount_pct": "NaN"}, 422), ({"requested_discount_pct": 1}, 403),
            ({"requested_discount_pct": 6}, 403), ({"agent_id": "someone-else"}, 403),
            ({"item_id": 15}, 422), ({"item_id": 3, "quantity": 150, "requested_discount_pct": 5}, 403),
        ]:
            with self.subTest(terms=terms):
                self.assertEqual(expected, self.post(**terms).status_code)
        with self.db() as db:
            db.get(Mandate, 1).status = "revoked"
            db.commit()
        self.assertEqual(403, self.post().status_code)
        with self.db() as db:
            mandate = db.get(Mandate, 1)
            mandate.status, mandate.category_scope = "active", ["stationery/notebooks"]
            db.commit()
        self.assertEqual(403, self.post().status_code)
        self.start.assert_not_called()
        with self.db() as db:
            db.get(Mandate, 1).category_scope = ["stationery/writing"]
            db.commit()
        self.start.side_effect = [(201, {"id": ORDER}), self.order("PENDING"), (201, {}), self.order("AWAITING_PAYMENT", "LINKED")]
        result = self.post()
        self.assertEqual(200, result.status_code, result.text)
        self.assertEqual(9000, self.start.call_args_list[0].kwargs["order"]["amount_paise"])

    def test_retry_reuses_keys_and_changed_equal_totals_are_rejected(self):
        lost = HTTPException(503, "Temporary service outage")
        self.start.side_effect = [lost, (201, {"id": ORDER}), self.order("PENDING"), lost,
                                  self.order("PENDING"), (202, {"status_url": "/ignore"}),
                                  self.order("PENDING", "UNKNOWN")]
        self.assertEqual(503, self.post().status_code)
        self.assertEqual(409, self.post(item_id=6, quantity=6).status_code)  # Same ₹90 total.
        self.assertEqual(503, self.post().status_code)
        self.assertEqual(202, self.post().status_code)
        posts = [call for call in self.start.call_args_list if call.args[0] == "POST"]
        keys = [call.kwargs["key"] for call in posts]
        self.assertEqual([keys[0], keys[0], keys[2], keys[2]], keys)
        self.assertNotEqual(keys[0], keys[2])
        self.assertEqual([(f"/orders/{ORDER}/pay", {"key": keys[2]})] * 2, [(c.args[1], c.kwargs) for c in posts[2:]])
        with self.db() as db:
            self.assertEqual(ORDER, db.get(CheckoutIntent, self.intent["checkout_id"]).order_id)

    def test_pending_polling_paid_audit_and_no_extra_pay_posts(self):
        self.start.side_effect = [
            (201, {"id": ORDER}), self.order("PENDING"), (202, {"status_url": "/ignore"}),
            self.order("PENDING", "UNKNOWN"), self.order("PENDING", "INITIATING"),
            self.order("AWAITING_PAYMENT", "LINKED"), self.order("PAID", "LINKED"),
            self.order("PAID", "LINKED"), self.order("PAID", "LINKED"),
        ]
        self.assertEqual(202, self.post().status_code)
        self.assertEqual(202, self.post().status_code)
        self.assertEqual("order_Test123", self.status().json()["order"]["razorpay_order_id"])
        with self.db() as db:
            self.assertEqual([], db.scalars(select(AuditLog)).all())
        self.assertEqual("PAID", self.status().json()["order"]["status"])
        self.assertEqual("PAID", self.status().json()["order"]["status"])
        self.assertEqual("PAID", self.post().json()["order"]["status"])
        self.assertEqual(2, sum(c.args[0] == "POST" for c in self.start.call_args_list))
        with self.db() as db:
            self.assertEqual(1, len(db.scalars(select(AuditLog)).all()))

    def test_public_demo_is_rejected_before_request(self):
        with patch.dict(os.environ, {"PAYMENTS_SERVICE_URL": "https://payments-service-dp3k.onrender.com"}):
            self.assertEqual(503, self.post().status_code)
        self.start.assert_not_called()


class CheckoutCLITests(unittest.TestCase):
    def test_human_page_opens_once_with_linked_id_then_paid_resume_stays_closed(self):
        order = {"status": "AWAITING_PAYMENT", "razorpay_order_id": "order_Test123",
                 "amount_paise": 9000, "currency": "INR"}
        pending = {"status_code": 202, "body": {"order": {"status": "PENDING"}}}
        linked = {"status_code": 200, "body": {"order": order}}
        paid = {"status_code": 200, "body": {"order": {**order, "status": "PAID"}}}
        pages = []

        @contextmanager
        def observe_page(received_order, key):
            pages.append((received_order, key))
            with original(received_order, key) as url:
                html = checkout.requests.get(url, timeout=2).text
                self.assertIn('"order_id": "order_Test123"', html)
                self.assertIn('"key": "rzp_test_Example"', html)
                self.assertNotIn("razorpay_signature", html)
                self.assertIn("Check the terminal for capture confirmation", html)
                yield url

        original = checkout._serve_checkout
        with (
            patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_test_Example"}),
            patch.object(checkout, "_catalog_request", side_effect=[pending, linked, paid, paid]) as request,
            patch.object(checkout, "_serve_checkout", observe_page),
            patch.object(checkout.webbrowser, "open") as browser,
        ):
            checkout_id = uuid4()
            self.assertEqual(paid, checkout.pay_with_checkout(SERVICE, checkout_id, AGENT, payload={}, interval=0))
            self.assertEqual(paid, checkout.pay_with_checkout(SERVICE, checkout_id, AGENT, interval=0))
            browser.assert_called_once()
            self.assertEqual(["POST", "GET", "GET", "GET"], [call.args[0] for call in request.call_args_list])
        self.assertEqual([(order, "rzp_test_Example")], pages)

    def test_repeated_model_pay_calls_issue_one_checkout(self):
        def turn(args):
            return {"candidates": [{"content": {"parts": [{"functionCall": {"name": "pay", "args": args}}]}}]}

        terms = {"item_id": 1, "quantity": 2}
        turns = [turn(terms), turn(terms.copy()), turn({**terms, "quantity": 3})]
        with (
            patch.object(demo_agent, "_call_gemini_tools", side_effect=turns),
            patch.object(demo_agent, "tool_pay", return_value={"status_code": 202, "body": {"detail": "Pending"}}) as start,
        ):
            demo_agent.run_agent("Buy blue pens", max_turns=len(turns))
        start.assert_called_once()
