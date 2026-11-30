"""Read-only Admin monitoring routes for processing system, tenants, and onboarding state."""

from __future__ import annotations

import logging
import time
from collections import Counter
from typing import Any, Dict, List, Optional

import psycopg
from fastapi import APIRouter, Depends, Query
from psycopg.rows import dict_row

from app.core.config import settings as app_settings
from app.core.security import require_service
from app.services.merchant_onboarding import _ONBOARDING_SESSIONS
from config import settings

router = APIRouter(
    prefix="/admin",
    dependencies=[Depends(require_service)],
    tags=["Admin Monitoring"],
)
logger = logging.getLogger(__name__)


def _mask_phone(phone: Optional[str]) -> Optional[str]:
    if not phone or len(phone) < 6:
        return phone
    return f"{phone[:4]}****{phone[-3:]}"


def _in_memory_onboarding_summary() -> Dict[str, Any]:
    steps = Counter(s.step.value for s in _ONBOARDING_SESSIONS.values())
    sessions = [
        {
            "phone": _mask_phone(s.phone),
            "step": s.step.value,
            "preferred_language": s.preferred_language,
            "business_name": s.business_name,
            "revision": s.revision,
            "last_updated": s.last_updated.isoformat(),
        }
        for s in _ONBOARDING_SESSIONS.values()
    ]
    return {
        "count": len(_ONBOARDING_SESSIONS),
        "by_step": dict(steps),
        "sessions": sessions,
    }


def _query_postgres(fn):
    if settings.DATABASE_BACKEND != "postgres" or not settings.DATABASE_URL:
        return None, {"reachable": False, "reason": "postgres_not_configured"}
    started = time.perf_counter()
    try:
        with psycopg.connect(settings.DATABASE_URL, row_factory=dict_row, connect_timeout=3) as conn:
            data = fn(conn)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return data, {"reachable": True, "latency_ms": latency_ms}
    except Exception as exc:
        logger.warning("Admin postgres query failed (%s)", type(exc).__name__)
        return None, {"reachable": False, "reason": type(exc).__name__}


@router.get("/overview", summary="Processing System & Runtime Overview")
def admin_overview():
    """Returns runtime configuration, DB health, tenant counts, and processing metrics."""

    def _fetch(conn):
        merchants_row = conn.execute(
            "SELECT count(*) AS total, "
            "count(*) FILTER (WHERE is_approved) AS approved "
            "FROM merchants"
        ).fetchone()
        onboard_rows = conn.execute(
            "SELECT step, count(*) AS cnt FROM merchant_onboarding_sessions GROUP BY step"
        ).fetchall()
        msg_rows = conn.execute(
            "SELECT processing_status, count(*) AS cnt FROM workflow_messages GROUP BY processing_status"
        ).fetchall()
        cand_rows = conn.execute(
            "SELECT posting_status, count(*) AS cnt FROM transaction_candidates GROUP BY posting_status"
        ).fetchall()
        txn_row = conn.execute("SELECT count(*) AS total FROM transactions").fetchone()
        return {
            "merchants": dict(merchants_row or {"total": 0, "approved": 0}),
            "onboarding_sessions_by_step": {r["step"]: r["cnt"] for r in onboard_rows},
            "workflow_messages_by_status": {r["processing_status"]: r["cnt"] for r in msg_rows},
            "candidates_by_status": {r["posting_status"]: r["cnt"] for r in cand_rows},
            "committed_transactions": (txn_row or {}).get("total", 0),
        }

    db_metrics, db_status = _query_postgres(_fetch)
    return {
        "runtime": {
            "environment": settings.ENVIRONMENT,
            "database_backend": settings.DATABASE_BACKEND,
            "demo_mode": bool(settings.DASHBOARD_DEMO_MERCHANT_ID and settings.DASHBOARD_DEMO_PASSWORD),
            "has_gemini_key": bool(settings.GEMINI_API_KEY),
            "default_model": app_settings.DEFAULT_MODEL,
            "extractor_model": settings.EXTRACTOR_MODEL,
            "whatsapp_onboarding_enabled": settings.ENABLE_WHATSAPP_ONBOARDING,
        },
        "database": db_status,
        "metrics": db_metrics,
        "in_memory_onboarding": _in_memory_onboarding_summary(),
    }


