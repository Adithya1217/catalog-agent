"""Runtime configuration for the operator-only Docker checkout."""

import os
import re

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError


PAYMENTS_HOST = "127.0.0.1"
PAYMENTS_PORT = 8001
PAYMENTS_ORIGIN = f"http://{PAYMENTS_HOST}:{PAYMENTS_PORT}"
SYSTEM_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"


def operator_checkout() -> bool:
    return os.environ.get("CHECKOUT_MODE") == "operator"


def checkout_database_url() -> URL:
    try:
        url = make_url(os.environ.get("CHECKOUT_DATABASE_URL", ""))
    except (ArgumentError, ValueError):
        raise ValueError("CHECKOUT_DATABASE_URL must be a PostgreSQL URI") from None
    if (
        url.drivername not in {"postgresql", "postgresql+psycopg2"}
        or not all((url.host, url.database, url.username, url.password))
        or not url.host.isascii()
        or not re.fullmatch(r"[A-Za-z0-9.-]+", url.host)
        or url.query.keys() - {"sslmode", "channel_binding"}
        or url.query.get("sslmode", "verify-full") != "verify-full"
        or url.query.get("channel_binding", "prefer") not in {"prefer", "require"}
    ):
        raise ValueError("CHECKOUT_DATABASE_URL requires a PostgreSQL host, credentials and verified TLS")
    return url.set(drivername="postgresql+psycopg2").update_query_dict({
        "sslmode": "verify-full",
        "sslrootcert": SYSTEM_CA_BUNDLE,
        "gssencmode": "disable",
    })
