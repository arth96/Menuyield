from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from menuyield.api import create_app
from menuyield.config import Settings
from menuyield.db import make_engine

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 3, 16, 0, tzinfo=IST)
AUTH = {"Authorization": "Bearer test-admin"}


@pytest.fixture
def client():
    app = create_app(
        settings=Settings(admin_token="test-admin"),
        engine=make_engine("sqlite://"),
        clock=lambda: NOW,
    )
    with TestClient(app, headers=AUTH) as test_client:
        yield test_client


def _setup(client):
    restaurant = client.post(
        "/restaurants", json={"name": "Indigo", "ondc_provider_id": "petpooja:indigo"}
    ).json()
    corporate = client.post("/corporates", json={"name": "Acme Bank"}).json()
    employee = client.post(
        "/employees", json={"corporate_id": corporate["id"], "external_ref": "emp-1"}
    ).json()
    tranche = client.post(
        f"/restaurants/{restaurant['id']}/tranches",
        headers={"Idempotency-Key": "adv-1"},
        json={
            "face_value": 100_000,
            "cost": 60_000,
            "starts_at": (NOW - timedelta(days=1)).isoformat(),
            "expires_at": (NOW + timedelta(days=90)).isoformat(),
        },
    )
    assert tranche.status_code == 201, tranche.text
    grant = client.post(
        f"/employees/{employee['id']}/grants",
        headers={"Idempotency-Key": "grant-1"},
        json={"face_value": 80_000, "price": 50_400, "expires_at": (NOW + timedelta(days=30)).isoformat()},
    )
    assert grant.status_code == 201, grant.text
    return restaurant, employee


def test_rejects_missing_admin_token():
    app = create_app(settings=Settings(admin_token="test-admin"), engine=make_engine("sqlite://"))
    with TestClient(app) as anonymous:
        assert anonymous.get("/coverage").status_code == 401


def test_redeem_over_http(client):
    restaurant, employee = _setup(client)

    response = client.post(
        "/redemptions",
        json={
            "idempotency_key": "ondc-txn-1",
            "employee_id": employee["id"],
            "restaurant_id": restaurant["id"],
            "bill_amount": 100_000,
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["wallet_amount"] == 80_000
    assert body["upsell_amount"] == 20_000
    assert body["commission"] == 800
    assert client.get(f"/employees/{employee['id']}/wallet").json()["balance"] == 0
    assert client.get("/coverage").json() == {
        "merchant_capacity": 20_000,
        "wallet_liability": 0,
        "unallocated": 20_000,
        "shortfall": 0,
    }


def test_domain_errors_map_to_http_status(client):
    restaurant, employee = _setup(client)

    over_grant = client.post(
        f"/employees/{employee['id']}/grants",
        headers={"Idempotency-Key": "grant-2"},
        json={"face_value": 50_000, "price": 1, "expires_at": (NOW + timedelta(days=1)).isoformat()},
    )
    assert over_grant.status_code == 409
    assert over_grant.json()["error"] == "InsufficientCapacityError"

    client.post(
        f"/restaurants/{restaurant['id']}/signals",
        json={"last_heartbeat_at": (NOW - timedelta(days=3)).isoformat(), "orders": 0, "cancelled_orders": 0},
    )
    held = client.post(
        "/redemptions",
        json={
            "idempotency_key": "ondc-txn-2",
            "employee_id": employee["id"],
            "restaurant_id": restaurant["id"],
            "bill_amount": 1_000,
        },
    )
    assert held.status_code == 423


def test_idempotency_key_header_required(client):
    restaurant = client.post(
        "/restaurants", json={"name": "Bastian", "ondc_provider_id": "petpooja:bastian"}
    ).json()
    response = client.post(
        f"/restaurants/{restaurant['id']}/tranches",
        json={
            "face_value": 100,
            "cost": 60,
            "starts_at": NOW.isoformat(),
            "expires_at": (NOW + timedelta(days=1)).isoformat(),
        },
    )
    assert response.status_code == 422
