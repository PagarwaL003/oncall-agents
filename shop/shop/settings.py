"""Settings for every shop service, read from environment variables."""

import os


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


SERVICE_NAME = os.environ.get("SERVICE_NAME", "shop")
APP_VERSION = os.environ.get("APP_VERSION", "1.0.0")
# "off" for the external provider stand-in and for unit tests: no traces or logs are exported.
TELEMETRY = os.environ.get("TELEMETRY", "on") == "on"

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql+psycopg://shop:shop@localhost:5432/shop")
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8080")
ORDERS_URL = os.environ.get("ORDERS_URL", "http://localhost:8081")
PAYMENTS_URL = os.environ.get("PAYMENTS_URL", "http://localhost:8082")
INVENTORY_URL = os.environ.get("INVENTORY_URL", "http://localhost:8083")
PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://localhost:8084")

PAYMENT_PROVIDER_TIMEOUT_MS = _int("PAYMENT_PROVIDER_TIMEOUT_MS", 2000)
DB_POOL_SIZE = _int("DB_POOL_SIZE", 5)
DB_POOL_TIMEOUT_S = float(os.environ.get("DB_POOL_TIMEOUT_S", "2"))
# A request still running after this long is cancelled and answered with 504. Callers have
# given up by then (the load generator waits 15 s), and finishing abandoned work let a
# backlog grow until the gateway never caught up again.
REQUEST_DEADLINE_S = float(os.environ.get("REQUEST_DEADLINE_S", "10"))

# Protects the /__chaos switches. A local-only demo value; override it in stack/.env if you like.
CHAOS_TOKEN = os.environ.get("CHAOS_TOKEN", "dev-chaos-token")


def version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def version_at_least(minimum: str) -> bool:
    return version_tuple(APP_VERSION) >= version_tuple(minimum)
