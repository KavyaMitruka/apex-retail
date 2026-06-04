"""Admin endpoints — seed POS transactions from the provided CSV.

The CSV ships with the challenge dataset:
    order_id, order_date, order_time, store_id, product_id, brand_name, total_amount

We parse `DD-MM-YYYY HH:MM:SS` into a tz-aware UTC datetime (the source has
no timezone marker, so we adopt UTC by convention — adjust if Apex provides
store-local zones later).
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PosTransaction
from app.db.session import get_session

router = APIRouter(tags=["admin"], prefix="/admin")


@router.post("/load-pos", summary="Load POS transactions from a CSV file on disk")
async def load_pos(
    session: Annotated[AsyncSession, Depends(get_session)],
    path: str = Query(
        default="POS - sample transactionsb1e826f.csv",
        description="Path (relative to working dir or absolute) to the POS CSV.",
    ),
    target_store_id: str | None = Query(
        default=None,
        description="If set, every loaded row gets this store_id instead of the "
                    "CSV value. Useful for aligning POS data with pipeline output, "
                    "e.g. `target_store_id=STORE_BLR_002`.",
    ),
) -> dict:
    p = Path(path)
    if not p.exists():
        raise HTTPException(status_code=404, detail=f"file not found: {p}")

    rows: list[dict] = []
    with p.open(newline="") as fh:
        for r in csv.DictReader(fh):
            try:
                ts = datetime.strptime(
                    f"{r['order_date']} {r['order_time']}", "%d-%m-%Y %H:%M:%S"
                ).replace(tzinfo=timezone.utc)
                rows.append(
                    {
                        "order_id": int(r["order_id"]),
                        "product_id": int(r["product_id"]),
                        "store_id": target_store_id or r["store_id"],
                        "timestamp": ts,
                        "brand_name": r.get("brand_name") or None,
                        "total_amount": float(r["total_amount"]),
                    }
                )
            except (KeyError, ValueError) as exc:
                raise HTTPException(
                    status_code=422, detail=f"bad row {r}: {exc}"
                ) from exc

    if not rows:
        return {"loaded": 0, "duplicates": 0}

    # Same idempotency trick as /events/ingest — re-running the loader is safe.
    stmt = (
        pg_insert(PosTransaction)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["order_id", "product_id"])
        .returning(PosTransaction.order_id)
    )
    result = await session.execute(stmt)
    inserted = len(result.scalars().all())
    await session.commit()
    return {
        "received": len(rows),
        "inserted": inserted,
        "duplicates": len(rows) - inserted,
    }
