"""Tests for Admin Monitoring endpoints (/api/v1/admin/*)."""

from datetime import datetime, timezone
from fastapi.testclient import TestClient

from config import settings
from app.api.v1 import admin_endpoints
from app.services.merchant_onboarding import OnboardingSession, OnboardingStep, _ONBOARDING_SESSIONS
from webhook_service.main import app


def _client():
    return TestClient(app)


def test_admin_routes_require_service_token(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_SEND_TOKEN", "test-internal-send-token-with-32-plus-chars")
    client = _client()
    for path in (
        "/api/v1/admin/overview",
        "/api/v1/admin/tenants",
        "/api/v1/admin/onboarding",
        "/api/v1/admin/processing",
    ):
        resp = client.get(path)
        assert resp.status_code == 401


def test_admin_overview_and_onboarding_with_valid_token(monkeypatch):
    token = "test-internal-send-token-with-32-plus-chars"
    monkeypatch.setattr(settings, "INTERNAL_SEND_TOKEN", token)
    monkeypatch.setattr(admin_endpoints, "_query_postgres", lambda fn: (None, {"reachable": False, "reason": "OfflineTest"}))

    test_phone = "+919876543210"
    sess = OnboardingSession(test_phone)
    sess.step = OnboardingStep.AWAITING_MSME_DETAILS
    sess.business_name = "Test Silks"
    _ONBOARDING_SESSIONS[test_phone] = sess

    try:
        client = _client()
        headers = {"Authorization": f"Bearer {token}"}

        ov = client.get("/api/v1/admin/overview", headers=headers)
        assert ov.status_code == 200
        data = ov.json()
        assert data["database"]["reachable"] is False
        assert data["in_memory_onboarding"]["count"] >= 1
        assert all(test_phone not in str(s) for s in data["in_memory_onboarding"]["sessions"])

        ob = client.get("/api/v1/admin/onboarding", headers=headers)
        assert ob.status_code == 200
        assert ob.json()["in_memory"]["count"] >= 1
    finally:
        _ONBOARDING_SESSIONS.pop(test_phone, None)


def test_admin_tenants_and_processing_with_mocked_db(monkeypatch):
    token = "test-internal-send-token-with-32-plus-chars"
    monkeypatch.setattr(settings, "INTERNAL_SEND_TOKEN", token)

    def fake_query(fn):
        if "admin_tenants" in fn.__qualname__:
            return [
                {
                    "merchant_id": "m-1",
                    "phone_e164": "+919****210",
                    "business_name": "Lakshmi Silks",
                    "owner_name": "Lakshmi",
                    "preferred_language": "te",
                    "script_preference": "Telugu",
                    "currency": "INR",
                    "stock_policy": "BLOCK_NEGATIVE",
                    "is_approved": True,
                    "gstin": "36AABCU9603R1ZM",
                    "created_at": datetime(2026, 11, 30, tzinfo=timezone.utc).isoformat(),
                    "transaction_count": 4,
                    "pending_candidates": 1,
                    "message_count": 9,
                }
            ], {"reachable": True, "latency_ms": 1.2}
        return {
            "recent_messages": [{"id": "wm-1", "processing_status": "DONE"}],
            "recent_candidates": [{"candidate_id": "c-1", "posting_status": "PENDING_CONFIRMATION"}],
        }, {"reachable": True, "latency_ms": 1.5}

    monkeypatch.setattr(admin_endpoints, "_query_postgres", fake_query)
    client = _client()
    headers = {"Authorization": f"Bearer {token}"}

    t_resp = client.get("/api/v1/admin/tenants", headers=headers)
    assert t_resp.status_code == 200
    assert t_resp.json()["count"] == 1
    assert t_resp.json()["tenants"][0]["business_name"] == "Lakshmi Silks"

    p_resp = client.get("/api/v1/admin/processing", headers=headers)
    assert p_resp.status_code == 200
    assert len(p_resp.json()["processing"]["recent_messages"]) == 1
    assert len(p_resp.json()["processing"]["recent_candidates"]) == 1



def test_admin_console_html_served():
    client = _client()
    resp = client.get("/admin")
    assert resp.status_code == 200
    assert "BizBuddy — Admin Monitoring Console" in resp.text
