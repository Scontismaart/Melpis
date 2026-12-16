"""Regression tests for scripts/audit_route_contracts.py."""

import importlib.util
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import APIRoute

from src.core.auth.dependencies import require_ruolo
from src.core.auth.oauth_state import oauth_start_owner

_SPEC = importlib.util.spec_from_file_location(
    "audit_route_contracts", Path("scripts/audit_route_contracts.py")
)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


class _CustomApiRoute(APIRoute):
    pass


def test_extract_route_contracts_captures_nested_routers_subclasses_and_oauth_guard():
    app = FastAPI()
    outer = APIRouter(prefix="/api/bookings")
    inner = APIRouter(prefix="/catalog")

    @inner.get("/draft")
    async def draft(user=Depends(require_ruolo("owner"))):
        return {"ok": True}

    outer.include_router(inner)
    app.include_router(outer)

    wa_router = APIRouter(prefix="/api/whatsapp", route_class=_CustomApiRoute)

    @wa_router.post("/connect")
    async def connect(user=Depends(require_ruolo("owner"))):
        return {"ok": True}

    app.include_router(wa_router)

    oauth_router = APIRouter(prefix="/api/calendar")

    @oauth_router.get("/auth")
    async def cal_auth(user=Depends(oauth_start_owner)):
        return {"ok": True}

    app.include_router(oauth_router)

    contracts = _MOD.extract_route_contracts(app=app)

    assert "/api/bookings/catalog/draft::GET" in contracts
    assert contracts["/api/bookings/catalog/draft::GET"]["required_roles"] == ["owner"]

    assert "/api/whatsapp/connect::POST" in contracts
    assert contracts["/api/whatsapp/connect::POST"]["required_roles"] == ["owner"]

    assert "/api/calendar/auth::GET" in contracts
    assert contracts["/api/calendar/auth::GET"]["required_roles"] == ["owner"]
    assert contracts["/api/calendar/auth::GET"]["has_org_context"] is True


def test_live_app_matches_committed_route_contracts_baseline():
    assert _MOD.verify_baseline("docs/route_contracts_baseline.json") == 0
