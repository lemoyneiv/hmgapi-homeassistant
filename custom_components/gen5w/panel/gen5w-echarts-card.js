/**
 * Custom Home Assistant Lovelace Card (<gen5w-echarts-card>) for the EV Lab tab.
 * Powered by self-hosted Apache ECharts 6.1.0 (/gen5w_static/vendor/echarts.min.js).
 *
 * View groups:
 *  1. 24/7 12V Terminal Voltage Timeline (BVM02) with shaded Drive/Charge bands & Top-Up markers
 *  2. 12V Battery Longitudinal Trends (Charge Acceptance, Long-Drive Ceiling, Parked Drain EWMA)
 *  3. Efficiency Matrix (Temp x Speed Heatmap + Multi-Factor Bubble Scatter)
 *  4. ComEd Pricing & Charging Efficiency Lab (7x24 Heatmaps, 24h Profile, Wall-to-Pack vs Temp)
 *  5. Synced 1 Hz Trip Telemetry Oscilloscope (Speed, Power/Regen, HVAC kW, HV SoC, 12V, Pack Temp)
 */

let _echartsLoadPromise = null;
function _ensureECharts() {
  if (window.echarts) return Promise.resolve(window.echarts);
  if (_echartsLoadPromise) return _echartsLoadPromise;
  _echartsLoadPromise = new Promise((resolve, reject) => {
    const existing = document.querySelector('script[data-gen5w-echarts="1"]');
    if (existing) {
      existing.addEventListener("load", () => resolve(window.echarts));
      existing.addEventListener("error", () => reject(new Error("Failed loading vendored ECharts")));
      return;
    }
    const sc = document.createElement("script");
    sc.src = "/gen5w_static/vendor/echarts.min.js?v=6.1.0";
    sc.async = true;
    sc.dataset.gen5wEcharts = "1";
    sc.onload = () => {
      if (window.echarts) resolve(window.echarts);
      else reject(new Error("ECharts loaded but window.echarts missing"));
    };
    sc.onerror = () => reject(new Error("Failed loading /gen5w_static/vendor/echarts.min.js"));
    document.head.appendChild(sc);
  });
  return _echartsLoadPromise;
}

