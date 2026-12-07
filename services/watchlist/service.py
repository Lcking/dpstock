"""
Watchlist Service
自选股列表服务 - 核心业务逻辑
"""
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import List, Optional, Dict, Any, Literal, Tuple
from database.db_factory import DatabaseFactory
from schemas.watchlist import (
    Watchlist, WatchlistCreate, WatchlistItemSummary,
    RelativeStrengthSummary, CapitalFlowSummary, RiskSummary,
    EventSummary, JudgementSummary, WatchlistSummaryResponse,
    WatchlistHealthOverview, IndustryExposureItem, RiskListHitItem,
)
from services.user_service import UserService
from services.trend import trend_calculator, TrendInput, TrendResult
from services.tushare.orchestrator import enhancement_orchestrator
from utils.logger import get_logger

logger = get_logger()


class WatchlistNotFoundError(LookupError):
    """No watchlist exists for this caller and ID."""


class WatchlistService:
    """
    自选股列表服务
    
    职责:
    - CRUD 操作
    - 批量摘要生成 (避免逐只拉取风暴)
    - 排序与筛选
    """
    
    def __init__(self):
        self.db = DatabaseFactory()
        self.user_service = UserService()

    def _get_watchlist_trial_state(self, user_id: str) -> tuple[bool, Optional[str]]:
        is_temporary = self.user_service.is_temporary_user(user_id)
        trial_message = "当前观察仅临时保存在本设备，绑定后长期保存，并支持跨设备同步。" if is_temporary else None
        return is_temporary, trial_message

    def _get_watchlist_owner_id(self, watchlist_id: str) -> Optional[str]:
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT user_id FROM watchlists WHERE id = ? LIMIT 1",
                (watchlist_id,),
            )
            row = cursor.fetchone()
        return row.get("user_id") if row else None

    def is_watchlist_owner(self, watchlist_id: str, user_id: str) -> bool:
        return bool(user_id) and self._get_watchlist_owner_id(watchlist_id) == user_id

    # ========== CRUD ==========
    
    def create_watchlist(self, user_id: str, data: WatchlistCreate) -> Watchlist:
        """创建自选股列表"""
        now = datetime.utcnow().isoformat() + 'Z'
        watchlist_id = f"wl_{uuid.uuid4().hex[:12]}"
        is_temporary, trial_message = self._get_watchlist_trial_state(user_id)
        
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO watchlists (id, user_id, name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
            """, (watchlist_id, user_id, data.name, now, now))
            conn.commit()
        
        return Watchlist(
            id=watchlist_id,
            user_id=user_id,
            name=data.name,
            created_at=datetime.fromisoformat(now.replace('Z', '+00:00')),
            updated_at=datetime.fromisoformat(now.replace('Z', '+00:00')),
            items_count=0,
            is_temporary=is_temporary,
            trial_message=trial_message,
        )
    
    def consolidate_duplicate_watchlists(self, user_id: str) -> None:
        """Merge duplicate lists and drop empty shells left by other-device page visits."""
        if not user_id:
            return

        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT w.id,
                       (SELECT COUNT(*) FROM watchlist_items wi WHERE wi.watchlist_id = w.id) AS items_count,
                       w.created_at
                FROM watchlists w
                WHERE w.user_id = ?
                ORDER BY items_count DESC, w.created_at ASC
                """,
                (user_id,),
            )
            rows = cursor.fetchall()
            if len(rows) <= 1:
                if rows:
                    primary_only = rows[0].get("id")
                    if primary_only:
                        self.dedupe_watchlist_items(primary_only)
                return

            primary_id = rows[0].get("id")
            for row in rows[1:]:
                duplicate_id = row.get("id")
                items_count = int(row.get("items_count") or 0)
                if items_count == 0:
                    cursor.execute("DELETE FROM watchlists WHERE id = ?", (duplicate_id,))
                    continue

                cursor.execute(
                    """
                    SELECT ts_code, name, added_at
                    FROM watchlist_items
                    WHERE watchlist_id = ?
                    """,
                    (duplicate_id,),
                )
                duplicate_items = cursor.fetchall()
                for item in duplicate_items:
                    norm_code = self._normalize_ts_code(str(item.get("ts_code") or ""))
                    if not norm_code:
                        continue
                    cursor.execute(
                        """
                        INSERT OR IGNORE INTO watchlist_items (watchlist_id, ts_code, name, added_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            primary_id,
                            norm_code,
                            item.get("name"),
                            item.get("added_at"),
                        ),
                    )
                cursor.execute("DELETE FROM watchlists WHERE id = ?", (duplicate_id,))

            now = datetime.utcnow().isoformat() + "Z"
            cursor.execute(
                "UPDATE watchlists SET updated_at = ? WHERE id = ?",
                (now, primary_id),
            )
            conn.commit()

        self.dedupe_watchlist_items(primary_id)

    def get_user_watchlists(self, user_id: str) -> List[Watchlist]:
        """获取用户的所有自选股列表"""
        is_temporary, trial_message = self._get_watchlist_trial_state(user_id)
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT w.id, w.user_id, w.name, w.created_at, w.updated_at,
                       (SELECT COUNT(*) FROM watchlist_items WHERE watchlist_id = w.id) as items_count
                FROM watchlists w
                WHERE w.user_id = ?
                ORDER BY items_count DESC, w.created_at ASC
            """, (user_id,))
            rows = cursor.fetchall()
        
        return [
            Watchlist(
                id=row.get('id'),
                user_id=row.get('user_id'),
                name=row.get('name'),
                created_at=datetime.fromisoformat(row.get('created_at', '').replace('Z', '+00:00')),
                updated_at=datetime.fromisoformat(row.get('updated_at', '').replace('Z', '+00:00')),
                items_count=row.get('items_count', 0),
                is_temporary=is_temporary,
                trial_message=trial_message,
            )
            for row in rows
        ]
    
    @staticmethod
    def _normalize_ts_code(raw: str) -> str:
        """将用户输入的股票代码标准化为 tushare 格式（如 600519 → 600519.SH）"""
        code = raw.strip().upper()
        if '.' in code:
            return code
        digits = code.lstrip('SHZ')
        if not digits.isdigit():
            return code
        if digits.startswith('6'):
            return f"{digits}.SH"
        if digits.startswith(('0', '3')):
            return f"{digits}.SZ"
        if digits.startswith(('4', '8')):
            return f"{digits}.BJ"
        return code

    def _matching_stored_ts_codes(self, watchlist_id: str, ts_code: str) -> List[str]:
        """Return raw DB keys that normalize to the same symbol as ts_code."""
        normalized = self._normalize_ts_code(ts_code)
        if not normalized:
            return []
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT ts_code FROM watchlist_items WHERE watchlist_id = ?",
                (watchlist_id,),
            )
            rows = cursor.fetchall()
        return [
            str(row.get("ts_code"))
            for row in rows
            if self._normalize_ts_code(str(row.get("ts_code") or "")) == normalized
        ]

    def _watchlist_items_supports_weight(self, cursor) -> bool:
        cursor.execute("PRAGMA table_info(watchlist_items)")
        for row in cursor.fetchall():
            try:
                col_name = row["name"]
            except (KeyError, TypeError, IndexError):
                col_name = row[1]
            if str(col_name) == "weight_pct":
                return True
        return False

    def dedupe_watchlist_items(self, watchlist_id: str) -> int:
        """
        Merge rows that normalize to the same ts_code (e.g. 600519 + 600519.SH).

        Returns the number of redundant rows removed.
        """
        merged = 0
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            supports_weight = self._watchlist_items_supports_weight(cursor)
            select_sql = (
                "SELECT ts_code, name, weight_pct, added_at FROM watchlist_items WHERE watchlist_id = ?"
                if supports_weight
                else "SELECT ts_code, name, added_at FROM watchlist_items WHERE watchlist_id = ?"
            )
            cursor.execute(select_sql, (watchlist_id,))
            rows = [dict(row) for row in cursor.fetchall()]
            groups: Dict[str, List[Dict[str, Any]]] = {}
            for row in rows:
                norm = self._normalize_ts_code(str(row.get("ts_code") or ""))
                if not norm:
                    continue
                groups.setdefault(norm, []).append(row)

            changed = False
            for norm, group in groups.items():
                if len(group) == 1 and group[0].get("ts_code") == norm:
                    continue

                best_name = None
                best_weight = None
                best_added = None
                for row in group:
                    name = str(row.get("name") or "").strip() or None
                    if name and (not best_name or len(name) > len(best_name)):
                        best_name = name
                    raw_weight = row.get("weight_pct")
                    if raw_weight is not None and best_weight is None:
                        try:
                            best_weight = float(raw_weight)
                        except (TypeError, ValueError):
                            pass
                    added = row.get("added_at")
                    if added and (not best_added or str(added) < str(best_added)):
                        best_added = added

                for row in group:
                    cursor.execute(
                        "DELETE FROM watchlist_items WHERE watchlist_id = ? AND ts_code = ?",
                        (watchlist_id, row.get("ts_code")),
                    )
                merged += max(0, len(group) - 1)
                changed = True

                added_at = best_added or datetime.utcnow().isoformat() + "Z"
                if supports_weight:
                    cursor.execute(
                        """
                        INSERT INTO watchlist_items (watchlist_id, ts_code, name, weight_pct, added_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (watchlist_id, norm, best_name, best_weight, added_at),
                    )
                else:
                    cursor.execute(
                        """
                        INSERT INTO watchlist_items (watchlist_id, ts_code, name, added_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (watchlist_id, norm, best_name, added_at),
                    )

            if changed:
                now = datetime.utcnow().isoformat() + "Z"
                cursor.execute(
                    "UPDATE watchlists SET updated_at = ? WHERE id = ?",
                    (now, watchlist_id),
                )
                conn.commit()

        if merged > 0:
            logger.info(f"[Watchlist] deduped {merged} alias rows in {watchlist_id}")
        return merged

    def add_symbols(self, watchlist_id: str, ts_codes: List[str]) -> int:
        """添加标的到自选股列表"""
        now = datetime.utcnow().isoformat() + 'Z'
        added = 0
        
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            for raw_code in ts_codes:
                ts_code = self._normalize_ts_code(raw_code)
                try:
                    cursor.execute("""
                        INSERT OR IGNORE INTO watchlist_items (watchlist_id, ts_code, added_at)
                        VALUES (?, ?, ?)
                    """, (watchlist_id, ts_code, now))
                    if cursor.rowcount > 0:
                        added += 1
                except Exception as e:
                    logger.warning(f"Failed to add {ts_code}: {e}")
            
            # 更新列表的 updated_at
            cursor.execute("""
                UPDATE watchlists SET updated_at = ? WHERE id = ?
            """, (now, watchlist_id))
            conn.commit()
        
        return added
    
    def remove_symbol(self, watchlist_id: str, ts_code: str) -> bool:
        """从自选股列表移除标的（兼容 legacy 与规范化 ts_code 别名）"""
        stored_codes = self._matching_stored_ts_codes(watchlist_id, ts_code)
        if not stored_codes:
            return False

        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            for stored_code in stored_codes:
                cursor.execute(
                    """
                    DELETE FROM watchlist_items
                    WHERE watchlist_id = ? AND ts_code = ?
                    """,
                    (watchlist_id, stored_code),
                )

            now = datetime.utcnow().isoformat() + "Z"
            cursor.execute(
                "UPDATE watchlists SET updated_at = ? WHERE id = ?",
                (now, watchlist_id),
            )
            conn.commit()

        return True
    
    def get_watchlist_item_weights(self, watchlist_id: str) -> Dict[str, Optional[float]]:
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT ts_code, weight_pct
                FROM watchlist_items
                WHERE watchlist_id = ?
                """,
                (watchlist_id,),
            )
            rows = cursor.fetchall()
        weights: Dict[str, Optional[float]] = {}
        for row in rows:
            ts_code = self._normalize_ts_code(str(row.get("ts_code") or ""))
            raw_weight = row.get("weight_pct")
            if raw_weight is None:
                weights[ts_code] = None
            else:
                try:
                    weights[ts_code] = float(raw_weight)
                except (TypeError, ValueError):
                    weights[ts_code] = None
        return weights

    def update_symbol_weight(
        self,
        watchlist_id: str,
        ts_code: str,
        weight_pct: Optional[float],
    ) -> bool:
        normalized = self._normalize_ts_code(ts_code)
        self.dedupe_watchlist_items(watchlist_id)
        stored_codes = self._matching_stored_ts_codes(watchlist_id, normalized)
        if not stored_codes:
            return False

        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            updated = False
            for stored_code in stored_codes:
                cursor.execute(
                    """
                    UPDATE watchlist_items
                    SET weight_pct = ?
                    WHERE watchlist_id = ? AND ts_code = ?
                    """,
                    (weight_pct, watchlist_id, stored_code),
                )
                if cursor.rowcount > 0:
                    updated = True
            if updated:
                now = datetime.utcnow().isoformat() + "Z"
                cursor.execute(
                    "UPDATE watchlists SET updated_at = ? WHERE id = ?",
                    (now, watchlist_id),
                )
            conn.commit()
        return updated

    def get_watchlist_items(self, watchlist_id: str) -> List[str]:
        """获取自选股列表中的所有标的代码"""
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT ts_code FROM watchlist_items
                WHERE watchlist_id = ?
                ORDER BY added_at DESC
            """, (watchlist_id,))
            rows = cursor.fetchall()
        
        return [row.get('ts_code') for row in rows]
    
    # ========== 批量摘要 ==========
    
    def get_summary(
        self,
        watchlist_id: str,
        asof: Optional[str] = None,
        sort: str = "SCORE_DESC",
        filters: Optional[List[str]] = None,
        phase: str = "full",
        *,
        user_id: str,
    ) -> WatchlistSummaryResponse:
        """
        获取批量摘要 (核心接口)
        
        PRD 强制: 必须批量返回，避免逐只触发 analysis 风暴
        phase=fast: 仅返回缓存命中 + 骨架行，用于首屏快速展示
        """
        if not self.is_watchlist_owner(watchlist_id, user_id):
            raise WatchlistNotFoundError()

        if asof is None:
            asof = datetime.now().strftime('%Y-%m-%d')

        self.dedupe_watchlist_items(watchlist_id)

        # 获取标的列表
        item_records = self.get_watchlist_item_records(watchlist_id, user_id=user_id)
        ts_codes = [record["ts_code"] for record in item_records]
        is_temporary, trial_message = self._get_watchlist_trial_state(user_id)
        
        if not ts_codes:
            return WatchlistSummaryResponse(
                watchlist_id=watchlist_id,
                asof=asof,
                items=[],
                total_count=0,
                filtered_count=0,
                health_overview=WatchlistHealthOverview(),
                is_temporary=is_temporary,
                trial_message=trial_message,
            )
        
        weights_by_code = {
            record["ts_code"]: record.get("weight_pct") for record in item_records
        }
        names_by_code = {
            record["ts_code"]: record.get("name") for record in item_records
        }
        risk_hits, risk_trade_date = self._get_risk_list_hits(ts_codes)

        if phase == "fast":
            summaries = self._batch_generate_summaries_fast(ts_codes, asof, names_by_code)
        else:
            summaries = self._batch_generate_summaries(ts_codes, asof)
        judgements = self._get_judgement_statuses(user_id, ts_codes)
        # Cached objects are market-only. Attach account data to request-local copies.
        summaries = [summary.model_copy(deep=True) for summary in summaries]
        for summary in summaries:
            summary.judgement = judgements.get(summary.ts_code, JudgementSummary())
            summary.weight_pct = weights_by_code.get(summary.ts_code)
            self._apply_risk_list_flags(summary, risk_hits)
        filtered = self._apply_filters(summaries, filters or [])
        
        # 应用排序
        sorted_items = self._apply_sort(filtered, sort)
        
        return WatchlistSummaryResponse(
            watchlist_id=watchlist_id,
            asof=asof,
            items=sorted_items,
            total_count=len(ts_codes),
            filtered_count=len(sorted_items),
            health_overview=self._build_health_overview(
                sorted_items,
                weights_by_code,
                risk_hits=risk_hits,
                risk_trade_date=risk_trade_date,
            ),
            is_temporary=is_temporary,
            trial_message=trial_message,
        )

    def get_watchlist_item_records(
        self, watchlist_id: str, *, user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        sql = """
            SELECT ts_code, name, weight_pct
            FROM watchlist_items
            WHERE watchlist_id = ?
        """
        params = (watchlist_id,)
        if user_id is not None:
            sql += " AND EXISTS (SELECT 1 FROM watchlists WHERE id = ? AND user_id = ?)"
            params += (watchlist_id, user_id)
        sql += " ORDER BY added_at DESC"
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows = cursor.fetchall()
        records = []
        seen_codes = set()
        for row in rows:
            ts_code = self._normalize_ts_code(str(row.get("ts_code") or ""))
            if not ts_code or ts_code in seen_codes:
                continue
            seen_codes.add(ts_code)
            raw_weight = row.get("weight_pct")
            weight_pct = None
            if raw_weight is not None:
                try:
                    weight_pct = float(raw_weight)
                except (TypeError, ValueError):
                    weight_pct = None
            records.append(
                {
                    "ts_code": ts_code,
                    "name": str(row.get("name") or "").strip() or None,
                    "weight_pct": weight_pct,
                }
            )
        return records
    
    def _batch_generate_summaries(
        self, 
        ts_codes: List[str], 
        asof: str
    ) -> List[WatchlistItemSummary]:
        """批量生成摘要（并行拉取，保留原顺序）"""
        if not ts_codes:
            return []
        if len(ts_codes) == 1:
            return [self._generate_single_summary(ts_codes[0], asof)]

        max_workers = min(4, len(ts_codes))
        results_by_code: Dict[str, WatchlistItemSummary] = {}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(self._generate_single_summary, ts_code, asof): ts_code
                for ts_code in ts_codes
            }
            for future in as_completed(futures):
                ts_code = futures[future]
                try:
                    results_by_code[ts_code] = future.result()
                except Exception as e:
                    logger.error(f"Failed to generate summary for {ts_code}: {e}")
                    results_by_code[ts_code] = self._degraded_summary(ts_code, asof)

        return [results_by_code[code] for code in ts_codes if code in results_by_code]

    def _batch_generate_summaries_fast(
        self,
        ts_codes: List[str],
        asof: str,
        names_by_code: Optional[Dict[str, Optional[str]]] = None,
    ) -> List[WatchlistItemSummary]:
        from .cache import watchlist_summary_cache

        summaries: List[WatchlistItemSummary] = []
        names_by_code = names_by_code or {}
        for ts_code in ts_codes:
            normalized = self._normalize_ts_code(ts_code)
            cached = watchlist_summary_cache.get(normalized, asof)
            if cached is not None:
                summaries.append(cached)
            else:
                summaries.append(
                    self._skeleton_summary(
                        normalized,
                        asof,
                        name=names_by_code.get(normalized),
                    )
                )
        return summaries

    def _skeleton_summary(
        self,
        ts_code: str,
        asof: str,
        name: Optional[str] = None,
    ) -> WatchlistItemSummary:
        display_name = name or self._resolve_display_name(ts_code) or ts_code
        return WatchlistItemSummary(
            ts_code=ts_code,
            name=display_name,
            asof=asof,
            price=0.0,
            change_pct=None,
            trend=TrendResult(
                direction="sideways",
                strength=0,
                degraded=True,
                evidence=["指标加载中…"],
            ),
            relative_strength=RelativeStrengthSummary(),
            capital_flow=CapitalFlowSummary(label="不可用", available=False, degraded=True),
            risk=RiskSummary(level="medium"),
            events=EventSummary(flag="unavailable", available=False),
            judgement=JudgementSummary(),
            is_skeleton=True,
        )

    def _resolve_display_name(self, ts_code: str) -> Optional[str]:
        try:
            from services.search_snapshot_service import SearchSnapshotService

            code = ts_code.split(".")[0]
            for row in SearchSnapshotService().search_a_shares(code, limit=1):
                if row.get("symbol") == code:
                    return row.get("name")
        except Exception:
            return None
        return None

    def _get_risk_list_hits(
        self,
        ts_codes: List[str],
    ) -> tuple[List[RiskListHitItem], Optional[str]]:
        from services.risk_stock_service import RiskStockService

        if not ts_codes:
            return [], None

        service = RiskStockService()
        trade_date = service.get_latest_trade_date()
        if not trade_date:
            return [], None

        risk_items = service.get_items(trade_date=trade_date)
        if not risk_items:
            return [], trade_date

        watch_codes = {self._normalize_ts_code(code) for code in ts_codes}
        hits: List[RiskListHitItem] = []
        for item in risk_items:
            code = self._normalize_ts_code(str(item.get("ts_code") or ""))
            if code not in watch_codes:
                continue
            hits.append(
                RiskListHitItem(
                    ts_code=code,
                    name=str(item.get("name") or code),
                    trade_date=trade_date,
                    tags=self._parse_risk_tags(item.get("tags_json")),
                    risk_level=str(item.get("risk_level") or "high"),
                    reason=str(item.get("reason") or ""),
                )
            )
        hits.sort(key=lambda hit: hit.ts_code)
        return hits, trade_date

    def _parse_risk_tags(self, raw_tags: Any) -> List[str]:
        if isinstance(raw_tags, list):
            return [str(tag) for tag in raw_tags if tag]
        try:
            import json

            parsed = json.loads(raw_tags or "[]")
            return [str(tag) for tag in parsed if tag] if isinstance(parsed, list) else []
        except Exception:
            return []

    def _apply_risk_list_flags(
        self,
        summary: WatchlistItemSummary,
        risk_hits: List[RiskListHitItem],
    ) -> None:
        hit_map = {hit.ts_code: hit for hit in risk_hits}
        hit = hit_map.get(summary.ts_code)
        if not hit:
            summary.on_risk_list = False
            summary.risk_list_tags = []
            return
        summary.on_risk_list = True
        summary.risk_list_tags = list(hit.tags)

    def _generate_single_summary(
        self,
        ts_code: str,
        asof: str
    ) -> WatchlistItemSummary:
        """生成单个标的摘要（带缓存）"""
        from .cache import watchlist_summary_cache

        ts_code = self._normalize_ts_code(ts_code)

        cached = watchlist_summary_cache.get(ts_code, asof)
        if cached is not None:
            logger.debug(f"[Watchlist] Cache HIT for {ts_code}")
            return cached

        logger.debug(f"[Watchlist] Cache MISS for {ts_code}, generating...")

        enhancements = enhancement_orchestrator.enhance(ts_code, asof)
        
        # 提取各模块数据
        rs_data = enhancements.relative_strength
        flow_data = enhancements.capital_flow
        events_data = enhancements.events
        
        # 构建 Trend (需要从数据源获取MA数据)
        trend = self._build_trend(ts_code, asof)
        
        # 构建 RelativeStrength
        relative_strength = self._build_rs_summary(rs_data)
        
        # 构建 CapitalFlow
        capital_flow = self._build_flow_summary(flow_data)
        
        # 构建 Risk
        risk = self._build_risk_summary(rs_data, flow_data)
        
        # 构建 Events
        events = self._build_events_summary(events_data)
        
        # 获取价格信息
        price, change_pct, name = self._get_price_info(ts_code, asof)
        
        summary = WatchlistItemSummary(
            ts_code=ts_code,
            name=name or ts_code,
            asof=asof,
            price=price,
            change_pct=change_pct,
            trend=trend,
            relative_strength=relative_strength,
            capital_flow=capital_flow,
            risk=risk,
            events=events,
            judgement=JudgementSummary(),
        )
        
        # Store in cache
        watchlist_summary_cache.set(ts_code, asof, summary)
        
        return summary
    
    def _build_trend(self, ts_code: str, asof: str) -> TrendResult:
        """构建趋势数据"""
        try:
            from services.tushare.client import tushare_client
            from datetime import timedelta
            
            normalized = self._normalize_ts_code(ts_code)
            
            end_date = datetime.now()
            start_date = end_date - timedelta(days=400)
            
            start_str = start_date.strftime('%Y%m%d')
            end_str = end_date.strftime('%Y%m%d')
            
            df = tushare_client.get_daily(normalized, start_date=start_str, end_date=end_str)
            
            if df is None or df.empty:
                return TrendResult(
                    direction="sideways",
                    strength=0,
                    degraded=True,
                    evidence=["无法获取行情数据"]
                )
            
            # Tushare 返回的数据通常是倒序的 (最新在前)，需要反转为时间正序以计算 rolling
            df = df.sort_values('trade_date')
            
            # 计算MA
            df['ma5'] = df['close'].rolling(5).mean()
            df['ma20'] = df['close'].rolling(20).mean()
            df['ma60'] = df['close'].rolling(60).mean()
            df['ma200'] = df['close'].rolling(200).mean()
            
            latest = df.iloc[-1]
            prev20 = df.iloc[-21] if len(df) > 20 else None
            
            input_data = TrendInput(
                close=latest['close'],
                ma5=latest.get('ma5'),
                ma20=latest.get('ma20'),
                ma60=latest.get('ma60'),
                ma200=latest.get('ma200'),
                ma200_prev20=prev20['ma200'] if prev20 is not None and 'ma200' in prev20 else None
            )
            
            return trend_calculator.calculate(input_data)
            
        except Exception as e:
            logger.error(f"Error building trend for {ts_code}: {e}")
            return TrendResult(
                direction="sideways",
                strength=0,
                degraded=True,
                evidence=["趋势计算失败"]
            )
    
    def _build_rs_summary(self, rs_data) -> RelativeStrengthSummary:
        """构建相对强弱摘要"""
        if rs_data is None or not rs_data.available:
            return RelativeStrengthSummary(
                excess_20d_vs_000300=None,
                label_20d=None,
                bench="000300.SH"
            )
        
        # 从 key_metrics 提取
        excess_20d = None
        for m in rs_data.key_metrics or []:
            if m.key == 'excess_20d':
                excess_20d = m.value / 100 if m.value else None  # 转换为小数
        
        # 判断 label
        label = None
        if excess_20d is not None:
            if excess_20d >= 0.015:
                label = "strong"
            elif excess_20d <= -0.015:
                label = "weak"
            else:
                label = "neutral"
        
        return RelativeStrengthSummary(
            excess_20d_vs_000300=excess_20d,
            label_20d=label,
            bench="000300.SH"
        )
    
    def _build_flow_summary(self, flow_data) -> CapitalFlowSummary:
        """构建资金流向摘要"""
        if flow_data is None or not flow_data.available:
            return CapitalFlowSummary(
                label="不可用",
                net_inflow_5d=None,
                available=False,
                degraded=True
            )
        
        # 从 key_metrics 提取
        label = "中性"
        net_5d = None
        
        for m in flow_data.key_metrics or []:
            if m.key == 'flow_label':
                label = m.value or "中性"
            elif m.key == 'net_inflow_5d':
                net_5d = m.value * 100000000 if m.value else None  # 亿转元
        
        return CapitalFlowSummary(
            label=label,
            net_inflow_5d=net_5d,
            available=True,
            degraded=flow_data.degraded
        )
    
    def _build_risk_summary(self, rs_data, flow_data) -> RiskSummary:
        """构建风险摘要"""
        # 简单规则: 弱势 + 资金流出 = high, 强势 + 资金流入 = low
        level = "medium"
        
        rs_weak = False
        flow_negative = False
        
        if rs_data and rs_data.available:
            for m in rs_data.key_metrics or []:
                if m.key == 'excess_20d' and m.value is not None:
                    if m.value <= -3:
                        rs_weak = True
        
        if flow_data and flow_data.available:
            for m in flow_data.key_metrics or []:
                if m.key == 'flow_label':
                    if m.value in ('分歧放量', '缩量阴跌'):
                        flow_negative = True
        
        if rs_weak and flow_negative:
            level = "high"
        elif not rs_weak and not flow_negative:
            level = "low"
        
        return RiskSummary(level=level, vol_percentile=None)
    
    def _build_events_summary(self, events_data) -> EventSummary:
        """构建事件摘要"""
        if events_data is None or not events_data.available:
            return EventSummary(
                flag="unavailable",
                event_count_30d=0,
                available=False
            )
        
        count = 0
        has_action = False
        
        for m in events_data.key_metrics or []:
            if m.key == 'event_count_30d':
                count = m.value or 0
            elif m.key == 'has_corporate_action':
                has_action = bool(m.value)
        
        if has_action:
            flag = "major"
        elif count > 0:
            flag = "minor"
        else:
            flag = "none"
        
        return EventSummary(
            flag=flag,
            event_count_30d=count,
            available=True
        )
    
    def _get_judgement_statuses(
        self, user_id: str, ts_codes: List[str],
    ) -> Dict[str, JudgementSummary]:
        """Read only this caller's active judgments, outside the shared market cache."""
        if not user_id or not ts_codes:
            return {}
        summaries: Dict[str, JudgementSummary] = {}
        try:
            with self.db.get_connection() as conn:
                cursor = conn.cursor()
                # Bound each IN clause to stay below SQLite's parameter limit.
                for start in range(0, len(ts_codes), 500):
                    codes = ts_codes[start:start + 500]
                    placeholders = ", ".join("?" for _ in codes)
                    cursor.execute(f"""
                        SELECT stock_code, candidate, validation_date
                        FROM judgments
                        WHERE user_id = ? AND stock_code IN ({placeholders})
                          AND status IN ('active', 'pending')
                        ORDER BY created_at DESC, id DESC
                    """, (user_id, *codes))
                    for row in cursor:
                        code = row["stock_code"]
                        if code in summaries:
                            continue
                        days_left = None
                        if row["validation_date"]:
                            try:
                                val_dt = datetime.fromisoformat(row["validation_date"].replace("Z", "+00:00"))
                                days_left = max(0, (val_dt - datetime.now(val_dt.tzinfo)).days)
                            except (TypeError, ValueError):
                                pass
                        summaries[code] = JudgementSummary(
                            has_active=True,
                            candidate=row["candidate"] if row["candidate"] in {"A", "B", "C"} else None,
                            validation_period_days=7,
                            days_left=days_left,
                        )
        except Exception as e:
            logger.debug(f"Error getting watchlist judgement statuses: {e}")
            return {}
        return summaries

    def _get_price_info(self, ts_code: str, asof: str):
        """获取价格信息及股票名称"""
        try:
            from services.tushare.client import tushare_client
            from datetime import timedelta

            # 确保代码带后缀
            normalized = self._normalize_ts_code(ts_code)

            # 获取股票名称
            name = None
            try:
                name_df = tushare_client.get_stock_basic(normalized)
                if name_df is not None and not name_df.empty:
                    name = name_df.iloc[0].get('name')
            except Exception:
                pass

            # 获取最近行情
            end_dt = datetime.now()
            start_dt = end_dt - timedelta(days=10)
            df = tushare_client.get_daily(
                normalized,
                start_date=start_dt.strftime('%Y%m%d'),
                end_date=end_dt.strftime('%Y%m%d'),
            )

            if df is not None and not df.empty:
                df = df.sort_values('trade_date')
                latest = df.iloc[-1]
                price = float(latest['close'])
                change_pct = float(latest['pct_chg']) / 100 if 'pct_chg' in latest and latest['pct_chg'] is not None else None
                return price, change_pct, name

            return 0.0, None, name
        except Exception as e:
            logger.warning(f"[Watchlist] _get_price_info failed for {ts_code}: {e}")

        return 0.0, None, None
    
    def _degraded_summary(self, ts_code: str, asof: str) -> WatchlistItemSummary:
        """降级摘要"""
        return WatchlistItemSummary(
            ts_code=ts_code,
            name=ts_code,
            asof=asof,
            price=0.0,
            change_pct=None,
            trend=TrendResult(
                direction="sideways",
                strength=0,
                degraded=True,
                evidence=["数据获取失败"]
            ),
            relative_strength=RelativeStrengthSummary(),
            capital_flow=CapitalFlowSummary(label="不可用", available=False, degraded=True),
            risk=RiskSummary(level="medium"),
            events=EventSummary(flag="unavailable", available=False),
            judgement=JudgementSummary()
        )

    def _build_health_overview(
        self,
        items: List[WatchlistItemSummary],
        weights_by_code: Optional[Dict[str, Optional[float]]] = None,
        risk_hits: Optional[List[RiskListHitItem]] = None,
        risk_trade_date: Optional[str] = None,
    ) -> WatchlistHealthOverview:
        total = len(items)
        if total == 0:
            return WatchlistHealthOverview()

        strong_count = 0
        weak_count = 0
        high_risk_count = 0
        active_judgment_count = 0
        scores = []

        for item in items:
            score = self._calc_structure_score(item)
            scores.append(score)

            # Keep high_risk_count aligned with the table "风险" column (risk.level only).
            is_high_risk = item.risk.level == "high"
            is_strong = (item.trend.direction == "up" and item.risk.level != "high") or item.relative_strength.label_20d == "strong"
            is_weak = item.trend.direction == "down" or item.relative_strength.label_20d == "weak"

            if is_high_risk:
                high_risk_count += 1
            elif is_weak:
                weak_count += 1
            elif is_strong:
                strong_count += 1
            if item.judgement.has_active:
                active_judgment_count += 1

        watch_count = max(0, total - strong_count - weak_count - high_risk_count)
        health_score = round(sum(scores) / total)
        if high_risk_count / total >= 0.3:
            label = "风险偏高"
        elif weak_count > strong_count:
            label = "偏弱"
        elif strong_count > weak_count:
            label = "偏强"
        else:
            label = "均衡"
        industry_count, top_industries, concentration_level, concentration_note, uses_position_weights = (
            self._build_industry_exposure(items, weights_by_code or {})
        )
        summary_line = self._build_health_summary_line(
            label=label,
            total=total,
            strong_count=strong_count,
            weak_count=weak_count,
            high_risk_count=high_risk_count,
            active_judgment_count=active_judgment_count,
            concentration_note=concentration_note,
            risk_hits=risk_hits or [],
        )

        return WatchlistHealthOverview(
            total_count=total,
            strong_count=strong_count,
            weak_count=weak_count,
            high_risk_count=high_risk_count,
            watch_count=watch_count,
            active_judgment_count=active_judgment_count,
            health_score=max(0, min(100, health_score)),
            label=label,
            summary_line=summary_line,
            industry_count=industry_count,
            top_industries=top_industries,
            concentration_level=concentration_level,
            concentration_note=concentration_note,
            uses_position_weights=uses_position_weights,
            risk_list_hits=risk_hits or [],
            risk_list_trade_date=risk_trade_date,
        )

    def _resolve_position_weights(
        self,
        items: List[WatchlistItemSummary],
        weights_by_code: Dict[str, Optional[float]],
    ) -> Tuple[Dict[str, float], bool]:
        codes = [item.ts_code for item in items]
        if not codes:
            return {}, False

        explicit = {
            code: float(weights_by_code[code])
            for code in codes
            if weights_by_code.get(code) is not None and float(weights_by_code[code]) > 0
        }
        uses_position_weights = len(explicit) > 0

        if not explicit:
            equal = 100.0 / len(codes)
            return {code: equal for code in codes}, False

        explicit_sum = sum(explicit.values())
        unset_codes = [code for code in codes if code not in explicit]
        resolved: Dict[str, float] = {}

        if explicit_sum >= 100 or not unset_codes:
            factor = 100.0 / explicit_sum if explicit_sum > 0 else 0.0
            for code in codes:
                resolved[code] = explicit.get(code, 0.0) * factor
            return resolved, uses_position_weights

        remainder = max(0.0, 100.0 - explicit_sum)
        per_unset = remainder / len(unset_codes) if unset_codes else 0.0
        for code in codes:
            resolved[code] = explicit.get(code, per_unset)
        return resolved, uses_position_weights

    def _build_industry_exposure(
        self,
        items: List[WatchlistItemSummary],
        weights_by_code: Dict[str, Optional[float]],
    ) -> tuple[
        int,
        List[IndustryExposureItem],
        Literal["分散", "中等", "偏高"],
        str,
        bool,
    ]:
        from services.a_share_industry_lookup import AShareIndustryLookup

        total = len(items)
        if total == 0:
            return 0, [], "分散", "", False

        resolved_weights, uses_position_weights = self._resolve_position_weights(
            items,
            weights_by_code,
        )

        industry_stats: Dict[str, Dict[str, float | int]] = {}
        unknown_weight = 0.0
        for item in items:
            industry = AShareIndustryLookup.lookup(item.ts_code)
            item_weight = float(resolved_weights.get(item.ts_code, 0.0))
            if not industry:
                unknown_weight += item_weight
                industry = "未分类"
            bucket = industry_stats.setdefault(industry, {"count": 0, "weight": 0.0})
            bucket["count"] = int(bucket["count"]) + 1
            bucket["weight"] = float(bucket["weight"]) + item_weight

        ranked = sorted(
            industry_stats.items(),
            key=lambda pair: (float(pair[1]["weight"]), int(pair[1]["count"]), pair[0]),
            reverse=True,
        )
        display_limit = min(len(ranked), 8)
        top_industries = [
            IndustryExposureItem(
                industry=name,
                count=int(stats["count"]),
                weight_pct=round(float(stats["weight"]), 1),
            )
            for name, stats in ranked[:display_limit]
        ]
        industry_count = len(ranked) - (1 if "未分类" in industry_stats else 0)
        top_name, top_stats = ranked[0]
        top_weight = float(top_stats["weight"])

        if top_weight >= 50:
            concentration_level = "偏高"
        elif top_weight >= 35 or (len(ranked) <= 2 and total >= 4):
            concentration_level = "中等"
        else:
            concentration_level = "分散"

        weight_basis = "持仓权重" if uses_position_weights else "等权"
        concentration_note = ""
        if top_name != "未分类" and concentration_level != "分散":
            concentration_note = (
                f"{top_name}行业占 {round(top_weight, 1)}%（{weight_basis}），"
                f"组合行业集中度{concentration_level}。"
            )
        elif unknown_weight >= 25:
            concentration_note = (
                f"部分标的暂无行业分类（约 {round(unknown_weight, 1)}%），"
                f"集中度按{weight_basis}仅供参考。"
            )

        return industry_count, top_industries, concentration_level, concentration_note, uses_position_weights
    
    def _build_health_summary_line(
        self,
        *,
        label: str,
        total: int,
        strong_count: int,
        weak_count: int,
        high_risk_count: int,
        active_judgment_count: int,
        concentration_note: str = "",
        risk_hits: Optional[List[RiskListHitItem]] = None,
    ) -> str:
        if total <= 0:
            return "暂无自选标的，添加后可查看组合健康度。"
        parts = [f"当前自选组合整体{label}，共 {total} 只标的。"]
        if risk_hits:
            names = "、".join(hit.name for hit in risk_hits[:3])
            suffix = f" 等 {len(risk_hits)} 只" if len(risk_hits) > 3 else ""
            parts.append(f"{len(risk_hits)} 只命中今日风险股清单（{names}{suffix}），建议优先复核。")
        if high_risk_count > 0:
            parts.append(f"{high_risk_count} 只处于高风险状态，建议优先复核。")
        elif weak_count > strong_count:
            parts.append(f"弱势标的 {weak_count} 只，多于强势标的 {strong_count} 只。")
        elif strong_count > 0:
            parts.append(f"强势标的 {strong_count} 只，结构相对占优。")
        if active_judgment_count > 0:
            parts.append(f"另有 {active_judgment_count} 只处于判断追踪中。")
        if concentration_note:
            parts.append(concentration_note)
        return "".join(parts)

    def _apply_filters(
        self, 
        summaries: List[WatchlistItemSummary],
        filters: List[str]
    ) -> List[WatchlistItemSummary]:
        """应用过滤条件"""
        result = summaries
        
        for f in filters:
            if f == "STRUCTURE_ADVANTAGE":
                result = [s for s in result if s.trend.direction == "up"]
            elif f == "NO_EVENT":
                result = [s for s in result if s.events.flag == "none"]
            elif f == "HAS_JUDGEMENT":
                result = [s for s in result if s.judgement.has_active]
            elif f == "LOW_RISK":
                result = [s for s in result if s.risk.level == "low"]
            elif f == "STRONG_RS":
                result = [s for s in result if s.relative_strength.label_20d == "strong"]
        
        return result
    
    def _apply_sort(
        self, 
        summaries: List[WatchlistItemSummary],
        sort: str
    ) -> List[WatchlistItemSummary]:
        """应用排序"""
        if sort == "SCORE_DESC":
            return sorted(summaries, key=lambda s: self._calc_structure_score(s), reverse=True)
        elif sort == "RS_20D_DESC":
            return sorted(summaries, key=lambda s: s.relative_strength.excess_20d_vs_000300 or -999, reverse=True)
        elif sort == "TREND_STRENGTH_DESC":
            return sorted(summaries, key=lambda s: s.trend.strength, reverse=True)
        elif sort == "RISK_ASC":
            risk_order = {"low": 0, "medium": 1, "high": 2}
            return sorted(summaries, key=lambda s: risk_order.get(s.risk.level, 1))
        elif sort == "JUDGEMENT_DUE_SOON":
            return sorted(summaries, key=lambda s: s.judgement.days_left if s.judgement.days_left is not None else 999)
        
        return summaries
    
    def _calc_structure_score(self, summary: WatchlistItemSummary) -> int:
        """
        计算结构评分 (0-100, 仅用于排序)
        
        PRD 2.4:
        Trend: up +30 / sideways +15 / down +0
        RS: strong +30 / neutral +15 / weak +0
        Flow: positive +20 / neutral +10 / negative +0 / unavailable +5
        Risk: low +20 / medium +10 / high +0
        Event: major -30 / minor -10 / none 0 / unavailable -5
        """
        score = 0
        
        # Trend
        trend_scores = {"up": 30, "sideways": 15, "down": 0}
        score += trend_scores.get(summary.trend.direction, 15)
        
        # RS
        rs_scores = {"strong": 30, "neutral": 15, "weak": 0}
        score += rs_scores.get(summary.relative_strength.label_20d or "neutral", 15)
        
        # Flow
        flow_label = summary.capital_flow.label
        if flow_label == "承接放量":
            score += 20
        elif flow_label in ("中性", "缩量潜伏"):
            score += 10
        elif flow_label in ("分歧放量", "缩量阴跌"):
            score += 0
        elif flow_label == "不可用":
            score += 5
        else:
            score += 10
        
        # Risk
        risk_scores = {"low": 20, "medium": 10, "high": 0}
        score += risk_scores.get(summary.risk.level, 10)
        
        # Event
        event_scores = {"none": 0, "minor": -10, "major": -30, "unavailable": -5}
        score += event_scores.get(summary.events.flag, 0)
        
        return max(0, min(100, score))


# 单例
watchlist_service = WatchlistService()
