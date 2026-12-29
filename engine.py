# -*- coding: utf-8 -*-
"""
八姐·煎蛋极简看盘面板 — 核心行情拉取与量化计算引擎
严格按 23 集课程蒸馏口径：
1. 大盘量能总开关：两市合并成交额（1.7万亿警戒 / 2.1万亿攻击 / 2.5万亿压力）+ 13/55均量线 + 全A涨跌家数
2. 全行业 ETF EXPMA(7, 50) 金叉雷达：总成交额排序、剔除低流动性防钓鱼品种，高亮刚金叉/多头向上
3. 10日最大真阴量“异动量快速收复”扫描器：剔除假阴线，10日内站上最高价 + EXPMA(7)拐头，给出触发价与异动量最低价硬止损
"""

from __future__ import annotations

import json
import random
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import akshare as ak
import numpy as np
import pandas as pd

from universe import BROKER_CODES, ETF_UNIVERSE, STOCK_UNIVERSE

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

_CACHE: Dict[str, Tuple[float, Any]] = {}
CACHE_TTL_SEC = 180
_KLINE_SEM = threading.Semaphore(8)
_KLINE_CACHE_DIR = Path(__file__).resolve().parent / ".cache_kline"
_KLINE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
_INDUSTRY_FILE = Path(__file__).resolve().parent / "stock_industry.json"
_INDUSTRY_MAP: Dict[str, str] = {}
if _INDUSTRY_FILE.exists():
    try:
        _INDUSTRY_MAP = json.loads(_INDUSTRY_FILE.read_text(encoding="utf-8"))
    except Exception:
        _INDUSTRY_MAP = {}

_CONCEPT_FILE = Path(__file__).resolve().parent / "stock_concepts.json"
_CONCEPT_MAP: Dict[str, List[str]] = {}
if _CONCEPT_FILE.exists():
    try:
        _CONCEPT_MAP = json.loads(_CONCEPT_FILE.read_text(encoding="utf-8"))
    except Exception:
        _CONCEPT_MAP = {}


def get_stock_industry(code: str) -> str:
    return _INDUSTRY_MAP.get(str(code).split(".")[0].strip(), "")


def get_stock_concepts(code: str) -> List[str]:
    return _CONCEPT_MAP.get(str(code).split(".")[0].strip(), [])


def _cache_get(key: str) -> Optional[Any]:
    item = _CACHE.get(key)
    if item and (time.time() - item[0]) < CACHE_TTL_SEC:
        return item[1]
    return None


def _cache_set(key: str, val: Any) -> Any:
    _CACHE[key] = (time.time(), val)
    return val


def normalize_symbol(raw: str) -> Optional[str]:
    s = raw.strip().lower()
    if not s:
        return None
    if s.startswith(("sh", "sz")) and len(s) == 8 and s[2:].isdigit():
        return s
    if len(s) == 6 and s.isdigit():
        if s.startswith(("5", "6", "9")):
            return f"sh{s}"
        if s.startswith(("0", "1", "2", "3")):
            return f"sz{s}"
    return None


def fetch_tx_quotes(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    batch_size = 60
    batches = [symbols[i : i + batch_size] for i in range(0, len(symbols), batch_size)]

    def _fetch_batch(batch: List[str]) -> Dict[str, Dict[str, Any]]:
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        local_res: Dict[str, Dict[str, Any]] = {}
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=10) as resp:
                    text = resp.read().decode("gbk", errors="ignore")
                for line in text.strip().splitlines():
                    if "=" not in line:
                        continue
                    lhs, rhs = line.split("=", 1)
                    sym = lhs.replace("v_", "").strip()
                    parts = rhs.strip('"; ').split("~")
                    if len(parts) < 38:
                        continue
                    try:
                        price = float(parts[3]) if parts[3] else 0.0
                        prev_close = float(parts[4]) if parts[4] else 0.0
                        open_p = float(parts[5]) if parts[5] else 0.0
                        high_p = float(parts[33]) if parts[33] else price
                        low_p = float(parts[34]) if parts[34] else price
                        chg_pct = float(parts[32]) if parts[32] else 0.0
                        amount_wan = float(parts[37]) if parts[37] else 0.0
                        float_mv_yi = float(parts[44]) if len(parts) > 44 and parts[44] else 0.0
                        local_res[sym] = {
                            "symbol": sym,
                            "code": parts[2],
                            "name": parts[1],
                            "price": price,
                            "prev_close": prev_close,
                            "open": open_p,
                            "high": high_p,
                            "low": low_p,
                            "chg_pct": chg_pct,
                            "amount_yi": round(amount_wan / 10000.0, 2),
                            "float_mv_yi": round(float_mv_yi, 1),
                        }
                    except ValueError:
                        continue
                return local_res
            except Exception:
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
        return local_res

    if len(batches) <= 2:
        for b in batches:
            result.update(_fetch_batch(b))
    else:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for d in ex.map(_fetch_batch, batches):
                result.update(d)
    return result


