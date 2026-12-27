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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from engine import _get_all_a_symbols, fetch_tx_kline, fetch_tx_quotes, get_stock_concepts, get_stock_industry, normalize_symbol
from universe import BROKER_CODES

BASE_DIR = Path(__file__).resolve().parent
SEED_FILE = BASE_DIR / "wyckoff_seed.json"
OVERRIDES_FILE = BASE_DIR / "wyckoff_overrides.json"
ALL_A_CODES_FILE = BASE_DIR / "all_a_codes.json"
BJ_TZ = timezone(timedelta(hours=8))

_LOCK = threading.Lock()
_SEED_DATA: Optional[Dict[str, Any]] = None
_STATE: Dict[str, Any] = {
    "status": "idle",  # idle | running | done
    "updated_at": "",
    "kline_refreshed_count": 0,
    "total_count": 0,
    "kline_map": {},   # symbol -> compact k dict {d,o,h,l,c,v}
    "last_refresh_ts": 0.0,
    "last_refresh_bj_date": "",
    "refreshed_after_close": False,
}

_FULL_WK_LOCK = threading.Lock()
_FULL_WK_STATE: Dict[str, Any] = {
    "status": "idle",  # idle | running | done
    "started_at": 0.0,
    "finished_at": 0.0,
    "updated_at": "",
    "total_eligible": 0,
    "scanned_count": 0,
    "progress_pct": 0,
    "hits": [],
    "last_refresh_bj_date": "",
    "refreshed_after_close": False,
}


def _bj_now() -> datetime:
    return datetime.now(BJ_TZ)


def _needs_post_close_refresh(last_bj_date: str, refreshed_after_close: bool) -> bool:
    """交易日（周一至周五）北京时间 15:05 收盘后，若还未拉过今日收盘数据，返回 True"""
    now = _bj_now()
    if now.weekday() >= 5:
        return False
    today_str = now.strftime("%Y-%m-%d")
    after_close = (now.hour > 15) or (now.hour == 15 and now.minute >= 5)
    if after_close and (last_bj_date != today_str or not refreshed_after_close):
        return True
    return False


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
        "industry": get_stock_industry(base_item["code"]),
        "concepts": get_stock_concepts(base_item["code"]),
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
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_one, c["symbol"]): c["symbol"] for c in cands}
        for f in as_completed(futs):
            sym, kdict = f.result()
            done_cnt += 1
            with _LOCK:
                if kdict:
                    _STATE["kline_map"][sym] = kdict
                _STATE["kline_refreshed_count"] = done_cnt

    now_bj = _bj_now()
    with _LOCK:
        _STATE["status"] = "done"
        _STATE["updated_at"] = now_bj.strftime("%Y-%m-%d %H:%M:%S")
        _STATE["last_refresh_ts"] = time.time()
        _STATE["last_refresh_bj_date"] = now_bj.strftime("%Y-%m-%d")
        _STATE["refreshed_after_close"] = (now_bj.hour > 15) or (now_bj.hour == 15 and now_bj.minute >= 5)


def start_wyckoff_refresh_async(force: bool = False) -> None:
    with _LOCK:
        if _STATE["status"] == "running":
            return
        need_pc = _needs_post_close_refresh(_STATE["last_refresh_bj_date"], _STATE["refreshed_after_close"])
        if not force and not need_pc and _STATE["status"] == "done" and (time.time() - _STATE["last_refresh_ts"] < 1800):
            return
    t = threading.Thread(target=_bg_refresh_klines, args=(force or need_pc,), daemon=True)
    t.start()


# =====================================================================
# 全 A 威科夫吸筹箱体自动重扫引擎（剔除 ST / 北交所 / 银行 / 券商 / >=200亿）
# =====================================================================
def _count_spaced_touches(arr: np.ndarray, lo_bound: float, hi_bound: float, min_gap: int = 3) -> int:
    cnt = 0
    last_i = -999
    for i, val in enumerate(arr):
        if lo_bound <= val <= hi_bound and (i - last_i) >= min_gap:
            cnt += 1
            last_i = i
    return cnt


