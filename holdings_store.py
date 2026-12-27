# -*- coding: utf-8 -*-
"""
云端持仓盯盘引擎（在线实时计算浮盈/浮亏%、持有天数、距止损线%、波段提醒）
- 数据持久化至 holdings.json，同时支持前端防丢自动回写（应对 Render 免费版休眠重启）
- 每次查询自动调用腾讯实时批量接口拉取最新行情
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from engine import fetch_tx_quotes, normalize_symbol

BASE_DIR = Path(__file__).resolve().parent
HOLDINGS_FILE = BASE_DIR / "holdings.json"
BJ_TZ = timezone(timedelta(hours=8))
_H_LOCK = threading.Lock()


def _load_raw() -> Dict[str, Dict[str, Any]]:
    if HOLDINGS_FILE.exists():
        try:
            data = json.loads(HOLDINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_raw(data: Dict[str, Dict[str, Any]]) -> None:
    try:
        HOLDINGS_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def upsert_holding(item: Dict[str, Any]) -> Dict[str, Any]:
    c6 = str(item.get("code", "")).split(".")[0].strip()
    sym = normalize_symbol(c6)
    if not sym:
        return {"ok": False, "error": "请输入有效的 6 位沪深 A 股代码"}
    buy_price = float(item.get("buy_price") or 0)
    if buy_price <= 0:
        return {"ok": False, "error": "买入价必须大于 0"}
    stop_price = float(item.get("stop_price") or 0)
    buy_date = str(item.get("buy_date") or datetime.now(BJ_TZ).strftime("%Y-%m-%d")).strip()
    shares = int(item.get("shares") or 0)
    name = str(item.get("name") or "").strip()

    # 若未传股票名，实时查一次名称
    if not name:
        q = fetch_tx_quotes([sym]).get(sym, {})
        name = q.get("name") or c6

    with _H_LOCK:
        cur = _load_raw()
        cur[c6] = {
            "code": c6,
            "symbol": sym,
            "name": name,
            "buy_price": round(buy_price, 3),
            "stop_price": round(stop_price, 3) if stop_price > 0 else 0.0,
            "buy_date": buy_date,
            "shares": shares,
            "note": str(item.get("note") or "").strip(),
            "updated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M"),
        }
        _save_raw(cur)
    return {"ok": True, "item": cur[c6]}


def delete_holding(code: str) -> Dict[str, Any]:
    c6 = str(code).split(".")[0].strip()
    with _H_LOCK:
        cur = _load_raw()
        existed = c6 in cur
        cur.pop(c6, None)
        _save_raw(cur)
    return {"ok": True, "deleted": existed}


def sync_holdings_bulk(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """当 Render 免费版重启后磁盘为空时，前端自动把本地备份的持仓回写到云端"""
    with _H_LOCK:
        cur = _load_raw()
        if cur:
            return {"ok": True, "restored": 0, "count": len(cur)}
        restored = 0
        for it in items:
            c6 = str(it.get("code", "")).split(".")[0].strip()
            sym = normalize_symbol(c6)
            bp = float(it.get("buy_price") or 0)
            if not sym or bp <= 0:
                continue
            cur[c6] = {
                "code": c6,
                "symbol": sym,
                "name": str(it.get("name") or c6),
                "buy_price": round(bp, 3),
                "stop_price": round(float(it.get("stop_price") or 0), 3),
                "buy_date": str(it.get("buy_date") or datetime.now(BJ_TZ).strftime("%Y-%m-%d")),
                "shares": int(it.get("shares") or 0),
                "note": str(it.get("note") or ""),
                "updated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M"),
            }
            restored += 1
        if restored:
            _save_raw(cur)
        return {"ok": True, "restored": restored, "count": len(cur)}


def get_holdings_live() -> Dict[str, Any]:
    """返回实时持仓盯盘列表（含实时价、涨跌幅、浮盈%、距止损%、持有天数与风控提示）"""
    with _H_LOCK:
        cur = _load_raw()

    if not cur:
        return {
            "count": 0,
            "updated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "items": [],
        }

    syms = [v["symbol"] for v in cur.values() if v.get("symbol")]
    quotes = fetch_tx_quotes(syms) if syms else {}
    today = datetime.now(BJ_TZ).date()

    items: List[Dict[str, Any]] = []
    for c6, h in cur.items():
        q = quotes.get(h["symbol"], {})
        price = float(q.get("price") or h["buy_price"])
        chg_pct = float(q.get("chg_pct") or 0.0)
        name = q.get("name") or h.get("name") or c6
        bp = float(h["buy_price"])
        sp = float(h.get("stop_price") or 0.0)
        shares = int(h.get("shares") or 0)

        pnl_pct = round((price / bp - 1) * 100, 2) if bp > 0 else 0.0
        pnl_yuan = round((price - bp) * shares, 0) if shares > 0 else None
        stop_dist_pct = round((price / sp - 1) * 100, 2) if sp > 0 else None

        try:
            bdt = datetime.strptime(h["buy_date"][:10], "%Y-%m-%d").date()
            hold_days = max(0, (today - bdt).days)
        except Exception:
            hold_days = 0

        # 智能波段与风控提示（贴合用户交割单纪律）
        if sp > 0 and price <= sp:
            alert = "⛔ 跌破止损线！严禁补仓，按纪律止损"
            alert_level = "danger"
        elif pnl_pct <= -6.0:
            alert = "⚠️ 浮亏超6%，严禁逆势补仓"
            alert_level = "danger"
        elif pnl_pct >= 15.0:
            alert = "🎯 盈利≥15%，可考虑 T1 分批止盈"
            alert_level = "good"
        elif pnl_pct > 0 and hold_days < 5:
            alert = f"⏳ 盈利中(第{hold_days}天)，守住止损拿波段"
            alert_level = "ok"
        else:
            alert = f"👀 正常观察(第{hold_days}天)"
            alert_level = "neutral"

        items.append({
            "code": c6,
            "symbol": h["symbol"],
            "name": name,
            "buy_price": bp,
            "stop_price": sp,
            "buy_date": h["buy_date"],
            "shares": shares,
            "price": round(price, 2),
            "chg_pct": round(chg_pct, 2),
            "pnl_pct": pnl_pct,
            "pnl_yuan": pnl_yuan,
            "stop_dist_pct": stop_dist_pct,
            "hold_days": hold_days,
            "alert": alert,
            "alert_level": alert_level,
        })

    items.sort(key=lambda x: (0 if x["alert_level"] == "danger" else 1, -x["pnl_pct"]))
    return {
        "count": len(items),
        "updated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "items": items,
    }