@router.get("/tenants", summary="List Registered & Pending Tenants")
def admin_tenants(
    limit: int = Query(50, ge=1, le=200),
    approved_only: bool = Query(False),
):
    """Lists merchant tenants with approval status and activity counts."""

    def _fetch(conn) -> List[Dict[str, Any]]:
        where = "WHERE m.is_approved = true" if approved_only else ""
        rows = conn.execute(
            f"""
            SELECT
                m.id::text AS merchant_id,
                m.phone_e164,
                m.business_name,
                m.owner_name,
                m.preferred_language,
                m.script_preference,
                m.currency,
                m.stock_policy,
                m.is_approved,
                m.tax_registration_number AS gstin,
                m.created_at,
                (SELECT count(*) FROM transactions t WHERE t.merchant_id = m.id) AS transaction_count,
                (SELECT count(*) FROM transaction_candidates c
                 WHERE c.merchant_id = m.id AND c.posting_status IN ('PENDING_CONFIRMATION', 'NEEDS_REVIEW')) AS pending_candidates,
                (SELECT count(*) FROM workflow_messages w WHERE w.merchant_id = m.id) AS message_count
            FROM merchants m
            {where}
            ORDER BY m.created_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["phone_e164"] = _mask_phone(item.get("phone_e164"))
            if item.get("created_at") is not None:
                item["created_at"] = item["created_at"].isoformat()
            out.append(item)
        return out

    tenants, db_status = _query_postgres(_fetch)
    return {
        "database": db_status,
        "count": len(tenants) if tenants is not None else 0,
        "tenants": tenants or [],
    }


@router.get("/onboarding", summary="Monitor MSME Onboarding Sessions & Events")
def admin_onboarding(limit: int = Query(50, ge=1, le=200)):
    """Returns persisted and in-memory MSME onboarding sessions and recent events."""

    def _fetch(conn):
        sessions = conn.execute(
            """
            SELECT sender_phone, step, revision, expires_at, lease_until, updated_at
            FROM merchant_onboarding_sessions
            ORDER BY updated_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        events = conn.execute(
            """
            SELECT sender_phone, external_message_id, message_type, interactive_id,
                   processing_status, received_at, processed_at
            FROM merchant_onboarding_events
            ORDER BY received_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return {
            "sessions": [
                {
                    "phone": _mask_phone(s["sender_phone"]),
                    "step": s["step"],
                    "revision": s["revision"],
                    "leased": bool(s["lease_until"]),
                    "expires_at": s["expires_at"].isoformat() if s["expires_at"] else None,
                    "updated_at": s["updated_at"].isoformat() if s["updated_at"] else None,
                }
                for s in sessions
            ],
            "recent_events": [
                {
                    "phone": _mask_phone(e["sender_phone"]),
                    "external_message_id": e["external_message_id"],
                    "message_type": e["message_type"],
                    "interactive_id": e["interactive_id"],
                    "processing_status": e["processing_status"],
                    "received_at": e["received_at"].isoformat() if e["received_at"] else None,
                    "processed_at": e["processed_at"].isoformat() if e["processed_at"] else None,
                }
                for e in events
            ],
        }

    db_data, db_status = _query_postgres(_fetch)
    return {
        "database": db_status,
        "persisted": db_data,
        "in_memory": _in_memory_onboarding_summary(),
    }


@router.get("/processing", summary="Monitor Message Processing & Staged Candidates")
def admin_processing(limit: int = Query(50, ge=1, le=200)):
    """Returns recent workflow messages and staged/reviewed transaction candidates."""

    def _fetch(conn):
        messages = conn.execute(
            """
            SELECT id::text AS id, merchant_id::text AS merchant_id, source_channel,
                   external_message_id, message_type, processing_status, received_at, processed_at
            FROM workflow_messages
            ORDER BY received_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        candidates = conn.execute(
            """
            SELECT id::text AS candidate_id, merchant_id::text AS merchant_id,
                   validation_status, posting_status, revision, expires_at, created_at
            FROM transaction_candidates
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return {
            "recent_messages": [
                {
                    **dict(m),
                    "received_at": m["received_at"].isoformat() if m["received_at"] else None,
                    "processed_at": m["processed_at"].isoformat() if m["processed_at"] else None,
                }
                for m in messages
            ],
            "recent_candidates": [
                {
                    **dict(c),
                    "expires_at": c["expires_at"].isoformat() if c["expires_at"] else None,
                    "created_at": c["created_at"].isoformat() if c["created_at"] else None,
                }
                for c in candidates
            ],
        }

    db_data, db_status = _query_postgres(_fetch)
    return {
        "database": db_status,
        "processing": db_data,
    }