def _detect_wyckoff_box(
    sym: str,
    quote: Dict[str, Any],
    df: pd.DataFrame,
    bench_ret_20d: float,
) -> Optional[Dict[str, Any]]:
    """严格按威科夫密集区箱体铁律筛选全新吸筹箱体"""
    if df is None or len(df) < 60:
        return None
    sub = df.tail(90).reset_index(drop=True)
    closes = sub["close"].astype(float).to_numpy()
    opens = sub["open"].astype(float).to_numpy()
    highs = sub["high"].astype(float).to_numpy()
    lows = sub["low"].astype(float).to_numpy()
    vols = sub["volume"].astype(float).to_numpy()

    # 用近 75 个交易日作为箱体密集区窗口，剔除单日尖峰
    win = min(75, len(closes))
    w_c = closes[-win:]
    w_h = highs[-win:]
    w_l = lows[-win:]

    trigger = round(float(0.5 * np.percentile(w_c, 95) + 0.5 * np.percentile(w_h, 90)), 2)
    box_lo = round(float(0.5 * np.percentile(w_c, 8) + 0.5 * np.percentile(w_l, 10)), 2)
    if box_lo <= 0 or trigger <= box_lo:
        return None

    amp = (trigger - box_lo) / box_lo
    if not (0.12 <= amp <= 0.38):
        return None

    # 上下沿各至少 2 次有效触碰
    top_touches = _count_spaced_touches(w_h, trigger * 0.97, trigger * 1.04, min_gap=3)
    bot_touches = _count_spaced_touches(w_l, box_lo * 0.96, box_lo * 1.03, min_gap=3)
    if top_touches < 2 or bot_touches < 2:
        return None

    # 现价必须在可操作区间（箱体下沿附近 ~ 刚突破上沿8%以内）
    close_now = float(quote.get("price") or closes[-1])
    if close_now < box_lo * 0.96 or close_now > trigger * 1.08:
        return None

    # 区间位置中低位（近90日位置 <= 68%，或在突破临界 <= 80%）
    hi_all, lo_all = float(np.max(highs)), float(np.min(lows))
    pos = int(round((close_now - lo_all) / (hi_all - lo_all) * 100)) if hi_all > lo_all else 50
    if pos > 72 and close_now < trigger:
        return None

    # 近 20 日阳量占优
    up_v = [vols[i] for i in range(-20, 0) if closes[i] >= opens[i]]
    dn_v = [vols[i] for i in range(-20, 0) if closes[i] < opens[i]]
    avg_up = float(np.mean(up_v)) if up_v else 0.0
    avg_dn = float(np.mean(dn_v)) if dn_v else 1.0
    bull_vol_ratio = (avg_up / avg_dn) if avg_dn > 0 else 1.0
    if bull_vol_ratio < 1.05:
        return None

    code6 = quote.get("code") or sym[2:]
    ts_code = f"{code6}.{'SH' if sym.startswith('sh') else 'SZ'}"
    compact_k = _df_to_compact_k(sub, max_bars=90)
    base_item = {
        "code": code6,
        "ts_code": ts_code,
        "symbol": sym,
        "name": quote.get("name", code6),
        "box_lo": box_lo,
        "trigger": trigger,
        "v_ratio": 1.0,
        "pos": pos,
        "status": "箱体内观察",
        "remark": f"全A自动扫描新发现（窗{win}日,振幅{amp*100:.1f}%,上触{top_touches}/下触{bot_touches},阳量比{bull_vol_ratio:.2f}）",
        "need_check": True,
        "verified": False,
        "close": close_now,
        "chg": float(quote.get("chg_pct") or 0),
        "date": compact_k.get("last_date", ""),
    }
    return _evaluate_candidate(base_item, quote, compact_k, None, bench_ret_20d)