class Gen5wEchartsCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._initialized = false;
    this._vehicles = [];
    this._selectedVid = this._readSaved("gen5w_lab_vid", "");
    this._range = this._readSaved("gen5w_lab_range", "30d");
    this._bvmRange = this._readSaved("gen5w_lab_bvm_range", "7d");
    this._unitOverride = this._readSaved("gen5w_unit_override", "auto");
    this._comedView = this._readSaved("gen5w_lab_comed_view", "profile");
    this._showBands = true;
    this._showTopups = true;
    this._showBvmTemp = true;
    this._data = null;
    this._selectedTripId = "";
    this._tripData = null;
    this._tripLoading = false;
    this._loading = false;
    this._error = "";
    this._charts = {};
    this._chartOptions = {};
    this._modalChart = null;
    this._resizeObs = null;
    this._resizeRaf = 0;
  }

  setConfig(config) {
    this._config = config || {};
    if (config && config.vehicle_id) this._selectedVid = String(config.vehicle_id);
    if (config && config.default_range) this._range = String(config.default_range);
  }

  getCardSize() {
    return 14;
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._initialized && hass) {
      this._initialized = true;
      this._renderShell();
      this._loadAll();
    }
  }

  connectedCallback() {
    this._attachResizeObserver();
    if (this._initialized && this._data) {
      requestAnimationFrame(() => {
        if (this.isConnected && this._data) {
          this._mountAllCharts();
        }
      });
    }
  }

  disconnectedCallback() {
    this._disposeCharts();
    if (this._modalChart) {
      try { this._modalChart.dispose(); } catch (_) {}
      this._modalChart = null;
    }
    if (this._resizeObs) {
      this._resizeObs.disconnect();
      this._resizeObs = null;
    }
  }

  _attachResizeObserver() {
    if (this._resizeObs || typeof ResizeObserver === "undefined") return;
    this._resizeObs = new ResizeObserver(() => {
      if (this._resizeRaf) cancelAnimationFrame(this._resizeRaf);
      this._resizeRaf = requestAnimationFrame(() => {
        if (!this.isConnected) return;
        if (this._data && Object.keys(this._charts).length === 0 && this.offsetWidth > 0) {
          this._mountAllCharts();
          return;
        }
        for (const ch of Object.values(this._charts)) {
          try { ch.resize(); } catch (_) {}
        }
        if (this._modalChart) {
          try { this._modalChart.resize(); } catch (_) {}
        }
      });
    });
    this._resizeObs.observe(this);
  }

  _mountAllCharts() {
    if (!this._data || !window.echarts) return;
    this._mountBvmChart();
    this._mountB12LongitudinalCharts();
    this._mountEfficiencyCharts();
    this._mountComedChargingCharts();
    this._updateScopeHeaderOnly();
    this._mountScopeCharts();
  }

  _readSaved(key, fallback) {
    try { return window.localStorage.getItem(key) || fallback; } catch (_) { return fallback; }
  }

  _writeSaved(key, val) {
    try { window.localStorage.setItem(key, val); } catch (_) {}
  }

  _useImperial() {
    if (this._unitOverride === "us") return true;
    if (this._unitOverride === "metric") return false;
    const us = (this._hass && this._hass.config && this._hass.config.unit_system) || {};
    return us.length === "mi";
  }

  _useFahrenheit() {
    if (this._unitOverride === "us") return true;
    if (this._unitOverride === "metric") return false;
    const us = (this._hass && this._hass.config && this._hass.config.unit_system) || {};
    return us.temperature === "°F" || us.temperature === "F";
  }

  _tempVal(c) {
    return this._useFahrenheit() ? (Number(c) * 9) / 5 + 32 : Number(c);
  }

  _fmtTemp(c, d = 0) {
    if (c == null || Number.isNaN(Number(c))) return "—";
    return `${this._tempVal(c).toFixed(d)}${this._useFahrenheit() ? "°F" : "°C"}`;
  }

  _fmtDist(km, d = 1) {
    if (km == null || Number.isNaN(Number(km))) return "—";
    return this._useImperial() ? `${(Number(km) * 0.621371192).toFixed(d)} mi` : `${Number(km).toFixed(d)} km`;
  }

  _fmtEff(miPerKwh) {
    if (miPerKwh == null || Number.isNaN(Number(miPerKwh))) return "—";
    return this._useImperial()
      ? `${Number(miPerKwh).toFixed(2)} mi/kWh`
      : `${(Number(miPerKwh) / 0.621371192).toFixed(2)} km/kWh`;
  }

  _fmtDateTime(ms) {
    if (!ms) return "—";
    return new Date(ms).toLocaleString(undefined, { month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit" });
  }

  _fmtDur(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return h > 0 ? `${h}h ${m}m` : m > 0 ? `${m}m` : `${s}s`;
  }

  _theme() {
    const cs = getComputedStyle(this);
    const v = (name, fb) => (cs.getPropertyValue(name) || "").trim() || fb;
    return {
      text: v("--primary-text-color", "#eef2f6"),
      sub: v("--secondary-text-color", "#94a3b8"),
      primary: v("--primary-color", "#38bdf8"),
      grid: "rgba(148, 163, 184, 0.14)",
      axisLine: "rgba(148, 163, 184, 0.28)",
      tipBg: "rgba(13, 19, 31, 0.94)",
      tipBorder: "rgba(56, 189, 248, 0.45)",
    };
  }

  async _apiFetch(path) {
    if (this._hass && typeof this._hass.fetchWithAuth === "function") {
      return this._hass.fetchWithAuth(path);
    }
    return fetch(path);
  }

  async _loadAll() {
    this._loading = true;
    this._error = "";
    this._renderBody();
    try {
      await _ensureECharts();
      const vRes = await this._apiFetch("/api/gen5w/admin/vehicles");
      const vJson = await vRes.json();
      if (!vJson || !vJson.ok) throw new Error((vJson && vJson.error) || "Failed loading vehicles");
      this._vehicles = vJson.vehicles || [];
      if (!this._vehicles.length) {
        this._data = null;
        return;
      }
      if (!this._selectedVid || !this._vehicles.some((v) => v.vehicle_id === this._selectedVid)) {
        this._selectedVid = this._vehicles[0].vehicle_id;
        this._writeSaved("gen5w_lab_vid", this._selectedVid);
      }
      await this._loadDeepAnalytics(false);
    } catch (err) {
      this._error = String(err);
    } finally {
      this._loading = false;
      this._renderBody();
    }
  }

  async _loadDeepAnalytics(showSpinner = true) {
    if (!this._selectedVid) return;
    if (showSpinner) {
      this._loading = true;
      this._error = "";
      this._renderBody();
    }
    try {
      await _ensureECharts();
      const q = `range=${encodeURIComponent(this._range)}&bvm_range=${encodeURIComponent(this._bvmRange)}`;
      const res = await this._apiFetch(`/api/gen5w/admin/deep_analytics/${encodeURIComponent(this._selectedVid)}?${q}`);
      const json = await res.json();
      if (!res.ok || !json || !json.ok) {
        throw new Error((json && json.error) || `HTTP ${res.status}`);
      }
      this._data = json;
      const trips = json.scope_trips || [];
      if (trips.length && (!this._selectedTripId || !trips.some((t) => t.id === this._selectedTripId))) {
        this._selectedTripId = trips[0].id;
        this._tripData = null;
      }
    } catch (err) {
      this._error = String(err);
    } finally {
      this._loading = false;
      this._renderBody();
      if (this._selectedTripId && (!this._tripData || this._tripData.session_id !== this._selectedTripId)) {
        this._loadTripTelemetry(this._selectedTripId);
      }
    }
  }

  async _loadTripTelemetry(sessionId, scrollIntoView = false) {
    if (!this._selectedVid || !sessionId) return;
    this._selectedTripId = sessionId;
    this._tripLoading = true;
    this._updateScopeHeaderOnly();
    if (scrollIntoView) {
      const el = this.shadowRoot.getElementById("sec-scope");
      if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    try {
      const res = await this._apiFetch(
        `/api/gen5w/admin/trip_telemetry/${encodeURIComponent(this._selectedVid)}/${encodeURIComponent(sessionId)}?max_points=1400`
      );
      const json = await res.json();
      if (!res.ok || !json || !json.ok) {
        throw new Error((json && json.error) || `HTTP ${res.status}`);
      }
      this._tripData = json;
    } catch (err) {
      this._tripData = { ok: false, error: String(err) };
    } finally {
      this._tripLoading = false;
      this._updateScopeHeaderOnly();
      this._mountScopeCharts();
    }
  }

  _disposeCharts() {
    for (const k of Object.keys(this._charts)) {
      try { this._charts[k].dispose(); } catch (_) {}
      delete this._charts[k];
    }
  }

  _mountChart(key, elId, option, onClick) {
    const ec = window.echarts;
    const dom = this.shadowRoot.getElementById(elId);
    if (!ec || !dom) return null;
    if (this._charts[key]) {
      try { this._charts[key].dispose(); } catch (_) {}
    }
    const inst = ec.init(dom, null, { renderer: "canvas" });
    inst.setOption(option, true);
    if (onClick) inst.on("click", onClick);
    this._charts[key] = inst;
    this._chartOptions[key] = option;
    return inst;
  }

  _openExpandModal(key, title) {
    const ec = window.echarts;
    const dlg = this.shadowRoot.getElementById("el-modal");
    const opt = this._chartOptions[key];
    if (!ec || !dlg || !opt) return;
    dlg.innerHTML = `
      <div class="em-head">
        <div class="em-title">${this._esc(title)}</div>
        <button class="em-close" id="em-close" aria-label="Close">✕</button>
      </div>
      <div class="em-body">
        <div id="em-canvas" class="em-canvas"></div>
      </div>
    `;
    dlg.querySelector("#em-close").onclick = () => dlg.close();
    if (!dlg.open) {
      try { dlg.showModal(); } catch (_) { dlg.setAttribute("open", ""); }
    }
    if (this._modalChart) {
      try { this._modalChart.dispose(); } catch (_) {}
      this._modalChart = null;
    }
    requestAnimationFrame(() => {
      const dom = dlg.querySelector("#em-canvas");
      if (!dom) return;
      this._modalChart = ec.init(dom, null, { renderer: "canvas" });
      this._modalChart.setOption(opt, true);
    });
  }

  _renderShell() {
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          padding: 14px 16px 40px;
          min-height: calc(100vh - 56px);
          color: var(--primary-text-color, #eef2f6);
          font-family: var(--primary-font-family, system-ui, -apple-system, Segoe UI, Roboto, sans-serif);
          box-sizing: border-box;
        }
        * { box-sizing: border-box; }
        .wrap { display: flex; flex-direction: column; gap: 16px; max-width: 1720px; margin: 0 auto; }
        .card, .topbar {
          background: var(--gen5w-card-bg, var(--ha-card-background, var(--card-background-color, #1e222a)));
          border: var(--ha-card-border-width, 1px) solid var(--gen5w-card-border, var(--ha-card-border-color, rgba(148,163,184,0.16)));
          box-shadow: var(--gen5w-card-shadow, var(--ha-card-box-shadow, none));
          backdrop-filter: var(--gen5w-card-blur, var(--ha-card-backdrop-filter, none));
          border-radius: var(--gen5w-card-radius, var(--ha-card-border-radius, 16px));
          padding: 15px 18px;
          min-width: 0;
        }
        .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
        .title-h { font-size: 20px; font-weight: 750; letter-spacing: -0.02em; }
        .sub { font-size: 12px; color: var(--secondary-text-color, #94a3b8); margin-top: 2px; font-variant-numeric: tabular-nums; }
        .ctrl-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
        .seg-track {
          display: inline-flex; flex-wrap: wrap; gap: 3px; padding: 3px; border-radius: 11px;
          background: var(--gen5w-seg-bg, var(--secondary-background-color, #141821));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.16));
        }
        .pill-btn {
          background: var(--gen5w-btn-bg, var(--input-fill-color, #252b37));
          color: var(--primary-text-color, #cbd5e1);
          border: 1px solid var(--divider-color, rgba(148,163,184,0.22));
          border-radius: 9px; padding: 5px 11px; font-size: 12px; font-weight: 600; cursor: pointer;
          transition: border-color 0.14s ease, background 0.14s ease, color 0.14s ease;
        }
        .pill-btn:hover { border-color: var(--primary-color, #38bdf8); color: #fff; }
        .seg-track .pill-btn { background: transparent; border-color: transparent; color: var(--secondary-text-color, #94a3b8); padding: 4px 9px; border-radius: 7px; }
        .seg-track .pill-btn:hover { background: rgba(148,163,184,0.12); color: #fff; }
        .pill-btn.active {
          background: color-mix(in srgb, var(--primary-color, #38bdf8) 24%, transparent);
          border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 58%, transparent);
          color: #fff;
        }
        .pill-btn.primary { background: var(--primary-color, #0284c7); border-color: transparent; color: #fff; }
        .chk { display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; color: var(--secondary-text-color, #cbd5e1); cursor: pointer; user-select: none; }
        .two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
        @media (max-width: 1020px) { .two-col { grid-template-columns: 1fr; } }
        .card-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 10px; }
        .card-title { font-size: 15px; font-weight: 700; letter-spacing: -0.01em; }
        .card-sub { font-size: 11.5px; color: var(--secondary-text-color, #94a3b8); margin-top: 2px; }
        .ec-box {
          width: 100%; height: 340px; border-radius: 12px;
          background: var(--gen5w-well-bg, var(--secondary-background-color, #111621));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.12));
        }
        .ec-box.tall { height: 390px; }
        .ec-box.scope-a { height: 290px; }
        .ec-box.scope-b { height: 240px; }
        .track-bar {
          display: flex; align-items: center; justify-content: space-between; gap: 8px;
          margin: 10px 0 6px; padding: 0 2px;
        }
        .track-lbl { font-size: 11.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--secondary-text-color, #94a3b8); }
        .trip-nav { display: flex; align-items: center; gap: 6px; flex: 1 1 320px; max-width: 560px; justify-content: flex-end; }
        .trip-select {
          background: var(--secondary-background-color, #141821);
          color: var(--primary-text-color, #f1f5f9);
          border: 1px solid var(--divider-color, rgba(148,163,184,0.28));
          border-radius: 10px; padding: 6px 10px; font-size: 12.5px; flex: 1 1 auto; min-width: 220px;
          font-variant-numeric: tabular-nums;
        }
        .scope-kpis { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
        .s-pill {
          background: var(--secondary-background-color, #131823);
          border: 1px solid var(--divider-color, rgba(148,163,184,0.16));
          border-radius: 9px; padding: 5px 10px; font-size: 12px; font-variant-numeric: tabular-nums;
        }
        .s-pill b { color: var(--primary-text-color, #f8fafc); margin-left: 4px; }
        .s-pill span { color: var(--secondary-text-color, #8ba0bc); font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }
        .badge {
          display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 10.5px; font-weight: 700;
          background: rgba(56,189,248,0.16); color: #7dd3fc; border: 1px solid rgba(56,189,248,0.32); margin-left: 6px;
        }
        .err { background: rgba(239,68,68,0.15); border: 1px solid rgba(248,113,113,0.45); color: #fecaca; padding: 12px 15px; border-radius: 12px; font-size: 13px; }
        .empty { padding: 28px 16px; text-align: center; color: var(--secondary-text-color, #8ba0bc); font-size: 13px; }
        dialog.el-modal {
          width: min(1360px, 95vw); max-width: 95vw; max-height: 92vh; margin: auto; padding: 0;
          border: 1px solid rgba(148,163,184,0.28); border-radius: 18px;
          background: var(--card-background-color, #131924); color: var(--primary-text-color, #f1f5f9);
          box-shadow: 0 24px 70px rgba(0,0,0,0.7); overflow: hidden;
        }
        dialog.el-modal[open] { display: flex; flex-direction: column; }
        dialog.el-modal::backdrop { background: rgba(5,9,16,0.74); backdrop-filter: blur(5px); }
        .em-head { display: flex; align-items: center; justify-content: space-between; padding: 13px 18px; border-bottom: 1px solid rgba(148,163,184,0.16); background: var(--secondary-background-color, #0f1520); }
        .em-title { font-size: 16px; font-weight: 750; }
        .em-close { background: transparent; color: #94a3b8; border: 1px solid rgba(148,163,184,0.28); border-radius: 9px; width: 32px; height: 32px; font-size: 17px; cursor: pointer; }
        .em-close:hover { color: #fff; border-color: #38bdf8; }
        .em-body { padding: 14px 18px 18px; }
        .em-canvas { width: 100%; height: clamp(380px, 68vh, 660px); border-radius: 12px; background: var(--secondary-background-color, #0e131e); }
      </style>
      <div id="root" class="wrap"><div class="card">Loading EV Lab (Apache ECharts)...</div></div>
      <dialog id="el-modal" class="el-modal" aria-label="Expanded Chart"></dialog>
    `;

    const dlg = this.shadowRoot.getElementById("el-modal");
    if (dlg) {
      dlg.addEventListener("click", (ev) => { if (ev.target === dlg) dlg.close(); });
      dlg.addEventListener("close", () => {
        if (this._modalChart) {
          try { this._modalChart.dispose(); } catch (_) {}
          this._modalChart = null;
        }
      });
    }

    this._attachResizeObserver();
  }

  _renderBody() {
    const root = this.shadowRoot.getElementById("root");
    if (!root) return;
    this._disposeCharts();

    if (this._error) {
      root.innerHTML = `<div class="err">EV Lab error: ${this._esc(this._error)}</div>`;
      return;
    }
    if (!this._data) {
      root.innerHTML = `<div class="card">${this._loading ? "Loading EV Lab (Apache ECharts)..." : "No Gen5W telemetry available yet."}</div>`;
      return;
    }

    const d = this._data;
    const isImp = this._useImperial();
    const isF = this._useFahrenheit();
    const bvm = d.bvm02_timeline || {};
    const b12 = d.b12_longitudinal || {};
    const trips = d.scope_trips || [];

    const vehPills =
      this._vehicles.length > 1
        ? `<div class="seg-track">${this._vehicles
            .map(
              (v) =>
                `<button class="pill-btn ${v.vehicle_id === this._selectedVid ? "active" : ""}" data-vid="${this._esc(v.vehicle_id)}">${this._esc(v.vehicle_name)}</button>`
            )
            .join("")}</div>`
        : "";

    const rangePills = ["7d", "14d", "30d", "90d", "all"]
      .map((rk) => `<button class="pill-btn ${this._range === rk ? "active" : ""}" data-range="${rk}">${rk.toUpperCase()}</button>`)
      .join("");

    const bvmRangePills = ["6h", "24h", "3d", "7d", "14d", "30d", "all"]
      .map((rk) => `<button class="pill-btn ${this._bvmRange === rk ? "active" : ""}" data-bvmrange="${rk}">${rk.toUpperCase()}</button>`)
      .join("");

    const unitLabel =
      this._unitOverride === "auto" ? `Units: HA (${isImp ? "mi" : "km"})` : `Units: ${isImp ? "US" : "Metric"}`;

    const wallList = ((d.comed_charging_lab && d.comed_charging_lab.wall_vs_temp) || []);
    const avgWallEff = wallList.length
      ? (wallList.reduce((acc, w) => acc + (Number(w.eff_pct) || 0), 0) / wallList.length).toFixed(1)
      : null;
    const matMode = (d.efficiency_matrix && d.efficiency_matrix.mode) === "1hz_speed_bands";

    const tripOpts = trips
      .map((t) => {
        const lbl = `${this._fmtDateTime(t.started_ms)} • ${this._fmtDist(t.distance_km, 1)} • ${this._fmtEff(t.mi_per_kwh)} • Out ${this._fmtTemp(t.avg_outside_temp_c, 0)}${t.segment_count > 1 ? ` (${t.segment_count}×)` : ""}`;
        return `<option value="${this._esc(t.id)}" ${t.id === this._selectedTripId ? "selected" : ""}>${this._esc(lbl)}</option>`;
      })
      .join("");

    root.innerHTML = `
      <div class="topbar">
        <div>
          <div class="title-h">${this._esc(d.vehicle_name)} — EV Lab <span class="badge">Apache ECharts</span></div>
          <div class="sub">
            Interactive Canvas analytics • Drag-zoom, scrub sliders, synced 1 Hz telemetry${this._loading ? " • Refreshing..." : ""}
          </div>
        </div>
        <div class="ctrl-row">
          ${vehPills}
          <div class="seg-track">${rangePills}</div>
          <button class="pill-btn" id="el-units">${this._esc(unitLabel)}</button>
          <button class="pill-btn" id="el-refresh">Refresh</button>
        </div>
      </div>

      <!-- 1. 24/7 12V Terminal Voltage Timeline with Event Bands -->
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">1. 24/7 12V Terminal Voltage Timeline (${this._esc(bvm.protocol_label || "BLE Monitor")} + Drive/Charge Bands)</div>
            <div class="card-sub">
              ${bvm.available
                ? `${(bvm.window_samples || 0).toLocaleString()} raw samples (${bvm.returned_points || 0} plotted) • ${(bvm.event_bands || []).length} drive/charge bands • ${(bvm.stats && bvm.stats.topup_count) || 0} parked ICCU top-ups`
                : "No BLE battery monitor paired on this vehicle (showing IBS longitudinal analytics below)."}
            </div>
          </div>
          ${bvm.available ? `
          <div class="ctrl-row">
            <div class="seg-track">${bvmRangePills}</div>
            <label class="chk"><input type="checkbox" id="el-chk-bands" ${this._showBands ? "checked" : ""} /> Bands</label>
            <label class="chk"><input type="checkbox" id="el-chk-topups" ${this._showTopups ? "checked" : ""} /> Top-Ups</label>
            <label class="chk"><input type="checkbox" id="el-chk-bvmtemp" ${this._showBvmTemp ? "checked" : ""} /> Temp (${isF ? "°F" : "°C"})</label>
            <button class="pill-btn" data-expand="bvm" data-etitle="24/7 12V Terminal Voltage Timeline">⤢ Expand</button>
          </div>` : ""}
        </div>
        ${bvm.available ? `<div id="ec-bvm" class="ec-box tall"></div>` : `<div class="empty">Pair a BLE battery monitor on ${this._esc(d.vehicle_name)} to unlock 24/7 voltage timelines.</div>`}
      </div>

      <!-- 2. Daily 12V Health Summary & Overnight Parked Drain -->
      <div class="two-col">
        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">2a. Daily 12V Battery Range &amp; Resting Voltage</div>
              <div class="card-sub">Verdict: <b>${this._esc(b12.verdict || "—")}</b> • Daily lowest/highest 12V SoC%${bvm.available ? " &amp; cold-soak resting voltage (V)" : ""}</div>
            </div>
            <button class="pill-btn" data-expand="b12_acc" data-etitle="Daily 12V Battery Range &amp; Resting Voltage">⤢ Expand</button>
          </div>
          <div id="ec-b12-acc" class="ec-box"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">2b. Overnight &amp; Long-Park 12V Drain (Parks ≥ 4h)</div>
              <div class="card-sub">Net 12V loss rate (%/day) across parked stretches ≥ 4h • Green diamonds = ICCU topped up while parked</div>
            </div>
            <button class="pill-btn" data-expand="b12_drain" data-etitle="Overnight &amp; Long-Park 12V Drain (≥ 4h)">⤢ Expand</button>
          </div>
          <div id="ec-b12-drain" class="ec-box"></div>
        </div>
      </div>

      <!-- 3. Efficiency Matrix (Temp x Speed Heatmap + Bubble Scatter) -->
      <div class="two-col">
        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">3a. Real-World Efficiency Matrix (Outside Temp × Speed)</div>
              <div class="card-sub">${matMode ? "Steady-cruise 1 Hz (|accel| ≤ 1.5 mph/s, ≥ 1 mi/cell)" : "Trip average"} ${isImp ? "mi/kWh" : "km/kWh"} by temperature &amp; speed</div>
            </div>
            <button class="pill-btn" data-expand="eff_heat" data-etitle="Efficiency Matrix (Temp × Speed)">⤢ Expand</button>
          </div>
          <div id="ec-eff-heat" class="ec-box"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">3b. Efficiency vs. Temp &amp; Peak Speed (Bubble Scatter)</div>
              <div class="card-sub">Size = distance • Color = max speed • Click any bubble to load its 1 Hz waveform below</div>
            </div>
            <button class="pill-btn" data-expand="eff_bub" data-etitle="Efficiency vs. Outside Temp &amp; Peak Speed">⤢ Expand</button>
          </div>
          <div id="ec-eff-bub" class="ec-box"></div>
        </div>
      </div>

      <!-- 4. ComEd Pricing & Charging Efficiency Lab -->
      <div class="two-col">
        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">4a. ComEd Hourly Pricing vs. EV Charging Schedule</div>
              <div class="card-sub">Compare hourly ComEd supply+delivery rates against Black &amp; White EV draw</div>
            </div>
            <div class="ctrl-row">
              <div class="seg-track">
                <button class="pill-btn ${this._comedView === "profile" ? "active" : ""}" data-cview="profile">24h Profile</button>
                <button class="pill-btn ${this._comedView === "rate" ? "active" : ""}" data-cview="rate">Rate Heatmap</button>
                <button class="pill-btn ${this._comedView === "kwh" ? "active" : ""}" data-cview="kwh">EV kWh Heatmap</button>
              </div>
              <button class="pill-btn" data-expand="comed" data-etitle="ComEd Hourly Pricing &amp; EV Charging">⤢ Expand</button>
            </div>
          </div>
          <div id="ec-comed" class="ec-box"></div>
        </div>

        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">4b. Wall-to-Pack Charging Efficiency vs. Outside Temp</div>
              <div class="card-sub">${avgWallEff ? `Avg <b>${avgWallEff}%</b> across ${wallList.length} sessions • ` : ""}Emporia wall kWh vs. BMS pack energy added</div>
            </div>
            <button class="pill-btn" data-expand="wall_eff" data-etitle="Wall-to-Pack Charging Efficiency vs. Outside Temp">⤢ Expand</button>
          </div>
          <div id="ec-wall-eff" class="ec-box"></div>
        </div>
      </div>

      <!-- 5. Synced 1 Hz Trip Telemetry Oscilloscope -->
      <div class="card" id="sec-scope">
        <div class="card-head">
          <div>
            <div class="card-title">5. Synced 1 Hz Trip Telemetry Oscilloscope</div>
            <div class="card-sub">Linked Speed, Drivetrain Power/Regen, Cabin HVAC/Heater, HV SoC, 12V &amp; Pack Temp tracks</div>
          </div>
          <div class="trip-nav">
            <button class="pill-btn" id="el-trip-prev" title="Newer trip">◀</button>
            <select class="trip-select" id="el-trip-sel">${tripOpts || `<option value="">No recorded drives yet</option>`}</select>
            <button class="pill-btn" id="el-trip-next" title="Older trip">▶</button>
          </div>
        </div>
        <div id="el-scope-kpis" class="scope-kpis"></div>
        <div class="track-bar">
          <span class="track-lbl">Track A — Speed, Drivetrain Power &amp; HVAC</span>
          <button class="pill-btn" data-expand="scope_a" data-etitle="Track A — 1 Hz Trip Dynamics &amp; Power">⤢ Expand</button>
        </div>
        <div id="ec-scope-a" class="ec-box scope-a"></div>
        <div class="track-bar">
          <span class="track-lbl">Track B — HV SoC, 12V Aux &amp; Pack Temperature</span>
          <button class="pill-btn" data-expand="scope_b" data-etitle="Track B — 1 Hz Battery &amp; Thermal">⤢ Expand</button>
        </div>
        <div id="ec-scope-b" class="ec-box scope-b"></div>
      </div>
    `;

    // Wire toolbar controls
    root.querySelectorAll("[data-vid]").forEach((b) => {
      b.onclick = () => {
        this._selectedVid = b.dataset.vid;
        this._writeSaved("gen5w_lab_vid", this._selectedVid);
        this._selectedTripId = "";
        this._tripData = null;
        this._loadDeepAnalytics();
      };
    });
    root.querySelectorAll("[data-range]").forEach((b) => {
      b.onclick = () => {
        this._range = b.dataset.range;
        this._writeSaved("gen5w_lab_range", this._range);
        this._loadDeepAnalytics();
      };
    });
    root.querySelectorAll("[data-bvmrange]").forEach((b) => {
      b.onclick = () => {
        this._bvmRange = b.dataset.bvmrange;
        this._writeSaved("gen5w_lab_bvm_range", this._bvmRange);
        this._loadDeepAnalytics();
      };
    });
    root.querySelectorAll("[data-cview]").forEach((b) => {
      b.onclick = () => {
        this._comedView = b.dataset.cview;
        this._writeSaved("gen5w_lab_comed_view", this._comedView);
        this._renderBody();
      };
    });
    root.querySelectorAll("[data-expand]").forEach((b) => {
      b.onclick = () => this._openExpandModal(b.dataset.expand, b.dataset.etitle || "Chart");
    });

    const uBtn = root.querySelector("#el-units");
    if (uBtn) {
      uBtn.onclick = () => {
        this._unitOverride = this._unitOverride === "auto" ? "us" : this._unitOverride === "us" ? "metric" : "auto";
        this._writeSaved("gen5w_unit_override", this._unitOverride);
        this._renderBody();
      };
    }
    const rBtn = root.querySelector("#el-refresh");
    if (rBtn) rBtn.onclick = () => this._loadDeepAnalytics();

    const chkBands = root.querySelector("#el-chk-bands");
    if (chkBands) chkBands.onchange = (e) => { this._showBands = !!e.target.checked; this._mountBvmChart(); };
    const chkTopups = root.querySelector("#el-chk-topups");
    if (chkTopups) chkTopups.onchange = (e) => { this._showTopups = !!e.target.checked; this._mountBvmChart(); };
    const chkTemp = root.querySelector("#el-chk-bvmtemp");
    if (chkTemp) chkTemp.onchange = (e) => { this._showBvmTemp = !!e.target.checked; this._mountBvmChart(); };

    const sel = root.querySelector("#el-trip-sel");
    if (sel) sel.onchange = (e) => this._loadTripTelemetry(e.target.value, false);
    const stepTrip = (delta) => {
      const list = (this._data && this._data.scope_trips) || [];
      if (!list.length) return;
      const curIdx = list.findIndex((t) => t.id === this._selectedTripId);
      const nextIdx = Math.max(0, Math.min(list.length - 1, (curIdx < 0 ? 0 : curIdx) + delta));
      if (list[nextIdx] && list[nextIdx].id !== this._selectedTripId) {
        this._loadTripTelemetry(list[nextIdx].id, false);
      }
    };
    const prevBtn = root.querySelector("#el-trip-prev");
    if (prevBtn) prevBtn.onclick = () => stepTrip(-1);
    const nextBtn = root.querySelector("#el-trip-next");
    if (nextBtn) nextBtn.onclick = () => stepTrip(1);

    // Mount all ECharts instances cleanly on the next animation frame
    requestAnimationFrame(() => {
      this._mountAllCharts();
    });
  }

  _baseToolbox(th) {
    return {
      right: 14,
      top: 6,
      iconStyle: { borderColor: th.sub },
      emphasis: { iconStyle: { borderColor: th.primary } },
      feature: {
        dataZoom: { yAxisIndex: "none", title: { zoom: "Box Zoom", back: "Undo Zoom" } },
        restore: { title: "Reset" },
        saveAsImage: { title: "Save PNG", backgroundColor: "#0e131e" },
      },
    };
  }

  _mountBvmChart() {
    const d = this._data;
    const bvm = d && d.bvm02_timeline;
    if (!bvm || !bvm.available) return;
    const th = this._theme();
    const isF = this._useFahrenheit();
    const tUnit = isF ? "°F" : "°C";
    const scale = bvm.is_24v ? 2.0 : 1.0;
    const pts = bvm.voltage_series || [];

    const vData = pts.map((p) => [p.t, p.v]);
    const tempData = pts.filter((p) => p.temp_c != null).map((p) => [p.t, Number(this._tempVal(p.temp_c).toFixed(1))]);
    const topupData = this._showTopups
      ? (bvm.topup_events || []).map((ev) => ({
          value: [ev.start_ms, ev.peak_v],
          dur: ev.duration_min,
          samples: ev.samples,
        }))
      : [];

    const markAreas = this._showBands
      ? (bvm.event_bands || []).map((b) => [
          {
            xAxis: b.start_ms,
            itemStyle: {
              color: b.kind === "drive" ? "rgba(34, 197, 94, 0.14)" : "rgba(168, 85, 247, 0.16)",
            },
          },
          { xAxis: b.end_ms },
        ])
      : [];

    const lowRestV = bvm.rest_watch_v != null ? Number(bvm.rest_watch_v) : 12.1 * scale;
    const chemLbl = bvm.battery_type === "agm" ? "AGM" : bvm.battery_type === "lifepo4" ? "LiFePO4" : "";

    const option = {
      animation: false,
      backgroundColor: "transparent",
      toolbox: this._baseToolbox(th),
      tooltip: {
        trigger: "axis",
        backgroundColor: th.tipBg,
        borderColor: th.tipBorder,
        textStyle: { color: th.text, fontSize: 12 },
        axisPointer: { type: "cross", lineStyle: { color: "rgba(248,250,252,0.4)" } },
      },
      legend: {
        top: 8,
        left: 14,
        textStyle: { color: th.sub, fontSize: 11.5 },
        data: ["Voltage (V)", ...(this._showTopups ? ["ICCU Top-Up"] : []), ...(this._showBvmTemp && tempData.length ? [`Sensor Temp (${tUnit})`] : [])],
      },
      grid: { left: 58, right: this._showBvmTemp && tempData.length ? 58 : 22, top: 64, bottom: 68 },
      xAxis: {
        type: "time",
        axisLine: { lineStyle: { color: th.axisLine } },
        axisLabel: {
          color: th.sub,
          fontSize: 11,
          formatter: {
            month: "{MM}/{dd}",
            day: "{MM}/{dd}",
            hour: "{HH}:{mm}",
            minute: "{HH}:{mm}",
          },
        },
        splitLine: { show: true, lineStyle: { color: "rgba(148,163,184,0.07)" } },
      },
      yAxis: [
        {
          type: "value",
          name: "Volts",
          nameGap: 10,
          nameTextStyle: { color: th.sub, fontSize: 11 },
          scale: true,
          axisLabel: { color: th.sub, fontSize: 11, formatter: (v) => `${Number(v).toFixed(1)}V` },
          splitLine: { lineStyle: { color: th.grid } },
        },
        {
          type: "value",
          show: this._showBvmTemp && tempData.length > 0,
          name: tUnit,
          nameGap: 10,
          nameTextStyle: { color: "#c084fc", fontSize: 11 },
          scale: true,
          axisLabel: { color: "#c084fc", fontSize: 11, formatter: (v) => `${Math.round(v)}${tUnit}` },
          splitLine: { show: false },
        },
      ],
      dataZoom: [
        { type: "inside", xAxisIndex: 0, filterMode: "none" },
        {
          type: "slider",
          xAxisIndex: 0,
          height: 24,
          bottom: 10,
          borderColor: "rgba(148,163,184,0.22)",
          fillerColor: "rgba(56,189,248,0.18)",
          handleStyle: { color: "#38bdf8" },
          textStyle: { color: th.sub, fontSize: 10.5 },
        },
      ],
      series: [
        {
          name: "Voltage (V)",
          type: "line",
          showSymbol: false,
          sampling: "lttb",
          itemStyle: { color: "#38bdf8" },
          lineStyle: { color: "#38bdf8", width: 1.8 },
          areaStyle: {
            color: {
              type: "linear", x: 0, y: 0, x2: 0, y2: 1,
              colorStops: [
                { offset: 0, color: "rgba(56,189,248,0.24)" },
                { offset: 1, color: "rgba(56,189,248,0.01)" },
              ],
            },
          },
          data: vData,
          markLine: {
            silent: true,
            symbol: "none",
            label: { fontSize: 10, position: "insideEndTop" },
            data: [
              { yAxis: 13.8 * scale, lineStyle: { color: "#fbbf24", type: "dashed" }, label: { formatter: `${(13.8 * scale).toFixed(1)}V Top-Up`, color: "#fbbf24" } },
              { yAxis: lowRestV, lineStyle: { color: "#f87171", type: "dashed" }, label: { formatter: `${lowRestV.toFixed(1)}V Low${chemLbl ? ` (${chemLbl})` : ""}`, color: "#f87171" } },
            ],
          },
          markArea: { silent: true, data: markAreas },
        },
        ...(this._showTopups
          ? [{
              name: "ICCU Top-Up",
              type: "scatter",
              symbolSize: 9,
              itemStyle: { color: "#fbbf24", borderColor: "#0b1220", borderWidth: 1.5 },
              data: topupData,
              tooltip: {
                formatter: (p) => {
                  const dt = this._fmtDateTime(p.value[0]);
                  return `<b>Parked ICCU Top-Up</b><br/>${dt}<br/>Peak: <b>${Number(p.value[1]).toFixed(2)} V</b> (~${p.data.dur} min)`;
                },
              },
            }]
          : []),
        ...(this._showBvmTemp && tempData.length
          ? [{
              name: `Sensor Temp (${tUnit})`,
              type: "line",
              yAxisIndex: 1,
              showSymbol: false,
              itemStyle: { color: "#c084fc" },
              lineStyle: { color: "#c084fc", width: 1.4, type: "dashed" },
              data: tempData,
            }]
          : []),
      ],
    };
    this._mountChart("bvm", "ec-bvm", option);
  }

  _mountB12LongitudinalCharts() {
    const b12 = (this._data && this._data.b12_longitudinal) || {};
    const th = this._theme();
    const daily = b12.daily || [];
    const parks = b12.overnight_parks || [];

    // 2a. Daily 12V Range (High / Low SoC%) & Cold-Soak Resting Voltage (V)
    const dayLabels = daily.map((x) => x.label);
    const hasOcv = daily.some((x) => x.resting_ocv_v != null);

    this._mountChart("b12_acc", "ec-b12-acc", {
      animation: false,
      backgroundColor: "transparent",
      toolbox: this._baseToolbox(th),
      tooltip: {
        trigger: "axis",
        backgroundColor: th.tipBg,
        borderColor: th.tipBorder,
        textStyle: { color: th.text, fontSize: 12 },
      },
      legend: { top: 8, left: 12, textStyle: { color: th.sub, fontSize: 11 } },
      grid: { left: 52, right: hasOcv ? 56 : 22, top: 64, bottom: 48 },
      xAxis: { type: "category", data: dayLabels, axisLine: { lineStyle: { color: th.axisLine } }, axisLabel: { color: th.sub, fontSize: 11 } },
      yAxis: [
        { type: "value", name: "12V SoC", nameGap: 10, min: 65, max: 100, nameTextStyle: { color: "#4ade80", fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5, formatter: "{value}%" }, splitLine: { lineStyle: { color: th.grid } } },
        { type: "value", show: hasOcv, name: "Resting V", nameGap: 10, min: 11.8, max: 13.0, nameTextStyle: { color: "#38bdf8", fontSize: 10.5 }, axisLabel: { color: "#38bdf8", fontSize: 10.5, formatter: (v) => `${Number(v).toFixed(1)}V` }, splitLine: { show: false } },
      ],
      dataZoom: [{ type: "inside", xAxisIndex: 0 }],
      series: [
        {
          name: "Daily High %",
          type: "line",
          smooth: 0.25,
          symbolSize: 6,
          itemStyle: { color: "#4ade80" },
          lineStyle: { color: "#4ade80", width: 2.2 },
          data: daily.map((x) => x.max_soc),
          markArea: {
            silent: true,
            data: [[{ yAxis: 80, itemStyle: { color: "rgba(34, 197, 94, 0.06)" } }, { yAxis: 100 }]],
          },
        },
        {
          name: "Daily Low %",
          type: "line",
          smooth: 0.25,
          symbolSize: 6,
          itemStyle: { color: "#fbbf24" },
          lineStyle: { color: "#fbbf24", width: 2.2 },
          areaStyle: { color: "rgba(251, 191, 36, 0.08)" },
          data: daily.map((x) => x.min_soc),
          markLine: {
            silent: true,
            symbol: "none",
            data: [{ yAxis: 75, lineStyle: { color: "#f87171", type: "dashed" }, label: { position: "insideEndTop", formatter: "75% Watch", color: "#f87171", fontSize: 10 } }],
          },
        },
        ...(hasOcv
          ? [{
              name: "Resting OCV (V)",
              type: "line",
              yAxisIndex: 1,
              smooth: 0.25,
              symbolSize: 7,
              itemStyle: { color: "#38bdf8" },
              lineStyle: { color: "#38bdf8", width: 2.2, type: "dashed" },
              data: daily.map((x) => x.resting_ocv_v),
            }]
          : []),
      ],
    });

    // 2b. Overnight & Long-Park 12V Drain (>= 4h parks only)
    const parkLabels = parks.map((p) => p.label.split(" ")[0]);
    const drainBars = parks.map((p) => ({
      value: p.recharged ? 0 : p.drain_per_day,
      itemStyle: {
        color: p.drain_per_day >= 20 ? "#f87171" : "#fbbf24",
        borderRadius: [4, 4, 0, 0],
      },
      meta: p,
    }));
    const rechargedPts = parks
      .map((p, idx) => (p.recharged ? { value: [idx, 0.8], meta: p } : null))
      .filter(Boolean);

    this._mountChart("b12_drain", "ec-b12-drain", {
      animation: false,
      backgroundColor: "transparent",
      toolbox: this._baseToolbox(th),
      tooltip: {
        trigger: "item",
        backgroundColor: th.tipBg,
        borderColor: th.tipBorder,
        textStyle: { color: th.text, fontSize: 12 },
        formatter: (params) => {
          const p = params.data && params.data.meta;
          if (!p) return "";
          const deltaStr = p.delta_pct >= 0 ? `+${p.delta_pct}%` : `${p.delta_pct}%`;
          const status = p.recharged
            ? `<span style="color:#4ade80;"><b>ICCU Topped Up</b> (${deltaStr})</span>`
            : `Drain: <b>${p.drain_per_day}% / day</b> (${deltaStr})`;
          return `<b>${p.label}</b><br/>Parked <b>${p.hours}h</b> • 12V: ${p.v_start}% → ${p.v_end}%<br/>${status}`;
        },
      },
      legend: { top: 8, left: 12, textStyle: { color: th.sub, fontSize: 11 } },
      grid: { left: 54, right: 20, top: 64, bottom: 48 },
      xAxis: { type: "category", data: parkLabels, axisLine: { lineStyle: { color: th.axisLine } }, axisLabel: { color: th.sub, fontSize: 10.5 } },
      yAxis: { type: "value", name: "% / day", nameGap: 10, min: 0, nameTextStyle: { color: th.sub, fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5 }, splitLine: { lineStyle: { color: th.grid } } },
      dataZoom: [{ type: "inside", xAxisIndex: 0 }],
      series: [
        {
          name: "Drain Rate (%/day)",
          type: "bar",
          barMaxWidth: 26,
          itemStyle: { color: "#fbbf24" },
          data: drainBars,
          markLine: b12.drain_baseline != null && b12.drain_baseline > 0
            ? { silent: true, symbol: "none", data: [{ yAxis: b12.drain_baseline, lineStyle: { color: "#94a3b8", type: "dashed" }, label: { position: "insideEndTop", formatter: `Usual ${b12.drain_baseline}%/day`, color: "#cbd5e1", fontSize: 10 } }] }
            : undefined,
        },
        {
          name: "ICCU Topped Up",
          type: "scatter",
          symbol: "diamond",
          symbolSize: 12,
          itemStyle: { color: "#4ade80", borderColor: "#0b1220", borderWidth: 1.4 },
          data: rechargedPts,
        },
      ],
    });
  }

  _mountEfficiencyCharts() {
    const mat = (this._data && this._data.efficiency_matrix) || {};
    const th = this._theme();
    const isImp = this._useImperial();
    const isF = this._useFahrenheit();
    const eScale = isImp ? 1.0 : 1.0 / 0.621371192;
    const eUnit = isImp ? "mi/kWh" : "km/kWh";
    const sUnit = isImp ? "mph" : "km/h";
    const tUnit = isF ? "°F" : "°C";

    const tLabels = isF ? (mat.temp_labels_f || []) : (mat.temp_labels_c || []);
    const sLabels = isImp ? (mat.speed_labels_mph || []) : (mat.speed_labels_kmh || []);
    const cells = (mat.cells || []).map((c) => ({
      value: [c.temp_idx, c.speed_idx, Number((c.mi_per_kwh * eScale).toFixed(2))],
      trips: c.trips,
      mins: c.minutes,
      dist: c.distance_mi,
      range70: c.est_range_70pct_mi,
    }));

    const effVals = cells.map((c) => c.value[2]);
    const minEff = effVals.length ? Math.min(1.8 * eScale, ...effVals) : 1.5 * eScale;
    const maxEff = effVals.length ? Math.max(3.6 * eScale, ...effVals) : 4.0 * eScale;

    this._mountChart("eff_heat", "ec-eff-heat", {
      animation: false,
      backgroundColor: "transparent",
      toolbox: { right: 12, top: 6, iconStyle: { borderColor: th.sub }, feature: { saveAsImage: { title: "Save PNG", backgroundColor: "#0e131e" } } },
      tooltip: {
        backgroundColor: th.tipBg, borderColor: th.tipBorder, textStyle: { color: th.text, fontSize: 12 },
        formatter: (p) => {
          const d = p.data;
          const rStr = isImp ? `${d.range70} mi` : `${Math.round(d.range70 / 0.621371)} km`;
          const distStr = isImp ? `${d.dist} mi` : `${(d.dist / 0.621371).toFixed(1)} km`;
          const minStr = d.mins != null ? ` • ${d.mins} min` : "";
          return `<b>${tLabels[d.value[0]]} • ${sLabels[d.value[1]]}</b><br/>Efficiency: <b>${d.value[2]} ${eUnit}</b><br/>Est. 80→10% Range: <b>${rStr}</b><br/>${distStr}${minStr} (${d.trips} drives)`;
        },
      },
      grid: { left: 82, right: 20, top: 24, bottom: 58 },
      xAxis: { type: "category", data: tLabels, axisLabel: { color: th.sub, fontSize: 10.5 }, splitArea: { show: true, areaStyle: { color: ["rgba(148,163,184,0.03)", "rgba(148,163,184,0.06)"] } } },
      yAxis: { type: "category", data: sLabels, axisLabel: { color: th.sub, fontSize: 10.5 } },
      visualMap: {
        min: minEff, max: maxEff, orient: "horizontal", left: "center", bottom: 6, itemWidth: 12, itemHeight: 140,
        text: [`High ${eUnit}`, "Low"], textStyle: { color: th.sub, fontSize: 10 },
        inRange: { color: ["#ef4444", "#f59e0b", "#eab308", "#22c55e", "#14b8a6"] },
      },
      series: [{
        type: "heatmap",
        data: cells,
        label: { show: true, color: "#0b1220", fontWeight: 700, fontSize: 11.5, formatter: (p) => p.value[2].toFixed(2) },
        itemStyle: { borderRadius: 6, borderColor: "#111621", borderWidth: 3 },
      }],
    });

    // 3b. Bubble Scatter (Temp vs Eff, colored by Max Speed, sized by Distance)
    const bubbles = (mat.bubbles || []).map((b) => {
      const avgSpd = isImp ? b.avg_mph : b.avg_mph / 0.621371192;
      const maxSpd = isImp ? b.max_mph : b.max_mph / 0.621371192;
      return {
        value: [Number(this._tempVal(b.temp_c).toFixed(1)), Number((b.mi_per_kwh * eScale).toFixed(2)), Number(maxSpd.toFixed(0)), b.distance_mi],
        id: b.id,
        t: b.t,
        avgSpd: Number(avgSpd.toFixed(1)),
      };
    });

    this._mountChart(
      "eff_bub",
      "ec-eff-bub",
      {
        animation: false,
        backgroundColor: "transparent",
        toolbox: this._baseToolbox(th),
        tooltip: {
          backgroundColor: th.tipBg, borderColor: th.tipBorder, textStyle: { color: th.text, fontSize: 12 },
          formatter: (p) => {
            const v = p.data.value;
            const distStr = isImp ? `${v[3]} mi` : `${(v[3] / 0.621371).toFixed(1)} km`;
            return `<b>${this._fmtDateTime(p.data.t)}</b><br/>Outside: <b>${v[0]}${tUnit}</b> • Eff: <b>${v[1]} ${eUnit}</b><br/>Max <b>${v[2]} ${sUnit}</b> (Avg ${p.data.avgSpd}) • ${distStr}<br/><span style="color:#7dd3fc;">Click to open 1 Hz Oscilloscope</span>`;
          },
        },
        grid: { left: 54, right: 26, top: 48, bottom: 56 },
        xAxis: { type: "value", name: tUnit, scale: true, nameTextStyle: { color: th.sub, fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5, formatter: `{value}${tUnit}` }, splitLine: { lineStyle: { color: th.grid } } },
        yAxis: { type: "value", name: eUnit, nameGap: 10, scale: true, nameTextStyle: { color: th.sub, fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5 }, splitLine: { lineStyle: { color: th.grid } } },
        visualMap: {
          dimension: 2, min: isImp ? 30 : 48, max: isImp ? 75 : 120, orient: "horizontal", left: "center", bottom: 6,
          itemWidth: 12, itemHeight: 140, text: [`Highway (${sUnit})`, "City"], textStyle: { color: th.sub, fontSize: 10 },
          inRange: { color: ["#4ade80", "#38bdf8", "#a855f7", "#f43f5e"] },
        },
        series: [{
          type: "scatter",
          data: bubbles,
          symbolSize: (val) => Math.max(8, Math.min(28, 6 + Math.sqrt(val[3] || 1) * 3.1)),
          itemStyle: { opacity: 0.85, borderColor: "#090e18", borderWidth: 1.2 },
        }],
      },
      (params) => {
        if (params && params.data && params.data.id) {
          this._loadTripTelemetry(params.data.id, true);
        }
      }
    );
  }

  _mountComedChargingCharts() {
    const lab = (this._data && this._data.comed_charging_lab) || {};
    const th = this._theme();
    const isF = this._useFahrenheit();
    const tUnit = isF ? "°F" : "°C";
    const hours = Array.from({ length: 24 }, (_, i) => `${i}h`);
    const days = lab.days_labels || ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

    if (this._comedView === "profile") {
      const prof = lab.hourly_profile || [];
      this._mountChart("comed", "ec-comed", {
        animation: false,
        backgroundColor: "transparent",
        toolbox: { right: 12, top: 6, iconStyle: { borderColor: th.sub }, feature: { saveAsImage: { title: "Save PNG", backgroundColor: "#0e131e" } } },
        tooltip: { trigger: "axis", backgroundColor: th.tipBg, borderColor: th.tipBorder, textStyle: { color: th.text, fontSize: 12 } },
        legend: { top: 8, left: 12, textStyle: { color: th.sub, fontSize: 11 } },
        grid: { left: 50, right: 56, top: 72, bottom: 32 },
        xAxis: { type: "category", data: hours, axisLabel: { color: th.sub, fontSize: 10 } },
        yAxis: [
          { type: "value", name: "EV kWh", nameGap: 10, nameTextStyle: { color: th.sub, fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5 }, splitLine: { lineStyle: { color: th.grid } } },
          { type: "value", name: "¢/kWh", nameGap: 10, nameTextStyle: { color: "#fbbf24", fontSize: 10.5 }, axisLabel: { color: "#fbbf24", fontSize: 10.5, formatter: "{value}¢" }, splitLine: { show: false } },
        ],
        series: [
          { name: "Black EV kWh", type: "bar", stack: "ev", itemStyle: { color: "#38bdf8", borderRadius: [0, 0, 2, 2] }, data: prof.map((p) => p.black_kwh) },
          { name: "White EV kWh", type: "bar", stack: "ev", itemStyle: { color: "#a855f7", borderRadius: [3, 3, 0, 0] }, data: prof.map((p) => p.white_kwh) },
          { name: "Avg ComEd Rate", type: "line", yAxisIndex: 1, smooth: true, symbolSize: 5, lineStyle: { color: "#fbbf24", width: 2.3 }, itemStyle: { color: "#fbbf24" }, data: prof.map((p) => p.avg_rate_cents) },
        ],
      });
    } else {
      const isRate = this._comedView === "rate";
      const gridData = isRate ? (lab.rate_grid || []) : (lab.kwh_grid || []);
      const vals = gridData.map((r) => Number(r[2]) || 0);
      const maxV = vals.length ? Math.max(isRate ? 14 : 5, ...vals) : 15;
      const minV = isRate && vals.length ? Math.min(...vals) : 0;

      this._mountChart("comed", "ec-comed", {
        animation: false,
        backgroundColor: "transparent",
        toolbox: { right: 12, top: 6, iconStyle: { borderColor: th.sub }, feature: { saveAsImage: { title: "Save PNG", backgroundColor: "#0e131e" } } },
        tooltip: {
          backgroundColor: th.tipBg, borderColor: th.tipBorder, textStyle: { color: th.text, fontSize: 12 },
          formatter: (p) => `<b>${days[p.value[1]]} ${hours[p.value[0]]}</b><br/>${isRate ? `Avg Rate: <b>${p.value[2]}¢/kWh</b>` : `Total EV Draw: <b>${p.value[2]} kWh</b>`}`,
        },
        grid: { left: 46, right: 16, top: 24, bottom: 56 },
        xAxis: { type: "category", data: hours, axisLabel: { color: th.sub, fontSize: 9.5, interval: 1 } },
        yAxis: { type: "category", data: days, axisLabel: { color: th.sub, fontSize: 10.5 } },
        visualMap: {
          min: minV, max: maxV, orient: "horizontal", left: "center", bottom: 6, itemWidth: 12, itemHeight: 140,
          text: [isRate ? "Expensive" : "Heavy kWh", isRate ? "Cheap" : "0"], textStyle: { color: th.sub, fontSize: 10 },
          inRange: isRate
            ? { color: ["#14b8a6", "#22c55e", "#eab308", "#f97316", "#ef4444"] }
            : { color: ["#111827", "#0369a1", "#38bdf8", "#a855f7", "#e879f9"] },
        },
        series: [{
          type: "heatmap",
          data: gridData,
          itemStyle: { borderColor: "#111621", borderWidth: 1.5, borderRadius: 3 },
        }],
      });
    }

    // 4b. Wall-to-Pack Charging Efficiency vs Outside Temp
    const wPts = (lab.wall_vs_temp || [])
      .filter((w) => w.temp_c != null)
      .map((w) => ({
        value: [Number(this._tempVal(w.temp_c).toFixed(1)), w.eff_pct, w.wall_kwh, w.avg_rate_cents],
        pack: w.pack_kwh,
        loss: w.loss_kwh,
        cost: w.est_cost_usd,
        t: w.t,
      }));

    this._mountChart("wall_eff", "ec-wall-eff", {
      animation: false,
      backgroundColor: "transparent",
      toolbox: this._baseToolbox(th),
      tooltip: {
        backgroundColor: th.tipBg, borderColor: th.tipBorder, textStyle: { color: th.text, fontSize: 12 },
        formatter: (p) => {
          const d = p.data;
          return `<b>${this._fmtDateTime(d.t)}</b><br/>Outside: <b>${d.value[0]}${tUnit}</b> • Wall→Pack: <b>${d.value[1]}%</b><br/>Wall ${d.value[2]} kWh → Pack ${d.pack} kWh (Loss ${d.loss} kWh)<br/>Rate ${d.value[3]}¢/kWh • Cost $${Number(d.cost).toFixed(2)}`;
        },
      },
      grid: { left: 54, right: 26, top: 48, bottom: 54 },
      xAxis: { type: "value", name: tUnit, scale: true, nameTextStyle: { color: th.sub, fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5, formatter: `{value}${tUnit}` }, splitLine: { lineStyle: { color: th.grid } } },
      yAxis: { type: "value", name: "Eff %", nameGap: 10, min: 65, max: 100, nameTextStyle: { color: th.sub, fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5, formatter: "{value}%" }, splitLine: { lineStyle: { color: th.grid } } },
      visualMap: {
        dimension: 3, min: 5, max: 18, orient: "horizontal", left: "center", bottom: 6, itemWidth: 12, itemHeight: 140,
        text: ["High ¢/kWh", "Cheap"], textStyle: { color: th.sub, fontSize: 10 },
        inRange: { color: ["#4ade80", "#38bdf8", "#fbbf24", "#f87171"] },
      },
      series: [{
        type: "scatter",
        data: wPts,
        symbolSize: (v) => Math.max(9, Math.min(26, 7 + Math.sqrt(v[2] || 1) * 2.8)),
        itemStyle: { opacity: 0.88, borderColor: "#090e18", borderWidth: 1.2 },
        markLine: { silent: true, symbol: "none", data: [{ yAxis: 90, lineStyle: { color: "#4ade80", type: "dashed" }, label: { position: "insideEndTop", formatter: "90% Ideal AC", color: "#4ade80", fontSize: 10 } }] },
      }],
    });
  }

  _updateScopeHeaderOnly() {
    const kpiEl = this.shadowRoot.getElementById("el-scope-kpis");
    const sel = this.shadowRoot.getElementById("el-trip-sel");
    if (sel && this._selectedTripId) sel.value = this._selectedTripId;
    if (!kpiEl) return;

    if (this._tripLoading) {
      kpiEl.innerHTML = `<div class="s-pill"><span>Status</span><b>Loading stitched 1 Hz telemetry...</b></div>`;
      return;
    }
    const td = this._tripData;
    if (!td || !td.ok) {
      kpiEl.innerHTML = `<div class="s-pill"><span>Status</span><b>${this._esc((td && td.error) || "Select a drive above")}</b></div>`;
      return;
    }
    const tr = td.trip || {};
    const st = td.stats || {};
    const maxSpd = this._useImperial() ? `${(st.max_speed_kmh * 0.621371).toFixed(0)} mph` : `${st.max_speed_kmh} km/h`;
    kpiEl.innerHTML = `
      <div class="s-pill"><span>Distance</span><b>${this._fmtDist(tr.distance_km, 1)}</b></div>
      <div class="s-pill"><span>Efficiency</span><b style="color:#4ade80;">${this._fmtEff(tr.mi_per_kwh)}</b></div>
      <div class="s-pill"><span>Duration</span><b>${this._fmtDur(tr.duration_sec)}</b></div>
      <div class="s-pill"><span>Peak Drive</span><b style="color:#38bdf8;">${st.peak_drive_kw ?? "—"} kW</b></div>
      <div class="s-pill"><span>Peak Regen</span><b style="color:#4ade80;">-${st.peak_regen_kw ?? "—"} kW</b></div>
      <div class="s-pill"><span>Avg HVAC</span><b style="color:#fb923c;">${st.avg_hvac_kw != null ? `${st.avg_hvac_kw} kW` : "—"}</b></div>
      <div class="s-pill"><span>Max Speed</span><b>${maxSpd}</b></div>
      <div class="s-pill"><span>Samples</span><b>${(td.raw_seconds || 0).toLocaleString()}s (${td.segment_count || 1} seg)</b></div>
    `;
  }

  _mountScopeCharts() {
    const td = this._tripData;
    const ec = window.echarts;
    if (!td || !td.ok || !ec) return;
    const pts = td.points || [];
    if (!pts.length) return;

    const th = this._theme();
    const isImp = this._useImperial();
    const isF = this._useFahrenheit();
    const sUnit = isImp ? "mph" : "km/h";
    const tUnit = isF ? "°F" : "°C";
    const sScale = isImp ? 0.621371192 : 1.0;

    const spdData = pts.filter((p) => p.spd != null).map((p) => [p.t, Number((p.spd * sScale).toFixed(1))]);
    const kwData = pts.filter((p) => p.kw != null).map((p) => [p.t, p.kw]);
    const hvacData = pts.filter((p) => p.hvac_kw != null).map((p) => [p.t, p.hvac_kw]);

    const socData = pts.filter((p) => p.soc != null).map((p) => [p.t, p.soc]);
    const s12Data = pts.filter((p) => p.s12 != null).map((p) => [p.t, p.s12]);
    const packData = pts.filter((p) => p.pack_c != null).map((p) => [p.t, Number(this._tempVal(p.pack_c).toFixed(1))]);

    const packVals = packData.map((p) => p[1]);
    let pkMin = null;
    let pkMax = null;
    if (packVals.length) {
      const lo = Math.min(...packVals);
      const hi = Math.max(...packVals);
      const minSpan = isF ? 6 : 3.5;
      if (hi - lo < minSpan) {
        const mid = (lo + hi) / 2;
        pkMin = Math.floor(mid - minSpan / 2);
        pkMax = Math.ceil(mid + minSpan / 2);
      } else {
        pkMin = Math.floor(lo - 1);
        pkMax = Math.ceil(hi + 1);
      }
    }

    const chA = this._mountChart("scope_a", "ec-scope-a", {
      animation: false,
      backgroundColor: "transparent",
      toolbox: this._baseToolbox(th),
      tooltip: { trigger: "axis", backgroundColor: th.tipBg, borderColor: th.tipBorder, textStyle: { color: th.text, fontSize: 12 }, axisPointer: { type: "cross" } },
      legend: { top: 8, left: 12, textStyle: { color: th.sub, fontSize: 11 } },
      grid: { left: 56, right: 56, top: 62, bottom: 26 },
      xAxis: { type: "time", axisLine: { lineStyle: { color: th.axisLine } }, axisLabel: { color: th.sub, fontSize: 10.5 } },
      yAxis: [
        { type: "value", name: sUnit, nameGap: 10, nameTextStyle: { color: "#38bdf8", fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5 }, splitLine: { lineStyle: { color: th.grid } } },
        { type: "value", name: "kW", nameGap: 10, nameTextStyle: { color: "#a855f7", fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5 }, splitLine: { show: false } },
      ],
      dataZoom: [{ type: "inside", xAxisIndex: 0 }],
      series: [
        { name: `Speed (${sUnit})`, type: "line", showSymbol: false, itemStyle: { color: "#38bdf8" }, lineStyle: { color: "#38bdf8", width: 2 }, data: spdData },
        {
          name: "Drivetrain kW (+Drive / -Regen)", type: "line", yAxisIndex: 1, showSymbol: false, itemStyle: { color: "#a855f7" }, lineStyle: { color: "#a855f7", width: 1.5 },
          areaStyle: { color: "rgba(168,85,247,0.16)" }, data: kwData,
          markLine: { silent: true, symbol: "none", data: [{ yAxis: 0, lineStyle: { color: "rgba(148,163,184,0.35)", type: "dashed" } }] },
        },
        ...(hvacData.length ? [{ name: "HVAC / Heater kW", type: "line", yAxisIndex: 1, showSymbol: false, itemStyle: { color: "#fb923c" }, lineStyle: { color: "#fb923c", width: 1.6, type: "dashed" }, data: hvacData }] : []),
      ],
    });

    const chB = this._mountChart("scope_b", "ec-scope-b", {
      animation: false,
      backgroundColor: "transparent",
      tooltip: { trigger: "axis", backgroundColor: th.tipBg, borderColor: th.tipBorder, textStyle: { color: th.text, fontSize: 12 }, axisPointer: { type: "cross" } },
      legend: { top: 8, left: 12, textStyle: { color: th.sub, fontSize: 11 } },
      grid: { left: 56, right: 56, top: 58, bottom: 54 },
      xAxis: { type: "time", axisLine: { lineStyle: { color: th.axisLine } }, axisLabel: { color: th.sub, fontSize: 10.5 } },
      yAxis: [
        { type: "value", name: "SoC %", nameGap: 10, scale: true, nameTextStyle: { color: "#4ade80", fontSize: 10.5 }, axisLabel: { color: th.sub, fontSize: 10.5, formatter: "{value}%" }, splitLine: { lineStyle: { color: th.grid } } },
        { type: "value", name: tUnit, nameGap: 10, min: pkMin, max: pkMax, nameTextStyle: { color: "#38bdf8", fontSize: 10.5 }, axisLabel: { color: "#38bdf8", fontSize: 10.5, formatter: `{value}${tUnit}` }, splitLine: { show: false } },
      ],
      dataZoom: [
        { type: "inside", xAxisIndex: 0 },
        { type: "slider", xAxisIndex: 0, height: 20, bottom: 8, fillerColor: "rgba(56,189,248,0.18)", textStyle: { color: th.sub, fontSize: 10 } },
      ],
      series: [
        { name: "HV SoC %", type: "line", showSymbol: false, itemStyle: { color: "#4ade80" }, lineStyle: { color: "#4ade80", width: 2 }, data: socData },
        { name: "12V Aux %", type: "line", showSymbol: false, itemStyle: { color: "#fbbf24" }, lineStyle: { color: "#fbbf24", width: 1.8, type: "dashed" }, data: s12Data },
        { name: `Pack Min (${tUnit})`, type: "line", yAxisIndex: 1, showSymbol: false, itemStyle: { color: "#38bdf8" }, lineStyle: { color: "#38bdf8", width: 1.8 }, data: packData },
      ],
    });

    if (chA && chB) {
      chA.group = "gen5w_scope_grp";
      chB.group = "gen5w_scope_grp";
      ec.connect("gen5w_scope_grp");
    }
  }

  _esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
}

if (!customElements.get("gen5w-echarts-card")) {
  customElements.define("gen5w-echarts-card", Gen5wEchartsCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "gen5w-echarts-card")) {
  window.customCards.push({
    type: "gen5w-echarts-card",
    name: "Gen5W EV Lab (Apache ECharts)",
    description: "Interactive Apache ECharts workbench: 24/7 BLE 12V voltage timeline with event bands, 12V longitudinal trends, Temp x Speed efficiency matrix, ComEd charging heatmaps, and synced 1 Hz trip oscilloscope.",
  });
}
