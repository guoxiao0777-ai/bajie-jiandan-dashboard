/* ============================================================================
 * 威科夫·箱体突破前端交互模块 (v2.0)
 * 修复全部原版 Bug 并增强实战体验：
 * 1. 拖动金色触发线实时重算：触发价、距触发%、买点①价格、区间进度条与按钮状态
 * 2. localStorage 本地防丢持久化 + 可视化「定版清单」弹窗（预览/单删/复制/同步服务端）
 * 3. 右侧独立价格轴，触发/下沿文字绝不压住 K 线柱
 * 4. 点击单张卡片「🔍 放大」弹出 90 日高清 K 线大图 + 精确微调触发价/下沿
 * 5. 一级临战池 + 相对强弱 RS + 防量化质量标记 + 导出同花顺(.txt)
 * ============================================================================ */

(function () {
  const STORAGE_KEY = "wyckoff_box_overrides_v2";
  const HIDDEN_KEY = "wyckoff_box_hidden_v1";
  let wkData = null;
  let wkScanData = null;
  let wkPoolMode = "curated"; // curated (167精选池) | discovered (全A新发现箱体)
  let wkLoaded = false;
  let wkPollTimer = null;
  let wkScanPollTimer = null;
  let wkFilter = "focus"; // focus | all | buy | spring | near_lo | need_check
  let wkSort = "dist";    // dist | rs | vol | pos
  let wkSearch = "";
  let wkMainboardOnly = false;
  let wkOverrides = loadLocalOverrides();
  let wkHidden = loadLocalHidden();
  let wkPageLimit = 36;   // 分页渲染防卡顿，支持一键展开全部
  let modalStockCode = null;
  let modalZoomItem = null;
  let modalZoomGeom = null;

  function isMainboard10cm(code) {
    const c = String(code || "").trim();
    return c.startsWith("60") || c.startsWith("00");
  }

  function loadLocalOverrides() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      return raw ? JSON.parse(raw) : {};
    } catch {
      return {};
    }
  }

  function saveLocalOverrides() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(wkOverrides));
    } catch {}
  }

  function loadLocalHidden() {
    try {
      const raw = localStorage.getItem(HIDDEN_KEY);
      return raw ? JSON.parse(raw) : {};
    } catch {
      return {};
    }
  }

  function saveLocalHidden() {
    try {
      localStorage.setItem(HIDDEN_KEY, JSON.stringify(wkHidden));
    } catch {}
  }

  function getEffectiveItem(raw) {
    const ov = wkOverrides[raw.code];
    if (!ov) return raw;
    const trigger = ov.trigger ? Number(ov.trigger) : raw.trigger;
    const box_lo = ov.box_lo ? Number(ov.box_lo) : raw.box_lo;
    const close = raw.close;
    const to_trigger_pct = close > 0 && trigger > 0
      ? Number(((trigger - close) / close * 100).toFixed(2))
      : raw.to_trigger_pct;
    const to_box_lo_pct = box_lo > 0 && close > 0
      ? Number(((close - box_lo) / box_lo * 100).toFixed(2))
      : raw.to_box_lo_pct;
    const verified = ov.verified !== undefined ? ov.verified : raw.verified;
    const need_check = verified ? false : raw.need_check;
    return {
      ...raw,
      trigger,
      box_lo,
      to_trigger_pct,
      to_box_lo_pct,
      verified,
      need_check,
      _edited: Boolean(ov.edited),
      _confirmed: Boolean(ov.verified),
    };
  }

  function toast(msg) {
    if (typeof window.showToast === "function") window.showToast(msg);
  }

  function updateFinalBtnCount() {
    const cnt = Object.keys(wkOverrides).length;
    const el = document.getElementById("wkFinalCnt");
    if (el) el.textContent = cnt;
  }

  function renderTrafficLight(m, sync) {
    const box = document.getElementById("wkTrafficBox");
    if (!box || !m) return;
    const fmtIdx = (idx) => {
      if (!idx) return "";
      const cls = idx.chg >= 0 ? "up" : "down";
      const s = (idx.chg >= 0 ? "+" : "") + Number(idx.chg).toFixed(2) + "%";
      return `<span class="wk-idx-item"><b>${idx.name}</b> <span class="mono">${Number(idx.close).toFixed(2)}</span> <span class="mono ${cls}">${s}</span> <span class="wk-idx-ma">MA20:${idx.ma20}</span></span>`;
    };
    const syncTxt = sync && sync.status === "running"
      ? `⏳ K线同步中 ${sync.done}/${sync.total}`
      : `✅ 实时行情已同步 (${wkData.as_of})`;

    // 精简成一行紧凑指数条（大盘红绿灯与仓位上限已在全局顶部横幅统一展示）
    box.className = "wk-traffic";
    box.style.padding = "8px 14px";
    box.innerHTML = `
      <div class="wk-traffic-main" style="justify-content:space-between;">
        <div class="wk-traffic-indices">
          ${fmtIdx(m.gz2000)}
          ${fmtIdx(m.sh)}
        </div>
        <span class="wk-sync-tag">${syncTxt}</span>
      </div>
    `;
  }

  function getActiveRawPool() {
    if (wkPoolMode === "discovered") {
      return (wkScanData && wkScanData.hits) ? wkScanData.hits : [];
    }
    return (wkData && wkData.candidates) ? wkData.candidates : [];
  }

  function getFilteredList() {
    const rawPool = getActiveRawPool();
    if (!rawPool.length) return [];
    let list = rawPool.filter(x => !wkHidden[x.code]).map(getEffectiveItem);

    if (wkMainboardOnly) {
      list = list.filter(x => isMainboard10cm(x.code));
    }

    if (wkSearch) {
      const q = wkSearch.toLowerCase();
      list = list.filter(x =>
        x.name.toLowerCase().includes(q) ||
        x.code.includes(q) ||
        (x.industry || "").toLowerCase().includes(q) ||
        (x.concepts || []).some(c => c.toLowerCase().includes(q))
      );
    }

    if (wkFilter === "focus") {
      list = list.filter(x => x.is_focus || x._edited);
    } else if (wkFilter === "buy") {
      list = list.filter(x => x.status.includes("买点"));
    } else if (wkFilter === "spring") {
      list = list.filter(x => x.status === "观察-破位");
    } else if (wkFilter === "near_lo") {
      list = list.filter(x => x.to_box_lo_pct >= -1 && x.to_box_lo_pct <= 5.5);
    } else if (wkFilter === "need_check") {
      list = list.filter(x => x.need_check);
    }

    if (wkSort === "dist") {
      list.sort((a, b) => Math.abs(a.to_trigger_pct) - Math.abs(b.to_trigger_pct));
    } else if (wkSort === "rs") {
      list.sort((a, b) => b.rs_20d - a.rs_20d);
    } else if (wkSort === "vol") {
      list.sort((a, b) => b.v_ratio - a.v_ratio);
    } else if (wkSort === "pos") {
      list.sort((a, b) => a.pos - b.pos);
    }
    return list;
  }

  function updateFilterCounts() {
    const rawPool = getActiveRawPool();
    let all = rawPool.filter(x => !wkHidden[x.code]).map(getEffectiveItem);
    if (wkMainboardOnly) {
      all = all.filter(x => isMainboard10cm(x.code));
    }
    const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
    setTxt("wkCntAll", all.length);
    setTxt("wkCntFocus", all.filter(x => x.is_focus || x._edited).length);
    setTxt("wkCntBuy", all.filter(x => x.status.includes("买点")).length);
    setTxt("wkCntSpring", all.filter(x => x.status === "观察-破位").length);
    setTxt("wkCntNearLo", all.filter(x => x.to_box_lo_pct >= -1 && x.to_box_lo_pct <= 5.5).length);
    setTxt("wkCntNeed", all.filter(x => x.need_check).length);

    if (wkData && wkData.candidates) {
      setTxt("wkPoolCuratedCnt", wkData.candidates.length);
      const navBadge = document.getElementById("navWkFocusCnt");
      if (navBadge) navBadge.textContent = wkData.candidates.map(getEffectiveItem).filter(x => x.is_focus).length;
    }
    if (wkScanData) {
      setTxt("wkPoolDiscCnt", wkScanData.hit_count || 0);
    }
  }

  /* ---- K线 Canvas 绘制（右侧独立坐标轴，文字绝不压K线，支持拖拽触发线） ---- */
  function drawKlineCanvas(canvas, item, opts = {}) {
    const k = item.k || {};
    const cArr = k.c || [], oArr = k.o || [], hArr = k.h || [], lArr = k.l || [], vArr = k.v || [], dArr = k.d || [];
    const maxBars = opts.maxBars || 60;
    const start = Math.max(0, cArr.length - maxBars);
    const n = cArr.length - start;
    if (n < 2) return null;

    const dpr = window.devicePixelRatio || 1;
    const cssW = canvas.clientWidth || (opts.large ? 760 : 320);
    const cssH = opts.large ? 360 : 158;
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);
    canvas.style.height = cssH + "px";

    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, cssW, cssH);

    const padL = 8, padR = 54, padT = 12, padB = opts.large ? 22 : 6;
    const plotW = cssW - padL - padR;
    const volH = opts.large ? 64 : 28;
    const priceH = cssH - padT - padB - volH - 6;

    let minP = Math.min(...lArr.slice(start), item.box_lo || Infinity);
    let maxP = Math.max(...hArr.slice(start), item.trigger || -Infinity);
    const padP = (maxP - minP) * 0.08 || 0.5;
    minP = Math.max(0.01, minP - padP);
    maxP = maxP + padP;

    const yOf = (p) => padT + (maxP - p) / (maxP - minP) * priceH;
    const pOf = (y) => maxP - ((y - padT) / priceH) * (maxP - minP);

    // 淡背景网格
    ctx.strokeStyle = "rgba(139,152,176,0.10)";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 3; i++) {
      const gy = padT + (priceH / 3) * i;
      ctx.beginPath();
      ctx.moveTo(padL, gy);
      ctx.lineTo(padL + plotW, gy);
      ctx.stroke();
    }

    // 箱体阴影区
    if (item.trigger > 0 && item.box_lo > 0 && item.trigger > item.box_lo) {
      const yTop = Math.max(padT, Math.min(padT + priceH, yOf(item.trigger)));
      const yBot = Math.max(padT, Math.min(padT + priceH, yOf(item.box_lo)));
      ctx.fillStyle = "rgba(245, 185, 66, 0.06)";
      ctx.fillRect(padL, yTop, plotW, Math.max(1, yBot - yTop));
    }

    // K 线柱 + 成交量柱
    const step = plotW / n;
    const barW = Math.max(1.5, Math.min(opts.large ? 7 : 4.2, step * 0.68));
    const maxV = Math.max(...vArr.slice(start), 1);
    const volBaseY = cssH - padB;

    for (let i = 0; i < n; i++) {
      const idx = start + i;
      const o = oArr[idx], c = cArr[idx], h = hArr[idx], l = lArr[idx], v = vArr[idx];
      const up = c >= o;
      const col = up ? "#ef5350" : "#26a69a";
      const cx = padL + (i + 0.5) * step;

      // 影线
      ctx.strokeStyle = col;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx, yOf(h));
      ctx.lineTo(cx, yOf(l));
      ctx.stroke();

      // 实体
      const yO = yOf(o), yC = yOf(c);
      const bodyTop = Math.min(yO, yC);
      const bodyH = Math.max(1.2, Math.abs(yC - yO));
      ctx.fillStyle = col;
      ctx.fillRect(cx - barW / 2, bodyTop, barW, bodyH);

      // 成交量
      const vh = Math.max(1, (v / maxV) * volH);
      ctx.fillStyle = up ? "rgba(239,83,80,0.45)" : "rgba(38,166,154,0.45)";
      ctx.fillRect(cx - barW / 2, volBaseY - vh, barW, vh);
    }

    // 叠加 MA20 生命线（浅蓝线）
    ctx.save();
    ctx.strokeStyle = "rgba(144, 202, 249, 0.85)";
    ctx.lineWidth = opts.large ? 1.5 : 1.15;
    ctx.beginPath();
    let startedMa = false;
    for (let i = 0; i < n; i++) {
      const idx = start + i;
      if (idx < 19) continue;
      let sum20 = 0;
      for (let j = idx - 19; j <= idx; j++) sum20 += cArr[j];
      const ma20 = sum20 / 20;
      const cx = padL + (i + 0.5) * step;
      const cy = Math.max(padT, Math.min(padT + priceH, yOf(ma20)));
      if (!startedMa) { ctx.moveTo(cx, cy); startedMa = true; }
      else ctx.lineTo(cx, cy);
    }
    ctx.stroke();
    ctx.restore();

    // 右轴标签绘制辅助（绝不遮挡 K 线）
    const drawHLine = (price, color, label, dashed) => {
      if (!price || price <= 0) return -999;
      const y = Math.max(padT + 4, Math.min(padT + priceH - 4, yOf(price)));
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = dashed ? 1.4 : 1;
      if (dashed) ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();
      ctx.restore();

      // 右侧坐标标签框
      ctx.fillStyle = color;
      ctx.fillRect(padL + plotW + 2, y - 8, padR - 4, 15);
      ctx.fillStyle = "#0b0e14";
      ctx.font = "bold 10px Consolas, monospace";
      ctx.textBaseline = "middle";
      ctx.fillText(Number(price).toFixed(2), padL + plotW + 5, y);

      if (opts.large && label) {
        ctx.fillStyle = color;
        ctx.font = "11px Microsoft YaHei, sans-serif";
        ctx.fillText(label, padL + 4, y - 8);
      }
      return y;
    };

    const yLo = drawHLine(item.box_lo, "#26a69a", "下沿", true);
    const yTrig = drawHLine(item.trigger, "#f5b942", "触发(可拖)", true);

    // 现价右侧蓝标：与触发价/下沿防碰撞（间距 < 16px 时自动隐藏避免重叠）
    const yNow = Math.max(padT + 4, Math.min(padT + priceH - 4, yOf(item.close)));
    if (Math.abs(yNow - yTrig) >= 16 && Math.abs(yNow - yLo) >= 16) {
      ctx.fillStyle = "#4f8cff";
      ctx.font = "10px Consolas, monospace";
      ctx.textBaseline = "middle";
      ctx.fillText(Number(item.close).toFixed(2), padL + plotW + 5, yNow);
    }

    // 大图鼠标悬停十字星
    if (opts.large && typeof opts.hoverIdx === "number" && opts.hoverIdx >= 0 && opts.hoverIdx < n) {
      const hi = opts.hoverIdx;
      const hx = padL + (hi + 0.5) * step;
      const hy = Math.max(padT, Math.min(padT + priceH, yOf(cArr[start + hi])));
      ctx.save();
      ctx.strokeStyle = "rgba(230, 237, 247, 0.45)";
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, volBaseY);
      ctx.moveTo(padL, hy);
      ctx.lineTo(padL + plotW, hy);
      ctx.stroke();
      ctx.restore();
    }

    // 大图底部日期刻度
    if (opts.large && dArr.length > start) {
      ctx.fillStyle = "#8b98b0";
      ctx.font = "10px Consolas, monospace";
      const ticks = [0, Math.floor(n / 3), Math.floor((n * 2) / 3), n - 1];
      ticks.forEach(ti => {
        const tx = padL + (ti + 0.5) * step;
        ctx.fillText(dArr[start + ti] || "", Math.max(padL, tx - 16), cssH - 6);
      });
    }

    return { yOf, pOf, padL, padT, plotW, priceH, minP, maxP, start, n, step };
  }

  function syncCardMetrics(cardEl, rawItem) {
    const item = getEffectiveItem(rawItem);
    const trigEl = cardEl.querySelector("[data-f='trigger']");
    const distEl = cardEl.querySelector("[data-f='dist']");
    const loEl = cardEl.querySelector("[data-f='box_lo']");
    const buyEl = cardEl.querySelector("[data-f='buy1']");
    const barFill = cardEl.querySelector("[data-f='range-fill']");
    const btnOk = cardEl.querySelector("[data-act='confirm']");

    if (trigEl) trigEl.textContent = item.trigger.toFixed(2);
    if (loEl) loEl.textContent = `下沿 ${item.box_lo.toFixed(2)}`;
    if (distEl) {
      const sign = item.to_trigger_pct >= 0 ? "+" : "";
      distEl.textContent = `(${sign}${item.to_trigger_pct}%)`;
      distEl.className = "mono " + (item.to_trigger_pct <= 0 ? "up" : item.to_trigger_pct <= 5 ? "wk-amber" : "");
    }
    if (buyEl) buyEl.textContent = `买点① 放量收上 ${item.trigger.toFixed(2)}`;
    if (barFill && item.trigger > item.box_lo) {
      const pct = Math.max(0, Math.min(100, (item.close - item.box_lo) / (item.trigger - item.box_lo) * 100));
      barFill.style.width = pct.toFixed(1) + "%";
    }
    if (btnOk) {
      if (item._edited) {
        btnOk.className = "btn wk-btn-edited";
        btnOk.textContent = `✏️ 已调线 ${item.trigger.toFixed(2)}/${item.box_lo.toFixed(2)}（已入定版）`;
      } else if (item._confirmed) {
        btnOk.className = "btn wk-btn-confirmed";
        btnOk.textContent = `✅ 已定版无误`;
      } else {
        btnOk.className = "btn";
        btnOk.textContent = `✅ 箱体无误 · 加入定版`;
      }
    }
  }

  function bindCanvasDrag(canvas, cardEl, rawItem) {
    let draggingType = null; // "trigger" | "box_lo" | null
    let geom = drawKlineCanvas(canvas, getEffectiveItem(rawItem));

    const getY = (e) => {
      const rect = canvas.getBoundingClientRect();
      const clientY = e.touches ? e.touches[0].clientY : e.clientY;
      return clientY - rect.top;
    };

    const pickTarget = (y, cur, tol) => {
      const dTrig = cur.trigger > 0 ? Math.abs(y - geom.yOf(cur.trigger)) : Infinity;
      const dLo = cur.box_lo > 0 ? Math.abs(y - geom.yOf(cur.box_lo)) : Infinity;
      if (dTrig > tol && dLo > tol) return null;
      return dTrig <= dLo ? "trigger" : "box_lo";
    };

    const onStart = (e) => {
      if (!geom) return;
      const cur = getEffectiveItem(rawItem);
      const y = getY(e);
      const target = pickTarget(y, cur, 18);
      if (target) {
        draggingType = target;
        canvas.style.cursor = "ns-resize";
        e.preventDefault();
      }
    };

    const onMove = (e) => {
      if (!geom) return;
      const y = getY(e);
      const cur = getEffectiveItem(rawItem);
      if (!draggingType) {
        canvas.style.cursor = pickTarget(y, cur, 14) ? "ns-resize" : "default";
        return;
      }
      e.preventDefault();
      const clampedY = Math.max(geom.padT + 4, Math.min(geom.padT + geom.priceH - 4, y));
      const rawPrice = Number(Math.max(0.01, geom.pOf(clampedY)).toFixed(2));
      const prev = wkOverrides[rawItem.code] || { trigger: rawItem.trigger, box_lo: rawItem.box_lo };
      let nextTrig = prev.trigger || rawItem.trigger;
      let nextLo = prev.box_lo || rawItem.box_lo;

      if (draggingType === "trigger") {
        nextTrig = Number(Math.max(nextLo + 0.01, rawPrice).toFixed(2));
      } else if (draggingType === "box_lo") {
        nextLo = Number(Math.max(0.01, Math.min(nextTrig - 0.01, rawPrice)).toFixed(2));
      }

      wkOverrides[rawItem.code] = {
        ...prev,
        name: rawItem.name,
        code: rawItem.code,
        ts_code: rawItem.ts_code,
        trigger: nextTrig,
        box_lo: nextLo,
        verified: true,
        edited: true,
      };
      saveLocalOverrides();
      updateFinalBtnCount();
      // 实时重绘 K 线 + 同步重算卡片所有指标！
      geom = drawKlineCanvas(canvas, getEffectiveItem(rawItem));
      syncCardMetrics(cardEl, rawItem);
    };

    const onEnd = () => {
      if (draggingType) {
        const doneType = draggingType;
        draggingType = null;
        canvas.style.cursor = "default";
        updateFilterCounts();
        const cur = getEffectiveItem(rawItem);
        if (doneType === "trigger") {
          toast(`${rawItem.name} 上沿触发价已更新为 ${cur.trigger.toFixed(2)}（已自动防丢保存）`);
        } else {
          toast(`${rawItem.name} 箱体下沿已更新为 ${cur.box_lo.toFixed(2)}（已自动防丢保存）`);
        }
      }
    };

    canvas.addEventListener("mousedown", onStart);
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onEnd);
    canvas.addEventListener("touchstart", onStart, { passive: false });
    canvas.addEventListener("touchmove", onMove, { passive: false });
    canvas.addEventListener("touchend", onEnd);
  }

  function renderCards() {
    const grid = document.getElementById("wkGrid");
    const moreWrap = document.getElementById("wkMoreWrap");
    if (!grid) return;

    const list = getFilteredList();
    updateFilterCounts();
    updateFinalBtnCount();

    if (!list.length) {
      grid.innerHTML = `<div class="empty" style="grid-column:1/-1;">当前筛选条件下暂无候选标的。</div>`;
      if (moreWrap) moreWrap.style.display = "none";
      return;
    }

    const visible = list.slice(0, wkPageLimit);
    grid.innerHTML = visible.map(item => {
      const chgCls = item.chg >= 0 ? "up" : "down";
      const chgStr = (item.chg >= 0 ? "+" : "") + item.chg.toFixed(2) + "%";
      const rsCls = item.rs_20d >= 0 ? "wk-rs-up" : "wk-rs-dn";
      const rsStr = `RS ${(item.rs_20d >= 0 ? "+" : "")}${item.rs_20d}%`;

      let stCls = "tag-weak";
      if (item.status.includes("买点①")) stCls = "tag-golden";
      else if (item.status.includes("买点②")) stCls = "tag-bull";
      else if (item.status === "观察-破位") stCls = "tag-warn";

      const distSign = item.to_trigger_pct >= 0 ? "+" : "";
      const distCls = item.to_trigger_pct <= 0 ? "up" : item.to_trigger_pct <= 5 ? "wk-amber" : "";
      const barPct = item.trigger > item.box_lo
        ? Math.max(0, Math.min(100, (item.close - item.box_lo) / (item.trigger - item.box_lo) * 100)).toFixed(1)
        : 50;

      const btnCls = item._edited ? "btn wk-btn-edited" : item._confirmed ? "btn wk-btn-confirmed" : "btn";
      const btnTxt = item._edited
        ? `✏️ 已调线 ${item.trigger.toFixed(2)}/${item.box_lo.toFixed(2)}（已入定版）`
        : item._confirmed
        ? `✅ 已定版无误`
        : `✅ 箱体无误 · 加入定版`;

      const mvTxt = item.float_mv_yi > 0 ? `<span class="wk-mv">${Math.round(item.float_mv_yi)}亿</span>` : "";
      const indTxt = item.industry ? `<span class="tag tag-weak" style="font-weight:500;">${item.industry}</span>` : "";
      const conceptTxts = (item.concepts || []).slice(0, 2).map(c => `<span class="tag tag-concept">${c}</span>`).join("");
      const newBadge = item.is_new ? `<span class="tag tag-golden">🆕 新入池</span>` : "";
      const needBadge = item.need_check ? `<span class="tag tag-warn">⚠️ 待人工核</span>` : "";
      const qualBadge = item.quality_tag ? `<span class="wk-qual">${item.quality_tag}</span>` : "";

      return `
        <div class="wk-card" data-code="${item.code}">
          <div class="wk-card-top">
            <div>
              <b class="wk-name">${item.name}</b><span class="code-badge">${item.code}</span>${mvTxt}${newBadge}
            </div>
            <div style="display:flex;gap:5px;align-items:center;flex-wrap:wrap;justify-content:flex-end;">
              <span class="wk-rs ${rsCls}" title="近20日跑赢国证2000幅度">${rsStr}</span>
              <span class="tag ${stCls}">${item.status}</span>
            </div>
          </div>

          <div class="wk-card-sub">
            <span class="wk-phase">${item.phase}</span>
            ${indTxt}
            ${conceptTxts}
            ${qualBadge}
            ${needBadge}
          </div>

          <div class="wk-metrics">
            <div><span class="k">现价</span><b class="mono">${item.close.toFixed(2)}</b> <span class="mono ${chgCls}">${chgStr}</span></div>
            <div><span class="k">触发</span><b class="mono wk-amber" data-f="trigger">${item.trigger.toFixed(2)}</b> <span class="mono ${distCls}" data-f="dist">(${distSign}${item.to_trigger_pct}%)</span></div>
            <div><span class="k">20日量比</span><b class="mono">${item.v_ratio}x</b> <span class="k">阳/阴</span><b class="mono">${item.bull_vol_ratio}</b></div>
          </div>

          <div class="wk-range-wrap">
            <span class="mono" style="color:var(--green);font-size:11px;" data-f="box_lo">下沿 ${item.box_lo.toFixed(2)}</span>
            <div class="wk-range-bar"><div class="wk-range-fill" data-f="range-fill" style="width:${barPct}%;"></div></div>
            <span class="mono" style="color:var(--amber);font-size:11px;" data-f="buy1">买点① 放量收上 ${item.trigger.toFixed(2)}</span>
          </div>

          <div class="wk-canvas-wrap">
            <canvas class="wk-canvas"></canvas>
            <button class="wk-zoom-btn" data-act="zoom" title="放大查看90日高清K线并微调上下沿">🔍 放大</button>
          </div>

          <div class="wk-card-foot">
            <button class="${btnCls}" data-act="confirm">${btnTxt}</button>
            <button class="btn" data-act="hold" title="一键记入云端持仓盯盘条">⭐ 持仓</button>
            <button class="btn" data-act="log">📝 日志</button>
            <button class="btn" data-act="hide" title="剔除误判或已脱离箱体的标的（刷新不恢复，可在定版清单撤销）" style="color:var(--muted);">🗑️ 剔除</button>
          </div>
          <div class="wk-log-box" style="display:none;">${item.remark || "暂无历史记录"}</div>
        </div>
      `;
    }).join("");

    // 绑定每张卡的 Canvas 绘图/拖拽 & 按钮事件
    const rawPool = getActiveRawPool();
    visible.forEach(item => {
      const rawItem = rawPool.find(c => c.code === item.code) || item;
      const cardEl = grid.querySelector(`.wk-card[data-code="${item.code}"]`);
      if (!cardEl) return;
      const canvas = cardEl.querySelector(".wk-canvas");
      if (canvas) bindCanvasDrag(canvas, cardEl, rawItem);

      cardEl.querySelector("[data-act='confirm']").addEventListener("click", () => {
        const cur = getEffectiveItem(rawItem);
        if (wkOverrides[rawItem.code] && !wkOverrides[rawItem.code].edited) {
          delete wkOverrides[rawItem.code];
          toast(`已从定版清单移除 ${rawItem.name}`);
        } else {
          wkOverrides[rawItem.code] = {
            name: rawItem.name,
            code: rawItem.code,
            ts_code: rawItem.ts_code,
            trigger: cur.trigger,
            box_lo: cur.box_lo,
            verified: true,
            edited: Boolean(wkOverrides[rawItem.code]?.edited),
          };
          toast(`已确认 ${rawItem.name} 加入定版清单（已防丢保存）`);
        }
        saveLocalOverrides();
        updateFinalBtnCount();
        updateFilterCounts();
        syncCardMetrics(cardEl, rawItem);
      });

      cardEl.querySelector("[data-act='log']").addEventListener("click", () => {
        const lb = cardEl.querySelector(".wk-log-box");
        lb.style.display = lb.style.display === "none" ? "block" : "none";
      });

      cardEl.querySelector("[data-act='hold']")?.addEventListener("click", () => {
        const cur = getEffectiveItem(rawItem);
        if (typeof window.prefillCloudHolding === "function") {
          window.prefillCloudHolding(cur.code, cur.close, cur.box_lo);
        }
      });

      cardEl.querySelector("[data-act='zoom']").addEventListener("click", () => {
        openZoomModal(rawItem);
      });

      cardEl.querySelector("[data-act='hide']")?.addEventListener("click", () => {
        wkHidden[rawItem.code] = {
          code: rawItem.code,
          name: rawItem.name,
          at: new Date().toISOString().slice(0, 10),
        };
        if (wkOverrides[rawItem.code]) {
          delete wkOverrides[rawItem.code];
          saveLocalOverrides();
        }
        saveLocalHidden();
        renderCards();
        toast(`已剔除 ${rawItem.name}(${rawItem.code})（可在顶部「定版清单」里随时恢复）`);
      });
    });

    if (moreWrap) {
      if (list.length > wkPageLimit) {
        moreWrap.style.display = "block";
        document.getElementById("wkMoreBtn").textContent = `展开更多（当前显示 ${visible.length} / 共 ${list.length} 只）`;
      } else {
        moreWrap.style.display = "none";
      }
    }
  }

  /* ---- K线大图 + 十字星明细 + 精确调线弹窗 ---- */
  function openZoomModal(rawItem) {
    modalStockCode = rawItem.code;
    const item = getEffectiveItem(rawItem);
    modalZoomItem = item;
    const modal = document.getElementById("wkZoomModal");
    document.getElementById("wkZoomTitle").textContent = `${item.name} (${item.code}) · ${item.status} · RS ${item.rs_20d >= 0 ? "+" : ""}${item.rs_20d}%`;
    document.getElementById("wkZoomTrig").value = item.trigger.toFixed(2);
    document.getElementById("wkZoomLo").value = item.box_lo.toFixed(2);
    document.getElementById("wkZoomRemark").textContent = item.remark || "暂无日志";
    const hud = document.getElementById("wkZoomHud");
    if (hud) hud.textContent = "💡 浅蓝线 = MA20生命线 · 移动鼠标查看任意K线十字星与量价明细";
    modal.classList.add("show");
    requestAnimationFrame(() => {
      const c = document.getElementById("wkZoomCanvas");
      modalZoomGeom = drawKlineCanvas(c, item, { large: true, maxBars: 90 });
    });
  }

  function bindZoomCrosshair() {
    const c = document.getElementById("wkZoomCanvas");
    if (!c) return;
    const handleMove = (e) => {
      if (!modalZoomItem || !modalZoomGeom) return;
      const rect = c.getBoundingClientRect();
      const clientX = e.touches ? e.touches[0].clientX : e.clientX;
      const mx = clientX - rect.left;
      const hi = Math.floor((mx - modalZoomGeom.padL) / modalZoomGeom.step);
      if (hi < 0 || hi >= modalZoomGeom.n) return;
      drawKlineCanvas(c, modalZoomItem, { large: true, maxBars: 90, hoverIdx: hi });
      const k = modalZoomItem.k || {};
      const idx = modalZoomGeom.start + hi;
      const o = k.o[idx], h = k.h[idx], l = k.l[idx], cl = k.c[idx], v = k.v[idx], dt = k.d[idx];
      const prevC = idx > 0 ? k.c[idx - 1] : o;
      const pct = prevC > 0 ? ((cl / prevC - 1) * 100).toFixed(2) : "0.00";
      let vrStr = "--";
      if (idx >= 20) {
        let s20 = 0;
        for (let j = idx - 20; j < idx; j++) s20 += k.v[j];
        if (s20 > 0) vrStr = (v / (s20 / 20)).toFixed(2) + "x";
      }
      const hud = document.getElementById("wkZoomHud");
      if (hud) {
        hud.textContent = `📅 ${dt} | 开 ${o} 高 ${h} 低 ${l} 收 ${cl} (${Number(pct) >= 0 ? "+" : ""}${pct}%) | 20日量比 ${vrStr}`;
      }
    };
    c.addEventListener("mousemove", handleMove);
    c.addEventListener("mouseleave", () => {
      if (modalZoomItem) drawKlineCanvas(c, modalZoomItem, { large: true, maxBars: 90 });
    });
  }

  function applyZoomEdits() {
    if (!modalStockCode) return;
    const rawItem = getActiveRawPool().find(c => c.code === modalStockCode);
    if (!rawItem) return;
    const newTrig = Number(document.getElementById("wkZoomTrig").value);
    const newLo = Number(document.getElementById("wkZoomLo").value);
    if (!(newTrig > 0) || !(newLo > 0)) return toast("请输入有效的上沿与下沿价格");
    wkOverrides[rawItem.code] = {
      name: rawItem.name,
      code: rawItem.code,
      ts_code: rawItem.ts_code,
      trigger: Number(newTrig.toFixed(2)),
      box_lo: Number(newLo.toFixed(2)),
      verified: true,
      edited: true,
    };
    saveLocalOverrides();
    drawKlineCanvas(document.getElementById("wkZoomCanvas"), getEffectiveItem(rawItem), { large: true, maxBars: 90 });
    renderCards();
    toast(`${rawItem.name} 上下沿已更新并保存！`);
  }

  /* ---- 定版清单预览 / 管理 / 复制 / 服务端同步弹窗 ---- */
  function openFinalModal() {
    const modal = document.getElementById("wkFinalModal");
    const listEl = document.getElementById("wkFinalList");
    const keys = Object.keys(wkOverrides);
    const hiddenKeys = Object.keys(wkHidden);
    let html = "";
    if (!keys.length) {
      html += `<div class="empty">暂未加入任何定版标的。在卡片上拖动黄/绿线或点击「箱体无误」即可加入（自动本地防丢保存）。</div>`;
    } else {
      html += keys.map(code => {
        const it = wkOverrides[code];
        return `
          <div class="wk-final-row">
            <div><b>${it.name}</b> <span class="mono" style="color:var(--muted);">${it.code}</span> · 上沿 <b class="wk-amber mono">${Number(it.trigger).toFixed(2)}</b> / 下沿 <span class="down mono">${Number(it.box_lo).toFixed(2)}</span> ${it.edited ? '<span class="tag tag-warn">已调线</span>' : '<span class="tag tag-bull">已核无误</span>'}</div>
            <button class="btn" data-del="${code}" style="padding:2px 8px;">移除</button>
          </div>
        `;
      }).join("");
    }
    if (hiddenKeys.length) {
      html += `
        <div style="margin-top:14px;padding-top:10px;border-top:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;">
          <span style="font-size:12px;color:var(--muted);">🗑️ 已手动剔除（共 ${hiddenKeys.length} 只，刷新不会再出现）</span>
          <button class="btn" id="wkRestoreAllHidden" style="padding:2px 8px;font-size:11px;">全部恢复</button>
        </div>
      ` + hiddenKeys.map(code => {
        const h = wkHidden[code];
        return `
          <div class="wk-final-row" style="opacity:0.85;">
            <div><b>${h.name || code}</b> <span class="mono" style="color:var(--muted);">${code}</span> <span style="font-size:11px;color:var(--muted);">(${h.at || ""})</span></div>
            <button class="btn" data-restore="${code}" style="padding:2px 8px;">恢复</button>
          </div>
        `;
      }).join("");
    }
    listEl.innerHTML = html;
    listEl.querySelectorAll("[data-del]").forEach(btn => {
      btn.addEventListener("click", () => {
        delete wkOverrides[btn.dataset.del];
        saveLocalOverrides();
        openFinalModal();
        renderCards();
      });
    });
    listEl.querySelectorAll("[data-restore]").forEach(btn => {
      btn.addEventListener("click", () => {
        const c = btn.dataset.restore;
        const nm = wkHidden[c]?.name || c;
        delete wkHidden[c];
        saveLocalHidden();
        openFinalModal();
        renderCards();
        toast(`已恢复 ${nm}(${c})`);
      });
    });
    listEl.querySelector("#wkRestoreAllHidden")?.addEventListener("click", () => {
      wkHidden = {};
      saveLocalHidden();
      openFinalModal();
      renderCards();
      toast("已恢复全部手动剔除的标的");
    });
    modal.classList.add("show");
  }

  async function syncOverridesToServer() {
    if (!Object.keys(wkOverrides).length) return toast("清单为空，无需同步");
    try {
      const r = await fetch("/api/wyckoff/overrides", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ items: wkOverrides }),
      });
      const j = await r.json();
      if (j.ok) toast(`已同步 ${j.count} 条定版记录到服务端！`);
    } catch {
      toast("服务端同步失败，但本地已安全保存");
    }
  }

  async function loadWyckoff(force = false) {
    const grid = document.getElementById("wkGrid");
    if (!wkLoaded && grid) {
      grid.innerHTML = `<div class="empty" style="grid-column:1/-1;">正在加载 167 只威科夫候选股实时行情与 K 线...</div>`;
    }
    try {
      const res = await fetch(`/api/wyckoff?force=${force}`);
      wkData = await res.json();
      wkLoaded = true;
      renderTrafficLight(wkData.market, wkData.kline_sync);
      if (typeof window.onWyckoffMarketUpdate === "function") {
        window.onWyckoffMarketUpdate(wkData.market);
      }
      // 更新今日自动淘汰记录
      const elimList = wkData.eliminated || [];
      const elimBtn = document.getElementById("wkBtnElim");
      const elimCnt = document.getElementById("wkElimCnt");
      const elimBox = document.getElementById("wkElimBox");
      if (elimBtn && elimCnt && elimBox) {
        elimCnt.textContent = elimList.length;
        elimBtn.style.display = elimList.length > 0 ? "inline-block" : "none";
        elimBox.innerHTML = elimList.length
          ? `<b>今日自动淘汰（共 ${elimList.length} 只）：</b><br>` + elimList.map(e => `• ${e.name}(${e.code}) 现价 ${e.close} — ${e.reason}`).join("<br>")
          : "";
      }
      renderCards();

      if (wkData.kline_sync && wkData.kline_sync.status === "running") {
        if (!wkPollTimer) {
          wkPollTimer = setTimeout(() => {
            wkPollTimer = null;
            loadWyckoff(false);
          }, 3000);
        }
      } else if (wkPollTimer) {
        clearTimeout(wkPollTimer);
        wkPollTimer = null;
      }
    } catch {
      if (grid) grid.innerHTML = `<div class="empty" style="grid-column:1/-1;">威科夫数据加载失败，请点击右上角刷新重试。</div>`;
    }
  }

  function initWyckoffUI() {
    // 筛选按钮
    document.querySelectorAll("[data-wk-filter]").forEach(btn => {
      btn.addEventListener("click", () => {
        wkFilter = btn.dataset.wkFilter;
        wkPageLimit = 36;
        document.querySelectorAll("[data-wk-filter]").forEach(b => b.classList.toggle("active", b === btn));
        renderCards();
      });
    });

    // 排序按钮
    document.querySelectorAll("[data-wk-sort]").forEach(btn => {
      btn.addEventListener("click", () => {
        wkSort = btn.dataset.wkSort;
        document.querySelectorAll("[data-wk-sort]").forEach(b => b.classList.toggle("active", b === btn));
        renderCards();
      });
    });

    // 搜索框
    const searchEl = document.getElementById("wkSearch");
    if (searchEl) {
      searchEl.addEventListener("input", () => {
        wkSearch = searchEl.value.trim();
        wkPageLimit = 36;
        renderCards();
      });
    }

    // 展开更多
    const moreBtn = document.getElementById("wkMoreBtn");
    if (moreBtn) {
      moreBtn.addEventListener("click", () => {
        wkPageLimit += 60;
        renderCards();
      });
    }

    // 规则折叠
    const ruleBtn = document.getElementById("wkToggleRules");
    if (ruleBtn) {
      ruleBtn.addEventListener("click", () => {
        const body = document.getElementById("wkRulesBody");
        const show = body.style.display === "none";
        body.style.display = show ? "grid" : "none";
        ruleBtn.textContent = show ? "收起铁律 ▲" : "展开查看威科夫箱体铁律 v2.0 ▼";
      });
    }

    // 定版清单弹窗
    document.getElementById("wkBtnFinal")?.addEventListener("click", openFinalModal);
    document.getElementById("wkFinalClose")?.addEventListener("click", () => document.getElementById("wkFinalModal").classList.remove("show"));
    document.getElementById("wkFinalCopy")?.addEventListener("click", async () => {
      const keys = Object.keys(wkOverrides);
      if (!keys.length) return toast("定版清单为空");
      const lines = keys.map(c => {
        const it = wkOverrides[c];
        return `${it.name}(${it.ts_code || it.code}) | 上沿 ${Number(it.trigger).toFixed(2)} | 下沿 ${Number(it.box_lo).toFixed(2)} | ${it.edited ? "已调线" : "箱体无误"}`;
      });
      try {
        await navigator.clipboard.writeText(lines.join("\n"));
        toast(`已复制 ${keys.length} 条定版清单！`);
      } catch {
        toast("复制失败，请检查剪贴板权限");
      }
    });
    document.getElementById("wkFinalSync")?.addEventListener("click", syncOverridesToServer);
    document.getElementById("wkFinalClear")?.addEventListener("click", () => {
      if (!Object.keys(wkOverrides).length) return;
      wkOverrides = {};
      saveLocalOverrides();
      openFinalModal();
      renderCards();
      toast("已清空本地定版清单");
    });

    // 导出同花顺自选股(.txt)
    document.getElementById("wkBtnExportTHS")?.addEventListener("click", () => {
      const list = getFilteredList();
      if (!list.length) return toast("当前筛选列表为空");
      const codes = list.map(x => x.code);
      const blob = new Blob([codes.join("\r\n") + "\r\n"], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      const dt = (wkData && wkData.as_of) ? wkData.as_of : new Date().toISOString().slice(0, 10);
      a.href = url;
      a.download = `威科夫箱体_${wkFilter}_${dt}.txt`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      toast(`已导出 ${codes.length} 只代码，同花顺可直接导入！`);
    });

    document.getElementById("wkBtnElim")?.addEventListener("click", () => {
      const box = document.getElementById("wkElimBox");
      if (box) box.style.display = box.style.display === "none" ? "block" : "none";
    });

    // 只看主板 10cm 开关
    document.getElementById("wkBtnMainboard")?.addEventListener("click", () => {
      wkMainboardOnly = !wkMainboardOnly;
      wkPageLimit = 36;
      document.getElementById("wkBtnMainboard").classList.toggle("mb-active", wkMainboardOnly);
      renderCards();
      toast(wkMainboardOnly ? "已开启：只看主板 10cm（已屏蔽 20cm）" : "已恢复显示全部板块");
    });

    bindZoomCrosshair();

    // 大图弹窗控制
    document.getElementById("wkZoomClose")?.addEventListener("click", () => document.getElementById("wkZoomModal").classList.remove("show"));
    document.getElementById("wkZoomSave")?.addEventListener("click", applyZoomEdits);

    // 精选池 vs 全A新发现箱体 切换
    document.getElementById("wkPoolCurated")?.addEventListener("click", () => {
      wkPoolMode = "curated";
      wkFilter = "focus";
      wkPageLimit = 36;
      document.getElementById("wkPoolCurated").classList.add("active");
      document.getElementById("wkPoolDiscovered").classList.remove("active");
      document.querySelectorAll("[data-wk-filter]").forEach(b => b.classList.toggle("active", b.dataset.wkFilter === "focus"));
      renderCards();
    });

    document.getElementById("wkPoolDiscovered")?.addEventListener("click", () => {
      wkPoolMode = "discovered";
      wkFilter = "all";
      wkPageLimit = 36;
      document.getElementById("wkPoolDiscovered").classList.add("active");
      document.getElementById("wkPoolCurated").classList.remove("active");
      document.querySelectorAll("[data-wk-filter]").forEach(b => b.classList.toggle("active", b.dataset.wkFilter === "all"));
      if (!wkScanData || wkScanData.status === "idle") {
        pollFullWyckoffScan(true, false);
      } else {
        renderCards();
      }
    });

    document.getElementById("wkBtnRescanAll")?.addEventListener("click", () => {
      wkPoolMode = "discovered";
      wkFilter = "all";
      wkPageLimit = 36;
      document.getElementById("wkPoolDiscovered").classList.add("active");
      document.getElementById("wkPoolCurated").classList.remove("active");
      document.querySelectorAll("[data-wk-filter]").forEach(b => b.classList.toggle("active", b.dataset.wkFilter === "all"));
      toast("已启动全A威科夫箱体扫描（剔除ST/北交所/银行/券商/≥200亿）...");
      pollFullWyckoffScan(true, true);
    });
  }

  async function pollFullWyckoffScan(start = false, force = false) {
    const txtEl = document.getElementById("wkScanProgressTxt");
    const btnEl = document.getElementById("wkBtnRescanAll");
    if (btnEl) btnEl.disabled = true;
    try {
      const r = await fetch(`/api/wyckoff/scan?start=${start}&force=${force}`);
      wkScanData = await r.json();
      updateFilterCounts();
      if (wkPoolMode === "discovered") renderCards();

      if (wkScanData.status === "running") {
        if (txtEl) {
          txtEl.textContent = `⏳ 全A扫描中 ${wkScanData.scanned_count}/${wkScanData.total_eligible || "?"} (${wkScanData.progress_pct || 0}%) · 已发现 ${wkScanData.hit_count} 只新箱体`;
        }
        if (!wkScanPollTimer) {
          wkScanPollTimer = setTimeout(() => {
            wkScanPollTimer = null;
            pollFullWyckoffScan(false, false);
          }, 3000);
        }
      } else {
        if (btnEl) btnEl.disabled = false;
        if (wkScanPollTimer) { clearTimeout(wkScanPollTimer); wkScanPollTimer = null; }
        if (txtEl) {
          txtEl.textContent = wkScanData.updated_at
            ? `✅ 全A重扫完成（${wkScanData.updated_at.slice(5, 16)} · 发现 ${wkScanData.hit_count} 只）· 每交易日 15:15/17:05 自动更新`
            : `每日交易日 15:15 / 17:05 自动收盘更新`;
        }
      }
    } catch {
      if (btnEl) btnEl.disabled = false;
    }
  }

  window.WyckoffApp = {
    init: initWyckoffUI,
    load: loadWyckoff,
    isLoaded: () => wkLoaded,
  };
})();