def _fetch_sina_kline(symbol: str, days: int = 120) -> Optional[pd.DataFrame]:
    url = (
        f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=no&datalen={days}"
    )
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=10) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if not rows or len(rows) < 15:
            return None
        parsed = [
            {
                "date": str(r["day"]),
                "open": float(r["open"]),
                "close": float(r["close"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "volume": float(r["volume"]),
            }
            for r in rows
        ]
        return pd.DataFrame(parsed)
    except Exception:
        return None


def fetch_tx_kline(symbol: str, days: int = 120, allow_cache: bool = True) -> Optional[pd.DataFrame]:
    today_tag = datetime.now().strftime("%Y%m%d")
    cache_file = _KLINE_CACHE_DIR / f"{today_tag}_{symbol}_{days}.json"
    if allow_cache and cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if data and len(data) >= 15:
                return pd.DataFrame(data)
        except Exception:
            pass

    url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={symbol},day,,,{days},qfq"
    df_out: Optional[pd.DataFrame] = None
    with _KLINE_SEM:
        time.sleep(random.uniform(0.03, 0.08))
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=6) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                node = data.get("data", {}).get(symbol, {})
                rows = node.get("qfqday") or node.get("day")
                if not rows or len(rows) < 15:
                    break
                parsed = []
                for r in rows:
                    if len(r) < 6:
                        continue
                    parsed.append(
                        {
                            "date": str(r[0]),
                            "open": float(r[1]),
                            "close": float(r[2]),
                            "high": float(r[3]),
                            "low": float(r[4]),
                            "volume": float(r[5]),
                        }
                    )
                if parsed:
                    df_out = pd.DataFrame(parsed)
                    break
            except Exception:
                if attempt == 0:
                    time.sleep(0.2)

    if df_out is None:
        with _KLINE_SEM:
            df_out = _fetch_sina_kline(symbol, days)

    if df_out is not None and len(df_out) >= 15:
        try:
            cache_file.write_text(
                df_out.to_json(orient="records", force_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass
    return df_out


def calc_expma(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


_ALL_A_CODES_FILE = Path(__file__).resolve().parent / "all_a_codes.json"


def _fetch_breadth_from_tx() -> Tuple[int, int, int, int, int, str]:
    """兜底数据源：直接用腾讯 qt.gtimg.cn 批量拉取 all_a_codes.json 实时统计全A涨跌家数（海外 Render 稳定直连）"""
    if not _ALL_A_CODES_FILE.exists():
        return 0, 0, 0, 0, 0, ""
    try:
        codes = json.loads(_ALL_A_CODES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return 0, 0, 0, 0, 0, ""

    syms: List[str] = []
    for raw in codes:
        s = str(raw).strip().lower()
        if s.startswith(("sh", "sz", "bj")) and len(s) == 8:
            syms.append(s)
        elif len(s) == 6 and s.isdigit():
            if s.startswith(("5", "6", "9")) and not s.startswith("92"):
                syms.append(f"sh{s}")
            elif s.startswith(("0", "1", "2", "3")):
                syms.append(f"sz{s}")
            elif s.startswith(("4", "8", "92")):
                syms.append(f"bj{s}")

    if not syms:
        return 0, 0, 0, 0, 0, ""

    batches = [syms[i : i + 80] for i in range(0, len(syms), 80)]

    def _batch(b: List[str]) -> Tuple[int, int, int, int, int]:
        u = d = f = lu = ld = 0
        url = "https://qt.gtimg.cn/q=" + ",".join(b)
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=8) as resp:
                text = resp.read().decode("gbk", errors="ignore")
            for line in text.strip().splitlines():
                if "=" not in line:
                    continue
                rhs = line.split("=", 1)[1].strip('"; ')
                parts = rhs.split("~")
                if len(parts) < 38:
                    continue
                try:
                    p = float(parts[3]) if parts[3] else 0.0
                    pc = float(parts[4]) if parts[4] else 0.0
                    chg = float(parts[32]) if parts[32] else 0.0
                except ValueError:
                    continue
                if p <= 0 or pc <= 0:
                    continue
                if chg > 0:
                    u += 1
                elif chg < 0:
                    d += 1
                else:
                    f += 1
                code = parts[2]
                name = parts[1].upper()
                if "ST" in name:
                    thr = 4.9
                elif code.startswith(("30", "68")):
                    thr = 19.8
                elif code.startswith(("4", "8", "92")):
                    thr = 29.8
                else:
                    thr = 9.85
                if chg >= thr:
                    lu += 1
                elif chg <= -thr:
                    ld += 1
        except Exception:
            pass
        return u, d, f, lu, ld

    up = down = flat = lup = ldn = 0
    with ThreadPoolExecutor(max_workers=10) as ex:
        for u, d, f, lu, ld in ex.map(_batch, batches):
            up += u
            down += d
            flat += f
            lup += lu
            ldn += ld

    tot = up + down + flat
    act = f"{up / tot * 100:.1f}%" if tot > 0 else ""
    return up, down, flat, lup, ldn, act


def get_market_switch(force: bool = False) -> Dict[str, Any]:
    if not force:
        cached = _cache_get("market_switch")
        if cached:
            return cached

    quotes = fetch_tx_quotes(["sh000001", "sz399001", "sz399006", "sh000688", "sh000016"])
    sh_df = fetch_tx_kline("sh000001", 120)
    sz_df = fetch_tx_kline("sz399001", 120)

    sh_amt_yi = quotes.get("sh000001", {}).get("amount_yi", 0.0)
    sz_amt_yi = quotes.get("sz399001", {}).get("amount_yi", 0.0)
    total_amount_wan_yi = round((sh_amt_yi + sz_amt_yi) / 10000.0, 2)

    ma13_status = "数据不足"
    vol_above_13 = False
    vol_above_55 = False
    ma13_above_55 = False
    vol_ratio_13 = 0.0
    vol_ratio_55 = 0.0
    trade_date = datetime.now().strftime("%Y-%m-%d")

    if sh_df is not None and sz_df is not None:
        m = pd.merge(
            sh_df[["date", "volume"]],
            sz_df[["date", "volume"]],
            on="date",
            suffixes=("_sh", "_sz"),
        )
        m["total_vol"] = m["volume_sh"] + m["volume_sz"]
        m["ma13"] = m["total_vol"].rolling(13).mean()
        m["ma55"] = m["total_vol"].rolling(55).mean()
        if len(m) >= 55:
            last = m.iloc[-1]
            trade_date = str(last["date"])
            v_now = float(last["total_vol"])
            v13 = float(last["ma13"])
            v55 = float(last["ma55"])
            vol_above_13 = v_now >= v13
            vol_above_55 = v_now >= v55
            ma13_above_55 = v13 >= v55
            vol_ratio_13 = round(v_now / v13, 2) if v13 > 0 else 0.0
            vol_ratio_55 = round(v_now / v55, 2) if v55 > 0 else 0.0
            if vol_above_13 and vol_above_55 and ma13_above_55:
                ma13_status = "多头放量（量>13>55）"
            elif vol_above_13 and vol_above_55:
                ma13_status = "双线之上（量压13/55）"
            elif not vol_above_13 and not vol_above_55:
                ma13_status = "双线之下（缩量弱势）"
            else:
                ma13_status = "均量线缠绕震荡"

    up_cnt, down_cnt, flat_cnt, limit_up, limit_down, activity = _fetch_breadth_from_tx()
    stat_time = trade_date
    if up_cnt + down_cnt + flat_cnt == 0:
        try:
            df_legu = ak.stock_market_activity_legu()
            kv = dict(zip(df_legu["item"], df_legu["value"]))
            up_cnt = int(float(kv.get("上涨", 0)))
            down_cnt = int(float(kv.get("下跌", 0)))
            flat_cnt = int(float(kv.get("平盘", 0)))
            limit_up = int(float(kv.get("涨停", 0)))
            limit_down = int(float(kv.get("跌停", 0)))
            activity = str(kv.get("活跃度", ""))
            stat_time = str(kv.get("统计日期", trade_date))
        except Exception:
            pass

    if total_amount_wan_yi >= 2.1 and vol_above_13:
        regime_level = "attack"
        regime_label = "放量攻击开启"
        regime_hint = "成交额站上 2.1 万亿攻击线且放量，可积极跟随强势 ETF 与突破结构。"
    elif total_amount_wan_yi >= 1.7:
        regime_level = "neutral"
        regime_label = "震荡控仓区间"
        regime_hint = "成交额位于 1.7–2.1 万亿震荡带，轻仓试错（≤30%），严控节奏不追高。"
    elif total_amount_wan_yi <= 1.25:
        regime_level = "warning"
        regime_label = "地量观察·喝茶防守"
        regime_hint = "成交额逼近 1.15 万亿地量区（仅看超跌技术修复非反转），未带量收复防守点前空仓喝茶，严禁追高。"
    else:
        regime_level = "warning"
        regime_label = "缩量警戒防守"
        regime_hint = "成交额跌破 1.7 万亿警戒线，哑铃举不动，优先减仓/空仓喝茶，静待带量收复防守点。"

    indices = []
    for sym, label in [
        ("sh000001", "上证指数"),
        ("sz399001", "深证成指"),
        ("sz399006", "创业板指"),
        ("sh000688", "科创50"),
        ("sh000016", "上证50"),
    ]:
        q = quotes.get(sym, {})
        indices.append(
            {
                "symbol": sym,
                "name": label,
                "price": q.get("price", 0.0),
                "chg_pct": q.get("chg_pct", 0.0),
                "amount_yi": q.get("amount_yi", 0.0),
            }
        )

    out = {
        "trade_date": trade_date,
        "stat_time": stat_time,
        "total_amount_wan_yi": total_amount_wan_yi,
        "thresholds": {"ground": 1.15, "warning": 1.7, "attack": 2.1, "pressure": 2.5},
        "ma13_55": {
            "status": ma13_status,
            "vol_above_13": vol_above_13,
            "vol_above_55": vol_above_55,
            "ma13_above_55": ma13_above_55,
            "vol_ratio_13": vol_ratio_13,
            "vol_ratio_55": vol_ratio_55,
        },
        "breadth": {
            "up": up_cnt,
            "down": down_cnt,
            "flat": flat_cnt,
            "limit_up": limit_up,
            "limit_down": limit_down,
            "activity": activity,
        },
        "regime": {
            "level": regime_level,
            "label": regime_label,
            "hint": regime_hint,
        },
        "indices": indices,
    }
    if ma13_status != "数据不足" and total_amount_wan_yi > 0:
        _cache_set("market_switch", out)
    return out


def analyze_kline_metrics(
    df: pd.DataFrame, live_quote: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    df = df.copy()
    if live_quote and live_quote.get("price", 0) > 0:
        last_idx = df.index[-1]
        df.loc[last_idx, "close"] = live_quote["price"]
        if live_quote.get("high", 0) > 0:
            df.loc[last_idx, "high"] = max(float(df.loc[last_idx, "high"]), live_quote["high"])
        if live_quote.get("low", 0) > 0:
            df.loc[last_idx, "low"] = min(float(df.loc[last_idx, "low"]), live_quote["low"])

    df["exp7"] = calc_expma(df["close"], 7)
    df["exp50"] = calc_expma(df["close"], 50)
    df["prev_close"] = df["close"].shift(1)

    last = df.iloc[-1]
    prev = df.iloc[-2]
    exp7_now = float(last["exp7"])
    exp50_now = float(last["exp50"])
    exp7_prev = float(prev["exp7"])
    exp7_up = exp7_now > exp7_prev

    recent_golden = False
    if len(df) >= 55:
        for back in range(0, 3):
            idx = len(df) - 1 - back
            if idx >= 1:
                if (df.iloc[idx]["exp7"] >= df.iloc[idx]["exp50"]) and (
                    df.iloc[idx - 1]["exp7"] < df.iloc[idx - 1]["exp50"]
                ):
                    recent_golden = True
                    break

    if recent_golden and exp7_up:
        etf_state = "golden_cross"
        etf_state_label = "刚金叉"
    elif exp7_now > exp50_now and exp7_up:
        etf_state = "bull_up"
        etf_state_label = "多头向上"
    elif exp7_now > exp50_now:
        etf_state = "bull_flat"
        etf_state_label = "多头震荡"
    else:
        etf_state = "bear"
        etf_state_label = "未金叉"

    # ---- 10 日最大真阴量“异动量”扫描（同时产出：今日已收复 + 明日备选待收复预警池）----
    recovery_hit = None
    pending_hit = None
    if len(df) >= 25:
        n = len(df)
        curr_close = float(df.iloc[-1]["close"])
        curr_high = float(df.iloc[-1]["high"])
        search_start = max(10, n - 11)
        search_end = n - 1
        window = df.iloc[search_start:search_end]
        if len(window) > 0:
            max_vol_pos = window["volume"].idxmax()
            bar = df.loc[max_vol_pos]
            days_ago = (n - 1) - int(max_vol_pos)

            prior_10_start = max(0, int(max_vol_pos) - 9)
            is_10d_max_vol = float(bar["volume"]) >= float(
                df.iloc[prior_10_start : int(max_vol_pos) + 1]["volume"].max()
            )

            is_real_yin = (float(bar["close"]) < float(bar["open"])) and (
                pd.notna(bar["prev_close"]) and float(bar["close"]) < float(bar["prev_close"])
            )

            ab_high = float(bar["high"])
            ab_low = float(bar["low"])
            ab_date = str(bar["date"])

            # 补充 MA20 与 60日相对位置（贴合高胜率精选过滤）
            ma20_val = float(df["close"].tail(20).mean()) if n >= 20 else curr_close
            above_ma20 = bool(curr_close >= ma20_val)
            w60 = df.tail(60)
            hi60, lo60 = float(w60["high"].max()), float(w60["low"].min())
            pos60 = int(round((curr_close - lo60) / (hi60 - lo60) * 100)) if hi60 > lo60 else 50

            after_slice = df.iloc[int(max_vol_pos) + 1 :]
            never_broke_low = bool((after_slice["close"] >= ab_low * 0.995).all())

            recovered_now = curr_close >= ab_high or curr_high >= ab_high
            prev_recovered_days = int((after_slice.iloc[:-1]["close"] >= ab_high).sum()) if len(after_slice) > 1 else 0

            if (
                is_10d_max_vol
                and is_real_yin
                and (1 <= days_ago <= 10)
                and never_broke_low
                and recovered_now
                and exp7_up
                and prev_recovered_days <= 3
            ):
                stop_dist_pct = round((curr_close - ab_low) / curr_close * 100.0, 2) if curr_close > 0 else 0.0
                recovery_hit = {
                    "price": round(curr_close, 3),
                    "recovery_days": days_ago,
                    "trigger_high": round(ab_high, 3),
                    "stop_low": round(ab_low, 3),
                    "stop_dist_pct": stop_dist_pct,
                    "ab_date": ab_date,
                    "close_recovered": curr_close >= ab_high,
                    "above_ma20": above_ma20,
                    "pos60": pos60,
                }

        # B) 盘后明日备选（含今日 0~9 个交易日前刚出 10 日最大真阴量、未破低点、尚未收复最高价）
        if recovery_hit is None:
            p_start = max(10, n - 10)
            p_window = df.iloc[p_start:n]
            if len(p_window) > 0:
                p_pos = p_window["volume"].idxmax()
                p_bar = df.loc[p_pos]
                p_days_ago = (n - 1) - int(p_pos)
                p_prior_start = max(0, int(p_pos) - 9)
                p_is_10d_max = float(p_bar["volume"]) >= float(
                    df.iloc[p_prior_start : int(p_pos) + 1]["volume"].max()
                )
                p_is_real_yin = (float(p_bar["close"]) < float(p_bar["open"])) and (
                    pd.notna(p_bar["prev_close"]) and float(p_bar["close"]) < float(p_bar["prev_close"])
                )
                p_high = float(p_bar["high"])
                p_low = float(p_bar["low"])
                p_date = str(p_bar["date"])
                p_after = df.iloc[int(p_pos) + 1 :]
                p_never_broke = True if len(p_after) == 0 else bool((p_after["close"] >= p_low * 0.995).all())
                p_never_recovered = True if len(p_after) == 0 else bool((p_after["close"] < p_high).all())

                if (
                    p_is_10d_max
                    and p_is_real_yin
                    and (0 <= p_days_ago <= 9)
                    and p_never_broke
                    and p_never_recovered
                    and curr_close < p_high
                    and curr_close > 0
                ):
                    to_trigger_pct = round((p_high - curr_close) / curr_close * 100.0, 2)
                    stop_dist_pct = round((curr_close - p_low) / curr_close * 100.0, 2)
                    if 0.05 <= to_trigger_pct <= 15.0:
                        ma20_val = float(df["close"].tail(20).mean()) if n >= 20 else curr_close
                        above_ma20 = bool(curr_close >= ma20_val)
                        w60 = df.tail(60)
                        hi60, lo60 = float(w60["high"].max()), float(w60["low"].min())
                        pos60 = int(round((curr_close - lo60) / (hi60 - lo60) * 100)) if hi60 > lo60 else 50
                        pending_hit = {
                            "price": round(curr_close, 3),
                            "days_since": p_days_ago,
                            "trigger_high": round(p_high, 3),
                            "to_trigger_pct": to_trigger_pct,
                            "stop_low": round(p_low, 3),
                            "stop_dist_pct": stop_dist_pct,
                            "ab_date": p_date,
                            "above_ma20": above_ma20,
                            "pos60": pos60,
                        }

    return {
        "exp7": round(exp7_now, 3),
        "exp50": round(exp50_now, 3),
        "exp7_up": exp7_up,
        "etf_state": etf_state,
        "etf_state_label": etf_state_label,
        "recovery": recovery_hit,
        "pending": pending_hit,
    }


def get_etf_radar(min_amount_yi: float = 0.5, force: bool = False) -> Dict[str, Any]:
    cache_key = f"etf_radar_{min_amount_yi}"
    if not force:
        cached = _cache_get(cache_key)
        if cached:
            return cached

    symbols = [x[0] for x in ETF_UNIVERSE]
    meta_map = {x[0]: {"sector": x[1], "alias": x[2]} for x in ETF_UNIVERSE}
    quotes = fetch_tx_quotes(symbols)

    ranked = []
    filtered_out = 0
    for sym in symbols:
        q = quotes.get(sym)
        if not q or q["price"] <= 0:
            continue
        if q["amount_yi"] < min_amount_yi:
            filtered_out += 1
            continue
        ranked.append(q)
    ranked.sort(key=lambda x: x["amount_yi"], reverse=True)

    items: List[Dict[str, Any]] = []

    def _worker(q: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        sym = q["symbol"]
        df = fetch_tx_kline(sym, 120)
        if df is None:
            return None
        m = analyze_kline_metrics(df, live_quote=q)
        return {
            "symbol": sym,
            "code": q["code"],
            "name": meta_map[sym]["alias"],
            "sector": meta_map[sym]["sector"],
            "price": round(q["price"], 3),
            "chg_pct": round(q["chg_pct"], 2),
            "amount_yi": q["amount_yi"],
            "exp7": m["exp7"],
            "exp50": m["exp50"],
            "state": m["etf_state"],
            "state_label": m["etf_state_label"],
            "recovery": m["recovery"],
        }

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(_worker, q) for q in ranked]
        for f in as_completed(futs):
            res = f.result()
            if res:
                items.append(res)

    order_rank = {"golden_cross": 0, "bull_up": 1, "bull_flat": 2, "bear": 3}
    items.sort(key=lambda x: (order_rank.get(x["state"], 9), -x["amount_yi"]))

    strong = [x for x in items if x["state"] in ("golden_cross", "bull_up")]
    weak = [x for x in items if x["state"] not in ("golden_cross", "bull_up")]
    etf_recoveries = [
        {
            "symbol": x["symbol"],
            "code": x["code"],
            "name": x["name"],
            "sector": x["sector"],
            "chg_pct": x["chg_pct"],
            "amount_yi": x["amount_yi"],
            **x["recovery"],
        }
        for x in items
        if x["recovery"] is not None
    ]
    etf_recoveries.sort(key=lambda x: (x["recovery_days"], -x["amount_yi"]))

    out = {
        "total_scanned": len(items),
        "filtered_low_liquidity": filtered_out,
        "min_amount_yi": min_amount_yi,
        "strong_count": len(strong),
        "golden_cross_count": sum(1 for x in strong if x["state"] == "golden_cross"),
        "strong": strong,
        "weak": weak,
        "etf_recoveries": etf_recoveries,
    }
    return _cache_set(cache_key, out)


_CONSTITUENT_CACHE: Dict[str, Tuple[float, List[str]]] = {}
_ALL_A_CACHE: Tuple[float, List[str]] = (0.0, [])
_FULL_SCAN_LOCK = threading.Lock()
_FULL_SCAN_STATE: Dict[str, Any] = {
    "status": "idle",
    "started_at": 0.0,
    "finished_at": 0.0,
    "total_a_raw": 0,
    "total_eligible": 0,
    "scanned_count": 0,
    "progress_pct": 0,
    "hits": [],
    "pending_hits": [],
    "pool_label": "全A全部合格标的(<200亿/去券商/ST/北交所)",
}
FULL_SCAN_TTL_SEC = 600


def _get_all_a_symbols() -> List[str]:
    global _ALL_A_CACHE
    now = time.time()
    if _ALL_A_CACHE[1] and (now - _ALL_A_CACHE[0]) < 86400:
        return _ALL_A_CACHE[1]
    raw_codes: List[str] = []
    try:
        df = ak.stock_info_a_code_name()
        raw_codes = [str(c).zfill(6) for c in df["code"].tolist()]
    except Exception:
        pass
    if not raw_codes:
        for idx_c in ("000300", "000905", "000852", "932000"):
            raw_codes.extend(_get_csindex_symbols(idx_c))
    syms: List[str] = []
    seen = set()
    for c in raw_codes:
        c = str(c).strip()
        if c.startswith("9"):
            continue
        ns = normalize_symbol(c)
        if ns and ns not in seen:
            seen.add(ns)
            syms.append(ns)
    if syms:
        _ALL_A_CACHE = (now, syms)
        return syms
    return list(STOCK_UNIVERSE)


def _compact_kline(df: pd.DataFrame, max_bars: int = 100) -> Dict[str, List[Any]]:
    sub = df.tail(max_bars)
    return {
        "d": [str(x) for x in sub["date"].tolist()],
        "o": [round(float(x), 3) for x in sub["open"].tolist()],
        "h": [round(float(x), 3) for x in sub["high"].tolist()],
        "l": [round(float(x), 3) for x in sub["low"].tolist()],
        "c": [round(float(x), 3) for x in sub["close"].tolist()],
        "v": [round(float(x), 1) for x in sub["volume"].tolist()],
    }


def _run_full_a_scan_worker() -> None:
    try:
        all_syms = _get_all_a_symbols()
        with _FULL_SCAN_LOCK:
            _FULL_SCAN_STATE["total_a_raw"] = len(all_syms)
            _FULL_SCAN_STATE["pool_label"] = f"全A全量扫描中(正在拉取{len(all_syms)}只实时快照...)"
        quotes = fetch_tx_quotes(all_syms)
        valid = [q for q in quotes.values() if _is_stock_eligible(q)]
        valid.sort(key=lambda x: x.get("amount_yi", 0.0), reverse=True)
        eligible_syms = [x["symbol"] for x in valid]
        total_el = len(eligible_syms)
        with _FULL_SCAN_LOCK:
            _FULL_SCAN_STATE["total_eligible"] = total_el
            _FULL_SCAN_STATE["scanned_count"] = 0
            _FULL_SCAN_STATE["progress_pct"] = 0
            _FULL_SCAN_STATE["hits"] = []
            _FULL_SCAN_STATE["pending_hits"] = []
            _FULL_SCAN_STATE["pool_label"] = f"全A全部合格标的 {total_el} 只(<200亿/去券商/ST/北交所)"

        def _worker(sym: str) -> Optional[Dict[str, Any]]:
            q = quotes.get(sym)
            if not q or q["price"] <= 0:
                return None
            df = fetch_tx_kline(sym, 100)
            if df is None:
                return None
            m = analyze_kline_metrics(df, live_quote=q)
            if m["recovery"] is None and m["pending"] is None:
                return None
            base = {
                "symbol": sym,
                "code": q["code"],
                "name": q["name"],
                "industry": get_stock_industry(q["code"]),
                "concepts": get_stock_concepts(q["code"]),
                "chg_pct": round(q["chg_pct"], 2),
                "amount_yi": q["amount_yi"],
                "float_mv_yi": q.get("float_mv_yi", 0.0),
                "k": _compact_kline(df, 100),
            }
            return {
                "recovery": {**base, **m["recovery"]} if m["recovery"] else None,
                "pending": {**base, **m["pending"]} if m["pending"] else None,
            }

        scanned = 0
        with ThreadPoolExecutor(max_workers=16) as ex:
            futs = [ex.submit(_worker, s) for s in eligible_syms]
            for f in as_completed(futs):
                scanned += 1
                res = None
                try:
                    res = f.result()
                except Exception:
                    pass
                with _FULL_SCAN_LOCK:
                    _FULL_SCAN_STATE["scanned_count"] = scanned
                    _FULL_SCAN_STATE["progress_pct"] = int(scanned * 100 / max(1, total_el))
                    if res:
                        if res["recovery"]:
                            _FULL_SCAN_STATE["hits"].append(res["recovery"])
                            _FULL_SCAN_STATE["hits"].sort(key=lambda x: (x["recovery_days"], -x["amount_yi"]))
                        if res["pending"]:
                            _FULL_SCAN_STATE["pending_hits"].append(res["pending"])
                            _FULL_SCAN_STATE["pending_hits"].sort(key=lambda x: (x["to_trigger_pct"], -x["amount_yi"]))
        with _FULL_SCAN_LOCK:
            _FULL_SCAN_STATE["status"] = "done"
            _FULL_SCAN_STATE["finished_at"] = time.time()
            _FULL_SCAN_STATE["progress_pct"] = 100
    except Exception:
        with _FULL_SCAN_LOCK:
            _FULL_SCAN_STATE["status"] = "done"
            _FULL_SCAN_STATE["finished_at"] = time.time()


def start_full_scan_async(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    need_start = False
    with _FULL_SCAN_LOCK:
        st = _FULL_SCAN_STATE["status"]
        fresh = st == "done" and (now - _FULL_SCAN_STATE["finished_at"]) < FULL_SCAN_TTL_SEC
        if st != "running" and (force or not fresh):
            _FULL_SCAN_STATE["status"] = "running"
            _FULL_SCAN_STATE["started_at"] = now
            _FULL_SCAN_STATE["scanned_count"] = 0
            _FULL_SCAN_STATE["progress_pct"] = 0
            _FULL_SCAN_STATE["hits"] = []
            _FULL_SCAN_STATE["pending_hits"] = []
            need_start = True
    if need_start:
        threading.Thread(target=_run_full_a_scan_worker, daemon=True).start()
    with _FULL_SCAN_LOCK:
        hits_copy = list(_FULL_SCAN_STATE["hits"])
        pending_copy = list(_FULL_SCAN_STATE["pending_hits"])
        return {
            "mode": "all",
            "status": _FULL_SCAN_STATE["status"],
            "pool_label": _FULL_SCAN_STATE["pool_label"],
            "total_eligible": _FULL_SCAN_STATE["total_eligible"],
            "scanned_count": _FULL_SCAN_STATE["scanned_count"],
            "progress_pct": _FULL_SCAN_STATE["progress_pct"],
            "hit_count": len(hits_copy),
            "hits": hits_copy,
            "pending_count": len(pending_copy),
            "pending_hits": pending_copy,
        }


def _get_csindex_symbols(index_code: str) -> List[str]:
    now = time.time()
    cached = _CONSTITUENT_CACHE.get(index_code)
    if cached and (now - cached[0]) < 86400:
        return cached[1]
    try:
        df = ak.index_stock_cons_csindex(symbol=index_code)
        syms: List[str] = []
        for raw in df["成分券代码"].astype(str).tolist():
            ns = normalize_symbol(raw)
            if ns:
                syms.append(ns)
        if syms:
            _CONSTITUENT_CACHE[index_code] = (now, syms)
            return syms
    except Exception:
        pass
    return []


def _is_stock_eligible(q: Dict[str, Any], max_float_mv_yi: float = 200.0) -> bool:
    if not q or q.get("price", 0) <= 0:
        return False
    code = str(q.get("code", ""))
    name = str(q.get("name", ""))
    if code.startswith("9"):
        return False
    if "ST" in name.upper():
        return False
    if code in BROKER_CODES or "证券" in name:
        return False
    mv = float(q.get("float_mv_yi", 0.0))
    if mv <= 0 or mv >= max_float_mv_yi:
        return False
    return True


def _get_pool_symbols(mode: str) -> Tuple[List[str], str]:
    if mode == "hs300":
        syms = _get_csindex_symbols("000300") or list(STOCK_UNIVERSE)
        quotes = fetch_tx_quotes(syms)
        valid = [q for q in quotes.values() if _is_stock_eligible(q)]
        valid.sort(key=lambda x: x.get("amount_yi", 0.0), reverse=True)
        return [x["symbol"] for x in valid], "沪深300(<200亿/去券商ST)"
    if mode == "zz500":
        syms = _get_csindex_symbols("000905") or list(STOCK_UNIVERSE)
        quotes = fetch_tx_quotes(syms)
        valid = [q for q in quotes.values() if _is_stock_eligible(q)]
        valid.sort(key=lambda x: x.get("amount_yi", 0.0), reverse=True)
        return [x["symbol"] for x in valid], "中证500(<200亿/去券商ST)"
    if mode == "top300":
        all_syms: List[str] = []
        seen = set()
        for code in ("000300", "000905", "000852"):
            for s in _get_csindex_symbols(code):
                if s not in seen:
                    seen.add(s)
                    all_syms.append(s)
        if not all_syms:
            all_syms = list(STOCK_UNIVERSE)
        quotes = fetch_tx_quotes(all_syms)
        valid = [q for q in quotes.values() if _is_stock_eligible(q)]
        valid.sort(key=lambda x: x.get("amount_yi", 0.0), reverse=True)
        top_syms = [x["symbol"] for x in valid[:300]]
        return top_syms, f"全A主流{len(valid)}只合格→Top{len(top_syms)}(<200亿/去券商/ST/北交所)"
    quotes = fetch_tx_quotes(list(STOCK_UNIVERSE))
    valid = [q for q in quotes.values() if _is_stock_eligible(q)]
    return [x["symbol"] for x in valid], "人气代表股池(<200亿/去券商ST)"


def scan_abnormal_recovery(
    mode: str = "all", custom_codes: Optional[List[str]] = None, force: bool = False
) -> Dict[str, Any]:
    if mode == "all":
        return start_full_scan_async(force=force)

    if mode == "etf":
        etf_data = get_etf_radar(force=force)
        return {
            "mode": "etf",
            "pool_label": "高流动性行业ETF池",
            "scanned_count": etf_data["total_scanned"],
            "hit_count": len(etf_data["etf_recoveries"]),
            "hits": etf_data["etf_recoveries"],
        }

    if mode == "custom" and custom_codes:
        symbols = []
        for raw in custom_codes:
            ns = normalize_symbol(raw)
            if ns and ns not in symbols:
                symbols.append(ns)
        pool_label = "自定义代码池"
        cache_key = None
    else:
        cache_key = f"scan_{mode}"
        if not force:
            cached = _cache_get(cache_key)
            if cached:
                return cached
        symbols, pool_label = _get_pool_symbols(mode)

    quotes = fetch_tx_quotes(symbols)
    hits: List[Dict[str, Any]] = []

    def _worker(sym: str) -> Optional[Dict[str, Any]]:
        q = quotes.get(sym)
        if not q or q["price"] <= 0:
            return None
        df = fetch_tx_kline(sym, 100)
        if df is None:
            return None
        m = analyze_kline_metrics(df, live_quote=q)
        if m["recovery"] is None:
            return None
        return {
            "symbol": sym,
            "code": q["code"],
            "name": q["name"],
            "industry": get_stock_industry(q["code"]),
            "concepts": get_stock_concepts(q["code"]),
            "chg_pct": round(q["chg_pct"], 2),
            "amount_yi": q["amount_yi"],
            "float_mv_yi": q.get("float_mv_yi", 0.0),
            "k": _compact_kline(df, 100),
            **m["recovery"],
        }

    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = [ex.submit(_worker, s) for s in symbols]
        for f in as_completed(futs):
            res = f.result()
            if res:
                hits.append(res)

    hits.sort(key=lambda x: (x["recovery_days"], -x["amount_yi"]))
    out = {
        "mode": mode,
        "pool_label": pool_label,
        "scanned_count": len(symbols),
        "hit_count": len(hits),
        "hits": hits,
    }
    if cache_key:
        _cache_set(cache_key, out)
    return out


def build_skill_brief(market: Dict[str, Any], etf: Dict[str, Any], scan: Dict[str, Any]) -> str:
    b = market["breadth"]
    m13 = market["ma13_55"]
    lines = [
        f"请用 `bajie-jiandan` Skill 帮我复核今日（{market['trade_date']}）盘面与候选计划：",
        "",
        "### 一、大盘量能总开关",
        f"- 两市成交额：**{market['total_amount_wan_yi']} 万亿**（地量 1.15 / 警戒线 1.7 / 攻击线 2.1 / 压力线 2.5）",
        f"- 13/55 均量线：**{m13['status']}**（量/MA13={m13['vol_ratio_13']}，量/MA55={m13['vol_ratio_55']}）",
        f"- 全 A 涨跌家数：上涨 {b['up']} / 下跌 {b['down']} / 涨停 {b['limit_up']} / 跌停 {b['limit_down']}（活跃度 {b['activity']}）",
        f"- 面板状态：**{market['regime']['label']}**",
        "",
        f"### 二、行业 ETF EXPMA(7,50) 强势雷达（共 {etf['strong_count']} 只，刚金叉 {etf['golden_cross_count']} 只）",
    ]
    for item in etf["strong"][:10]:
        lines.append(
            f"- [{item['state_label']}] {item['name']}({item['code']}) | {item['sector']} | 现价 {item['price']} ({item['chg_pct']:+.2f}%) | 成交 {item['amount_yi']}亿"
        )
    lines.append("")
    lines.append(f"### 三、10日最大真阴量“异动量快速收复”扫描（命中 {scan['hit_count']} 只）")
    if not scan["hits"]:
        lines.append("- 当前扫描池暂无符合严格条件的快速收复标的。")
    else:
        for h in scan["hits"][:10]:
            lines.append(
                f"- {h['name']}({h['code']}) | 现价 {h['price']} | {h['recovery_days']}日收复 | 触发位 {h['trigger_high']} | 硬止损(异动量低点) {h['stop_low']} (距止损 -{h['stop_dist_pct']}%)"
            )
    return "\n".join(lines)


# =====================================================================
# 个人交割单盈利模型：温和堆量（MA13>MA55）+ 回调缩量（3~7.8成）+ 中低位平台（60日位<=60%）
# =====================================================================
_PULLBACK_LOCK = threading.Lock()
_PULLBACK_STATE: Dict[str, Any] = {
    "status": "idle",  # idle | running | done
    "started_at": 0.0,
    "finished_at": 0.0,
    "updated_at": "",
    "total_eligible": 0,
    "scanned_count": 0,
    "progress_pct": 0,
    "hits": [],
}


def _analyze_pullback_pattern(df: pd.DataFrame, live_quote: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if df is None or len(df) < 62:
        return None
    sub = df.tail(100).reset_index(drop=True)
    closes = sub["close"].astype(float).to_numpy()
    opens = sub["open"].astype(float).to_numpy()
    highs = sub["high"].astype(float).to_numpy()
    lows = sub["low"].astype(float).to_numpy()
    vols = sub["volume"].astype(float).to_numpy()
    n = len(closes)

    c0 = float(live_quote.get("price") or closes[-1])
    chg0 = float(live_quote.get("chg_pct") or 0.0)
    if c0 <= 0:
        return None

    # 1. 当日不能追大阳，也不能暴跌破位
    if not (-6.5 <= chg0 <= 2.8):
        return None

    # 近3日累计涨幅 <= 5%（处于回调/横盘段，非连续大涨末端）
    if n >= 5 and closes[-4] > 0:
        ret_3d = (closes[-1] / closes[-4] - 1.0) * 100.0
        if ret_3d > 5.0:
            return None

    # 2. 13/55 均量线多头（前期温和堆量）
    ma13_v = float(np.mean(vols[-13:]))
    ma55_v = float(np.mean(vols[-55:]))
    if ma55_v <= 0 or ma13_v <= ma55_v:
        return None
    vol_ma_ratio = round(ma13_v / ma55_v, 2)

    # 近10日（不含今日）有温和放量阳线，且阳量占优
    pre10_up = [vols[i] for i in range(n - 11, n - 1) if closes[i] >= opens[i]]
    pre10_dn = [vols[i] for i in range(n - 11, n - 1) if closes[i] < opens[i]]
    if not pre10_up:
        return None
    max_up_to_ma55 = float(max(pre10_up)) / ma55_v
    if not (1.45 <= max_up_to_ma55 <= 6.5):
        return None
    avg_up = float(np.mean(pre10_up))
    avg_dn = float(np.mean(pre10_dn)) if pre10_dn else avg_up * 0.8
    bull_vol_ratio = round(avg_up / avg_dn, 2) if avg_dn > 0 else 1.5
    if bull_vol_ratio < 1.05:
        return None

    # 3. 回调缩量（今日量 / 前5日最大量 在 0.25 ~ 0.78 之间）
    pre5_max_v = float(np.max(vols[-6:-1])) if n >= 6 else float(vols[-1])
    if pre5_max_v <= 0:
        return None
    shrink_ratio = round(float(vols[-1]) / pre5_max_v, 2)
    if not (0.25 <= shrink_ratio <= 0.78):
        return None

    # 4. 平台结构 & 60日中低位
    hi20, lo20 = float(np.max(highs[-20:])), float(np.min(lows[-20:]))
    hi60, lo60 = float(np.max(highs[-60:])), float(np.min(lows[-60:]))
    if lo20 <= 0 or hi60 <= lo60:
        return None
    amp20 = round((hi20 - lo20) / lo20 * 100.0, 1)
    if amp20 > 38.0:
        return None
    pos60 = int(round((c0 - lo60) / (hi60 - lo60) * 100.0))
    pos60 = max(0, min(100, pos60))
    if pos60 > 60:
        return None

    ma20 = float(np.mean(closes[-20:]))
    bias_ma20 = round((c0 / ma20 - 1.0) * 100.0, 2) if ma20 > 0 else 0.0
    if not (-8.0 <= bias_ma20 <= 8.0):
        return None

    # 平台防守低点（近20日低点）与平台压力上沿（近20日高点）
    stop_low = round(lo20, 2)
    box_high = round(hi20, 2)
    stop_dist_pct = round((c0 - stop_low) / c0 * 100.0, 2) if c0 > 0 else 99.0
    to_high_pct = round((box_high - c0) / c0 * 100.0, 2) if c0 > 0 else 0.0
    if stop_dist_pct < 0.0 or stop_dist_pct > 10.0:
        return None

    # 综合打分（对齐交割单大赚基因）
    score = 50.0
    if pos60 <= 35:
        score += 18.0
    elif pos60 <= 50:
        score += 10.0
    if 0.42 <= shrink_ratio <= 0.70:
        score += 14.0
    else:
        score += 6.0
    if bull_vol_ratio >= 1.35:
        score += 10.0
    elif bull_vol_ratio >= 1.15:
        score += 6.0
    if amp20 <= 24.0:
        score += 8.0
    if stop_dist_pct <= 6.0:
        score += 6.0
    if c0 >= ma20:
        score += 4.0

    # 标注前5日最大量日（方便在K线图上高亮“前期堆量柱”）
    pre5_rel = int(np.argmax(vols[-6:-1]))
    peak_date = str(sub["date"].iloc[n - 6 + pre5_rel])

    return {
        "price": round(c0, 2),
        "chg_pct": round(chg0, 2),
        "shrink_ratio": shrink_ratio,
        "shrink_pct": int(round(shrink_ratio * 100)),
        "vol_ma_ratio": vol_ma_ratio,
        "max_up_to_ma55": round(max_up_to_ma55, 2),
        "bull_vol_ratio": bull_vol_ratio,
        "amp20": amp20,
        "pos60": pos60,
        "bias_ma20": bias_ma20,
        "above_ma20": bool(c0 >= ma20),
        "trigger_high": box_high,
        "to_trigger_pct": to_high_pct,
        "stop_low": stop_low,
        "stop_dist_pct": stop_dist_pct,
        "ab_date": peak_date,
        "score": round(score, 1),
        "k": _compact_kline(sub, 100),
    }


def _run_pullback_scan_worker() -> None:
    try:
        all_syms = _get_all_a_symbols()
        quotes = fetch_tx_quotes(all_syms)
        valid = [
            q for q in quotes.values()
            if _is_stock_eligible(q)
            and float(q.get("amount_yi") or 0.0) >= 0.8
            and "银行" not in str(q.get("name", ""))
        ]
        valid.sort(key=lambda x: x.get("amount_yi", 0.0), reverse=True)
        eligible_syms = [x["symbol"] for x in valid]
        total_el = len(eligible_syms)
        with _PULLBACK_LOCK:
            _PULLBACK_STATE["total_eligible"] = total_el
            _PULLBACK_STATE["scanned_count"] = 0
            _PULLBACK_STATE["progress_pct"] = 0
            _PULLBACK_STATE["hits"] = []

        def _worker(sym: str) -> Optional[Dict[str, Any]]:
            q = quotes.get(sym)
            if not q or q["price"] <= 0:
                return None
            df = fetch_tx_kline(sym, 100)
            if df is None:
                return None
            hit = _analyze_pullback_pattern(df, q)
            if not hit:
                return None
            return {
                "symbol": sym,
                "code": q["code"],
                "name": q["name"],
                "industry": get_stock_industry(q["code"]),
                "concepts": get_stock_concepts(q["code"]),
                "amount_yi": q["amount_yi"],
                "float_mv_yi": q.get("float_mv_yi", 0.0),
                **hit,
            }

        scanned = 0
        hits_acc: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=16) as ex:
            futs = [ex.submit(_worker, s) for s in eligible_syms]
            for f in as_completed(futs):
                scanned += 1
                res = None
                try:
                    res = f.result()
                except Exception:
                    pass
                if res:
                    hits_acc.append(res)
                if scanned % 40 == 0 or scanned == total_el:
                    hits_sorted = sorted(hits_acc, key=lambda x: (-x["score"], x["pos60"], -x["amount_yi"]))
                    with _PULLBACK_LOCK:
                        _PULLBACK_STATE["scanned_count"] = scanned
                        _PULLBACK_STATE["progress_pct"] = int(scanned * 100 / max(1, total_el))
                        _PULLBACK_STATE["hits"] = hits_sorted[:80]

        with _PULLBACK_LOCK:
            _PULLBACK_STATE["status"] = "done"
            _PULLBACK_STATE["finished_at"] = time.time()
            _PULLBACK_STATE["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _PULLBACK_STATE["progress_pct"] = 100
    except Exception:
        with _PULLBACK_LOCK:
            _PULLBACK_STATE["status"] = "done"
            _PULLBACK_STATE["finished_at"] = time.time()


def get_pullback_scan() -> Dict[str, Any]:
    with _PULLBACK_LOCK:
        hits_copy = list(_PULLBACK_STATE["hits"])
        return {
            "status": _PULLBACK_STATE["status"],
            "updated_at": _PULLBACK_STATE["updated_at"],
            "total_eligible": _PULLBACK_STATE["total_eligible"],
            "scanned_count": _PULLBACK_STATE["scanned_count"],
            "progress_pct": _PULLBACK_STATE["progress_pct"],
            "hit_count": len(hits_copy),
            "hits": hits_copy,
        }


def start_pullback_scan_async(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    need_start = False
    with _PULLBACK_LOCK:
        st = _PULLBACK_STATE["status"]
        fresh = st == "done" and (now - _PULLBACK_STATE["finished_at"]) < FULL_SCAN_TTL_SEC
        if st != "running" and (force or not fresh):
            _PULLBACK_STATE["status"] = "running"
            _PULLBACK_STATE["started_at"] = now
            _PULLBACK_STATE["scanned_count"] = 0
            _PULLBACK_STATE["progress_pct"] = 0
            _PULLBACK_STATE["hits"] = []
            need_start = True
    if need_start:
        threading.Thread(target=_run_pullback_scan_worker, daemon=True).start()
    return get_pullback_scan()