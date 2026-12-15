"""Serve human Razorpay Test Mode Checkout while observing catalog payment status."""

from contextlib import ExitStack, contextmanager
import http.server
import json
import os
import re
import threading
import time
from uuid import UUID
import webbrowser

import requests

import console_ui as ui


CHECKOUT_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Time &amp; Co. Checkout</title></head>
<body>
<h3>Time &amp; Co. test checkout</h3>
<button id="pay">Pay</button>
<p id="status" role="status"></p>
<script src="https://checkout.razorpay.com/v1/checkout.js"></script>
<script>
const options = {options};
const statusText = document.getElementById("status");
options.handler = () => {{
    statusText.textContent = "Checkout submitted. Check the terminal for capture confirmation.";
    document.getElementById("pay").disabled = true;
}};
options.modal = {{ondismiss: () => {{ statusText.textContent = "Checkout closed."; }}}};
const checkout = new Razorpay(options);
checkout.on("payment.failed", () => {{
    statusText.textContent = "Checkout failed. You can try again on this page.";
}});
document.getElementById("pay").onclick = () => checkout.open();
</script>
</body>
</html>
"""


@contextmanager
def _serve_checkout(order: dict, key_id: str):
    options = json.dumps({
        "key": key_id, "order_id": order["razorpay_order_id"],
        "amount": order["amount_paise"], "currency": order["currency"],
        "name": "Time & Co.", "theme": {"color": "#cc785c"},
    }).replace("<", "\\u003c")
    page = CHECKOUT_HTML_TEMPLATE.format(options=options).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, fmt, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/"
        finally:
            server.shutdown()
            thread.join()


def _catalog_request(method: str, base_url: str, path: str, **kwargs) -> dict:
    try:
        response = requests.request(
            method, f"{base_url.rstrip('/')}{path}", timeout=(3, 25),
            headers={"X-API-Key": os.environ.get("API_KEY", "")}, allow_redirects=False,
            **kwargs,
        )
        body = response.json()
    except (requests.RequestException, ValueError):
        return {"status_code": 503, "body": {"detail": "Catalog API unavailable. Resume this same checkout."}}
    if not isinstance(body, dict):
        body = {"detail": "Invalid catalog checkout response"}
    # The CLI exposes catalog results only. Keep infrastructure error pages out of the conversation.
    return {"status_code": response.status_code, "body": body}


def pay_with_checkout(
    base_url: str, checkout_id: UUID, agent_id: str, *, payload: dict | None = None,
    wait_seconds: float = 240, interval: float = 3,
) -> dict:
    path = f"/payment/{checkout_id}"
    ui.note(f"Checkout ID {checkout_id}. Resume with python demo_agent.py --resume {checkout_id}")

    def get_status():
        return _catalog_request("GET", base_url, path, params={"agent_id": agent_id})

    def start(terms):
        request = _catalog_request("POST", base_url, "/payment", json=terms)
        if request["status_code"] == 503:
            time.sleep(interval)
            request = _catalog_request("POST", base_url, "/payment", json=terms)
        return request

    if payload is None:
        result = get_status()
        body = result["body"]
        order = body.get("order", {})
        if result["status_code"] == 202 and order.get("attempt_status") is None:
            result = start({
                "checkout_id": str(checkout_id), "agent_id": agent_id, "mandate_id": body["mandate_id"],
                "item_id": body["item_id"], "quantity": body["quantity"],
                "requested_discount_pct": body["requested_discount_pct"],
            })
    else:
        result = start({**payload, "checkout_id": str(checkout_id), "agent_id": agent_id})

    deadline = time.monotonic() + wait_seconds
    with ExitStack() as stack:
        checkout_opened = False
        while True:
            status = result["status_code"]
            order = result["body"].get("order", {})
            if status not in (200, 202, 503) or order.get("status") in ("PAID", "CANCELLED") or order.get("attempt_status") == "FAILED":
                return result
            if status == 503 and not checkout_opened:
                return result
            if order.get("status") == "AWAITING_PAYMENT" and not checkout_opened:
                key_id = os.environ.get("RAZORPAY_KEY_ID", "")
                if not re.fullmatch(r"rzp_test_[A-Za-z0-9]+", key_id):
                    return {"status_code": 503, "body": {"detail": "Set the matching public Razorpay Test Mode key ID, then resume."}}
                url = stack.enter_context(_serve_checkout(order, key_id))
                checkout_opened = True
                ui.mandate_passed()
                ui.razorpay_order_created(order["razorpay_order_id"], order["amount_paise"])
                ui.checkout_ready(url)
                try:
                    webbrowser.open(url)
                except Exception:
                    pass  # The printed URL is also available for manual opening.
            if time.monotonic() >= deadline:
                return {"status_code": 202, "body": {"detail": "Capture is still unconfirmed. Resume this same checkout."}}
            time.sleep(interval)
            result = get_status()
