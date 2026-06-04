"""Aggregate v1 routers. Each endpoint module is filled in across phases."""
from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import admin, anomalies, events, funnel, health, heatmap, metrics

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(events.router, prefix="/events")
api_router.include_router(admin.router)
api_router.include_router(metrics.router, prefix="/stores")
api_router.include_router(funnel.router, prefix="/stores")
api_router.include_router(heatmap.router, prefix="/stores")
api_router.include_router(anomalies.router, prefix="/stores")
