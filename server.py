# -*- coding: utf-8 -*-
"""
八姐·煎蛋极简看盘与选股面板 — FastAPI 后端服务
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from engine import (
    build_skill_brief,
    get_etf_radar,
    get_market_switch,
    scan_abnormal_recovery,
    start_full_scan_async,
)
from wyckoff_engine import (
    get_wyckoff_dashboard,
    save_box_overrides,
    start_wyckoff_refresh_async,
)

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = (BASE_DIR / "static" / "index.html") if (BASE_DIR / "static" / "index.html").exists() else (BASE_DIR / "index.html")

app = FastAPI(title="八姐·煎蛋 & 威科夫双核看盘面板", version="2.0.0")
if (BASE_DIR / "static").exists():
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.on_event("startup")
def _warmup_full_scan():
    start_full_scan_async(force=False)
    start_wyckoff_refresh_async(force=False)


class CustomScanRequest(BaseModel):
    codes_text: str


class WyckoffOverrideRequest(BaseModel):
    items: dict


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


@app.get("/api/wyckoff")
def api_wyckoff(force: bool = Query(False)):
    return JSONResponse(get_wyckoff_dashboard(force=force))


@app.post("/api/wyckoff/overrides")
def api_wyckoff_overrides(req: WyckoffOverrideRequest):
    saved = save_box_overrides(req.items)
    return JSONResponse({"ok": True, "count": len(saved)})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8765, log_level="info")