def _bg_full_wyckoff_scan(force: bool = False) -> None:
    try:
        seed = _load_seed()
        existing_codes = {c["code"] for c in seed.get("candidates", [])}

        raw_syms: List[str] = []
        if ALL_A_CODES_FILE.exists():
            try:
                raw_syms = json.loads(ALL_A_CODES_FILE.read_text(encoding="utf-8"))
            except Exception:
                raw_syms = []
        if not raw_syms:
            raw_syms = _get_all_a_symbols()
        # 剔除北交所、券商与已在 167 精选池中的标的
        syms: List[str] = []
        seen = set()
        for s in raw_syms:
            s_norm = normalize_symbol(str(s))
            if not s_norm or s_norm in seen:
                continue
            c6 = s_norm[2:]
            if c6.startswith(("4", "8", "9")) or c6 in BROKER_CODES or c6 in existing_codes:
                continue
            seen.add(s_norm)
            syms.append(s_norm)

        market = _compute_traffic_light()
        bench_ret_20d = float(market.get("gz2000", {}).get("ret_20d") or 0.0)
        quotes = fetch_tx_quotes(syms) if syms else {}

        eligible: List[tuple[str, Dict[str, Any]]] = []
        for s, q in quotes.items():
            name = q.get("name", "")
            mv = float(q.get("float_mv_yi") or 0)
            amt = float(q.get("amount_yi") or 0)
            if not name or "ST" in name.upper() or "退" in name or "银行" in name:
                continue
            if mv <= 0 or mv >= 200.0:
                continue
            if amt < 0.3:  # 日成交额 < 3000万过滤低流动性
                continue
            eligible.append((s, q))

        # 优先扫描成交活跃的标的，按成交额降序
        eligible.sort(key=lambda x: -float(x[1].get("amount_yi") or 0))

        with _FULL_WK_LOCK:
            _FULL_WK_STATE["total_eligible"] = len(eligible)
            _FULL_WK_STATE["scanned_count"] = 0
            _FULL_WK_STATE["progress_pct"] = 0
            _FULL_WK_STATE["hits"] = []

        hits: List[Dict[str, Any]] = []
        scanned = 0

        def _scan_one(pair: tuple[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            s, q = pair
            df = fetch_tx_kline(s, days=100, allow_cache=not force)
            return _detect_wyckoff_box(s, q, df, bench_ret_20d)

        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(_scan_one, p) for p in eligible]
            for f in as_completed(futs):
                scanned += 1
                res = f.result()
                if res:
                    hits.append(res)
                if scanned % 40 == 0 or scanned == len(eligible):
                    hits_sorted = sorted(hits, key=lambda x: (not x["is_focus"], abs(x["to_trigger_pct"])))
                    with _FULL_WK_LOCK:
                        _FULL_WK_STATE["scanned_count"] = scanned
                        _FULL_WK_STATE["progress_pct"] = int(round(scanned / max(1, len(eligible)) * 100))
                        _FULL_WK_STATE["hits"] = hits_sorted[:120]

        now_bj = _bj_now()
        with _FULL_WK_LOCK:
            _FULL_WK_STATE["status"] = "done"
            _FULL_WK_STATE["finished_at"] = time.time()
            _FULL_WK_STATE["updated_at"] = now_bj.strftime("%Y-%m-%d %H:%M:%S")
            _FULL_WK_STATE["last_refresh_bj_date"] = now_bj.strftime("%Y-%m-%d")
            _FULL_WK_STATE["refreshed_after_close"] = (now_bj.hour > 15) or (now_bj.hour == 15 and now_bj.minute >= 5)
    except Exception:
        with _FULL_WK_LOCK:
            _FULL_WK_STATE["status"] = "done"


def start_wyckoff_full_scan_async(force: bool = False) -> Dict[str, Any]:
    with _FULL_WK_LOCK:
        if _FULL_WK_STATE["status"] == "running":
            return get_wyckoff_full_scan()
        need_pc = _needs_post_close_refresh(
            _FULL_WK_STATE["last_refresh_bj_date"],
            _FULL_WK_STATE["refreshed_after_close"],
        )
        if not force and not need_pc and _FULL_WK_STATE["status"] == "done" and (time.time() - _FULL_WK_STATE["finished_at"] < 1800):
            return get_wyckoff_full_scan()
        _FULL_WK_STATE["status"] = "running"
        _FULL_WK_STATE["started_at"] = time.time()
    t = threading.Thread(target=_bg_full_wyckoff_scan, args=(force or need_pc,), daemon=True)
    t.start()
    return get_wyckoff_full_scan()


def get_wyckoff_full_scan() -> Dict[str, Any]:
    with _FULL_WK_LOCK:
        return {
            "status": _FULL_WK_STATE["status"],
            "updated_at": _FULL_WK_STATE["updated_at"],
            "total_eligible": _FULL_WK_STATE["total_eligible"],
            "scanned_count": _FULL_WK_STATE["scanned_count"],
            "progress_pct": _FULL_WK_STATE["progress_pct"],
            "hit_count": len(_FULL_WK_STATE["hits"]),
            "hits": list(_FULL_WK_STATE["hits"]),
        }


def _check_elimination_reason(ev: Dict[str, Any], quote: Optional[Dict[str, Any]]) -> Optional[str]:
    """每日自动优胜劣汰规则：不符合威科夫箱体标准则自动移出活跃池并记录原因"""
    reasons: List[str] = []
    name = ev.get("name", "")
    mv = float(ev.get("float_mv_yi") or 0)
    amt = float((quote or {}).get("amount_yi") or 0)
    close = float(ev.get("close") or 0)
    trig = float(ev.get("trigger") or 0)
    lo = float(ev.get("box_lo") or 0)

    if "ST" in name.upper() or "退" in name or "银行" in name:
        reasons.append("ST/退市/银行")
    if mv >= 200.0:
        reasons.append(f"市值{mv:.0f}亿≥200亿")
    if 0 < amt < 0.30:
        reasons.append(f"成交额{amt:.2f}亿<3000万")
    if ev.get("status") == "观察-破位" and (ev.get("spring_days_left") or 0) == 0:
        reasons.append("放量破位或超3日未收回")
    elif lo > 0 and close > 0 and close < lo * 0.94:
        reasons.append(f"跌破下沿超6%({ev.get('to_box_lo_pct', 0):+.1f}%)")
    if trig > 0 and close > trig * 1.15:
        reasons.append(f"已涨飞超上沿{(close/trig-1)*100:.1f}%")
    if float(ev.get("bull_vol_ratio") or 1.0) < 0.90:
        reasons.append(f"阴量压阳量(阳/阴={ev.get('bull_vol_ratio')})")
    if int(ev.get("pos") or 50) > 85 and close < trig:
        reasons.append(f"90日高位{ev.get('pos')}%派发风险")

    return "；".join(reasons) if reasons else None


def get_wyckoff_dashboard(force: bool = False) -> Dict[str, Any]:
    """返回完整威科夫箱体突破看板数据（每日自动优胜劣汰 + 自动并入全A新发现箱体）"""
    seed = _load_seed()
    cands = seed.get("candidates", [])
    overrides = _load_overrides()

    # 触发后台 K 线自动刷新（首次或强制刷新时）
    start_wyckoff_refresh_async(force=force)

    # 实时拉取大盘红绿灯 + 精选池实时快照（约 0.3 秒）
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

    with _FULL_WK_LOCK:
        new_discovered = list(_FULL_WK_STATE["hits"])

    results = []
    eliminated = []
    seen_codes = set()

    for c in cands:
        sym = c["symbol"]
        q = quotes.get(sym)
        ov = overrides.get(c["code"])
        item = _evaluate_candidate(c, q, k_map.get(sym), ov, bench_ret_20d)
        item["is_new"] = False
        # 若已有完整K线且未人工强行定版覆盖，执行自动优胜劣汰
        elim_reason = _check_elimination_reason(item, q) if (sym in k_map) else None
        if elim_reason and not ov:
            eliminated.append({
                "code": item["code"],
                "name": item["name"],
                "close": item["close"],
                "trigger": item["trigger"],
                "reason": elim_reason,
            })
        else:
            seen_codes.add(item["code"])
            results.append(item)

    # 将全A每日扫描新发现的优质箱体自动并入动态活跃池（标注 is_new=True）
    new_added_cnt = 0
    for nh in new_discovered:
        if nh["code"] not in seen_codes:
            nh_copy = dict(nh)
            nh_copy["is_new"] = True
            results.append(nh_copy)
            seen_codes.add(nh["code"])
            new_added_cnt += 1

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
            "eliminated": len(eliminated),
            "new_added": new_added_cnt,
        },
        "eliminated": eliminated,
        "candidates": results,
    }
