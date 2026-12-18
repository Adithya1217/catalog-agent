"""Authorize checkout in the catalog and use payments-service for order state."""

import os
import re
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlsplit
from uuid import UUID

import requests
import razorpay
from fastapi import HTTPException
from razorpay.errors import SignatureVerificationError
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

import audit
import negotiate
from deployment import PAYMENTS_ORIGIN, operator_checkout
from models import CatalogItem, CheckoutIntent, Mandate

# Merchant-approved prices per sellable unit, paired with the merchant's categories.
# Raw SKU names survive reseeding and enrichment. Unlisted SKUs are browse-only.
MERCHANT_OFFERS = {
    "Blue Ball Pen (Pack of 10)": (4500, "stationery/writing"),
    "A4 Notebook 200pg Ruled": (8500, "stationery/notebooks"),
    "sticky notes asstd colors": (12000, "stationery/organization"),  # Four ₹30 pads.
    "STAPLER SMALL NO.10": (6000, "stationery/organization"),
    "Whiteboard Markers (set of 4)": (12000, "stationery/writing"),
    "gel pen 0.5mm blk": (1500, "stationery/writing"),
    "File Folder A4": (1800, "stationery/organization"),
    "Highlighter Neon Set/5": (9000, "stationery/writing"),
    "Wooden Desk Organiser": (35000, "stationery/organization"),
    "correction tape 5mm": (3500, "stationery/writing"),
    "Glue Stick 15g (Dozen)": (9600, "stationery/adhesives"),  # Twelve ₹8 sticks.
    'Scissors 8"': (5500, "stationery/office supplies"),
    "rubber bands (pack)": (2500, "stationery/organization"),
}


def offer_for(item: CatalogItem, quantity: int, discount: Decimal) -> tuple[dict, int, str]:
    merchant_offer = MERCHANT_OFFERS.get(item.raw_name)
    if merchant_offer is None:
        raise HTTPException(422, "No merchant-approved checkout price for this item")
    unit_paise, category = merchant_offer
    result = negotiate.evaluate_offer(unit_paise / 100, quantity, float(discount))
    subtotal = unit_paise * quantity
    if result["approved"]:
        subtotal = int((Decimal(subtotal) * (1 - discount / 100)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP,
        ))
    result["final_price"] = subtotal / 100
    return result, subtotal, category


def owned_mandate(db: Session, mandate_id: int, agent_id: str) -> Mandate:
    mandate = db.get(Mandate, mandate_id)
    if mandate is None or mandate.agent_id != agent_id:
        raise HTTPException(403, "Mandate is unavailable for this buyer")
    return mandate


def authorize(db: Session, mandate: Mandate, item: CatalogItem, quantity: int, discount: Decimal) -> int:
    reason = None
    if mandate.status != "active":
        reason = "Mandate is not active"
    else:
        result, amount, category = offer_for(item, quantity, discount)
        scope = mandate.category_scope
        if scope and not any(category == entry or category.startswith(entry + "/") for entry in scope):
            reason = "Item category not covered by mandate"
        elif not result["approved"]:
            reason = "Requested discount violates merchant rules"
        else:
            cap = Decimal(str(mandate.spend_cap)) * 100
            if not cap.is_finite() or amount > cap:
                reason = "Mandate spend cap exceeded"

    if reason:
        audit.log_event(
            actor="buyer_agent", action="mandate_check", decision="blocked", reason=reason,
            reasoning_basis="blocked-mandate-violation", linked_entity_type="mandate",
            linked_entity_id=mandate.id, db=db,
        )
        raise HTTPException(403, reason)
    if amount < 100:
        raise HTTPException(422, "Checkout requires at least 100 paise")
    return amount


def verify_checkout_signature(order_id: str, payment_id: str, signature: str) -> None:
    key_id = os.environ.get("RAZORPAY_KEY_ID", "")
    secret = os.environ.get("RAZORPAY_KEY_SECRET", "")
    if not re.fullmatch(r"rzp_test_[A-Za-z0-9]+", key_id) or not secret:
        raise HTTPException(503, "Razorpay Test Mode verification is unavailable")
    client = razorpay.Client(auth=(key_id, secret))
    try:
        client.utility.verify_payment_signature({
            "razorpay_order_id": order_id,
            "razorpay_payment_id": payment_id,
            "razorpay_signature": signature,
        })
    except SignatureVerificationError:
        raise HTTPException(400, "Invalid Razorpay payment signature") from None


class PaymentsService:
    def __init__(self):
        if operator_checkout():
            self.url = PAYMENTS_ORIGIN
            return
        url = os.environ.get("PAYMENTS_SERVICE_URL", "").rstrip("/")
        try:
            target = urlsplit(url)
            valid = (
                target.scheme in {"http", "https"} and target.hostname
                and target.hostname.lower().rstrip(".") != "payments-service-dp3k.onrender.com"
                and target.username is None and target.password is None
                and not (target.path or target.query or target.fragment)
                and (target.port is None or target.port > 0)
            )
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(503, "Configure the trusted full payments-service URL")
        self.url = url

    def request(self, method: str, path: str, *, key=None, order=None) -> tuple[int, dict]:
        headers = {"Idempotency-Key": key} if key else {}
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(
                    method, self.url + path, headers=headers, json=order,
                    timeout=(3, 8), allow_redirects=False,
                )
            body = response.json()
        except (requests.RequestException, ValueError):
            raise HTTPException(503, "Payments service unavailable. Retry the same checkout.") from None
        if not isinstance(body, dict):
            raise HTTPException(502, "Invalid payments service response")
        return response.status_code, body


