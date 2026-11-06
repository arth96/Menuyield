import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, List, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from menuyield import ledger as acct
from menuyield.errors import (
    ConflictError,
    InsufficientCapacityError,
    MerchantHoldError,
    NotFoundError,
    NothingToRedeemError,
)
from menuyield.ledger import Ledger
from menuyield.models import (
    Corporate,
    Employee,
    Grant,
    MerchantStatus,
    Redemption,
    RedemptionLeg,
    Restaurant,
    Tranche,
    utcnow,
)
from menuyield.risk import SEVERITY, RiskPolicy, assess
from menuyield.schemas import (
    CorporateIn,
    EmployeeIn,
    GrantIn,
    MerchantSignals,
    RedemptionIn,
    RestaurantIn,
    TrancheIn,
)

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class Coverage:
    """Credit-unit position in paise. `merchant_capacity` always equals `wallet_liability + unallocated`."""

    merchant_capacity: int
    wallet_liability: int
    unallocated: int

    @property
    def shortfall(self) -> int:
        return max(0, self.wallet_liability - self.merchant_capacity)


class CapacityService:
    """Buy restaurant capacity, sell it to corporates as employee credit, and settle redemptions.

    Restaurants are paid cash up front for tranches of menu face value. Corporates pay for grants
    of face value to employees. A redemption burns grant face against tranche face one-for-one,
    recognises revenue and cost pro rata, and charges commission on whatever the employee tops up.
    """

    def __init__(
        self,
        session: Session,
        clock: Callable[[], datetime] = utcnow,
        risk_policy: RiskPolicy = RiskPolicy(),
    ) -> None:
        self._session = session
        self._ledger = Ledger(session)
        self._clock = clock
        self._risk_policy = risk_policy

    @property
    def ledger(self) -> Ledger:
        return self._ledger

    def onboard_restaurant(self, data: RestaurantIn) -> Restaurant:
        existing = self._session.scalar(
            select(Restaurant).where(Restaurant.ondc_provider_id == data.ondc_provider_id)
        )
        if existing is not None:
            raise ConflictError("restaurant already onboarded")
        restaurant = Restaurant(
            name=data.name,
            ondc_provider_id=data.ondc_provider_id,
            commission_bps=data.commission_bps,
        )
        self._session.add(restaurant)
        self._session.commit()
        return restaurant

    def add_corporate(self, data: CorporateIn) -> Corporate:
        existing = self._session.scalar(select(Corporate).where(Corporate.name == data.name))
        if existing is not None:
            raise ConflictError("corporate already exists")
        corporate = Corporate(name=data.name)
        self._session.add(corporate)
        self._session.commit()
        return corporate

    def add_employee(self, data: EmployeeIn) -> Employee:
        self._require(Corporate, data.corporate_id)
        existing = self._session.scalar(
            select(Employee).where(
                Employee.corporate_id == data.corporate_id,
                Employee.external_ref == data.external_ref,
            )
        )
        if existing is not None:
            return existing
        employee = Employee(corporate_id=data.corporate_id, external_ref=data.external_ref)
        self._session.add(employee)
        self._session.commit()
        return employee

    def advance(self, restaurant_id: uuid.UUID, data: TrancheIn, idempotency_key: str) -> Tranche:
        key = f"advance:{idempotency_key}"
        replay = self._replay(Tranche, key)
        if replay is not None:
            if replay.restaurant_id != restaurant_id or replay.face_value != data.face_value:
                raise ConflictError("idempotency key reused for a different advance")
            return replay

        restaurant = self._require(Restaurant, restaurant_id)
        if restaurant.status is not MerchantStatus.active:
            raise MerchantHoldError(f"restaurant is on {restaurant.status.value}")

        entry = self._ledger.post(
            key,
            "advance",
            [
                (acct.PREPAID_CAPACITY, data.cost),
                (acct.CASH, -data.cost),
                (acct.merchant_capacity(restaurant.id), data.face_value),
                (acct.UNALLOCATED_CREDIT, -data.face_value),
            ],
        )
        tranche = Tranche(
            restaurant_id=restaurant.id,
            entry_id=entry.id,
            face_value=data.face_value,
            cost=data.cost,
            redeemed_face=0,
            expired_face=0,
            weekdays=sorted(data.weekdays),
            window_start_minute=data.window_start_minute,
            window_end_minute=data.window_end_minute,
            starts_at=data.starts_at,
            expires_at=data.expires_at,
        )
        self._session.add(tranche)
        self._session.commit()
        return tranche

    def fund_wallet(self, employee_id: uuid.UUID, data: GrantIn, idempotency_key: str) -> Grant:
        key = f"grant:{idempotency_key}"
        replay = self._replay(Grant, key)
        if replay is not None:
            if replay.employee_id != employee_id or replay.face_value != data.face_value:
                raise ConflictError("idempotency key reused for a different grant")
            return replay

        employee = self._require(Employee, employee_id)
        unallocated = -self._ledger.balance(acct.UNALLOCATED_CREDIT)
        if data.face_value > unallocated:
            raise InsufficientCapacityError(
                f"grant needs {data.face_value} but only {unallocated} capacity is unallocated"
            )

        entry = self._ledger.post(
            key,
            "grant",
            [
                (acct.CASH, data.price),
                (acct.DEFERRED_REVENUE, -data.price),
                (acct.UNALLOCATED_CREDIT, data.face_value),
                (acct.wallet(employee.id), -data.face_value),
            ],
        )
        grant = Grant(
            employee_id=employee.id,
            corporate_id=employee.corporate_id,
            entry_id=entry.id,
            face_value=data.face_value,
            price=data.price,
            redeemed_face=0,
            expired_face=0,
            expires_at=data.expires_at,
        )
        self._session.add(grant)
        self._session.commit()
        return grant

    def wallet_balance(self, employee_id: uuid.UUID) -> int:
        return -self._ledger.balance(acct.wallet(employee_id))

    def redeem(self, data: RedemptionIn) -> Redemption:
        existing = self._session.scalar(
            select(Redemption).where(Redemption.idempotency_key == data.idempotency_key)
        )
        if existing is not None:
            if (
                existing.employee_id != data.employee_id
                or existing.restaurant_id != data.restaurant_id
                or existing.bill_amount != data.bill_amount
            ):
                raise ConflictError("idempotency key reused for a different redemption")
            return existing

        now = self._clock()
        employee = self._require(Employee, data.employee_id)
        restaurant = self._require(Restaurant, data.restaurant_id)
        if restaurant.status is MerchantStatus.suspended:
            raise MerchantHoldError("restaurant is suspended")

        grants = self._live_grants(employee.id, now)
        tranches = [t for t in self._live_tranches(restaurant.id, now) if _in_window(t, now)]
        limit = data.bill_amount
        if data.max_wallet_amount is not None:
            limit = min(limit, data.max_wallet_amount)
        wallet_amount = min(
            limit,
            sum(g.remaining_face for g in grants),
            sum(t.remaining_face for t in tranches),
        )
        if wallet_amount == 0:
            raise NothingToRedeemError("no live credit or no open capacity for this restaurant")

        slices = _match(grants, tranches, wallet_amount)
        revenue = 0
        cost = 0
        for grant, tranche, face in slices:
            revenue += _recognise(grant.price, grant.face_value, grant.redeemed_face, face)
            cost += _recognise(tranche.cost, tranche.face_value, tranche.redeemed_face, face)
            grant.redeemed_face += face
            tranche.redeemed_face += face

        upsell = data.bill_amount - wallet_amount
        commission = upsell * restaurant.commission_bps // 10_000
        entry = self._ledger.post(
            f"redeem:{data.idempotency_key}",
            "redeem",
            [
                (acct.wallet(employee.id), wallet_amount),
                (acct.merchant_capacity(restaurant.id), -wallet_amount),
                (acct.DEFERRED_REVENUE, revenue),
                (acct.REDEMPTION_REVENUE, -revenue),
                (acct.REDEMPTION_COST, cost),
                (acct.PREPAID_CAPACITY, -cost),
                (acct.merchant_receivable(restaurant.id), commission),
                (acct.COMMISSION_REVENUE, -commission),
            ],
        )
        redemption = Redemption(
            idempotency_key=data.idempotency_key,
            employee_id=employee.id,
            restaurant_id=restaurant.id,
            entry_id=entry.id,
            bill_amount=data.bill_amount,
            wallet_amount=wallet_amount,
            upsell_amount=upsell,
            commission=commission,
        )
        self._session.add(redemption)
        for grant, tranche, face in slices:
            self._session.add(
                RedemptionLeg(redemption=redemption, grant_id=grant.id, tranche_id=tranche.id, face=face)
            )
        self._session.commit()
        return redemption

    def expire_grants(self) -> int:
        """Release unspent employee credit back to the pool and book the unearned price as breakage."""
        now = self._clock()
        expired = self._session.scalars(
            select(Grant)
            .where(
                Grant.expires_at <= now,
                Grant.face_value > Grant.redeemed_face + Grant.expired_face,
            )
            .with_for_update()
        ).all()
        total = 0
        for grant in expired:
            face = grant.remaining_face
            unearned = grant.price - grant.price * grant.redeemed_face // grant.face_value
            self._ledger.post(
                f"expire-grant:{grant.id}",
                "expire_grant",
                [
                    (acct.wallet(grant.employee_id), face),
                    (acct.UNALLOCATED_CREDIT, -face),
                    (acct.DEFERRED_REVENUE, unearned),
                    (acct.BREAKAGE_REVENUE, -unearned),
                ],
            )
            grant.expired_face += face
            total += face
        self._session.commit()
        return total

    def expire_tranches(self) -> int:
        """Close unredeemed capacity and turn its unrecovered cost into a cash claim on the restaurant."""
        now = self._clock()
        expired = self._session.scalars(
            select(Tranche)
            .where(
                Tranche.expires_at <= now,
                Tranche.face_value > Tranche.redeemed_face + Tranche.expired_face,
            )
            .with_for_update()
        ).all()
        total = 0
        for tranche in expired:
            face = tranche.remaining_face
            unrecovered = tranche.cost - tranche.cost * tranche.redeemed_face // tranche.face_value
            self._ledger.post(
                f"expire-tranche:{tranche.id}",
                "expire_tranche",
                [
                    (acct.UNALLOCATED_CREDIT, face),
                    (acct.merchant_capacity(tranche.restaurant_id), -face),
                    (acct.merchant_receivable(tranche.restaurant_id), unrecovered),
                    (acct.PREPAID_CAPACITY, -unrecovered),
                ],
            )
            tranche.expired_face += face
            total += face
        self._session.commit()
        return total

    def apply_signals(self, restaurant_id: uuid.UUID, signals: MerchantSignals) -> Restaurant:
        """Escalate a restaurant's status from risk signals. De-escalation is a manual review."""
        restaurant = self._require(Restaurant, restaurant_id)
        status, reason = assess(signals, self._clock(), self._risk_policy)
        if SEVERITY[status] > SEVERITY[restaurant.status]:
            restaurant.status = status
            restaurant.status_reason = reason
            self._session.commit()
        return restaurant

    def reinstate(self, restaurant_id: uuid.UUID) -> Restaurant:
        restaurant = self._require(Restaurant, restaurant_id)
        restaurant.status = MerchantStatus.active
        restaurant.status_reason = None
        self._session.commit()
        return restaurant

    def coverage(self) -> Coverage:
        return Coverage(
            merchant_capacity=self._ledger.balance_by_prefix("credit:merchant:"),
            wallet_liability=-self._ledger.balance_by_prefix("credit:wallet:"),
            unallocated=-self._ledger.balance(acct.UNALLOCATED_CREDIT),
        )

    def _live_grants(self, employee_id: uuid.UUID, now: datetime) -> List[Grant]:
        return list(
            self._session.scalars(
                select(Grant)
                .where(
                    Grant.employee_id == employee_id,
                    Grant.expires_at > now,
                    Grant.face_value > Grant.redeemed_face + Grant.expired_face,
                )
                .order_by(Grant.expires_at, Grant.created_at)
                .with_for_update()
            )
        )

    def _live_tranches(self, restaurant_id: uuid.UUID, now: datetime) -> List[Tranche]:
        return list(
            self._session.scalars(
                select(Tranche)
                .where(
                    Tranche.restaurant_id == restaurant_id,
                    Tranche.starts_at <= now,
                    Tranche.expires_at > now,
                    Tranche.face_value > Tranche.redeemed_face + Tranche.expired_face,
                )
                .order_by(Tranche.expires_at, Tranche.created_at)
                .with_for_update()
            )
        )

    def _replay(self, model, key: str):
        entry = self._ledger.find(key)
        if entry is None:
            return None
        return self._session.scalar(select(model).where(model.entry_id == entry.id))

    def _require(self, model, record_id: uuid.UUID):
        record = self._session.get(model, record_id)
        if record is None:
            raise NotFoundError(f"{model.__tablename__[:-1]} not found")
        return record


def _in_window(tranche: Tranche, now: datetime) -> bool:
    local = now.astimezone(IST)
    minute = local.hour * 60 + local.minute
    return (
        local.weekday() in tranche.weekdays
        and tranche.window_start_minute <= minute < tranche.window_end_minute
    )


def _match(grants: List[Grant], tranches: List[Tranche], amount: int) -> List[Tuple[Grant, Tranche, int]]:
    """Pair earliest-expiring grant face with earliest-expiring tranche face until `amount` is covered."""
    slices = []
    g = t = 0
    grant_left = grants[0].remaining_face
    tranche_left = tranches[0].remaining_face
    while amount > 0:
        face = min(amount, grant_left, tranche_left)
        slices.append((grants[g], tranches[t], face))
        amount -= face
        grant_left -= face
        tranche_left -= face
        if amount and grant_left == 0:
            g += 1
            grant_left = grants[g].remaining_face
        if amount and tranche_left == 0:
            t += 1
            tranche_left = tranches[t].remaining_face
    return slices


def _recognise(total: int, face_value: int, consumed_before: int, face: int) -> int:
    """Pro-rata share of `total` for `face` more consumption, exact once the lot is fully consumed."""
    return total * (consumed_before + face) // face_value - total * consumed_before // face_value
