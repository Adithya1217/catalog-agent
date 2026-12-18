"""Exercise the Render image with isolated PostgreSQL, verified TLS and a fake provider."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


API_KEY = "local-only-operator-key"
CHECKOUT_SECRET = "local-smoke-only"
WEBHOOK_SECRET = "local-only-webhook-secret"
DB_URL = "postgresql://postgres:local-smoke-only@database/checkout_demo?sslmode=verify-full"
AGENT = "demo-buyer-agent-01"
PORT = 18085


def probe(host, phase, *args):
    import httpx

    with httpx.Client(base_url=f"http://{host}:{PORT}", trust_env=False, timeout=5) as client:
        if phase == "browse":
            assert len(client.get("/catalog").json()) == 15
            assert client.post("/webhooks/razorpay").status_code == 404
            assert client.post("/payment", headers={"X-API-Key": API_KEY}, json={}).status_code == 404
            for route in ("/api/create-order", "/api/verify-payment"):
                assert client.post(route, headers={"X-API-Key": API_KEY}, json={}).status_code == 404
            return

        checkout_id = args[0]
        headers = {"X-API-Key": API_KEY}
        path = f"/payment/{checkout_id}?agent_id={AGENT}"
        if phase == "resume":
            assert client.get(path, headers=headers).json()["order"]["status"] == "PAID"
            return

        if phase == "capture":
            assert len(client.get("/catalog").json()) == 15
            for route in ("/orders", "/orders/example/pay", "/admin", "/admin/reconcile", "/webhooks/other"):
                assert client.post(route).status_code == 404, route
            assert client.get(path).status_code == 401
            try:
                client.get(f"http://{host}:8001/health")
            except httpx.ConnectError:
                pass
            else:
                raise AssertionError("Payments API bound to the container network")

        terms = {"checkout_id": checkout_id, "agent_id": AGENT, "item_id": 1, "mandate_id": 1, "quantity": 1}

        def start(_):
            result = client.post("/api/create-order", headers=headers, json=terms)
            assert result.status_code in (200, 202), result.text

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(start, range(6)))
        order = client.get(path, headers=headers).json()["order"]
        assert order["amount_paise"] == 4500 and order["status"] == "AWAITING_PAYMENT", order

        if phase == "missed":
            return

        order_id, payment_id = order["razorpay_order_id"], "pay_SmokeCapture"
        signature = hmac.new(CHECKOUT_SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
        callback = {"checkout_id": checkout_id, "agent_id": AGENT, "razorpay_order_id": order_id,
                    "razorpay_payment_id": payment_id, "razorpay_signature": signature}
        verify = "/api/verify-payment"
        assert client.post(verify, json=callback).status_code == 401
        assert client.post(verify, headers=headers, json={**callback, "razorpay_signature": "0" * 64}).status_code == 400
        assert client.post(verify, headers=headers, json=callback).json() == {"verified": True}
        assert client.get(path, headers=headers).json()["order"]["status"] == "AWAITING_PAYMENT"

        event = {"event": "payment.captured", "payload": {"payment": {"entity": {
            "id": payment_id, "order_id": order_id,
            "status": "captured", "amount": 4500, "currency": "INR", "captured": True,
        }}}}
        body = (json.dumps(event, indent=2) + "\n").encode()
        webhook = "/webhooks/razorpay"
        signature = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
        event_headers = {"X-Razorpay-Signature": signature, "X-Razorpay-Event-Id": "evt_smoke"}
        assert client.post(webhook, content=body).status_code == 400
        assert client.post(webhook, content=body + b" ", headers=event_headers).status_code == 400
        assert client.post(webhook, content=b"x" * (1024 * 1024 + 1), headers=event_headers).status_code == 400
        assert client.post(webhook, content=body, headers=event_headers).json()["status"] == "processed"
        assert client.post(webhook, content=body, headers=event_headers).json()["status"] == "duplicate"
        assert client.get(path, headers=headers).json()["order"]["status"] == "PAID"
        audit = [event for event in client.get("/audit-log").json() if event["action"] == "payment"]
        assert len(audit) == 1 and audit[0]["metadata"] is None and audit[0]["linked_entity_id"] is None


def smoke(image):
    network = f"catalog-smoke-{uuid4().hex[:10]}"
    database, catalog = f"{network}-db", f"{network}-app"
    script = Path(__file__).resolve()

    def docker(*args, quiet=False):
        return subprocess.check_output(["docker", *args], text=True, timeout=90,
                                       stderr=subprocess.DEVNULL if quiet else None).strip()

    def wait_until(check):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.5)
        raise AssertionError("Local container failed readiness")

    def start_app(*options):
        docker("run", "-d", "--name", catalog, "--network", network, "--health-interval", "1s", "-e", f"PORT={PORT}",
               "-e", f"API_KEY={API_KEY}", *options, image)
        wait_until(lambda: status() == "healthy")

    def status():
        return docker("inspect", "--format", "{{if .State.Health}}{{.State.Health.Status}}{{end}}", catalog)

    def run_probe(phase, *ids):
        docker("run", "--rm", "--network", network, "-v", f"{script}:/probe.py:ro",
               image, "python", "/probe.py", "probe", catalog, phase, *ids)

    def sql(statement):
        return docker("exec", database, "psql", "-U", "postgres", "-d", "checkout_demo",
                      "-At", "-v", "ON_ERROR_STOP=1", "-c", statement)

    def stop_app():
        docker("stop", "-t", "10", catalog)
        assert docker("inspect", "--format", "{{.State.ExitCode}}", catalog) == "0"
        docker("rm", "-v", catalog)

    with tempfile.TemporaryDirectory(prefix="catalog-smoke-", dir="/tmp") as directory:
        cert, key = Path(directory) / "server.crt", Path(directory) / "server.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=database", "-addext", "subjectAltName=DNS:database",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        cert.chmod(0o644)
        docker("network", "create", "--internal", network)
        try:
            start_app()
            run_probe("browse")
            stop_app()
            print("Browse mode serves 15 products with checkout and webhook disabled.", flush=True)

            docker("run", "-d", "--name", database, "--network", network, "--network-alias", "database",
                   "--network-alias", "wrong-host", "-e", "POSTGRES_PASSWORD=local-smoke-only",
                   "-e", "POSTGRES_DB=checkout_demo", "-v", f"{directory}:/fixtures:ro", "--entrypoint", "/bin/sh",
                   "postgres:16", "-ec",
                   "cp /fixtures/server.crt /fixtures/server.key /tmp/ && "
                   "chown postgres /tmp/server.key && chmod 600 /tmp/server.key && "
                   "exec docker-entrypoint.sh postgres -c ssl=on "
                   "-c ssl_cert_file=/tmp/server.crt -c ssl_key_file=/tmp/server.key")
            wait_until(lambda: docker("inspect", "--format", "{{.State.Running}}", database) == "true")

            fixture = script.with_name("fake_razorpay.py")
            runtime = ("-e", "CHECKOUT_MODE=operator", "-e", "RAZORPAY_KEY_ID=rzp_test_Smoke",
                       "-e", f"RAZORPAY_KEY_SECRET={CHECKOUT_SECRET}", "-e", f"RAZORPAY_WEBHOOK_SECRET={WEBHOOK_SECRET}",
                       "-v", f"{cert}:/etc/ssl/certs/ca-certificates.crt:ro",
                       "-v", f"{fixture}:/opt/payments/.venv/lib/python3.11/site-packages/sitecustomize.py:ro")
            # Allow the DB's first initialization to finish before testing hostname validation.
            def db_ready():
                try:
                    return docker("exec", database, "pg_isready", "-h", "127.0.0.1", quiet=True).endswith("accepting connections")
                except subprocess.CalledProcessError:
                    return False

            wait_until(db_ready)
            bad_url = DB_URL.replace("@database/", "@wrong-host/")
            for invalid in (bad_url, DB_URL.replace("verify-full", "require")):
                failed = subprocess.run(
                    ["docker", "run", "--rm", "--network", network, *runtime, "-e", f"API_KEY={API_KEY}",
                     "-e", f"CHECKOUT_DATABASE_URL={invalid}", image],
                    text=True, capture_output=True, timeout=30, check=False,
                )
                assert failed.returncode == 1 and "verified TLS" in failed.stderr, failed.stderr
            options = (*runtime, "-e", f"CHECKOUT_DATABASE_URL={DB_URL}")
            start_app(*options)
            checkout_id = str(uuid4())
            run_probe("capture", checkout_id)
            assert sql("SELECT count(*) FROM orders") == "1"
            assert sql("SELECT count(*) FROM payment_attempts") == "1"
            assert sql("SELECT count(*) FROM webhook_events") == "1"
            assert int(sql("SELECT count(*) FROM pg_stat_ssl WHERE ssl AND pid IN "
                           "(SELECT pid FROM pg_stat_activity WHERE datname = 'checkout_demo')")) >= 2
            stop_app()
            start_app(*options)
            run_probe("resume", checkout_id)
            cli = docker("exec", "-e", f"API_BASE_URL=http://127.0.0.1:{PORT}", catalog,
                         "python", "demo_agent.py", "--resume", checkout_id)
            assert "TRANSACTION COMPLETE" in cli and "₹45.00" in cli, cli
            assert sql("SELECT count(*) FROM checkout_intents WHERE paid_logged") == "1"
            print("Checkout signature, signed capture, event deduplication and six concurrent retries passed. A fresh container resumes PAID.", flush=True)

            missed_id = str(uuid4())
            run_probe("missed", missed_id)
            sql("UPDATE orders SET updated_at = now() - interval '11 minutes' WHERE status = 'AWAITING_PAYMENT'")
            result = docker("exec", "-w", "/opt/payments", "-e", f"DATABASE_URL={DB_URL}&sslrootcert=/etc/ssl/certs/ca-certificates.crt",
                            catalog, ".venv/bin/python", "-c",
                            "from app.config import Settings; from app.db import create_db_engine; "
                            "from app.providers.razorpay import RazorpayOrderProvider; "
                            "from app.services.reconciliation import run_scheduled_reconciliation; "
                            "s = Settings(); print(run_scheduled_reconciliation(create_db_engine(s), RazorpayOrderProvider(s)))")
            assert "'repaired': 1" in result, result
            run_probe("resume", missed_id)
            docker("exec", catalog, "python", "-c",
                   "import os, signal; from pathlib import Path; "
                   "pid = next(p.parent.name for p in Path('/proc').glob('[0-9]*/cmdline') "
                   "if p.read_bytes().startswith(b'/opt/payments/.venv/bin/python\\0-m\\0uvicorn\\0')); "
                   "os.kill(int(pid), signal.SIGTERM)")
            assert docker("wait", catalog) == "1"
            print("Missed capture reconciles and private API exit stops the container.")
        except Exception:
            subprocess.run(["docker", "logs", catalog], check=False)
            raise
        finally:
            for name in (catalog, database):
                subprocess.run(["docker", "rm", "-fv", name], capture_output=True, check=False)
            docker("network", "rm", network)


if __name__ == "__main__":
    if sys.argv[1] == "probe":
        probe(*sys.argv[2:])
    else:
        smoke(sys.argv[1])
