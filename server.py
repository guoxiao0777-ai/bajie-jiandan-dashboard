# -*- coding: utf-8 -*-
"""
八姐·煎蛋极简看盘与选股面板 — FastAPI 后端服务
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from engine import (
    build_skill_brief,
    fetch_tx_kline,
    fetch_tx_quotes,
    get_etf_radar,
    get_market_switch,
    get_pullback_scan,
    normalize_symbol,
    scan_abnormal_recovery,
    start_full_scan_async,
    start_pullback_scan_async,
)
from wyckoff_engine import (
    get_wyckoff_dashboard,
    get_wyckoff_full_scan,
    save_box_overrides,
    start_wyckoff_full_scan_async,
    start_wyckoff_refresh_async,
)
from holdings_store import (
    delete_holding,
    get_holdings_live,
    sync_holdings_bulk,
    upsert_holding,
)

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = (BASE_DIR / "static" / "index.html") if (BASE_DIR / "static" / "index.html").exists() else (BASE_DIR / "index.html")
BJ_TZ = timezone(timedelta(hours=8))

app = FastAPI(title="八姐·煎蛋 & 威科夫双核看盘面板", version="2.1.0")
if (BASE_DIR / "static").exists():
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


def _trigger_all_daily_refresh(force: bool = True) -> dict:
    """触发全盘收盘后刷新：大盘量能 + 行业ETF + 八姐全A异动收复 + 威科夫167精选 + 威科夫全A新箱体"""
    threading.Thread(target=get_market_switch, args=(force,), daemon=True).start()
    threading.Thread(target=get_etf_radar, args=(0.5, force), daemon=True).start()
    start_full_scan_async(force=force)
    start_pullback_scan_async(force=force)
    start_wyckoff_refresh_async(force=force)
    start_wyckoff_full_scan_async(force=force)
    return {
        "ok": True,
        "triggered_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": ["market_switch", "etf_radar", "bajie_full_a_scan", "pullback_scan", "wyckoff_167_refresh", "wyckoff_full_a_scan"],
    }


def _daily_post_close_scheduler():
    """进程内轻量定时守护：每个交易日北京时间 15:15 与 17:05 自动刷新收盘数据"""
    triggered_slots = set()
    while True:
        try:
            now = datetime.now(BJ_TZ)
            if now.weekday() < 5:  # 周一至周五
                slot = f"{now.strftime('%Y-%m-%d')}_{now.hour:02d}"
                if (now.hour == 15 and now.minute >= 15) or (now.hour == 17 and now.minute >= 5):
                    if slot not in triggered_slots:
                        triggered_slots.add(slot)
                        _trigger_all_daily_refresh(force=True)
            if len(triggered_slots) > 20:
                triggered_slots.clear()
        except Exception:
            pass
        time.sleep(60)


@app.on_event("startup")
def _warmup_full_scan():
    start_full_scan_async(force=False)
    start_wyckoff_refresh_async(force=False)
    threading.Thread(target=_daily_post_close_scheduler, daemon=True).start()


class CustomScanRequest(BaseModel):
    codes_text: str


class WyckoffOverrideRequest(BaseModel):
    items: dict


class HoldingUpsertRequest(BaseModel):
    code: str
    name: str = ""
    buy_price: float
    stop_price: float = 0.0
    buy_date: str = ""
    shares: int = 0
    note: str = ""


class HoldingSyncRequest(BaseModel):
    items: List[dict]


class PaperSyncRequest(BaseModel):
    ledger: dict


_PAPER_LOCK = threading.Lock()
_PAPER_LOCAL_FILE = BASE_DIR.parent / "paper_trading" / "ledger.json"
_PAPER_REPO_FILE = BASE_DIR / "paper_ledger.json"
_PAPER_MEM: Optional[dict] = None


def _load_paper_ledger() -> dict:
    global _PAPER_MEM
    with _PAPER_LOCK:
        if _PAPER_LOCAL_FILE.exists():
            try:
                _PAPER_MEM = json.loads(_PAPER_LOCAL_FILE.read_text(encoding="utf-8"))
                return dict(_PAPER_MEM)
            except Exception:
                pass
        if _PAPER_MEM is not None:
            return dict(_PAPER_MEM)
        if _PAPER_REPO_FILE.exists():
            try:
                _PAPER_MEM = json.loads(_PAPER_REPO_FILE.read_text(encoding="utf-8"))
                return dict(_PAPER_MEM)
            except Exception:
                pass
        return {
            "account_name": "AI双核虚拟模拟盘（八姐煎蛋 × 威科夫）",
            "initial_capital": 100000.0,
            "cash": 100000.0,
            "consecutive_losses": 0,
            "holdings": [],
            "closed_trades": [],
            "equity_curve": [],
            "journal_logs": [],
        }


def _build_paper_live() -> dict:
    ledger = _load_paper_ledger()
    holdings = ledger.get("holdings", [])
    syms = [normalize_symbol(h["code"]) for h in holdings if normalize_symbol(h.get("code", ""))]
    quotes = fetch_tx_quotes(syms) if syms else {}

    mv_total = 0.0
    holdings_live = []
    for h in holdings:
        sym = normalize_symbol(h.get("code", ""))
        q = quotes.get(sym, {}) if sym else {}
        px = float(q.get("price") or h.get("buy_price") or 0)
        shares = int(h.get("shares") or 0)
        mv = px * shares
        mv_total += mv
        bp = float(h.get("buy_price") or 0)
        sp = float(h.get("stop_price") or 0)
        pnl_pct = round((px / bp - 1.0) * 100.0, 2) if bp > 0 else 0.0
        pnl_amt = round((px - bp) * shares, 2)
        to_stop = round((px - sp) / px * 100.0, 2) if (px > 0 and sp > 0) else None
        holdings_live.append(
            {
                **h,
                "live_price": round(px, 3),
                "chg_pct": round(float(q.get("chg_pct") or 0), 2),
                "market_value": round(mv, 2),
                "pnl_pct": pnl_pct,
                "pnl_amt": pnl_amt,
                "to_stop_pct": to_stop,
            }
        )

    cash = float(ledger.get("cash") or 0)
    init_cap = float(ledger.get("initial_capital") or 100000.0)
    total_eq = round(cash + mv_total, 2)
    ret_pct = round((total_eq / init_cap - 1.0) * 100.0, 2) if init_cap > 0 else 0.0
    pos_pct = round(mv_total / total_eq * 100.0, 1) if total_eq > 0 else 0.0

    # 分策略战绩对比统计
    buckets = ["威科夫箱体", "八姐异动收复", "温和堆量低吸"]
    stats = {b: {"strategy": b, "holding": 0, "closed": 0, "wins": 0, "pnl": 0.0, "rets": []} for b in buckets}

    def _bucket_of(st: str) -> str:
        for b in buckets:
            if b in st or st in b:
                return b
        if "堆量" in st or "缩量" in st:
            return "温和堆量低吸"
        if "威科夫" in st or "箱体" in st:
            return "威科夫箱体"
        return "八姐异动收复"

    for h in holdings_live:
        stats[_bucket_of(str(h.get("strategy", "")))]["holding"] += 1
    for t in ledger.get("closed_trades", []):
        s = stats[_bucket_of(str(t.get("strategy", "")))]
        s["closed"] += 1
        if float(t.get("pnl") or 0) > 0:
            s["wins"] += 1
        s["pnl"] = round(s["pnl"] + float(t.get("pnl") or 0), 2)
        s["rets"].append(float(t.get("ret_pct") or 0))

    strategy_stats = []
    for b in buckets:
        s = stats[b]
        win_rate = round(s["wins"] / s["closed"] * 100.0, 1) if s["closed"] > 0 else None
        avg_ret = round(sum(s["rets"]) / len(s["rets"]), 2) if s["rets"] else None
        strategy_stats.append(
            {
                "strategy": b,
                "holding": s["holding"],
                "closed": s["closed"],
                "win_rate": win_rate,
                "avg_ret": avg_ret,
                "pnl": s["pnl"],
            }
        )

    return {
        "ok": True,
        "account_name": ledger.get("account_name", "AI双核虚拟模拟盘"),
        "initial_capital": init_cap,
        "cash": round(cash, 2),
        "market_value": round(mv_total, 2),
        "total_equity": total_eq,
        "return_pct": ret_pct,
        "position_pct": pos_pct,
        "consecutive_losses": int(ledger.get("consecutive_losses") or 0),
        "holdings": holdings_live,
        "closed_trades": list(reversed(ledger.get("closed_trades", []))),
        "equity_curve": ledger.get("equity_curve", []),
        "journal_logs": list(reversed(ledger.get("journal_logs", []))),
        "strategy_stats": strategy_stats,
    }


@app.get("/")
def serve_index():
    return FileResponse(INDEX_HTML)


@app.get("/api/market")
def api_market(force: bool = Query(False)):
    return JSONResponse(get_market_switch(force=force))


@app.get("/api/etf")
def api_etf(force: bool = Query(False)):
    return JSONResponse(get_etf_radar(force=force))


@app.get("/api/dashboard")
def api_dashboard(
    force: bool = Query(False, description="是否跳过缓存强制刷新"),
    scan_mode: str = Query("all", description="异动量扫描模式: all | top300 | hs300 | zz500 | etf"),
):
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_m = ex.submit(get_market_switch, force)
        f_e = ex.submit(get_etf_radar, 0.5, force)
        f_s = ex.submit(scan_abnormal_recovery, scan_mode, None, force)
        market = f_m.result()
        etf = f_e.result()
        scan = f_s.result()
    brief = build_skill_brief(market, etf, scan)
    return JSONResponse(
        {
            "market": market,
            "etf": etf,
            "scan": scan,
            "skill_brief": brief,
        }
    )


@app.get("/api/scan")
def api_scan(
    mode: str = Query("all", description="all | top300 | hs300 | zz500 | etf"),
    force: bool = Query(False),
):
    scan = scan_abnormal_recovery(mode=mode, force=force)
    return JSONResponse(scan)


@app.post("/api/scan/custom")
def api_scan_custom(req: CustomScanRequest):
    tokens = [t for t in re.split(r"[\s,，;；\n\r]+", req.codes_text.strip()) if t]
    scan = scan_abnormal_recovery(mode="custom", custom_codes=tokens, force=True)
    return JSONResponse(scan)


@app.get("/api/pullback")
def api_pullback(
    start: bool = Query(True, description="是否自动触发扫描"),
    force: bool = Query(False, description="是否强制重扫"),
):
    cur = get_pullback_scan()
    if force or (start and cur["status"] == "idle"):
        return JSONResponse(start_pullback_scan_async(force=force))
    return JSONResponse(cur)


@app.get("/api/kline/{symbol}")
def api_kline(symbol: str, days: int = Query(120, ge=30, le=200)):
    sym = normalize_symbol(symbol) or symbol.strip().lower()
    df = fetch_tx_kline(sym, days=days, allow_cache=True)
    if df is None or len(df) < 5:
        return JSONResponse({"ok": False, "error": "K线获取失败"}, status_code=404)
    return JSONResponse(
        {
            "ok": True,
            "symbol": sym,
            "d": [str(x) for x in df["date"].tolist()],
            "o": [round(float(x), 3) for x in df["open"].tolist()],
            "h": [round(float(x), 3) for x in df["high"].tolist()],
            "l": [round(float(x), 3) for x in df["low"].tolist()],
            "c": [round(float(x), 3) for x in df["close"].tolist()],
            "v": [round(float(x), 1) for x in df["volume"].tolist()],
        }
    )


@app.get("/api/wyckoff")
def api_wyckoff(force: bool = Query(False)):
    return JSONResponse(get_wyckoff_dashboard(force=force))


@app.post("/api/wyckoff/overrides")
def api_wyckoff_overrides(req: WyckoffOverrideRequest):
    saved = save_box_overrides(req.items)
    return JSONResponse({"ok": True, "count": len(saved)})


@app.get("/api/wyckoff/scan")
def api_wyckoff_scan(
    start: bool = Query(False, description="是否启动扫描"),
    force: bool = Query(False, description="是否强制重扫"),
):
    cur = get_wyckoff_full_scan()
    if force or (start and cur["status"] == "idle"):
        return JSONResponse(start_wyckoff_full_scan_async(force=force))
    return JSONResponse(cur)


@app.get("/api/daily-refresh")
def api_daily_refresh():
    return JSONResponse(_trigger_all_daily_refresh(force=True))


@app.get("/api/holdings")
def api_holdings_list():
    return JSONResponse(get_holdings_live())


@app.post("/api/holdings")
def api_holdings_upsert(req: HoldingUpsertRequest):
    return JSONResponse(upsert_holding(req.dict()))


@app.delete("/api/holdings/{code}")
def api_holdings_delete(code: str):
    return JSONResponse(delete_holding(code))


@app.post("/api/holdings/sync")
def api_holdings_sync(req: HoldingSyncRequest):
    return JSONResponse(sync_holdings_bulk(req.items))


@app.get("/api/paper")
def api_paper_get():
    return JSONResponse(_build_paper_live())


@app.post("/api/paper/sync")
def api_paper_sync(req: PaperSyncRequest):
    global _PAPER_MEM
    with _PAPER_LOCK:
        _PAPER_MEM = dict(req.ledger)
        try:
            _PAPER_REPO_FILE.write_text(
                json.dumps(_PAPER_MEM, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass
    return JSONResponse({"ok": True, "synced_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8765, log_level="info")
