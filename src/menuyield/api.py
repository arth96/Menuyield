import hmac
import uuid
from datetime import datetime
from typing import Callable, Iterator, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.engine import Engine

from menuyield.config import Settings
from menuyield.db import init_db, make_engine, session_factory
from menuyield.errors import (
    ConflictError,
    InsufficientCapacityError,
    MenuYieldError,
    MerchantHoldError,
    NotFoundError,
    NothingToRedeemError,
)
from menuyield.models import utcnow
from menuyield.schemas import (
    CorporateIn,
    CorporateOut,
    CoverageOut,
    EmployeeIn,
    EmployeeOut,
    ExpiryOut,
    GrantIn,
    GrantOut,
    MerchantSignals,
    RedemptionIn,
    RedemptionOut,
    RestaurantIn,
    RestaurantOut,
    TrancheIn,
    TrancheOut,
    WalletOut,
)
from menuyield.service import CapacityService

_STATUS_BY_ERROR = {
    NotFoundError: 404,
    ConflictError: 409,
    InsufficientCapacityError: 409,
    MerchantHoldError: 423,
    NothingToRedeemError: 422,
}


def create_app(
    settings: Optional[Settings] = None,
    engine: Optional[Engine] = None,
    clock: Callable[[], datetime] = utcnow,
) -> FastAPI:
    settings = settings or Settings.from_env()
    engine = engine or make_engine(settings.database_url)
    init_db(engine)
    factory = session_factory(engine)

    def require_admin(authorization: Optional[str] = Header(default=None)) -> None:
        if not settings.admin_token:
            return
        expected = f"Bearer {settings.admin_token}"
        if authorization is None or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="invalid admin token")

    def get_service() -> Iterator[CapacityService]:
        with factory() as session:
            yield CapacityService(session, clock=clock)

    app = FastAPI(title="MenuYield", version="0.1.0", dependencies=[Depends(require_admin)])

    @app.exception_handler(MenuYieldError)
    def _domain_error(_request: Request, exc: MenuYieldError) -> JSONResponse:
        status = next((code for cls, code in _STATUS_BY_ERROR.items() if isinstance(exc, cls)), 400)
        return JSONResponse(status_code=status, content={"error": type(exc).__name__, "detail": str(exc)})

    @app.post("/restaurants", response_model=RestaurantOut, status_code=201)
    def onboard_restaurant(data: RestaurantIn, service: CapacityService = Depends(get_service)):
        return service.onboard_restaurant(data)

    @app.post("/restaurants/{restaurant_id}/tranches", response_model=TrancheOut, status_code=201)
    def advance(
        restaurant_id: uuid.UUID,
        data: TrancheIn,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
        service: CapacityService = Depends(get_service),
    ):
        return service.advance(restaurant_id, data, idempotency_key)

    @app.post("/restaurants/{restaurant_id}/signals", response_model=RestaurantOut)
    def apply_signals(
        restaurant_id: uuid.UUID, data: MerchantSignals, service: CapacityService = Depends(get_service)
    ):
        return service.apply_signals(restaurant_id, data)

    @app.post("/restaurants/{restaurant_id}/reinstate", response_model=RestaurantOut)
    def reinstate(restaurant_id: uuid.UUID, service: CapacityService = Depends(get_service)):
        return service.reinstate(restaurant_id)

    @app.post("/corporates", response_model=CorporateOut, status_code=201)
    def add_corporate(data: CorporateIn, service: CapacityService = Depends(get_service)):
        return service.add_corporate(data)

    @app.post("/employees", response_model=EmployeeOut, status_code=201)
    def add_employee(data: EmployeeIn, service: CapacityService = Depends(get_service)):
        return service.add_employee(data)

    @app.post("/employees/{employee_id}/grants", response_model=GrantOut, status_code=201)
    def fund_wallet(
        employee_id: uuid.UUID,
        data: GrantIn,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
        service: CapacityService = Depends(get_service),
    ):
        return service.fund_wallet(employee_id, data, idempotency_key)

    @app.get("/employees/{employee_id}/wallet", response_model=WalletOut)
    def wallet(employee_id: uuid.UUID, service: CapacityService = Depends(get_service)):
        return WalletOut(employee_id=employee_id, balance=service.wallet_balance(employee_id))

    @app.post("/redemptions", response_model=RedemptionOut)
    def redeem(data: RedemptionIn, service: CapacityService = Depends(get_service)):
        return service.redeem(data)

    @app.post("/jobs/expire", response_model=ExpiryOut)
    def expire(service: CapacityService = Depends(get_service)):
        return ExpiryOut(
            grants_expired_face=service.expire_grants(),
            tranches_expired_face=service.expire_tranches(),
        )

    @app.get("/coverage", response_model=CoverageOut)
    def coverage(service: CapacityService = Depends(get_service)):
        return service.coverage()

    return app
