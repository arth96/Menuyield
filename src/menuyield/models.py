import enum
import uuid
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON, TypeDecorator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Stores UTC and always returns aware datetimes, including on SQLite."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], dialect) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetimes are not allowed")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: Optional[datetime], dialect) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class Unit(enum.Enum):
    inr = "INR"
    credit = "CREDIT"


class MerchantStatus(enum.Enum):
    active = "active"
    watch = "watch"
    suspended = "suspended"


def _enum_values(enum_cls: type) -> list:
    return [member.value for member in enum_cls]


def _enum(enum_cls: type) -> Enum:
    return Enum(enum_cls, values_callable=_enum_values, native_enum=False, length=16)


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    unit: Mapped[Unit] = mapped_column(_enum(Unit))


class JournalEntry(Base):
    __tablename__ = "journal_entries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    postings: Mapped[List["Posting"]] = relationship(back_populates="entry")


class Posting(Base):
    """Signed amount: debits are positive, credits are negative. Amounts are paise."""

    __tablename__ = "postings"
    __table_args__ = (CheckConstraint("amount <> 0", name="ck_posting_nonzero"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journal_entries.id"), index=True)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id"), index=True)
    amount: Mapped[int] = mapped_column(BigInteger)

    entry: Mapped[JournalEntry] = relationship(back_populates="postings")
    account: Mapped[Account] = relationship()


class Restaurant(Base):
    __tablename__ = "restaurants"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128))
    ondc_provider_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    commission_bps: Mapped[int] = mapped_column(Integer)
    status: Mapped[MerchantStatus] = mapped_column(_enum(MerchantStatus), default=MerchantStatus.active)
    status_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    tranches: Mapped[List["Tranche"]] = relationship(back_populates="restaurant")


class Corporate(Base):
    __tablename__ = "corporates"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Employee(Base):
    __tablename__ = "employees"
    __table_args__ = (UniqueConstraint("corporate_id", "external_ref"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    corporate_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("corporates.id"), index=True)
    external_ref: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Tranche(Base):
    """Capacity bought from a restaurant: `cost` paid in cash for `face_value` of menu credit."""

    __tablename__ = "tranches"
    __table_args__ = (
        CheckConstraint("cost > 0 AND cost <= face_value", name="ck_tranche_cost"),
        CheckConstraint("redeemed_face + expired_face <= face_value", name="ck_tranche_consumed"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurants.id"), index=True)
    entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journal_entries.id"), unique=True)
    face_value: Mapped[int] = mapped_column(BigInteger)
    cost: Mapped[int] = mapped_column(BigInteger)
    redeemed_face: Mapped[int] = mapped_column(BigInteger, default=0)
    expired_face: Mapped[int] = mapped_column(BigInteger, default=0)
    weekdays: Mapped[List[int]] = mapped_column(JSON)
    window_start_minute: Mapped[int] = mapped_column(Integer)
    window_end_minute: Mapped[int] = mapped_column(Integer)
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    restaurant: Mapped[Restaurant] = relationship(back_populates="tranches")

    @property
    def remaining_face(self) -> int:
        return self.face_value - self.redeemed_face - self.expired_face


class Grant(Base):
    """Credit a corporate bought for one employee: `price` paid for `face_value` of credit."""

    __tablename__ = "grants"
    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_grant_price"),
        CheckConstraint("redeemed_face + expired_face <= face_value", name="ck_grant_consumed"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    employee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("employees.id"), index=True)
    corporate_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("corporates.id"), index=True)
    entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journal_entries.id"), unique=True)
    face_value: Mapped[int] = mapped_column(BigInteger)
    price: Mapped[int] = mapped_column(BigInteger)
    redeemed_face: Mapped[int] = mapped_column(BigInteger, default=0)
    expired_face: Mapped[int] = mapped_column(BigInteger, default=0)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    @property
    def remaining_face(self) -> int:
        return self.face_value - self.redeemed_face - self.expired_face


class Redemption(Base):
    __tablename__ = "redemptions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    employee_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("employees.id"), index=True)
    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurants.id"), index=True)
    entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journal_entries.id"), unique=True)
    bill_amount: Mapped[int] = mapped_column(BigInteger)
    wallet_amount: Mapped[int] = mapped_column(BigInteger)
    upsell_amount: Mapped[int] = mapped_column(BigInteger)
    commission: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    legs: Mapped[List["RedemptionLeg"]] = relationship(back_populates="redemption")


class RedemptionLeg(Base):
    """One slice of a redemption: `face` drawn from one grant against one tranche."""

    __tablename__ = "redemption_legs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    redemption_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("redemptions.id"), index=True)
    grant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("grants.id"), index=True)
    tranche_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tranches.id"), index=True)
    face: Mapped[int] = mapped_column(BigInteger)

    redemption: Mapped[Redemption] = relationship(back_populates="legs")
