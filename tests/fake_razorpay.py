"""Mounted as sitecustomize only for the isolated Docker smoke test."""

from functools import partial
import json
import sys

import httpx

# sitecustomize runs before Python adds the module working directory to sys.path.
sys.path.insert(0, "/opt/payments")
from app.providers import razorpay


def handle(request):
    assert request.url.host == "api.razorpay.com", request.url
    path = request.url.path
    if request.method == "POST" and path == "/v1/orders":
        terms = json.loads(request.content)
        return httpx.Response(200, json={
            **terms, "id": "order_" + terms["receipt"].removeprefix("rcpt_"), "entity": "order",
        })
    # A test order with a missing webhook has already been captured at the provider.
    order_id = path.split("/")[3]
    order = {"id": order_id, "entity": "order", "amount": 4500, "currency": "INR", "status": "paid"}
    if path.endswith("/payments"):
        payment = {"id": "pay_Reconciled", "entity": "payment", "order_id": order_id,
                   "amount": 4500, "currency": "INR", "status": "captured", "captured": True}
        return httpx.Response(200, json={"entity": "collection", "count": 1, "items": [payment]})
    return httpx.Response(200, json=order)


razorpay.RazorpayOrderProvider = partial(razorpay.RazorpayOrderProvider, transport=httpx.MockTransport(handle))
