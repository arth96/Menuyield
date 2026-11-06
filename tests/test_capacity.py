from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from menuyield import ledger as acct
from menuyield.db import init_db, make_engine, session_factory
from menuyield.errors import (
    ConflictError,
    InsufficientCapacityError,
    MerchantHoldError,
    NothingToRedeemError,
    UnbalancedEntryError,
)
from menuyield.models import MerchantStatus, Unit
from menuyield.schemas import (
    CorporateIn,
    EmployeeIn,
    GrantIn,
    MerchantSignals,
    RedemptionIn,
    RestaurantIn,
    TrancheIn,
)
from menuyield.service import CapacityService

IST = ZoneInfo("Asia/Kolkata")
TUESDAY_4PM = datetime(2026, 11, 3, 16, 0, tzinfo=IST)
FRIDAY_8PM = datetime(2026, 11, 6, 20, 0, tzinfo=IST)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock():
    return Clock(TUESDAY_4PM)


@pytest.fixture
def service(clock):
    engine = make_engine("sqlite://")
    init_db(engine)
    factory = session_factory(engine)
    with factory() as session:
        yield CapacityService(session, clock=clock)


@pytest.fixture
def restaurant(service):
    return service.onboard_restaurant(
        RestaurantIn(name="Indigo", ondc_provider_id="petpooja:indigo-colaba", commission_bps=400)
    )


@pytest.fixture
def employee(service):
    corporate = service.add_corporate(CorporateIn(name="Acme Bank"))
    return service.add_employee(EmployeeIn(corporate_id=corporate.id, external_ref="emp-1"))


def _tranche(**overrides) -> TrancheIn:
    payload = {
        "face_value": 100_000,
        "cost": 60_000,
        "starts_at": TUESDAY_4PM - timedelta(days=1),
        "expires_at": TUESDAY_4PM + timedelta(days=90),
    }
    payload.update(overrides)
    return TrancheIn(**payload)


def _grant(**overrides) -> GrantIn:
    payload = {
        "face_value": 100_000,
        "price": 63_000,
        "expires_at": TUESDAY_4PM + timedelta(days=30),
    }
    payload.update(overrides)
    return GrantIn(**payload)


def _redeem(employee, restaurant, bill: int, key: str = "ondc-txn-1", **overrides) -> RedemptionIn:
    return RedemptionIn(
        idempotency_key=key,
        employee_id=employee.id,
        restaurant_id=restaurant.id,
        bill_amount=bill,
        **overrides,
    )


def _assert_balanced(service: CapacityService) -> None:
    totals = {Unit.inr: 0, Unit.credit: 0}
    for code, amount in service.ledger.trial_balance():
        totals[Unit.inr if code.startswith("inr:") else Unit.credit] += amount
    assert totals == {Unit.inr: 0, Unit.credit: 0}


def test_full_cycle_books_spread_and_upsell_commission(service, restaurant, employee):
    service.advance(restaurant.id, _tranche(), "adv-1")
    service.fund_wallet(employee.id, _grant(), "grant-1")

    redemption = service.redeem(_redeem(employee, restaurant, bill=120_000))

    assert redemption.wallet_amount == 100_000
    assert redemption.upsell_amount == 20_000
    assert redemption.commission == 800
    ledger = service.ledger
    assert -ledger.balance(acct.REDEMPTION_REVENUE) == 63_000
    assert ledger.balance(acct.REDEMPTION_COST) == 60_000
    assert ledger.balance(acct.PREPAID_CAPACITY) == 0
    assert ledger.balance(acct.DEFERRED_REVENUE) == 0
    assert ledger.balance(acct.merchant_receivable(restaurant.id)) == 800
    assert service.wallet_balance(employee.id) == 0
    assert service.coverage().merchant_capacity == 0
    _assert_balanced(service)


def test_partial_redemptions_recognise_exact_totals(service, restaurant, employee):
    service.advance(restaurant.id, _tranche(face_value=3, cost=2), "adv-1")
    service.fund_wallet(employee.id, _grant(face_value=3, price=100), "grant-1")

    for key in ("a", "b", "c"):
        service.redeem(_redeem(employee, restaurant, bill=1, key=key))

    assert -service.ledger.balance(acct.REDEMPTION_REVENUE) == 100
    assert service.ledger.balance(acct.REDEMPTION_COST) == 2
    assert service.ledger.balance(acct.DEFERRED_REVENUE) == 0
    _assert_balanced(service)


def test_redemption_replay_is_idempotent(service, restaurant, employee):
    service.advance(restaurant.id, _tranche(), "adv-1")
    service.fund_wallet(employee.id, _grant(), "grant-1")

    first = service.redeem(_redeem(employee, restaurant, bill=40_000))
    again = service.redeem(_redeem(employee, restaurant, bill=40_000))

    assert again.id == first.id
    assert service.wallet_balance(employee.id) == 60_000
    with pytest.raises(ConflictError):
        service.redeem(_redeem(employee, restaurant, bill=50_000))


def test_max_wallet_amount_lets_employee_pay_the_rest(service, restaurant, employee):
    service.advance(restaurant.id, _tranche(), "adv-1")
    service.fund_wallet(employee.id, _grant(), "grant-1")

    redemption = service.redeem(_redeem(employee, restaurant, bill=50_000, max_wallet_amount=10_000))

    assert redemption.wallet_amount == 10_000
    assert redemption.upsell_amount == 40_000
    assert service.wallet_balance(employee.id) == 90_000


