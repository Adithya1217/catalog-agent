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
import secrets
from datetime import datetime

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

import audit
import negotiate
import payment
from models import AuditLog, CatalogItem, CheckoutIntent, SessionLocal, init_db


logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))


def require_api_key(x_api_key: str | None = Header(default=None)):
    """Guard for the agent-facing write endpoints. If API_KEY is unset the
    API is open (local dev); set it in any deployed environment."""
    expected = os.environ.get("API_KEY")
    if expected and not secrets.compare_digest((x_api_key or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


def require_payment_key(x_api_key: str | None = Header(default=None)):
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
    """Liveness/readiness probe: confirms the database is reachable."""
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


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


def checkout_response(db: Session, intent: CheckoutIntent, *, start: bool, mandate_active: bool):
    order = payment.advance(payment.PaymentsService(), db, intent, start=start)
    if order["status"] == "PAID":
        payment.record_capture(db, intent)
    elif order["status"] != "CANCELLED" and not mandate_active:
        raise HTTPException(403, "Mandate is not active")
    pending = order["status"] == "PENDING" and order.get("attempt_status") != "FAILED"
    return JSONResponse({
        "checkout_id": intent.id,
        "mandate_id": intent.mandate_id,
        "item_id": intent.item_id,
        "quantity": intent.quantity,
        "requested_discount_pct": float(intent.requested_discount_pct),
        "order": order,
    }, status_code=202 if pending else 200)


@app.post("/payment", dependencies=[Depends(require_payment_key)])
def fire_payment(req: PaymentRequest, db: Session = Depends(get_db)):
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
    return checkout_response(db, intent, start=True, mandate_active=True)


@app.get("/payment/{checkout_id}", dependencies=[Depends(require_payment_key)])
def payment_status(checkout_id: UUID, agent_id: BuyerID, db: Session = Depends(get_db)):
    intent = db.get(CheckoutIntent, str(checkout_id))
    if intent is None or intent.agent_id != agent_id:
        raise HTTPException(404, "Checkout not found")
    mandate = payment.owned_mandate(db, intent.mandate_id, agent_id)
    return checkout_response(db, intent, start=False, mandate_active=mandate.status == "active")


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
            "linked_entity_type": e.linked_entity_type,
            "linked_entity_id": e.linked_entity_id,
            "metadata": e.log_metadata,
        }
        for e in entries
    ]
