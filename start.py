"""Start the catalog and supervise its private payments API in operator mode."""

import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from threading import Event
from time import monotonic

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from deployment import PAYMENTS_HOST, PAYMENTS_ORIGIN, PAYMENTS_PORT, checkout_database_url


PAYMENTS_DIR = Path("/opt/payments")
PAYMENTS_PYTHON = PAYMENTS_DIR / ".venv/bin/python"
CATALOG_DIR = Path(__file__).resolve().parent


def operator_env() -> dict:
    for name in ("API_KEY", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET"):
        value = os.environ.get(name, "")
        if not re.fullmatch(r"[!-~]+", value):
            raise ValueError(f"{name} is required in operator mode")
    if not re.fullmatch(r"rzp_test_[A-Za-z0-9]+", os.environ.get("RAZORPAY_KEY_ID", "")):
        raise ValueError("RAZORPAY_KEY_ID must be a Razorpay Test Mode key ID")
    env = {
        **os.environ,
        "DATABASE_URL": checkout_database_url().render_as_string(hide_password=False),
        "RECONCILIATION_ENABLED": "true",
        "PYTHONPATH": "",
    }
    for name in ("API_KEY", "GEMINI_API_KEY", "CHECKOUT_DATABASE_URL"):
        env.pop(name, None)
    return env


def serve() -> int:
    mode = os.environ.setdefault("CHECKOUT_MODE", "browse")
    if mode not in {"browse", "operator"}:
        raise ValueError("CHECKOUT_MODE must be browse or operator")
    port = int(os.environ.get("PORT", "8000"))
    if not 1 <= port <= 65535 or (mode == "operator" and port == PAYMENTS_PORT):
        raise ValueError("PORT must be a valid catalog port distinct from the payments port")
    stopping = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())
    children: list[subprocess.Popen] = []
    servers: list[subprocess.Popen] = []

    def launch(*args, cwd=CATALOG_DIR, env=None):
        if stopping.is_set():
            raise InterruptedError
        child = subprocess.Popen(args, cwd=cwd, env=env)
        children.append(child)
        return child

    def setup(*args, **kwargs):
        child = launch(*args, **kwargs)
        deadline = monotonic() + 90
        while child.poll() is None:
            if stopping.wait(0.2):
                raise InterruptedError
            if monotonic() >= deadline:
                raise RuntimeError("Database schema setup timed out")
        if child.returncode:
            raise RuntimeError("Database schema setup failed")

    catalog_env = {**os.environ, "PYTHONPATH": ""}
    for name in ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", "ADMIN_TOKEN"):
        catalog_env.pop(name, None)

    try:
        if mode == "operator":
            payments_env = operator_env()
            # Serialize migrations and seeding if two Render instances overlap.
            engine = create_engine(checkout_database_url(), poolclass=NullPool, connect_args={
                "connect_timeout": 5, "options": "-c lock_timeout=30000",
            }, hide_parameters=True)
            try:
                with engine.connect() as conn:
                    conn.execute(text("SELECT pg_advisory_xact_lock(7328401106)"))
                    setup(PAYMENTS_PYTHON, "-m", "alembic", "upgrade", "head", cwd=PAYMENTS_DIR, env=payments_env)
                    setup(sys.executable, "seed.py", env=catalog_env)
            except SQLAlchemyError:
                raise RuntimeError("Unable to initialize checkout PostgreSQL over verified TLS") from None
            finally:
                engine.dispose()
            payments = launch(
                PAYMENTS_PYTHON, "-m", "uvicorn", "app.main:app",
                "--host", PAYMENTS_HOST, "--port", str(PAYMENTS_PORT), "--workers", "1",
                "--no-access-log", cwd=PAYMENTS_DIR, env=payments_env,
            )
            servers.append(payments)
            deadline = monotonic() + 30
            with httpx.Client(trust_env=False, timeout=2) as client:
                while not stopping.is_set():
                    if payments.poll() is not None or monotonic() >= deadline:
                        raise RuntimeError("Private payments API failed readiness")
                    try:
                        if client.get(f"{PAYMENTS_ORIGIN}/health").status_code == 200:
                            break
                    except httpx.RequestError:
                        pass
                    stopping.wait(0.25)
        else:
            setup(sys.executable, "seed.py", env=catalog_env)

        servers.append(launch(
            sys.executable, "-m", "uvicorn", "main:app", "--host", "0.0.0.0",
            "--port", str(port), "--workers", "1", "--no-access-log", env=catalog_env,
        ))
        while not stopping.wait(0.25):
            if any(child.poll() is not None for child in servers):
                raise RuntimeError("A web process stopped")
        return 0
    except InterruptedError:
        return 0
    finally:
        running = [child for child in children if child.poll() is None]
        for child in running:
            child.terminate()
        deadline = monotonic() + 8
        for child in running:
            try:
                child.wait(timeout=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    try:
        sys.exit(serve())
    except (ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
