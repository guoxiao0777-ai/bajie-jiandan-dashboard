# -*- coding: utf-8 -*-
"""
威科夫·箱体突破核心引擎
- 完整继承原 167 只候选股、人工定版箱体上下沿与历史日志（wyckoff_seed.json）
- 自动接入腾讯实时行情与日线 K 线，每日盘后/盘中自动刷新，告别静态快照
- 增强威科夫实战指标：大盘红绿灯（上证+国证2000 MA20/MA60 + 暴跌敏感期）、
  相对强弱 RS(20日跑赢国证2000)、阳量占优比、防量化假突破质量检测、Spring 3日宽限追踪、一级临战池
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from engine import fetch_tx_kline, fetch_tx_quotes

BASE_DIR = Path(__file__).resolve().parent
SEED_FILE = BASE_DIR / "wyckoff_seed.json"
OVERRIDES_FILE = BASE_DIR / "wyckoff_overrides.json"

_LOCK = threading.Lock()
_SEED_DATA: Optional[Dict[str, Any]] = None
_STATE: Dict[str, Any] = {
    "status": "idle",  # idle | running | done
    "updated_at": "",
    "kline_refreshed_count": 0,
    "total_count": 0,
    "kline_map": {},   # symbol -> compact k dict {d,o,h,l,c,v}
    "last_refresh_ts": 0.0,
}


def _load_seed() -> Dict[str, Any]:
    global _SEED_DATA
    if _SEED_DATA is None:
        if SEED_FILE.exists():
            _SEED_DATA = json.loads(SEED_FILE.read_text(encoding="utf-8"))
        else:
            _SEED_DATA = {"asOf": "", "holdings": [], "candidates": []}
    return _SEED_DATA


def _load_overrides() -> Dict[str, Dict[str, Any]]:
    if OVERRIDES_FILE.exists():
        try:
            return json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_box_overrides(items: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """合并保存人工调整的箱体上沿/下沿与定版标记"""
    with _LOCK:
        cur = _load_overrides()
        for code, val in items.items():
            c6 = str(code).split(".")[0].strip()
            if not c6:
                continue
            prev = cur.get(c6, {})
            if "trigger" in val and val["trigger"]:
                prev["trigger"] = round(float(val["trigger"]), 2)
            if "box_lo" in val and val["box_lo"]:
                prev["box_lo"] = round(float(val["box_lo"]), 2)
            if "verified" in val:
                prev["verified"] = bool(val["verified"])
                if prev["verified"]:
                    prev["need_check"] = False
            prev["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            cur[c6] = prev
        try:
            OVERRIDES_FILE.write_text(
                json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass
        return cur


def _df_to_compact_k(df: pd.DataFrame, max_bars: int = 90) -> Dict[str, List[Any]]:
    sub = df.tail(max_bars)
    return {
        "d": [str(x)[-5:] for x in sub["date"].tolist()],
        "o": [round(float(x), 2) for x in sub["open"].tolist()],
        "h": [round(float(x), 2) for x in sub["high"].tolist()],
        "l": [round(float(x), 2) for x in sub["low"].tolist()],
        "c": [round(float(x), 2) for x in sub["close"].tolist()],
        "v": [round(float(x), 1) for x in sub["volume"].tolist()],
        "last_date": str(sub["date"].iloc[-1]) if len(sub) else "",
    }


def _compute_traffic_light() -> Dict[str, Any]:
    """计算威科夫大盘红绿灯：上证指数 + 国证2000 的 MA20/MA60 及暴跌敏感期"""
    quotes = fetch_tx_quotes(["sh000001", "sz399303"])
    sh_df = fetch_tx_kline("sh000001", 90)
    gz_df = fetch_tx_kline("sz399303", 90)

    def _eval_idx(sym: str, name: str, df: Optional[pd.DataFrame]) -> Dict[str, Any]:
        q = quotes.get(sym, {})
        close = float(q.get("price") or 0)
        chg = float(q.get("chg_pct") or 0)
        ma20 = 0.0
        ma60 = 0.0
        ret_20d = 0.0
        crash_today = chg <= -2.0
        crash_recent = crash_today
        last_date = datetime.now().strftime("%Y-%m-%d")

        if df is not None and len(df) >= 20:
            closes = df["close"].astype(float)
            last_date = str(df["date"].iloc[-1])
            if close <= 0:
                close = float(closes.iloc[-1])
                if len(closes) >= 2:
                    chg = round((closes.iloc[-1] / closes.iloc[-2] - 1) * 100, 2)
            ma20 = round(float(closes.tail(20).mean()), 2)
            ma60 = round(float(closes.tail(60).mean()), 2) if len(closes) >= 60 else ma20
            if len(closes) >= 21:
                ret_20d = round((close / float(closes.iloc[-21]) - 1) * 100, 2)
            # 检查最近2个交易日是否有单日跌幅 >= 2%
            pcts = closes.pct_change() * 100
            recent_min = float(pcts.tail(2).min()) if len(pcts) >= 2 else chg
            if recent_min <= -2.0 or chg <= -2.0:
                crash_recent = True

        if ma20 > 0 and close >= ma20 and close >= ma60:
            light = "绿灯"
        elif ma20 > 0 and (close >= ma20 or close >= ma60):
            light = "黄灯"
        else:
            light = "红灯"

        return {
            "symbol": sym,
            "name": name,
            "close": round(close, 2),
            "chg": round(chg, 2),
            "ma20": ma20,
            "ma60": ma60,
            "ret_20d": ret_20d,
            "light": light,
            "crash": crash_today,
            "cooldown": crash_recent,
            "date": last_date,
        }

    sh = _eval_idx("sh000001", "上证指数", sh_df)
    gz = _eval_idx("sz399303", "国证2000", gz_df)

    # 综合红绿灯：以国证2000（中小盘主战场）为主，上证辅助
    if gz["light"] == "绿灯" and sh["light"] != "红灯":
        light, cap, max_stocks = "绿灯", "80%", 8
    elif gz["light"] == "红灯" and sh["light"] == "红灯":
        light, cap, max_stocks = "红灯", "30%", 3
    elif gz["light"] == "红灯":
        light, cap, max_stocks = "红灯", "30%", 3
    else:
        light, cap, max_stocks = "黄灯", "50%", 5

    cooldown = bool(gz["cooldown"] or sh["cooldown"])
    crash = bool(gz["crash"] or sh["crash"])

    return {
        "date": gz["date"] or sh["date"],
        "light": light,
        "cap": cap,
        "max_stocks": max_stocks,
        "crash": crash,
        "cooldown": cooldown,
        "gz2000": gz,
        "sh": sh,
    }


def _evaluate_candidate(
    base_item: Dict[str, Any],
    quote: Optional[Dict[str, Any]],
    live_k: Optional[Dict[str, Any]],
    override: Optional[Dict[str, Any]],
    bench_ret_20d: float,
) -> Dict[str, Any]:
    """结合最新行情与 K 线，计算单只候选股的威科夫全维度状态"""
    box_lo = float(override["box_lo"]) if (override and override.get("box_lo")) else float(base_item["box_lo"])
    trigger = float(override["trigger"]) if (override and override.get("trigger")) else float(base_item["trigger"])
    verified = bool(override["verified"]) if (override and "verified" in override) else bool(base_item.get("verified"))
    need_check = False if verified else bool(base_item.get("need_check"))

    k = live_k if (live_k and len(live_k.get("c", [])) >= 20) else (base_item.get("k") or {})
    closes = [float(x) for x in k.get("c", [])]
    opens = [float(x) for x in k.get("o", [])]
    highs = [float(x) for x in k.get("h", [])]
    lows = [float(x) for x in k.get("l", [])]
    vols = [float(x) for x in k.get("v", [])]
    dates = list(k.get("d", []))

    # 若实时报价有效且比 K 线更新，同步最新现价
    close = float(base_item.get("close") or 0)
    chg = float(base_item.get("chg") or 0)
    float_mv_yi = 0.0
    if quote and quote.get("price", 0) > 0:
        close = float(quote["price"])
        chg = float(quote.get("chg_pct") or 0)
        float_mv_yi = float(quote.get("float_mv_yi") or 0)
    elif closes:
        close = closes[-1]
        if len(closes) >= 2 and closes[-2] > 0:
            chg = round((closes[-1] / closes[-2] - 1) * 100, 2)

    data_date = (live_k.get("last_date") if live_k else "") or base_item.get("date") or ""

    # 距触发价 / 距下沿
    to_trigger_pct = round((trigger - close) / close * 100, 2) if close > 0 and trigger > 0 else 999.0
    to_box_lo_pct = round((close - box_lo) / box_lo * 100, 2) if box_lo > 0 and close > 0 else 0.0

    # 区间位置 (近90日高低点位置 %)
    pos = int(base_item.get("pos") or 50)
    if highs and lows:
        hi_all, lo_all = max(highs), min(lows)
        if hi_all > lo_all:
            pos = int(round((close - lo_all) / (hi_all - lo_all) * 100))
            pos = max(0, min(100, pos))

    # 20日量比 & 阳量占优比（近20日阳线均量 / 阴线均量）
    v_ratio = float(base_item.get("v_ratio") or 1.0)
    bull_vol_ratio = 1.0
    if len(vols) >= 21:
        ma20_v = float(np.mean(vols[-21:-1]))
        if ma20_v > 0:
            v_ratio = round(vols[-1] / ma20_v, 2)
        up_v = [vols[i] for i in range(-20, 0) if closes[i] >= opens[i]]
        dn_v = [vols[i] for i in range(-20, 0) if closes[i] < opens[i]]
        avg_up = float(np.mean(up_v)) if up_v else 0.0
        avg_dn = float(np.mean(dn_v)) if dn_v else 1.0
        bull_vol_ratio = round(avg_up / avg_dn, 2) if avg_dn > 0 else 1.5

    # 相对强弱 RS（近20日涨幅 - 国证2000近20日涨幅）
    rs_20d = 0.0
    if len(closes) >= 21 and closes[-21] > 0:
        stock_ret_20 = (close / closes[-21] - 1) * 100
        rs_20d = round(stock_ret_20 - bench_ret_20d, 1)

    # 防量化假突破质量检测：
    # 1) 当日收盘在K线上半部（剔除长上影避雷针）
    # 2) 突破前3~5日是否有缩量蓄势（威科夫吸收）
    upper_half_close = True
    pre_shrink = False
    if highs and lows and opens and len(vols) >= 10:
        h0, l0, c0 = highs[-1], lows[-1], closes[-1]
        if h0 > l0:
            upper_half_close = ((c0 - l0) / (h0 - l0)) >= 0.5
        ma20_v_pre = float(np.mean(vols[-21:-1])) if len(vols) >= 21 else float(np.mean(vols[:-1]))
        if ma20_v_pre > 0:
            min_pre5 = min(vols[-6:-1]) if len(vols) >= 6 else vols[-1]
            pre_shrink = (min_pre5 / ma20_v_pre) <= 0.85

    # 威科夫状态机判定
    status = "箱体内观察"
    phase = "Phase B 筑底"
    spring_days_left = None
    quality_tag = ""

    if trigger > 0 and close >= trigger:
        if v_ratio >= 1.8:
            status = "买点①触发 买5%"
            phase = "Phase D 突破(SOS)"
            if upper_half_close and pre_shrink:
                quality_tag = "实体强·缩量蓄势"
            elif upper_half_close:
                quality_tag = "实体强"
            else:
                quality_tag = "⚠️ 长上影防假突"
        else:
            # 检查是否近3~10日内有放量突破，今天缩量回踩守住上沿且收阳
            had_break = False
            if len(closes) >= 12 and len(vols) >= 22:
                ma20_ref = float(np.mean(vols[-21:-1])) or 1.0
                for idx in range(-10, -1):
                    if closes[idx] >= trigger and (vols[idx] / ma20_ref) >= 1.7:
                        had_break = True
                        break
            ma5_v = float(np.mean(vols[-6:-1])) if len(vols) >= 6 else 0.0
            if had_break and opens and closes[-1] >= opens[-1] and (ma5_v <= 0 or vols[-1] >= ma5_v):
                status = "买点②确认 加5%"
                phase = "Phase D 回踩(LPS)"
                quality_tag = "缩量回踩确认"
            else:
                status = "买点①触发 买5%" if v_ratio >= 1.4 else "突破缩量待确认"
                phase = "Phase D 试探"
                quality_tag = "量能偏弱" if v_ratio < 1.8 else ""
    elif box_lo > 0 and close < box_lo:
        # 统计连续收在箱体下沿之下的天数
        below_days = 0
        for c_val in reversed(closes[-5:]):
            if c_val < box_lo:
                below_days += 1
            else:
                break
        below_days = max(1, below_days)
        if v_ratio < 1.1 and below_days <= 3:
            status = "观察-破位"
            phase = "Phase C Spring宽限"
            spring_days_left = max(1, 4 - below_days)
            quality_tag = f"缩量Spring·宽限剩{spring_days_left}日"
        else:
            status = "观察-破位"
            phase = "破位淘汰预警"
            spring_days_left = 0
            quality_tag = "放量破位或超3日"
    else:
        # 箱体内：看是否近10日曾突破后跌回
        recent_above = any(c_val >= trigger for c_val in closes[-10:-1]) if (trigger > 0 and len(closes) >= 11) else False
        if recent_above:
            status = "跌回观察"
            phase = "假突破回落"
        elif -1.0 <= to_trigger_pct <= 5.0:
            status = "箱体内观察"
            phase = "Phase D 临门一脚"
        elif 0 <= to_box_lo_pct <= 5.0:
            status = "箱体内观察"
            phase = "Phase C 贴近下沿"

    # 一级临战池判定：已核对/无待核 + (触发买点 或 缩量Spring宽限 或 距触发<=6%且阳量占优)
    is_focus = (not need_check) and (
        status in ("买点①触发 买5%", "买点②确认 加5%")
        or (status == "观察-破位" and (spring_days_left or 0) > 0)
        or (0.0 <= to_trigger_pct <= 6.0 and bull_vol_ratio >= 1.0)
    )

    return {
        "code": base_item["code"],
        "ts_code": base_item["ts_code"],
        "symbol": base_item["symbol"],
        "name": base_item["name"],
        "box_lo": round(box_lo, 2),
        "trigger": round(trigger, 2),
        "close": round(close, 2),
        "chg": round(chg, 2),
        "date": data_date,
        "float_mv_yi": round(float_mv_yi, 1),
        "to_trigger_pct": to_trigger_pct,
        "to_box_lo_pct": to_box_lo_pct,
        "v_ratio": v_ratio,
        "bull_vol_ratio": bull_vol_ratio,
        "rs_20d": rs_20d,
        "pos": pos,
        "status": status,
        "phase": phase,
        "spring_days_left": spring_days_left,
        "quality_tag": quality_tag,
        "upper_half_close": upper_half_close,
        "pre_shrink": pre_shrink,
        "is_focus": is_focus,
        "verified": verified,
        "need_check": need_check,
        "remark": base_item.get("remark", ""),
        "k": {
            "d": dates[-90:],
            "o": opens[-90:],
            "h": highs[-90:],
            "l": lows[-90:],
            "c": closes[-90:],
            "v": vols[-90:],
        },
    }


def _bg_refresh_klines(force: bool = False) -> None:
    seed = _load_seed()
    cands = seed.get("candidates", [])
    with _LOCK:
        _STATE["status"] = "running"
        _STATE["total_count"] = len(cands)
        _STATE["kline_refreshed_count"] = 0

    def _one(sym: str) -> tuple[str, Optional[Dict[str, Any]]]:
        df = fetch_tx_kline(sym, days=100, allow_cache=not force)
        if df is not None and len(df) >= 20:
            return sym, _df_to_compact_k(df, max_bars=90)
        return sym, None

    done_cnt = 0
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(_one, c["symbol"]): c["symbol"] for c in cands}
        for f in as_completed(futs):
            sym, kdict = f.result()
            done_cnt += 1
            with _LOCK:
                if kdict:
                    _STATE["kline_map"][sym] = kdict
                _STATE["kline_refreshed_count"] = done_cnt

    with _LOCK:
        _STATE["status"] = "done"
        _STATE["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _STATE["last_refresh_ts"] = time.time()


def start_wyckoff_refresh_async(force: bool = False) -> None:
    with _LOCK:
        if _STATE["status"] == "running":
            return
        if not force and _STATE["status"] == "done" and (time.time() - _STATE["last_refresh_ts"] < 1800):
            return
    t = threading.Thread(target=_bg_refresh_klines, args=(force,), daemon=True)
    t.start()


def get_wyckoff_dashboard(force: bool = False) -> Dict[str, Any]:
    """返回完整威科夫箱体突破看板数据"""
    seed = _load_seed()
    cands = seed.get("candidates", [])
    overrides = _load_overrides()

    # 触发后台 K 线自动刷新（首次或强制刷新时）
    start_wyckoff_refresh_async(force=force)

    # 实时拉取大盘红绿灯 + 167 只个股实时快照（约 0.3 秒）
    market = _compute_traffic_light()
    symbols = [c["symbol"] for c in cands]
    quotes = fetch_tx_quotes(symbols) if symbols else {}
    bench_ret_20d = float(market.get("gz2000", {}).get("ret_20d") or 0.0)

    with _LOCK:
        k_map = dict(_STATE["kline_map"])
        k_status = _STATE["status"]
        k_done = _STATE["kline_refreshed_count"]
        k_total = len(cands)
        updated_at = _STATE["updated_at"]

    results = []
    for c in cands:
        sym = c["symbol"]
        ov = overrides.get(c["code"])
        item = _evaluate_candidate(c, quotes.get(sym), k_map.get(sym), ov, bench_ret_20d)
        results.append(item)

    # 默认按距触发价由近到远排序（已突破且贴近的靠前）
    results.sort(key=lambda x: abs(x["to_trigger_pct"]))

    focus_cnt = sum(1 for x in results if x["is_focus"])
    buy1_cnt = sum(1 for x in results if "买点①" in x["status"])
    buy2_cnt = sum(1 for x in results if "买点②" in x["status"])
    spring_cnt = sum(1 for x in results if x["status"] == "观察-破位")
    need_check_cnt = sum(1 for x in results if x["need_check"])

    return {
        "as_of": market["date"] or seed.get("asOf", ""),
        "updated_at": updated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "kline_sync": {
            "status": k_status,
            "done": k_done,
            "total": k_total,
        },
        "market": market,
        "summary": {
            "total": len(results),
            "focus": focus_cnt,
            "buy1": buy1_cnt,
            "buy2": buy2_cnt,
            "spring": spring_cnt,
            "need_check": need_check_cnt,
        },
        "candidates": results,
    }