def test_off_peak_window_blocks_prime_time(service, clock, restaurant, employee):
    assert FRIDAY_8PM.weekday() == 4
    service.advance(
        restaurant.id,
        _tranche(weekdays=[0, 1, 2, 3], window_start_minute=12 * 60, window_end_minute=19 * 60),
        "adv-1",
    )
    service.fund_wallet(employee.id, _grant(), "grant-1")

    clock.now = FRIDAY_8PM
    with pytest.raises(NothingToRedeemError):
        service.redeem(_redeem(employee, restaurant, bill=10_000))

    clock.now = TUESDAY_4PM
    assert service.redeem(_redeem(employee, restaurant, bill=10_000)).wallet_amount == 10_000


def test_grant_cannot_exceed_unallocated_capacity(service, restaurant, employee):
    service.advance(restaurant.id, _tranche(face_value=50_000, cost=30_000), "adv-1")
    with pytest.raises(InsufficientCapacityError):
        service.fund_wallet(employee.id, _grant(face_value=50_001), "grant-1")


def test_redemption_spans_grants_and_tranches_earliest_expiry_first(service, restaurant, employee):
    late = service.advance(
        restaurant.id,
        _tranche(face_value=50_000, cost=30_000, expires_at=TUESDAY_4PM + timedelta(days=60)),
        "adv-late",
    )
    early = service.advance(
        restaurant.id,
        _tranche(face_value=30_000, cost=18_000, expires_at=TUESDAY_4PM + timedelta(days=10)),
        "adv-early",
    )
    soon = service.fund_wallet(
        employee.id,
        _grant(face_value=20_000, price=12_600, expires_at=TUESDAY_4PM + timedelta(days=5)),
        "g-soon",
    )
    later = service.fund_wallet(employee.id, _grant(face_value=60_000, price=37_800), "g-later")

    redemption = service.redeem(_redeem(employee, restaurant, bill=70_000))

    legs = [(leg.grant_id, leg.tranche_id, leg.face) for leg in redemption.legs]
    assert legs == [
        (soon.id, early.id, 20_000),
        (later.id, early.id, 10_000),
        (later.id, late.id, 40_000),
    ]
    assert soon.remaining_face == 0
    assert later.remaining_face == 10_000
    assert early.remaining_face == 0
    assert late.remaining_face == 10_000
    _assert_balanced(service)


def test_expired_grant_books_breakage_and_frees_capacity(service, clock, restaurant, employee):
    service.advance(restaurant.id, _tranche(), "adv-1")
    service.fund_wallet(employee.id, _grant(), "grant-1")
    service.redeem(_redeem(employee, restaurant, bill=25_000))

    clock.now = TUESDAY_4PM + timedelta(days=31)
    assert service.expire_grants() == 75_000
    assert service.expire_grants() == 0

    assert service.wallet_balance(employee.id) == 0
    assert -service.ledger.balance(acct.BREAKAGE_REVENUE) == 63_000 - 15_750
    assert service.ledger.balance(acct.DEFERRED_REVENUE) == 0
    assert service.coverage().unallocated == 75_000
    _assert_balanced(service)


def test_expired_tranche_becomes_cash_claim_and_exposes_shortfall(service, clock, restaurant, employee):
    service.advance(restaurant.id, _tranche(expires_at=TUESDAY_4PM + timedelta(days=7)), "adv-1")
    service.fund_wallet(employee.id, _grant(), "grant-1")
    service.redeem(_redeem(employee, restaurant, bill=40_000))

    clock.now = TUESDAY_4PM + timedelta(days=8)
    assert service.expire_tranches() == 60_000

    assert service.ledger.balance(acct.merchant_receivable(restaurant.id)) == 36_000
    assert service.ledger.balance(acct.PREPAID_CAPACITY) == 0
    coverage = service.coverage()
    assert coverage.wallet_liability == 60_000
    assert coverage.merchant_capacity == 0
    assert coverage.shortfall == 60_000
    _assert_balanced(service)


def test_stale_pos_suspends_redemptions(service, restaurant, employee):
    service.advance(restaurant.id, _tranche(), "adv-1")
    service.fund_wallet(employee.id, _grant(), "grant-1")

    signals = MerchantSignals(
        last_heartbeat_at=TUESDAY_4PM - timedelta(hours=49), orders=0, cancelled_orders=0
    )
    assert service.apply_signals(restaurant.id, signals).status is MerchantStatus.suspended

    with pytest.raises(MerchantHoldError):
        service.redeem(_redeem(employee, restaurant, bill=10_000))


def test_watch_blocks_new_advances_but_allows_redemption(service, restaurant, employee):
    service.advance(restaurant.id, _tranche(), "adv-1")
    service.fund_wallet(employee.id, _grant(), "grant-1")

    signals = MerchantSignals(last_heartbeat_at=TUESDAY_4PM, orders=100, cancelled_orders=12)
    assert service.apply_signals(restaurant.id, signals).status is MerchantStatus.watch

    with pytest.raises(MerchantHoldError):
        service.advance(restaurant.id, _tranche(), "adv-2")
    assert service.redeem(_redeem(employee, restaurant, bill=10_000)).wallet_amount == 10_000


def test_signals_do_not_auto_reinstate(service, restaurant):
    bad = MerchantSignals(last_heartbeat_at=TUESDAY_4PM, orders=100, cancelled_orders=30)
    good = MerchantSignals(last_heartbeat_at=TUESDAY_4PM, orders=100, cancelled_orders=0, rating=4.6)

    service.apply_signals(restaurant.id, bad)
    assert service.apply_signals(restaurant.id, good).status is MerchantStatus.suspended
    assert service.reinstate(restaurant.id).status is MerchantStatus.active


def test_ledger_rejects_unbalanced_entry(service):
    with pytest.raises(UnbalancedEntryError):
        service.ledger.post("bad", "manual", [(acct.CASH, 100), (acct.UNALLOCATED_CREDIT, -100)])
