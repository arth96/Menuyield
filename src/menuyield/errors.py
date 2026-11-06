class MenuYieldError(Exception):
    """Base error for capacity, wallet, and redemption operations."""


class NotFoundError(MenuYieldError):
    """The restaurant, corporate, employee, or tranche does not exist."""


class ConflictError(MenuYieldError):
    """A unique record already exists, or an idempotency key was reused for a different request."""


class MerchantHoldError(MenuYieldError):
    """The restaurant's risk status blocks this operation."""


class InsufficientCapacityError(MenuYieldError):
    """Unallocated restaurant capacity cannot cover the requested wallet grant."""


class NothingToRedeemError(MenuYieldError):
    """The employee has no live credit, or the restaurant has no capacity open right now."""


class UnbalancedEntryError(MenuYieldError):
    """Journal postings do not sum to zero for every unit."""
