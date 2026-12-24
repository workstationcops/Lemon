"""Domain FastAPI APIRouter package exposing all Lemon API routers."""

from __future__ import annotations

from fastapi import APIRouter

from src.api.routers.ai_settings import router as ai_settings_router
from src.api.routers.banking import router as banking_router
from src.api.routers.bills import router as bills_router
from src.api.routers.browser import router as browser_router
from src.api.routers.exports import router as exports_router
from src.api.routers.filing import router as filing_router
from src.api.routers.founder import router as founder_router
from src.api.routers.gstr2b import router as gstr2b_router
from src.api.routers.intake import router as intake_router
from src.api.routers.live_sync import router as live_sync_router
from src.api.routers.productivity import router as productivity_router
from src.api.routers.roc import router as roc_router
from src.api.routers.sales import router as sales_router
from src.api.routers.tds import router as tds_router
from src.api.routers.workspace import router as workspace_router

ALL_ROUTERS: tuple[APIRouter, ...] = (
    workspace_router,
    founder_router,
    sales_router,
    bills_router,
    gstr2b_router,
    filing_router,
    exports_router,
    banking_router,
    tds_router,
    roc_router,
    browser_router,
    ai_settings_router,
    live_sync_router,
    productivity_router,
    intake_router,
)

__all__ = ["ALL_ROUTERS"]
