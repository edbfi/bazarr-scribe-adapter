"""Exponential backoff with jitter for retries the worker schedules itself."""

import math
import random

# Translation retries: 5 min, 10, 20, 40, then hourly up to 6 h, with up to 25% less.
RETRY_BASE = 300.0
RETRY_CAP = 6 * 3600.0
# Circuit breaker probes: first after 5 min, doubling to one probe an hour.
PROBE_BASE = 300.0
PROBE_CAP = 3600.0


def delay(attempt: int, base: float, cap: float, rng: random.Random | None = None) -> float:
    """Wait before retry number ``attempt`` (1 for the first retry)."""
    exponent = min(max(attempt - 1, 0), 32)
    ceiling = min(cap, math.ldexp(base, exponent))
    # Spread retries so a recovered backend is not hit by the whole backlog at once.
    fraction = rng.random() if rng else random.random()
    return ceiling * (0.75 + 0.25 * fraction)
