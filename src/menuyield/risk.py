from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, Tuple

from menuyield.models import MerchantStatus
from menuyield.schemas import MerchantSignals

SEVERITY = {
    MerchantStatus.active: 0,
    MerchantStatus.watch: 1,
    MerchantStatus.suspended: 2,
}


@dataclass(frozen=True)
class RiskPolicy:
    heartbeat_timeout: timedelta = timedelta(hours=48)
    min_orders: int = 20
    watch_cancellation_rate: float = 0.10
    suspend_cancellation_rate: float = 0.25
    watch_rating: float = 3.8


def assess(
    signals: MerchantSignals, now: datetime, policy: RiskPolicy = RiskPolicy()
) -> Tuple[MerchantStatus, Optional[str]]:
    """Map one day of signals to a status. `watch` stops new advances; `suspended` also stops redemptions."""
    if now - signals.last_heartbeat_at > policy.heartbeat_timeout:
        return MerchantStatus.suspended, "POS offline beyond heartbeat timeout"

    if signals.orders >= policy.min_orders:
        rate = signals.cancelled_orders / signals.orders
        if rate >= policy.suspend_cancellation_rate:
            return MerchantStatus.suspended, f"cancellation rate {rate:.0%}"
        if rate >= policy.watch_cancellation_rate:
            return MerchantStatus.watch, f"cancellation rate {rate:.0%}"

    if signals.rating is not None and signals.rating < policy.watch_rating:
        return MerchantStatus.watch, f"rating {signals.rating:.1f}"

    return MerchantStatus.active, None
