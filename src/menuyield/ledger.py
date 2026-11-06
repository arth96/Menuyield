import uuid
from collections import defaultdict
from typing import Dict, List, Optional, Sequence, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from menuyield.errors import UnbalancedEntryError
from menuyield.models import Account, JournalEntry, Posting, Unit

CASH = "inr:cash"
PREPAID_CAPACITY = "inr:prepaid_capacity"
DEFERRED_REVENUE = "inr:deferred_revenue"
REDEMPTION_REVENUE = "inr:revenue:redemption"
REDEMPTION_COST = "inr:cost:redemption"
BREAKAGE_REVENUE = "inr:revenue:breakage"
COMMISSION_REVENUE = "inr:revenue:commission"
UNALLOCATED_CREDIT = "credit:unallocated"

ACCOUNT_UNITS = {
    "inr": Unit.inr,
    "credit": Unit.credit,
}


def merchant_capacity(restaurant_id: uuid.UUID) -> str:
    return f"credit:merchant:{restaurant_id}"


def wallet(employee_id: uuid.UUID) -> str:
    return f"credit:wallet:{employee_id}"


def merchant_receivable(restaurant_id: uuid.UUID) -> str:
    return f"inr:receivable:{restaurant_id}"


Line = Tuple[str, int]


class Ledger:
    """Append-only double-entry journal. Every entry balances to zero per unit.

    The unit of an account is its code prefix: `inr:` is rupees, `credit:` is menu face value.
    Both are stored in paise. The ledger never commits; callers own the transaction.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def post(self, idempotency_key: str, kind: str, lines: Sequence[Line]) -> JournalEntry:
        existing = self.find(idempotency_key)
        if existing is not None:
            return existing

        lines = [(code, amount) for code, amount in lines if amount != 0]
        if not lines:
            raise UnbalancedEntryError("entry has no postings")
        totals: Dict[Unit, int] = defaultdict(int)
        for code, amount in lines:
            totals[_unit_of(code)] += amount
        unbalanced = {unit.value: total for unit, total in totals.items() if total != 0}
        if unbalanced:
            raise UnbalancedEntryError(f"entry does not balance: {unbalanced}")

        entry = JournalEntry(idempotency_key=idempotency_key, kind=kind)
        self._session.add(entry)
        for code, amount in lines:
            self._session.add(Posting(entry=entry, account=self.account(code), amount=amount))
        self._session.flush()
        return entry

    def find(self, idempotency_key: str) -> Optional[JournalEntry]:
        return self._session.scalar(
            select(JournalEntry).where(JournalEntry.idempotency_key == idempotency_key)
        )

    def account(self, code: str) -> Account:
        account = self._session.scalar(select(Account).where(Account.code == code))
        if account is None:
            account = Account(code=code, unit=_unit_of(code))
            self._session.add(account)
            self._session.flush()
        return account

    def balance(self, code: str) -> int:
        return self._session.scalar(
            select(func.coalesce(func.sum(Posting.amount), 0))
            .join(Account, Posting.account_id == Account.id)
            .where(Account.code == code)
        )

    def balance_by_prefix(self, prefix: str) -> int:
        return self._session.scalar(
            select(func.coalesce(func.sum(Posting.amount), 0))
            .join(Account, Posting.account_id == Account.id)
            .where(Account.code.startswith(prefix))
        )

    def trial_balance(self) -> List[Tuple[str, int]]:
        rows = self._session.execute(
            select(Account.code, func.sum(Posting.amount))
            .join(Posting, Posting.account_id == Account.id)
            .group_by(Account.code)
            .order_by(Account.code)
        )
        return [(code, total) for code, total in rows]


def _unit_of(code: str) -> Unit:
    prefix = code.split(":", 1)[0]
    unit = ACCOUNT_UNITS.get(prefix)
    if unit is None:
        raise ValueError(f"account code has unknown unit prefix: {code}")
    return unit
