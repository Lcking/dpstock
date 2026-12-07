"""Privacy contracts for the watchlist API, using temporary fixtures only."""
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth.dependencies import UserContext
from routes.watchlists import get_current_user, router
from services.trend import TrendResult
from services.watchlist import watchlist_service
from services.watchlist.cache import watchlist_summary_cache


CODE = "600519.SH"
ASOF = "2026-01-02"
URL = "/api/watchlists"


@pytest.fixture
def account_api(isolated_db, monkeypatch):
    with sqlite3.connect(isolated_db) as conn:
        for account, candidate, weight, created in (
            ("alpha", "A", 10, "2025-12-30"),
            ("beta", "B", 30, "2025-12-31"),
            ("guest", None, 50, "2026-01-01"),
        ):
            conn.execute(
                "INSERT INTO watchlists (id, user_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (f"list-{account}", account, "fixture", created, created),
            )
            conn.execute(
                "INSERT INTO watchlist_items (watchlist_id, ts_code, name, weight_pct, added_at) VALUES (?, ?, ?, ?, ?)",
                (f"list-{account}", CODE, "fixture", weight, created),
            )
            if candidate:
                conn.execute(
                    """INSERT INTO judgments
                       (id, user_id, stock_code, candidate, status, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 'active', ?, ?)""",
                    (f"fixture-{account}", account, CODE, candidate, created, created),
                )

    monkeypatch.setattr(watchlist_service, "_get_risk_list_hits", lambda codes: ([], None))
    monkeypatch.setattr("services.a_share_industry_lookup.AShareIndustryLookup.lookup", lambda code: None)
    monkeypatch.setattr(watchlist_service, "_get_price_info", lambda *args: (17.0, 1.0, "fixture"))
    monkeypatch.setattr(
        watchlist_service, "_build_trend",
        lambda *args: TrendResult(direction="sideways", strength=0),
    )
    calls = []

    def market(*args):
        calls.append(args)
        return SimpleNamespace(relative_strength=None, capital_flow=None, events=None)

    monkeypatch.setattr("services.watchlist.service.enhancement_orchestrator.enhance", market)

    viewer = ["alpha"]
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: UserContext(
        user_id=viewer[0],
        identity_type="anonymous" if viewer[0] == "guest" else "email_anchor",
        is_authenticated=viewer[0] != "guest",
    )
    watchlist_summary_cache.clear()
    with TestClient(app) as client:
        yield client, viewer, calls
    watchlist_summary_cache.clear()


def test_fast_and_full_summaries_keep_account_data_out_of_market_cache(account_api):
    client, viewer, calls = account_api

    def item(account, phase):
        viewer[0] = account
        response = client.get(f"{URL}/list-{account}/summary", params={"asof": ASOF, "phase": phase})
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "private, no-store"
        return response.json()["items"][0]

    cold = item("alpha", "fast")
    assert cold["is_skeleton"] is True
    assert cold["judgement"]["candidate"] == "A"
    assert calls == []

    for account, phase, candidate, weight in (
        ("alpha", "full", "A", 10),
        ("beta", "fast", "B", 30),
        ("guest", "full", None, 50),
        ("alpha", "fast", "A", 10),
    ):
        result = item(account, phase)
        assert result["price"] == 17.0
        assert result["weight_pct"] == weight
        assert result["judgement"]["candidate"] == candidate
        assert result["judgement"]["has_active"] is (candidate is not None)

    assert calls == [(CODE, ASOF)]
    cached = watchlist_summary_cache.get(CODE, ASOF)
    assert cached.judgement.candidate is None
    assert not cached.judgement.has_active
    assert cached.weight_pct is None


def test_watchlist_resource_requires_owner(account_api):
    client, viewer, calls = account_api
    viewer[0] = "guest"
    for method, path, body in (
        ("GET", "/summary", {}),
        ("POST", "/symbols", {"json": {"ts_codes": ["000001.SZ"]}}),
        ("DELETE", f"/symbols/{CODE}", {}),
        ("PATCH", f"/symbols/{CODE}/weight", {"json": {"weight_pct": 90}}),
    ):
        response = client.request(method, f"{URL}/list-alpha{path}", **body)
        assert response.status_code == 404, response.text
    assert calls == []
