"""
main.py -- FastAPI app for Time & Co.'s AI-readiness layer.

Mounts static/dashboard.html and exposes the merchant-facing endpoints an
AI buyer agent talks to. Routes stay thin: real logic lives in
enrich.py / negotiate.py / payment.py / audit.py.

    GET  /catalog        (LLM-enriched, served from data/store.db)
    POST /negotiate      (LLM reasoning + hardcoded guardrails)
    POST /payment        (authorize and start checkout)
    GET  /payment/{id}   (read checkout progress)
    GET  /audit-log      (timeline feed for the dashboard)
    GET  /health         (liveness probe)

"""

from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated
from uuid import UUID
import logging
import os
import re
import secrets
from datetime import datetime

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

import audit
import negotiate
import payment
from deployment import PAYMENTS_ORIGIN, operator_checkout
from models import AuditLog, CatalogItem, CheckoutIntent, SessionLocal, init_db


logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
PRIVATE_AUDIT_ACTIONS = {"payment", "mandate_check"}


def require_api_key(x_api_key: str | None = Header(default=None)):
    """Guard for the agent-facing write endpoints. If API_KEY is unset the
    API is open (local dev); set it in any deployed environment."""
    expected = os.environ.get("API_KEY")
    if expected and not secrets.compare_digest((x_api_key or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


def require_payment_key(x_api_key: str | None = Header(default=None)):
    if os.environ.get("CHECKOUT_MODE") == "browse":
        raise HTTPException(404, "Checkout is disabled")
    if not os.environ.get("API_KEY"):
        raise HTTPException(503, "Catalog payments require a configured API key")
    require_api_key(x_api_key)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Time & Co. -- AI-Readiness Layer", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.get("/health")
def health(db: Session = Depends(get_db)):
    """Readiness checks catalog storage and the private API in operator mode."""
    try:
        db.execute(text("SELECT 1"))
        if operator_checkout():
            with httpx.Client(trust_env=False, timeout=2) as client:
                client.get(f"{PAYMENTS_ORIGIN}/health").raise_for_status()
    except (SQLAlchemyError, httpx.HTTPError):
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ok"}


if operator_checkout():
    @app.post("/webhooks/razorpay", include_in_schema=False)
    async def relay_razorpay(request: Request):
        signatures = request.headers.getlist("x-razorpay-signature")
        if len(signatures) != 1 or not re.fullmatch(r"[0-9a-fA-F]{64}", signatures[0]):
            return JSONResponse({"error": "invalid_signature"}, status_code=400)
        event_ids = request.headers.getlist("x-razorpay-event-id")
        if len(event_ids) != 1 or not re.fullmatch(r"[!-~]{1,255}", event_ids[0]):
            return JSONResponse({"error": "missing_event_id"}, status_code=400)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024 * 1024:
                return JSONResponse({"error": "malformed_event"}, status_code=400)
            body.extend(chunk)
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
                result = await client.post(f"{PAYMENTS_ORIGIN}/webhooks/razorpay", content=bytes(body), headers={
                    "Content-Type": "application/json",
                    "X-Razorpay-Signature": signatures[0],
                    "X-Razorpay-Event-Id": event_ids[0],
                })
        except httpx.RequestError:
            return JSONResponse({"error": "payments_unavailable"}, status_code=503)
        return Response(result.content, status_code=result.status_code, media_type="application/json")


@app.get("/")
def dashboard():
    """Serve the merchant's AI Activity dashboard."""
    return FileResponse("static/dashboard.html")


# ---------------------------------------------------------------------------
# GET /catalog
# ---------------------------------------------------------------------------

@app.get("/catalog")
def get_catalog(db: Session = Depends(get_db)):
    """Return Time & Co.'s AI-enriched catalog for buyer agents to browse."""
    items = db.query(CatalogItem).all()
    return [
        {
            "id": item.id,
            "name": item.raw_name,
            "description": item.clean_description or item.raw_description,
            "category": item.category,
            "tags": item.tags,
            "price": item.price,
            "checkout_price_paise": offer[0] if (offer := payment.MERCHANT_OFFERS.get(item.raw_name)) else None,
            "stock": item.stock,
            "terms": item.terms,
        }
        for item in items
    ]


# ---------------------------------------------------------------------------
# POST /negotiate
# ---------------------------------------------------------------------------

BuyerID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")]
EntityID = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class NegotiateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: BuyerID
    item_id: EntityID
    quantity: Annotated[int, Field(strict=True, ge=1, le=10000)]
    requested_discount_pct: Annotated[Decimal, Field(ge=0, le=100, allow_inf_nan=False, decimal_places=2)] = Decimal(0)


@app.post("/negotiate", dependencies=[Depends(require_api_key)])
def negotiate_offer(req: NegotiateRequest, db: Session = Depends(get_db)):
    """A buyer agent proposes terms; hardcoded guardrails decide, the LLM
    explains. Every attempt is written to the AI Activity Log."""
    item = db.get(CatalogItem, req.item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Catalog item not found")

    result, _, _ = payment.offer_for(item, req.quantity, req.requested_discount_pct)
    reason = negotiate.explain_decision(result)

    audit.log_event(
        actor="buyer_agent",
        action="negotiate_offer",
        decision="approved" if result.get("approved") else "blocked",
        reason=reason,
        reasoning_basis="rule-matched",
        linked_entity_type="catalog_item",
        linked_entity_id=item.id,
        log_metadata={"agent_id": req.agent_id, **result},
        db=db,
    )
    return result


# ---------------------------------------------------------------------------
# POST /payment
# ---------------------------------------------------------------------------

class PaymentRequest(NegotiateRequest):
    mandate_id: EntityID
    checkout_id: UUID


def checkout_response(db: Session, intent: CheckoutIntent, *, start: bool, mandate_active: bool, standard: bool = False):
    order = payment.advance(payment.PaymentsService(), db, intent, start=start)
    if order["status"] == "PAID":
        payment.record_capture(db, intent)
    elif order["status"] != "CANCELLED" and not mandate_active:
        raise HTTPException(403, "Mandate is not active")
    pending = order["status"] == "PENDING" and order.get("attempt_status") != "FAILED"
    details = {
        "checkout_id": intent.id,
        "mandate_id": intent.mandate_id,
        "item_id": intent.item_id,
        "quantity": intent.quantity,
        "requested_discount_pct": float(intent.requested_discount_pct),
        "order": order,
    }
    if standard:
        if order.get("attempt_status") == "FAILED":
            raise HTTPException(500, "Razorpay could not create this checkout order")
        if "razorpay_order_id" in order:
            details.update(order_id=order["razorpay_order_id"], amount=order["amount_paise"], currency=order["currency"])
    return JSONResponse(details, status_code=202 if pending else 200)


def authorize_checkout(req: PaymentRequest, db: Session) -> CheckoutIntent:
    mandate = payment.owned_mandate(db, req.mandate_id, req.agent_id)
    checkout_id = str(req.checkout_id)
    terms = req.model_dump(exclude={"checkout_id"})
    terms["requested_discount_pct"] = format(req.requested_discount_pct.quantize(Decimal("0.01")).copy_abs(), "f")
    intent = db.get(CheckoutIntent, checkout_id)
    if intent is not None:
        payment.check_terms(intent, terms)

    item = db.get(CatalogItem, req.item_id)
    if item is None:
        raise HTTPException(404, "Catalog item not found")
    amount = payment.authorize(db, mandate, item, req.quantity, req.requested_discount_pct)

    if intent is None:
        intent = payment.store_intent(db, checkout_id, terms, amount, payment.PaymentsService().url)
    if intent.amount_paise != amount:
        raise HTTPException(409, "Merchant price changed since this checkout started")
    return intent


@app.post("/payment", dependencies=[Depends(require_payment_key)])
def fire_payment(req: PaymentRequest, db: Session = Depends(get_db)):
    return checkout_response(db, authorize_checkout(req, db), start=True, mandate_active=True)


@app.post("/api/create-order", dependencies=[Depends(require_payment_key)])
def create_order(req: PaymentRequest, db: Session = Depends(get_db)):
    return checkout_response(db, authorize_checkout(req, db), start=True, mandate_active=True, standard=True)


def owned_checkout(db: Session, checkout_id: UUID, agent_id: str) -> CheckoutIntent:
    intent = db.get(CheckoutIntent, str(checkout_id))
    if intent is None or intent.agent_id != agent_id:
        raise HTTPException(404, "Checkout not found")
    return intent


@app.get("/payment/{checkout_id}", dependencies=[Depends(require_payment_key)])
def payment_status(checkout_id: UUID, agent_id: BuyerID, db: Session = Depends(get_db)):
    intent = owned_checkout(db, checkout_id, agent_id)
    mandate = payment.owned_mandate(db, intent.mandate_id, agent_id)
    return checkout_response(db, intent, start=False, mandate_active=mandate.status == "active")


class VerifyPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checkout_id: UUID
    agent_id: BuyerID
    razorpay_order_id: Annotated[str, Field(pattern=r"^order_[A-Za-z0-9]+$", max_length=80)]
    razorpay_payment_id: Annotated[str, Field(pattern=r"^pay_[A-Za-z0-9]+$", max_length=80)]
    razorpay_signature: Annotated[str, Field(pattern=r"^[a-fA-F0-9]{64}$")]


@app.post("/api/verify-payment", dependencies=[Depends(require_payment_key)])
def verify_payment(payload: Annotated[object, Body()] = None, db: Session = Depends(get_db)):
    try:
        req = VerifyPaymentRequest.model_validate(payload)
    except ValueError:
        raise HTTPException(400, "Missing or invalid Razorpay checkout fields") from None
    intent = owned_checkout(db, req.checkout_id, req.agent_id)
    order = payment.advance(payment.PaymentsService(), db, intent, start=False)
    expected_order = order.get("razorpay_order_id")
    if not expected_order or req.razorpay_order_id != expected_order:
        raise HTTPException(400, "Razorpay order does not match this checkout")
    payment.verify_checkout_signature(expected_order, req.razorpay_payment_id, req.razorpay_signature)
    return {"verified": True}


# ---------------------------------------------------------------------------
# GET /audit-log
# ---------------------------------------------------------------------------

@app.get("/audit-log")
def get_audit_log(db: Session = Depends(get_db)):
    """Timeline feed for the live dashboard. Polled every 2s."""
    entries = db.query(AuditLog).order_by(AuditLog.timestamp.asc()).all()
    return [
        {
            "id": e.id,
            "timestamp": e.timestamp.isoformat() if isinstance(e.timestamp, datetime) else e.timestamp,
            "actor": e.actor,
            "action": e.action,
            "decision": e.decision,
            "reason": e.reason,
            "reasoning_basis": e.reasoning_basis,
            "linked_entity_type": e.linked_entity_type if e.action not in PRIVATE_AUDIT_ACTIONS else None,
            "linked_entity_id": e.linked_entity_id if e.action not in PRIVATE_AUDIT_ACTIONS else None,
            "metadata": e.log_metadata if e.action not in PRIVATE_AUDIT_ACTIONS else None,
        }
        for e in entries
    ]
