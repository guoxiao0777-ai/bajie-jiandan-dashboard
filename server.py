# -*- coding: utf-8 -*-
"""
八姐·煎蛋极简看盘与选股面板 — FastAPI 后端服务
"""

from __future__ import annotations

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


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8765, log_level="info")
