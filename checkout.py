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
const key = {key};
const button = document.getElementById("pay");
const statusText = document.getElementById("status");
let paymentResponse;

async function post(path, data) {{
    const response = await fetch(path, {{
        method: "POST",
        headers: {{"Content-Type": "application/json"}},
        body: JSON.stringify(data),
    }});
    const body = await response.json();
    if (!response.ok) {{
        const error = new Error(typeof body.detail === "string" ? body.detail : "Checkout request failed.");
        error.status = response.status;
        throw error;
    }}
    return body;
}}

async function verify() {{
    button.disabled = true;
    statusText.textContent = "Verifying payment…";
    try {{
        await post("/api/verify-payment", paymentResponse);
        statusText.textContent = "Payment signature verified. Check the terminal for capture confirmation.";
    }} catch (error) {{
        statusText.textContent = error.message;
        if (!error.status || error.status >= 500) {{
            button.textContent = "Retry verification";
            button.disabled = false;
        }}
    }}
}}

button.onclick = async () => {{
    if (paymentResponse) {{
        await verify();
        return;
    }}
    button.disabled = true;
    statusText.textContent = "Preparing checkout…";
    try {{
        if (typeof Razorpay !== "function") throw new Error("Razorpay did not load. Refresh and try again.");
        const order = await post("/api/create-order", {{}});
        let failed = false;
        const checkout = new Razorpay({{
            key, ...order, name: "Time & Co.", theme: {{color: "#cc785c"}},
            handler: ({{razorpay_order_id, razorpay_payment_id, razorpay_signature}}) => {{
                paymentResponse = {{razorpay_order_id, razorpay_payment_id, razorpay_signature}};
                return verify();
            }},
            modal: {{ondismiss: () => {{
                if (paymentResponse) return;
                if (!failed) statusText.textContent = "Checkout closed.";
                button.disabled = false;
            }}}},
        }});
        checkout.on("payment.failed", () => {{
            failed = true;
            statusText.textContent = "Payment failed. Try again in Razorpay or close Checkout to retry.";
        }});
        statusText.textContent = "";
        checkout.open();
    }} catch (error) {{
        statusText.textContent = error.message;
        button.disabled = false;
    }}
}};
</script>
</body>
</html>
"""


@contextmanager
def _serve_checkout(key_id: str, get_status, verify_payment):
    page = CHECKOUT_HTML_TEMPLATE.format(key=json.dumps(key_id).replace("<", "\\u003c")).encode()
    verification_finished = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def respond(self, status, data, content_type="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Referrer-Policy", "same-origin")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path != "/" or self.headers.get("Host") != host:
                self.send_error(404)
                return
            self.respond(200, page, "text/html; charset=utf-8")

        def do_POST(self):
            if self.headers.get("Host") != host or self.headers.get("Origin") != origin:
                self.send_error(403)
                return
            if self.path not in ("/api/create-order", "/api/verify-payment"):
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048 or self.headers.get_content_type() != "application/json":
                    raise ValueError
                self.connection.settimeout(5)
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError
            except (ValueError, TimeoutError):
                self.respond(400, b'{"detail":"Invalid checkout request"}')
                return
            if self.path == "/api/create-order":
                result = get_status()
                order = result["body"].get("order", {})
                if order.get("status") == "AWAITING_PAYMENT":
                    result = {"status_code": 200, "body": {
                        "order_id": order["razorpay_order_id"],
                        "amount": order["amount_paise"], "currency": order["currency"],
                    }}
                elif result["status_code"] in (200, 202):
                    result = {"status_code": 409, "body": {"detail": "This order is no longer ready for Checkout. Check the terminal."}}
            else:
                result = verify_payment(data)
            try:
                self.respond(result["status_code"], json.dumps(result["body"]).encode())
            finally:
                if self.path == "/api/verify-payment" and result["status_code"] < 500:
                    verification_finished.set()

        def log_message(self, fmt, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        host = f"127.0.0.1:{server.server_address[1]}"
        origin = f"http://{host}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"{origin}/", verification_finished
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
        request = _catalog_request("POST", base_url, "/api/create-order", json=terms)
        if request["status_code"] == 503:
            time.sleep(interval)
            request = _catalog_request("POST", base_url, "/api/create-order", json=terms)
        return request

    def verify_payment(data):
        return _catalog_request("POST", base_url, "/api/verify-payment", json={
            **data, "checkout_id": str(checkout_id), "agent_id": agent_id,
        })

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
        verification_finished = None
        while True:
            status = result["status_code"]
            order = result["body"].get("order", {})
            if order.get("status") == "PAID" and verification_finished is not None:
                # The webhook can arrive before Checkout's browser handler.
                verification_finished.wait(timeout=max(0, min(8, deadline - time.monotonic())))
            if status not in (200, 202, 503) or order.get("status") in ("PAID", "CANCELLED") or order.get("attempt_status") == "FAILED":
                return result
            if status == 503 and verification_finished is None:
                return result
            if order.get("status") == "AWAITING_PAYMENT" and verification_finished is None:
                key_id = os.environ.get("RAZORPAY_KEY_ID", "")
                if not re.fullmatch(r"rzp_test_[A-Za-z0-9]+", key_id):
                    return {"status_code": 503, "body": {"detail": "Set the matching public Razorpay Test Mode key ID, then resume."}}
                url, verification_finished = stack.enter_context(_serve_checkout(key_id, get_status, verify_payment))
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
