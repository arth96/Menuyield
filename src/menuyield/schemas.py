import uuid
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from menuyield.models import MerchantStatus

MINUTES_PER_DAY = 24 * 60


def _require_aware(*values: datetime) -> None:
    for value in values:
        if value.tzinfo is None:
            raise ValueError("datetimes must be timezone-aware")


class RestaurantIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    ondc_provider_id: str = Field(min_length=1, max_length=255)
    commission_bps: int = Field(default=400, ge=0, le=10_000)


class CorporateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)


class EmployeeIn(BaseModel):
    corporate_id: uuid.UUID
    external_ref: str = Field(min_length=1, max_length=128)


class TrancheIn(BaseModel):
    """Amounts are paise. Weekdays are 0 (Monday) to 6; the window is minutes after IST midnight."""

    face_value: int = Field(gt=0)
    cost: int = Field(gt=0)
    weekdays: List[int] = Field(default_factory=lambda: list(range(7)))
    window_start_minute: int = Field(default=0, ge=0, le=MINUTES_PER_DAY)
    window_end_minute: int = Field(default=MINUTES_PER_DAY, ge=0, le=MINUTES_PER_DAY)
    starts_at: datetime
    expires_at: datetime

    @model_validator(mode="after")
    def _check(self) -> "TrancheIn":
        _require_aware(self.starts_at, self.expires_at)
        if self.cost > self.face_value:
            raise ValueError("cost cannot exceed face value")
        if self.starts_at >= self.expires_at:
            raise ValueError("tranche must start before it expires")
        if self.window_start_minute >= self.window_end_minute:
            raise ValueError("redemption window must start before it ends")
        if not self.weekdays or len(set(self.weekdays)) != len(self.weekdays):
            raise ValueError("weekdays must be a non-empty list without duplicates")
        if any(day < 0 or day > 6 for day in self.weekdays):
            raise ValueError("weekdays must be between 0 and 6")
        return self


class GrantIn(BaseModel):
    """`price` is what the corporate pays for `face_value` of credit, both in paise."""

    face_value: int = Field(gt=0)
    price: int = Field(ge=0)
    expires_at: datetime

    @model_validator(mode="after")
    def _check(self) -> "GrantIn":
        _require_aware(self.expires_at)
        return self


class RedemptionIn(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=255)
    employee_id: uuid.UUID
    restaurant_id: uuid.UUID
    bill_amount: int = Field(gt=0)
    max_wallet_amount: Optional[int] = Field(default=None, ge=0)


class MerchantSignals(BaseModel):
    """Daily risk inputs for one restaurant, from POS heartbeats and order outcomes."""

    last_heartbeat_at: datetime
    orders: int = Field(ge=0)
    cancelled_orders: int = Field(ge=0)
    rating: Optional[float] = Field(default=None, ge=0, le=5)

    @model_validator(mode="after")
    def _check(self) -> "MerchantSignals":
        _require_aware(self.last_heartbeat_at)
        if self.cancelled_orders > self.orders:
            raise ValueError("cancelled orders cannot exceed orders")
        return self


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class RestaurantOut(_Out):
    id: uuid.UUID
    name: str
    ondc_provider_id: str
    commission_bps: int
    status: MerchantStatus
    status_reason: Optional[str]


class CorporateOut(_Out):
    id: uuid.UUID
    name: str


class EmployeeOut(_Out):
    id: uuid.UUID
    corporate_id: uuid.UUID
    external_ref: str


class TrancheOut(_Out):
    id: uuid.UUID
    restaurant_id: uuid.UUID
    face_value: int
    cost: int
    remaining_face: int
    weekdays: List[int]
    window_start_minute: int
    window_end_minute: int
    starts_at: datetime
    expires_at: datetime


class GrantOut(_Out):
    id: uuid.UUID
    employee_id: uuid.UUID
    corporate_id: uuid.UUID
    face_value: int
    price: int
    remaining_face: int
    expires_at: datetime


class RedemptionLegOut(_Out):
    grant_id: uuid.UUID
    tranche_id: uuid.UUID
    face: int


class RedemptionOut(_Out):
    id: uuid.UUID
    idempotency_key: str
    employee_id: uuid.UUID
    restaurant_id: uuid.UUID
    bill_amount: int
    wallet_amount: int
    upsell_amount: int
    commission: int
    legs: List[RedemptionLegOut]


class WalletOut(BaseModel):
    employee_id: uuid.UUID
    balance: int


class CoverageOut(_Out):
    merchant_capacity: int
    wallet_liability: int
    unallocated: int
    shortfall: int


class ExpiryOut(BaseModel):
    grants_expired_face: int
    tranches_expired_face: int
