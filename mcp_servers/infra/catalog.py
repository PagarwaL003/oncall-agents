"""A small service catalog: which containers the on-call agent may see, and which settings of
each service it may change, with their defaults and meaning.

Connection strings and tokens are not settings here, so the agent can neither read nor change them.
"""

from __future__ import annotations

from dataclasses import dataclass

# Roles come from the `oncall.role` label in stack/docker-compose.yml. The payment provider
# (external), the load generator (traffic) and the monitoring stack (observability) stay hidden:
# the first is another company's system, the others are not part of the shop.
VISIBLE_ROLES = ("app", "data")


@dataclass(frozen=True)
class Tunable:
    default: str
    kind: type[int] | type[float]
    minimum: float
    maximum: float
    description: str

    def check(self, raw: str) -> str:
        """The value, normalized, or ValueError with a message the model can act on."""
        try:
            value = self.kind(raw)
        except ValueError:
            raise ValueError(f"expected {'a whole number' if self.kind is int else 'a number'}, got {raw!r}") from None
        if not self.minimum <= value <= self.maximum:
            raise ValueError(f"must be between {self.minimum:g} and {self.maximum:g}, got {raw!r}")
        return str(value)


_POOL_SIZE = Tunable("5", int, 1, 50, "Postgres connections each process keeps in its pool.")
_POOL_TIMEOUT = Tunable("2", float, 0.1, 30, "Seconds a request waits for a free pool connection before it fails.")

TUNABLES: dict[str, dict[str, Tunable]] = {
    "gateway": {},
    "orders": {"DB_POOL_SIZE": _POOL_SIZE, "DB_POOL_TIMEOUT_S": _POOL_TIMEOUT},
    "payments": {
        "PAYMENT_PROVIDER_TIMEOUT_MS": Tunable(
            "2000", int, 10, 30000, "How long payments waits for the payment provider before it gives up, in ms."
        ),
    },
    "inventory": {"DB_POOL_SIZE": _POOL_SIZE, "DB_POOL_TIMEOUT_S": _POOL_TIMEOUT},
}
