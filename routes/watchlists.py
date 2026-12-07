"""
Watchlist API Routes
自选股列表 API 端点 — uses unified auth
"""
from fastapi import APIRouter, HTTPException, Query, Depends, Response
from typing import Optional, List

from auth.dependencies import get_current_user, UserContext
from schemas.watchlist import (
    Watchlist, WatchlistCreate, WatchlistUpdate,
    WatchlistAddSymbols, WatchlistSummaryResponse, WatchlistSymbolWeightUpdate,
)
from services.watchlist import watchlist_service
from services.watchlist.service import WatchlistNotFoundError
from services.watchlist_risk_alert_service import WatchlistRiskAlertService
from services.watchlist_signal_service import WatchlistSignalService
from utils.logger import get_logger

logger = get_logger()


def _watchlist_risk_alert_service() -> WatchlistRiskAlertService:
    return WatchlistRiskAlertService()


def _watchlist_signal_service() -> WatchlistSignalService:
    return WatchlistSignalService()

router = APIRouter(prefix="/api/watchlists", tags=["watchlists"])


def _require_watchlist_owner(watchlist_id: str, user: UserContext) -> None:
    if not watchlist_service.is_watchlist_owner(watchlist_id, user.user_id):
        raise HTTPException(status_code=404, detail="Watchlist not found")


@router.get("", response_model=List[Watchlist])
async def list_watchlists(user: UserContext = Depends(get_current_user)):
    try:
        return watchlist_service.get_user_watchlists(user.user_id)
    except Exception as e:
        logger.error(f"Error listing watchlists: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("", response_model=Watchlist)
async def create_watchlist(
    data: WatchlistCreate,
    user: UserContext = Depends(get_current_user),
):
    try:
        return watchlist_service.create_watchlist(user.user_id, data)
    except Exception as e:
        logger.error(f"Error creating watchlist: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/risk-alerts/unread-count")
async def get_risk_alert_unread_count(user: UserContext = Depends(get_current_user)):
    try:
        user_id = user.user_id
        return {"count": _watchlist_risk_alert_service().get_unread_count(user_id)}
    except Exception as e:
        logger.error(f"Error getting risk alert unread count: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/risk-alerts")
async def list_risk_alerts(
    limit: int = Query(20, ge=1, le=100),
    unread_only: bool = Query(False),
    user: UserContext = Depends(get_current_user),
):
    try:
        user_id = user.user_id
        return _watchlist_risk_alert_service().list_alerts(
            user_id=user_id,
            limit=limit,
            unread_only=unread_only,
        )
    except Exception as e:
        logger.error(f"Error listing risk alerts: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/risk-alerts/mark-read")
async def mark_risk_alerts_read(user: UserContext = Depends(get_current_user)):
    try:
        user_id = user.user_id
        return _watchlist_risk_alert_service().mark_all_read(user_id)
    except Exception as e:
        logger.error(f"Error marking risk alerts read: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/signal-alerts")
async def list_signal_alerts(
    limit: int = Query(20, ge=1, le=100),
    unread_only: bool = Query(False),
    user: UserContext = Depends(get_current_user),
):
    try:
        user_id = user.user_id
        return _watchlist_signal_service().list_alerts(
            user_id=user_id,
            limit=limit,
            unread_only=unread_only,
        )
    except Exception as e:
        logger.error(f"Error listing signal alerts: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/signal-alerts/mark-read")
async def mark_signal_alerts_read(user: UserContext = Depends(get_current_user)):
    try:
        user_id = user.user_id
        return _watchlist_signal_service().mark_all_read(user_id)
    except Exception as e:
        logger.error(f"Error marking signal alerts read: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/{watchlist_id}", response_model=Watchlist)
async def update_watchlist(
    watchlist_id: str,
    data: WatchlistUpdate,
    user: UserContext = Depends(get_current_user),
):
    raise HTTPException(status_code=501, detail="Not implemented")


@router.post("/{watchlist_id}/symbols")
async def add_symbols(
    watchlist_id: str,
    data: WatchlistAddSymbols,
    user: UserContext = Depends(get_current_user),
):
    try:
        _require_watchlist_owner(watchlist_id, user)
        added = watchlist_service.add_symbols(watchlist_id, data.ts_codes)
        return {"added": added, "total": len(data.ts_codes)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error adding symbols: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{watchlist_id}/symbols/{ts_code}")
async def remove_symbol(
    watchlist_id: str,
    ts_code: str,
    user: UserContext = Depends(get_current_user),
):
    try:
        _require_watchlist_owner(watchlist_id, user)
        removed = watchlist_service.remove_symbol(watchlist_id, ts_code)
        if not removed:
            raise HTTPException(status_code=404, detail="Symbol not found")
        return {"removed": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing symbol: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/{watchlist_id}/symbols/{ts_code}/weight")
async def update_symbol_weight(
    watchlist_id: str,
    ts_code: str,
    data: WatchlistSymbolWeightUpdate,
    user: UserContext = Depends(get_current_user),
):
    try:
        _require_watchlist_owner(watchlist_id, user)
        updated = watchlist_service.update_symbol_weight(
            watchlist_id,
            ts_code,
            data.weight_pct,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Symbol not found")
        return {"updated": True, "weight_pct": data.weight_pct}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating symbol weight: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{watchlist_id}/summary", response_model=WatchlistSummaryResponse)
async def get_summary(
    watchlist_id: str,
    response: Response,
    asof: Optional[str] = Query(None, description="日期 YYYY-MM-DD"),
    sort: str = Query("SCORE_DESC", description="排序方式"),
    filters: Optional[str] = Query(None, description="过滤条件，逗号分隔"),
    phase: str = Query("full", description="加载阶段：fast=缓存+骨架，full=完整指标"),
    user: UserContext = Depends(get_current_user),
):
    try:
        filter_list = filters.split(",") if filters else []
        normalized_phase = phase if phase in {"fast", "full"} else "full"
        summary = watchlist_service.get_summary(
            watchlist_id=watchlist_id,
            user_id=user.user_id,
            asof=asof,
            sort=sort,
            filters=filter_list,
            phase=normalized_phase,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return summary
    except WatchlistNotFoundError:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    except Exception as e:
        logger.error(f"Error getting summary: {e}")
        raise HTTPException(status_code=500, detail=str(e))