def check_terms(intent: CheckoutIntent, terms: dict) -> None:
    if any(getattr(intent, name) != value for name, value in terms.items()):
        raise HTTPException(409, "Checkout ID already belongs to different terms")


def store_intent(db: Session, checkout_id: str, terms: dict, amount: int, service_url: str) -> CheckoutIntent:
    # Commit the key binding before sending traffic. Concurrent callers converge on one row.
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(insert(CheckoutIntent).values(
        id=checkout_id, **terms, amount_paise=amount, service_url=service_url,
    ).on_conflict_do_nothing(index_elements=[CheckoutIntent.id]))
    db.commit()
    intent = db.get(CheckoutIntent, checkout_id)
    check_terms(intent, terms)
    return intent


def customer_id(intent: CheckoutIntent) -> str:
    return f"catalog-agent:{intent.agent_id}:{intent.mandate_id}"


def read_order(service: PaymentsService, intent: CheckoutIntent) -> dict:
    status, body = service.request("GET", f"/orders/{intent.order_id}")
    if status >= 500:
        raise HTTPException(503, "Payments service unavailable. Retry the same checkout.")
    state = body.get("status")
    attempt = body.get("latest_payment_attempt", {})
    if (
        status != 200 or body.get("id") != intent.order_id
        or body.get("customer_id") != customer_id(intent)
        or type(body.get("amount_paise")) is not int or body["amount_paise"] != intent.amount_paise
        or body.get("currency") != "INR" or state not in ("PENDING", "AWAITING_PAYMENT", "PAID", "CANCELLED")
        or not isinstance(attempt, dict)
    ):
        raise HTTPException(502, "Could not verify the payments service order")
    order = {"id": intent.order_id, "status": state, "amount_paise": intent.amount_paise, "currency": "INR"}
    if state in ("AWAITING_PAYMENT", "PAID"):
        provider_id = attempt.get("razorpay_order_id")
        if (
            attempt.get("status") != "LINKED" or not isinstance(provider_id, str)
            or not re.fullmatch(r"order_[A-Za-z0-9]+", provider_id)
        ):
            raise HTTPException(502, "Could not verify a linked Razorpay order")
        order["razorpay_order_id"] = provider_id
    elif state == "PENDING":
        attempt_status = attempt.get("status")
        if attempt_status not in (None, "INITIATING", "UNKNOWN", "FAILED"):
            raise HTTPException(502, "Could not verify payment attempt status")
        order["attempt_status"] = attempt_status
    return order


def advance(service: PaymentsService, db: Session, intent: CheckoutIntent, *, start: bool) -> dict:
    # Keep the saved intent and keys bound to the same service during recovery.
    if intent.service_url != service.url:
        raise HTTPException(409, "Checkout belongs to a different payments service")
    key = f"catalog-agent:checkout:{intent.id}"
    if not intent.order_id:
        if not start:
            return {"status": "PENDING"}
        status, body = service.request("POST", "/orders", key=f"{key}:create", order={
            "amount_paise": intent.amount_paise, "currency": "INR",
            "customer_id": customer_id(intent),
        })
        if status == 409 and body.get("error") == "idempotency_request_in_flight":
            return {"status": "PENDING"}
        if status >= 500:
            raise HTTPException(503, "Payments service unavailable. Retry the same checkout.")
        try:
            order_id = str(UUID(body["id"])) if status == 201 else None
        except (TypeError, KeyError, ValueError, AttributeError):
            order_id = None
        if order_id is None:
            raise HTTPException(502, "Could not create the payments service order")
        intent.order_id = order_id
        db.commit()

    order = read_order(service, intent)
    if start and order["status"] == "PENDING" and order["attempt_status"] is None:
        status, _ = service.request("POST", f"/orders/{intent.order_id}/pay", key=f"{key}:pay")
        # A concurrent capture or a cached 202 can leave this response behind GET.
        order = read_order(service, intent)
        if order["status"] == "PENDING" and order["attempt_status"] is None and status not in (201, 202, 409):
            raise HTTPException(503, "Could not start payment. Retry the same checkout.")
    return order


def record_capture(db: Session, intent: CheckoutIntent) -> None:
    if intent.paid_logged:
        return
    updated = db.execute(update(CheckoutIntent).where(
        CheckoutIntent.id == intent.id, CheckoutIntent.paid_logged.is_(False),
    ).values(paid_logged=True))
    if updated.rowcount:
        audit.log_event(
            actor="merchant_system", action="payment", decision="approved",
            reason="Payments service confirmed capture", linked_entity_type="catalog_item",
            linked_entity_id=intent.item_id, db=db,
            log_metadata={"order_id": intent.order_id, "amount_paise": intent.amount_paise},
        )
    else:
        db.rollback()
