/**
 * Custom Home Assistant Lovelace Card (<gen5w-analytics-card>) for EV Data & Analytics.
 * Renders stitched trips, efficiency vs temperature scatter, Emporia + ComEd charging cost/efficiency,
 * and 12V / HV battery thermal health from /api/gen5w/admin/analytics/<vehicle_id>.
 */
class Gen5wAnalyticsCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._vehicles = [];
    this._selectedVid = this._readSaved("gen5w_analytics_vid", "");
    this._range = this._readSaved("gen5w_analytics_range", "30d");
    this._unitOverride = this._readSaved("gen5w_unit_override", "auto");
    this._b12ChartMode = this._readSaved("gen5w_b12_chart_mode", "auto");
    this._includeShort = false;
    this._data = null;
    this._loading = false;
    this._error = "";
    this._initialized = false;
  }

  setConfig(config) {
    this._config = config || {};
    if (config && config.vehicle_id) {
      this._selectedVid = String(config.vehicle_id);
    }
    if (config && config.default_range) {
      this._range = String(config.default_range);
    }
  }

  getCardSize() {
    return 12;
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._initialized && hass) {
      this._initialized = true;
      this._renderShell();
      this._loadAll();
    }
  }

  _readSaved(key, fallback) {
    try {
      return window.localStorage.getItem(key) || fallback;
    } catch (_) {
      return fallback;
    }
  }

  _writeSaved(key, val) {
    try {
      window.localStorage.setItem(key, val);
    } catch (_) {}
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

  _fmtDist(km, digits = 1) {
    if (km === undefined || km === null || Number.isNaN(Number(km))) return "—";
    const n = Number(km);
    return this._useImperial() ? `${(n * 0.621371192).toFixed(digits)} mi` : `${n.toFixed(digits)} km`;
  }

  _fmtEff(miPerKwh) {
    if (miPerKwh === undefined || miPerKwh === null || Number.isNaN(Number(miPerKwh))) return "—";
    const n = Number(miPerKwh);
    return this._useImperial() ? `${n.toFixed(2)} mi/kWh` : `${(n / 0.621371192).toFixed(2)} km/kWh`;
  }

  _fmtTemp(c, digits = 0) {
    if (c === undefined || c === null || Number.isNaN(Number(c))) return "—";
    const n = Number(c);
    return this._useFahrenheit() ? `${((n * 9) / 5 + 32).toFixed(digits)}°F` : `${n.toFixed(digits)}°C`;
  }

  _tempVal(c) {
    const n = Number(c);
    return this._useFahrenheit() ? (n * 9) / 5 + 32 : n;
  }

  _fmtSpeedKmh(kmh) {
    if (kmh === undefined || kmh === null || Number.isNaN(Number(kmh))) return "—";
    const n = Number(kmh);
    return this._useImperial() ? `${(n * 0.621371192).toFixed(0)} mph` : `${n.toFixed(0)} km/h`;
  }

  _fmtDur(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m`;
    return `${s}s`;
  }

  _fmtDateTime(ms) {
    if (!ms) return "—";
    const d = new Date(ms);
    return d.toLocaleString(undefined, {
      month: "numeric",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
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
    this._updateView();
    try {
      const vRes = await this._apiFetch("/api/gen5w/admin/vehicles");
      const vJson = await vRes.json();
      if (!vJson || !vJson.ok) throw new Error((vJson && vJson.error) || "Failed loading vehicles");
      this._vehicles = vJson.vehicles || [];
      if (this._vehicles.length === 0) {
        this._data = null;
        this._loading = false;
        this._updateView();
        return;
      }
      if (!this._selectedVid || !this._vehicles.some((v) => v.vehicle_id === this._selectedVid)) {
        this._selectedVid = this._vehicles[0].vehicle_id;
        this._writeSaved("gen5w_analytics_vid", this._selectedVid);
      }
      await this._loadAnalytics(false);
    } catch (err) {
      this._error = String(err);
    } finally {
      this._loading = false;
      this._updateView();
    }
  }

  async _loadAnalytics(showSpinner = true) {
    if (!this._selectedVid) return;
    if (showSpinner) {
      this._loading = true;
      this._error = "";
      this._updateView();
    }
    try {
      const q = `range=${encodeURIComponent(this._range)}&include_short=${this._includeShort ? "1" : "0"}`;
      const res = await this._apiFetch(`/api/gen5w/admin/analytics/${encodeURIComponent(this._selectedVid)}?${q}`);
      const json = await res.json();
      if (!res.ok || !json || !json.ok) {
        throw new Error((json && json.error) || `HTTP ${res.status}`);
      }
      this._data = json;
    } catch (err) {
      this._error = String(err);
    } finally {
      this._loading = false;
      this._updateView();
    }
  }

  _openInGarage(sessionId) {
    const path = sessionId ? `/gen5w?session=${encodeURIComponent(sessionId)}` : "/gen5w";
    try {
      window.history.pushState(null, "", path);
      window.dispatchEvent(new Event("location-changed"));
    } catch (_) {
      window.location.href = path;
    }
  }

  _cycleUnits() {
    this._unitOverride = this._unitOverride === "auto" ? "us" : this._unitOverride === "us" ? "metric" : "auto";
    this._writeSaved("gen5w_unit_override", this._unitOverride);
    this._updateView();
  }

  _renderShell() {
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          padding: 14px 16px 36px;
          min-height: calc(100vh - 56px);
          background: var(--gen5w-host-bg, transparent);
          color: var(--primary-text-color, #eef2f6);
          font-family: var(--primary-font-family, var(--paper-font-body1_-_font-family, system-ui, -apple-system, Segoe UI, Roboto, sans-serif));
          box-sizing: border-box;
          -webkit-font-smoothing: antialiased;
        }
        * { box-sizing: border-box; }
        ::-webkit-scrollbar { width: 7px; height: 7px; }
        ::-webkit-scrollbar-track { background: transparent; border-radius: 999px; }
        ::-webkit-scrollbar-thumb { background: rgba(148, 163, 184, 0.28); border-radius: 999px; }
        ::-webkit-scrollbar-thumb:hover { background: rgba(148, 163, 184, 0.48); }

        .wrap { display: flex; flex-direction: column; gap: 16px; max-width: 1680px; margin: 0 auto; }
        .topbar {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          background: var(--gen5w-topbar-bg, var(--ha-card-background, var(--card-background-color, #1e222a)));
          border: var(--ha-card-border-width, 1px) solid var(--gen5w-card-border, var(--ha-card-border-color, transparent));
          box-shadow: var(--gen5w-card-shadow, var(--ha-card-box-shadow, none));
          backdrop-filter: var(--gen5w-card-blur, var(--ha-card-backdrop-filter, none));
          border-radius: var(--gen5w-card-radius, var(--ha-card-border-radius, 16px));
          padding: 15px 18px;
        }
        .title-h {
          font-size: 20px;
          font-weight: 750;
          letter-spacing: -0.02em;
          margin: 0;
          color: var(--primary-text-color, #f8fafc);
        }
        .sub { font-size: 12px; color: var(--secondary-text-color, #94a3b8); margin-top: 3px; font-variant-numeric: tabular-nums; }
        .ctrl-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
        .seg-track {
          display: inline-flex;
          flex-wrap: wrap;
          gap: 3px;
          padding: 3px;
          border-radius: 11px;
          background: var(--gen5w-seg-bg, var(--secondary-background-color, #16191f));
          border: 1px solid var(--divider-color, rgba(148, 163, 184, 0.14));
        }
        .pill-btn {
          background: var(--gen5w-btn-bg, var(--input-fill-color, #282c35));
          color: var(--primary-text-color, #cbd5e1);
          border: 1px solid var(--gen5w-btn-border, var(--divider-color, rgba(148,163,184,0.24)));
          border-radius: var(--control-border-radius, 10px);
          padding: 6px 12px;
          font-size: 12px;
          font-weight: 600;
          cursor: pointer;
          transition: border-color 0.15s ease, background 0.15s ease, transform 0.12s ease, filter 0.15s ease;
        }
        .pill-btn:hover {
          border-color: var(--primary-color, #38bdf8);
          filter: brightness(1.08);
          transform: translateY(-1px);
        }
        .seg-track .pill-btn {
          background: transparent;
          border-color: transparent;
          box-shadow: none;
          color: var(--secondary-text-color, #94a3b8);
          padding: 5px 10px;
          border-radius: 8px;
        }
        .seg-track .pill-btn:hover {
          background: rgba(148, 163, 184, 0.12);
          border-color: transparent;
          color: var(--primary-text-color, #fff);
          transform: none;
        }
        .pill-btn.active {
          background: color-mix(in srgb, var(--primary-color, #38bdf8) 24%, transparent);
          border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 58%, transparent);
          color: var(--primary-text-color, #fff);
        }
        .pill-btn.primary {
          background: var(--gen5w-primary-btn-bg, var(--primary-color, #0284c7));
          border-color: transparent;
          color: var(--gen5w-primary-btn-color, var(--text-primary-color, #fff));
        }

        .kpi-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
          gap: 12px;
        }
        .card {
          background: var(--gen5w-card-bg, var(--ha-card-background, var(--card-background-color, #1e222a)));
          border: var(--ha-card-border-width, 1px) solid var(--gen5w-card-border, var(--ha-card-border-color, transparent));
          box-shadow: var(--gen5w-card-shadow, var(--ha-card-box-shadow, none));
          backdrop-filter: var(--gen5w-card-blur, var(--ha-card-backdrop-filter, none));
          border-radius: var(--gen5w-card-radius, var(--ha-card-border-radius, 14px));
          padding: 15px 17px;
          min-width: 0;
          position: relative;
        }
        .kpi-card {
          overflow: hidden;
          padding: 14px 16px 13px;
          transition: transform 0.18s cubic-bezier(0.22, 1, 0.36, 1), border-color 0.18s ease, box-shadow 0.18s ease;
        }
        .kpi-card::before {
          content: "";
          position: absolute;
          top: 0;
          left: 0;
          right: 0;
          height: 2px;
          background: var(--kpi-accent, linear-gradient(90deg, var(--primary-color, #38bdf8), transparent));
          opacity: var(--gen5w-kpi-accent-opacity, 0);
        }
        .kpi-card:hover {
          transform: translateY(-2px);
        }
        .kpi-label {
          font-size: 10.5px;
          font-weight: 650;
          text-transform: uppercase;
          letter-spacing: 0.06em;
          color: var(--secondary-text-color, #8ba0bc);
        }
        .kpi-val {
          font-size: 24px;
          font-weight: 750;
          margin-top: 5px;
          letter-spacing: -0.02em;
          font-variant-numeric: tabular-nums;
          color: var(--primary-text-color, #f8fafc);
        }
        .kpi-sub { font-size: 12px; color: var(--secondary-text-color, #94a3b8); margin-top: 4px; font-variant-numeric: tabular-nums; }
        .kpi-bar {
          margin-top: 8px;
          height: 4px;
          border-radius: 999px;
          background: var(--divider-color, rgba(148, 163, 184, 0.14));
          overflow: hidden;
        }
        .kpi-bar > span { display: block; height: 100%; border-radius: 999px; }

        .warn { color: var(--warning-color, #fbbf24); }
        .danger { color: var(--error-color, #f87171); }
        .good { color: var(--success-color, #4ade80); }
        .two-col {
          display: grid;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          gap: 16px;
        }
        @media (max-width: 960px) {
          .two-col { grid-template-columns: 1fr; }
        }
        .card-head {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          margin-bottom: 10px;
        }
        .card-title { font-size: 14.5px; font-weight: 700; letter-spacing: -0.01em; color: var(--primary-text-color, #f1f5f9); }
        .legend { display: flex; flex-wrap: wrap; gap: 10px; font-size: 11px; color: var(--secondary-text-color, #8ba0bc); font-variant-numeric: tabular-nums; }
        .lg-dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 4px; vertical-align: middle; }
        .chart-well {
          position: relative;
          background: var(--gen5w-well-bg, var(--secondary-background-color, #16191f));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.13));
          border-radius: 14px;
          padding: 6px 6px 4px;
          transition: border-color 0.16s ease;
        }
        .chart-well:hover { border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 40%, transparent); }
        svg.chart {
          width: 100%;
          height: 215px;
          display: block;
        }
        svg.chart [data-tip] { cursor: pointer; transition: opacity 0.12s ease; }
        svg.chart [data-tip]:hover { opacity: 1 !important; filter: brightness(1.18); }
        .chart-tip {
          position: absolute;
          top: 8px;
          right: 10px;
          background: var(--card-background-color, #111a29);
          border: 1px solid var(--primary-color, #38bdf8);
          border-radius: 8px;
          padding: 4px 9px;
          font-size: 11px;
          color: var(--primary-text-color, #f8fafc);
          pointer-events: none;
          display: none;
          font-variant-numeric: tabular-nums;
          box-shadow: 0 6px 18px rgba(0,0,0,0.42);
          z-index: 5;
          max-width: calc(100% - 24px);
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }

        .tbl-wrap {
          overflow-x: auto;
          max-height: 390px;
          overflow-y: auto;
          border-radius: 12px;
          border: 1px solid var(--divider-color, rgba(148,163,184,0.12));
          background: var(--gen5w-well-bg, var(--secondary-background-color, #16191f));
        }
        table { width: 100%; border-collapse: collapse; font-size: 12.5px; font-variant-numeric: tabular-nums; }
        th {
          text-align: left;
          padding: 9px 10px;
          color: var(--secondary-text-color, #8ba0bc);
          font-size: 10.5px;
          font-weight: 700;
          text-transform: uppercase;
          letter-spacing: 0.05em;
          border-bottom: 1px solid var(--divider-color, rgba(148,163,184,0.18));
          position: sticky;
          top: 0;
          background: var(--gen5w-th-bg, var(--secondary-background-color, #191c22));
          backdrop-filter: var(--gen5w-card-blur, none);
          white-space: nowrap;
          z-index: 2;
        }
        td {
          padding: 8.5px 10px;
          border-bottom: 1px solid var(--divider-color, rgba(148,163,184,0.08));
          white-space: nowrap;
        }
        th.num, td.num { text-align: right; }
        tr.clickable { cursor: pointer; transition: background 0.12s ease; }
        tr.clickable:hover td { background: color-mix(in srgb, var(--primary-color, #38bdf8) 12%, transparent); }
        .row-arrow {
          display: inline-block;
          margin-left: 6px;
          color: var(--primary-color, #38bdf8);
          opacity: 0;
          transform: translateX(-3px);
          transition: opacity 0.14s ease, transform 0.14s ease;
        }
        tr.clickable:hover .row-arrow { opacity: 1; transform: translateX(0); }

        .badge {
          display: inline-block;
          padding: 1.5px 6px;
          border-radius: 999px;
          font-size: 10px;
          font-weight: 700;
          background: color-mix(in srgb, var(--primary-color, #38bdf8) 16%, transparent);
          color: var(--primary-color, #7dd3fc);
          border: 1px solid color-mix(in srgb, var(--primary-color, #38bdf8) 28%, transparent);
          margin-left: 5px;
        }
        .badge.hwy { background: color-mix(in srgb, var(--primary-color, #38bdf8) 16%, transparent); color: var(--primary-color, #7dd3fc); border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 28%, transparent); }
        .badge.city { background: rgba(74,222,128,0.16); color: var(--success-color, #86efac); border-color: rgba(74,222,128,0.28); }
        .chk { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--primary-text-color, #cbd5e1); cursor: pointer; user-select: none; }
        .err {
          background: rgba(239,68,68,0.15);
          border: 1px solid rgba(248,113,113,0.45);
          color: var(--error-color, #fecaca);
          padding: 12px 15px;
          border-radius: 12px;
          font-size: 13px;
        }
        .b12-pill {
          display: inline-flex;
          align-items: center;
          gap: 5px;
          padding: 2.5px 9px;
          border-radius: 999px;
          font-size: 11px;
          font-weight: 700;
          letter-spacing: 0.02em;
        }
        .b12-pill.good { background: rgba(34,197,94,0.16); color: var(--success-color, #4ade80); border: 1px solid rgba(74,222,128,0.34); }
        .b12-pill.warn { background: rgba(245,158,11,0.16); color: var(--warning-color, #fbbf24); border: 1px solid rgba(251,191,36,0.36); }
        .b12-pill.danger { background: rgba(239,68,68,0.18); color: var(--error-color, #f87171); border: 1px solid rgba(248,113,113,0.42); }
        .b12-pill.muted { background: rgba(148,163,184,0.14); color: var(--secondary-text-color, #94a3b8); border: 1px solid rgba(148,163,184,0.24); }
        .b12-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
          gap: 10px;
          margin-top: 10px;
        }
        .b12-tile {
          background: var(--gen5w-well-bg, var(--secondary-background-color, #16191f));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.13));
          border-radius: 11px;
          padding: 9px 11px;
        }
        .b12-t-lbl {
          font-size: 10px;
          font-weight: 650;
          text-transform: uppercase;
          letter-spacing: 0.05em;
          color: var(--secondary-text-color, #8ba0bc);
        }
        .b12-t-val {
          font-size: 16px;
          font-weight: 700;
          margin-top: 3px;
          font-variant-numeric: tabular-nums;
          color: var(--primary-text-color, #f8fafc);
        }
        .b12-t-sub {
          font-size: 11px;
          color: var(--secondary-text-color, #94a3b8);
          margin-top: 2px;
          font-variant-numeric: tabular-nums;
        }
        .b12-reasons {
          margin: 8px 0 0;
          padding-left: 18px;
          font-size: 12.5px;
          color: var(--primary-text-color, #dbe3ee);
          display: flex;
          flex-direction: column;
          gap: 3px;
        }
        .b12-foot {
          margin-top: 8px;
          font-size: 11px;
          color: var(--secondary-text-color, #64748b);
          display: flex;
          flex-wrap: wrap;
          justify-content: space-between;
          gap: 8px;
        }
        @media (prefers-reduced-motion: reduce) {
          *, *::before, *::after { animation: none !important; transition: none !important; }
        }
      </style>
      <div id="root" class="wrap"><div class="card">Loading EV Analytics...</div></div>
    `;
  }

  _updateView() {
    const root = this.shadowRoot.getElementById("root");
    if (!root) return;

    if (this._error) {
      root.innerHTML = `<div class="err">EV Analytics error: ${this._esc(this._error)}</div>`;
      return;
    }
    if (!this._data) {
      root.innerHTML = `<div class="card">${this._loading ? "Loading EV Analytics..." : "No Gen5W vehicle telemetry found yet."}</div>`;
      return;
    }

    const d = this._data;
    const k = d.kpis || {};
    const pr = d.pricing || {};
    const isImp = this._useImperial();
    const isF = this._useFahrenheit();
    const unitLabel =
      this._unitOverride === "auto"
        ? `Units: HA (${isImp ? "mi" : "km"})`
        : `Units: ${isImp ? "US" : "Metric"}`;

    const s12Class =
      k.min_12v_soc != null && k.min_12v_soc < 75
        ? "danger"
        : k.min_12v_soc != null && k.min_12v_soc < 82
        ? "warn"
        : "good";

    const vehSwitcher =
      this._vehicles.length > 1
        ? this._vehicles
            .map(
              (v) => `
          <button class="pill-btn ${v.vehicle_id === this._selectedVid ? "active" : ""}" data-vid="${this._esc(v.vehicle_id)}">
            ${this._esc(v.vehicle_name)}
          </button>`
            )
            .join("")
        : "";

    const rangePills = ["7d", "30d", "90d", "all"]
      .map(
        (rk) => `
      <button class="pill-btn ${this._range === rk ? "active" : ""}" data-range="${rk}">
        ${rk.toUpperCase()}
      </button>`
      )
      .join("");

    const costPerDist =
      k.est_cost_per_mile_cents != null
        ? isImp
          ? `${k.est_cost_per_mile_cents.toFixed(1)}¢/mi`
          : `${(k.est_cost_per_mile_cents * 0.621371192).toFixed(1)}¢/km`
        : "—";

    const whPerDist =
      k.avg_wh_per_mi != null
        ? isImp
          ? `${Math.round(k.avg_wh_per_mi)} Wh/mi`
          : `${Math.round(k.avg_wh_per_mi * 0.621371192)} Wh/km`
        : "—";

    const dailyTotalKwh = (d.daily_charging || []).reduce((acc, r) => acc + (Number(r.total_kwh) || 0), 0);
    const dailyTotalCost = (d.daily_charging || []).reduce((acc, r) => acc + (Number(r.est_cost_usd) || 0), 0);

    root.innerHTML = `
      <div class="topbar">
        <div>
          <div class="title-h">${this._esc(d.vehicle_name)} — EV Data & Analytics</div>
          <div class="sub">
            Rate: ComEd ${pr.current_supply_cents ?? "—"}¢ + ${pr.delivery_cents ?? 7.5}¢ delivery
            (avg effective ${pr.effective_rate_cents ?? "—"}¢/kWh)
            ${this._loading ? " • Refreshing..." : ""}
          </div>
        </div>
        <div class="ctrl-row">
          ${vehSwitcher ? `<div class="seg-track">${vehSwitcher}</div>` : ""}
          <div class="seg-track">${rangePills}</div>
          <button class="pill-btn" id="btn-units">${this._esc(unitLabel)}</button>
          <button class="pill-btn" id="btn-refresh">Refresh</button>
          <button class="pill-btn primary" id="btn-garage">Garage Panel →</button>
        </div>
      </div>

      <div class="kpi-grid">
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#38bdf8,rgba(56,189,248,0.12));">
          <div class="kpi-label">Distance & Stitched Trips</div>
          <div class="kpi-val">${this._fmtDist(k.total_distance_km, 1)}</div>
          <div class="kpi-sub">${k.trip_count || 0} trips (${this._range.toUpperCase()})</div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#22c55e,rgba(34,197,94,0.12));">
          <div class="kpi-label">Weighted Avg Efficiency</div>
          <div class="kpi-val good">${this._fmtEff(k.avg_mi_per_kwh)}</div>
          <div class="kpi-sub">${whPerDist}</div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#0ea5e9,rgba(14,165,233,0.12));">
          <div class="kpi-label">Driving Energy & Est. Cost</div>
          <div class="kpi-val">${k.total_energy_used_kwh != null ? `${Number(k.total_energy_used_kwh).toFixed(1)} kWh` : "—"}</div>
          <div class="kpi-sub">$${Number(k.est_driving_cost_usd || 0).toFixed(2)} • ${costPerDist}</div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#a855f7,rgba(168,85,247,0.12));">
          <div class="kpi-label">Charging Added (In-Pack)</div>
          <div class="kpi-val">+${Number(k.total_energy_added_kwh || 0).toFixed(1)} kWh</div>
          <div class="kpi-sub">
            ${k.charge_count || 0} sessions • $${Number(k.total_charge_cost_usd || 0).toFixed(2)}
            ${k.avg_wall_to_pack_pct != null ? `• ${k.avg_wall_to_pack_pct}% wall→pack` : ""}
          </div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#14b8a6,rgba(20,184,166,0.12));">
          <div class="kpi-label">HV Battery Health & Pack Temp</div>
          <div class="kpi-val">${k.hv_soh != null ? `${k.hv_soh}% SOH` : "—"}</div>
          <div class="kpi-sub">
            Now ${k.hv_soc ?? "—"}% • Pack ${this._fmtTemp(k.pack_temp_min_c, 0)} – ${this._fmtTemp(k.pack_temp_max_c, 0)}
          </div>
          <div class="kpi-bar"><span style="width:${Math.max(0, Math.min(100, Number(k.hv_soc) || 0))}%;background:linear-gradient(90deg,#0d9488,#2dd4bf);"></span></div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#f59e0b,rgba(245,158,11,0.12));">
          <div class="kpi-label" style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
            <span>12V Auxiliary Battery</span>
            ${this._render12vVerdictBadge(d.battery_12v)}
          </div>
          <div class="kpi-val ${s12Class}">
            ${k.current_12v_soc != null ? `${k.current_12v_soc}%` : "—"}
            ${k.bvm02_voltage_v != null ? `<span style="font-size:15px;font-weight:650;color:#38bdf8;margin-left:6px;">${Number(k.bvm02_voltage_v).toFixed(2)}V</span>` : ""}
          </div>
          <div class="kpi-sub">
            Period low: <b class="${s12Class}">${k.min_12v_soc != null ? `${k.min_12v_soc}%` : "—"}</b>
            ${k.bvm02_resting_ocv_v != null ? ` • OCV ${Number(k.bvm02_resting_ocv_v).toFixed(2)}V` : " (watch <75%)"}
          </div>
          <div class="kpi-bar"><span style="width:${Math.max(0, Math.min(100, Number(k.current_12v_soc) || 0))}%;background:${k.min_12v_soc != null && k.min_12v_soc < 75 ? "#f87171" : "linear-gradient(90deg,#d97706,#fbbf24)"};"></span></div>
        </div>
      </div>

      ${this._render12vHealthCard(d.battery_12v)}

      <div class="two-col">
        <div class="card">
          <div class="card-head">
            <div class="card-title">Efficiency Over Time (Per Stitched Trip)</div>
            <div class="legend">
              <span><span class="lg-dot" style="background:#38bdf8;"></span>Trip ${isImp ? "mi/kWh" : "km/kWh"}</span>
              <span><span class="lg-dot" style="background:#fbbf24;"></span>Rolling Avg</span>
            </div>
          </div>
          <div class="chart-well">
            <div class="chart-tip"></div>
            ${this._renderEfficiencyTrendSvg(d.trips || [])}
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <div class="card-title">Efficiency vs. Outside Temperature</div>
            <div class="legend">
              <span><span class="lg-dot" style="background:#38bdf8;"></span>Highway (≥55 mph)</span>
              <span><span class="lg-dot" style="background:#4ade80;"></span>City / Mixed</span>
              <span><span class="lg-dot" style="background:#f59e0b;"></span>Trend</span>
            </div>
          </div>
          <div class="chart-well">
            <div class="chart-tip"></div>
            ${this._renderTempScatterSvg(d.temp_scatter || [])}
          </div>
        </div>
      </div>

      <div class="two-col">
        <div class="card">
          ${this._render12vChartSection(d)}
        </div>

        <div class="card">
          <div class="card-head">
            <div class="card-title">HV Pack Min Temp vs. Outside Temp</div>
            <div class="legend">
              <span><span class="lg-dot" style="background:#38bdf8;"></span>Pack Min (${isF ? "°F" : "°C"})</span>
              <span><span class="lg-dot" style="background:#94a3b8;"></span>Outside (${isF ? "°F" : "°C"})</span>
            </div>
          </div>
          <div class="chart-well">
            <div class="chart-tip"></div>
            ${this._renderTempHealthSvg(d.health_series || [])}
          </div>
        </div>
      </div>

      <div class="two-col">
        <div class="card">
          <div class="card-head">
            <div class="card-title">Household EV Charging (Emporia Wall kWh)</div>
            <div class="legend">
              <span><span class="lg-dot" style="background:#38bdf8;"></span>Black EV</span>
              <span><span class="lg-dot" style="background:#a855f7;"></span>White EV</span>
              <span>Total: ${dailyTotalKwh.toFixed(1)} kWh (~$${dailyTotalCost.toFixed(2)})</span>
            </div>
          </div>
          <div class="chart-well">
            <div class="chart-tip"></div>
            ${this._renderDailyChargingSvg(d.daily_charging || [])}
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <div class="card-title">Stitched Charging Sessions (${(d.charges || []).length})</div>
            <div class="sub">Click any row to inspect session in Garage Panel</div>
          </div>
          <div class="tbl-wrap">
            ${this._renderChargeTable(d.charges || [])}
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">Stitched Trip Log (${(d.trips || []).length})</div>
            <div class="sub">Contiguous 30-min rotated segments are merged automatically. Click any row for 1 Hz curves &amp; GPS route.</div>
          </div>
          <label class="chk">
            <input id="chk-short" type="checkbox" ${this._includeShort ? "checked" : ""} />
            Show &lt;0.3 mi shuffles
          </label>
        </div>
        <div class="tbl-wrap">
          ${this._renderTripTable(d.trips || [])}
        </div>
      </div>
    `;

    root.querySelectorAll("[data-vid]").forEach((btn) => {
      btn.onclick = () => {
        this._selectedVid = btn.dataset.vid;
        this._writeSaved("gen5w_analytics_vid", this._selectedVid);
        this._loadAnalytics();
      };
    });
    root.querySelectorAll("[data-range]").forEach((btn) => {
      btn.onclick = () => {
        this._range = btn.dataset.range;
        this._writeSaved("gen5w_analytics_range", this._range);
        this._loadAnalytics();
      };
    });
    root.querySelectorAll("[data-b12mode]").forEach((btn) => {
      btn.onclick = () => {
        this._b12ChartMode = btn.dataset.b12mode;
        this._writeSaved("gen5w_b12_chart_mode", this._b12ChartMode);
        this._updateView();
      };
    });
    const unitBtn = root.querySelector("#btn-units");
    if (unitBtn) unitBtn.onclick = () => this._cycleUnits();
    const refBtn = root.querySelector("#btn-refresh");
    if (refBtn) refBtn.onclick = () => this._loadAll();
    const garBtn = root.querySelector("#btn-garage");
    if (garBtn) garBtn.onclick = () => this._openInGarage("");
    const chkShort = root.querySelector("#chk-short");
    if (chkShort) {
      chkShort.onchange = (e) => {
        this._includeShort = !!e.target.checked;
        this._loadAnalytics();
      };
    }
    root.querySelectorAll("tr[data-sid]").forEach((tr) => {
      tr.onclick = () => this._openInGarage(tr.dataset.sid);
    });
    root.querySelectorAll(".chart-well").forEach((well) => {
      const tip = well.querySelector(".chart-tip");
      if (!tip) return;
      well.onmousemove = (ev) => {
        const target = ev.target && ev.target.closest ? ev.target.closest("[data-tip]") : null;
        if (target && target.dataset.tip) {
          tip.textContent = target.dataset.tip;
          tip.style.display = "block";
        } else {
          tip.style.display = "none";
        }
      };
      well.onmouseleave = () => {
        tip.style.display = "none";
      };
    });
  }

  _renderEfficiencyTrendSvg(tripsDesc) {
    const isImp = this._useImperial();
    const scale = isImp ? 1.0 : 1.0 / 0.621371192;
    const unit = isImp ? "mi/kWh" : "km/kWh";
    const pts = [...tripsDesc]
      .reverse()
      .filter((t) => t.mi_per_kwh != null)
      .slice(-30);
    if (pts.length === 0) {
      return `<svg class="chart" viewBox="0 0 520 200"><text x="260" y="105" fill="#64748b" font-size="13" text-anchor="middle">No efficiency trips in this timeframe</text></svg>`;
    }
    const vals = pts.map((p) => Number(p.mi_per_kwh) * scale);
    const maxV = Math.max(4.0 * scale, ...vals) * 1.12;
    const padL = 38, padR = 14, padT = 16, padB = 26;
    const w = 520 - padL - padR;
    const h = 200 - padT - padB;
    const step = w / Math.max(1, pts.length);
    const barW = Math.max(4, Math.min(22, step * 0.64));

    const yFor = (v) => padT + h - (Math.max(0, v) / maxV) * h;

    // Horizontal gridlines
    const ticks = [0, maxV * 0.33, maxV * 0.66, maxV * 0.95];
    const grid = ticks
      .map((tv) => {
        const y = yFor(tv).toFixed(1);
        return `<line x1="${padL}" y1="${y}" x2="${520 - padR}" y2="${y}" stroke="rgba(148,163,184,0.14)" stroke-width="1" />
                <text x="${padL - 5}" y="${Number(y) + 4}" fill="#94a3b8" font-size="10" text-anchor="end">${tv.toFixed(1)}</text>`;
      })
      .join("");

    const bars = pts
      .map((p, i) => {
        const v = vals[i];
        const x = padL + i * step + (step - barW) / 2;
        const y = yFor(v);
        const bh = Math.max(2, padT + h - y);
        const tip = `${this._fmtDateTime(p.started_ms)} • ${v.toFixed(2)} ${unit} • ${this._fmtDist(p.distance_km, 1)} • Out ${this._fmtTemp(p.avg_outside_temp_c, 0)}`;
        return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="3.5" fill="url(#eff-bar-grad)" fill-opacity="0.88" data-tip="${this._esc(tip)}"></rect>`;
      })
      .join("");

    // 4-trip moving average polyline
    const avgPts = vals
      .map((_, i) => {
        const start = Math.max(0, i - 3);
        const slice = vals.slice(start, i + 1);
        const avg = slice.reduce((a, b) => a + b, 0) / slice.length;
        const x = padL + i * step + step / 2;
        return `${x.toFixed(1)},${yFor(avg).toFixed(1)}`;
      })
      .join(" ");

    const firstLbl = new Date(pts[0].started_ms).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });
    const lastLbl = new Date(pts[pts.length - 1].started_ms).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });

    return `
      <svg class="chart" viewBox="0 0 520 200">
        <defs>
          <linearGradient id="eff-bar-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.95" />
            <stop offset="100%" stop-color="#0284c7" stop-opacity="0.32" />
          </linearGradient>
        </defs>
        ${grid}
        ${bars}
        ${pts.length >= 2 ? `<polyline fill="none" stroke="#fbbf24" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" points="${avgPts}" />` : ""}
        <text x="${padL}" y="194" fill="#94a3b8" font-size="10">${firstLbl}</text>
        <text x="${520 - padR}" y="194" fill="#94a3b8" font-size="10" text-anchor="end">${lastLbl}</text>
      </svg>`;
  }

  _renderTempScatterSvg(points) {
    const isImp = this._useImperial();
    const isF = this._useFahrenheit();
    const eScale = isImp ? 1.0 : 1.0 / 0.621371192;
    const eUnit = isImp ? "mi/kWh" : "km/kWh";
    const tUnit = isF ? "°F" : "°C";
    if (!points || points.length === 0) {
      return `<svg class="chart" viewBox="0 0 520 200"><text x="260" y="105" fill="#64748b" font-size="13" text-anchor="middle">No trips with valid ambient temperature yet</text></svg>`;
    }

    const xs = points.map((p) => this._tempVal(p.temp_c));
    const ys = points.map((p) => Number(p.mi_per_kwh) * eScale);
    let minX = Math.min(...xs) - 5;
    let maxX = Math.max(...xs) + 5;
    if (maxX - minX < 15) {
      minX -= 8;
      maxX += 8;
    }
    const minY = Math.max(0, Math.min(...ys) - 0.4);
    const maxY = Math.max(minY + 1.2, Math.max(...ys) + 0.4);

    const padL = 38, padR = 16, padT = 16, padB = 28;
    const w = 520 - padL - padR;
    const h = 200 - padT - padB;
    const xFor = (v) => padL + ((v - minX) / (maxX - minX)) * w;
    const yFor = (v) => padT + h - ((v - minY) / (maxY - minY)) * h;

    const yGrid = [minY, (minY + maxY) / 2, maxY]
      .map((tv) => {
        const y = yFor(tv).toFixed(1);
        return `<line x1="${padL}" y1="${y}" x2="${520 - padR}" y2="${y}" stroke="rgba(148,163,184,0.14)" />
                <text x="${padL - 5}" y="${Number(y) + 4}" fill="#94a3b8" font-size="10" text-anchor="end">${tv.toFixed(1)}</text>`;
      })
      .join("");

    // Linear regression trendline if >= 3 points with temperature spread
    let trendLine = "";
    if (points.length >= 3) {
      const mx = xs.reduce((a, b) => a + b, 0) / xs.length;
      const my = ys.reduce((a, b) => a + b, 0) / ys.length;
      let num = 0, den = 0;
      for (let i = 0; i < xs.length; i++) {
        num += (xs[i] - mx) * (ys[i] - my);
        den += (xs[i] - mx) * (xs[i] - mx);
      }
      if (den > 1.0) {
        const slope = num / den;
        const intercept = my - slope * mx;
        const x1 = minX + 1, x2 = maxX - 1;
        const y1 = Math.max(minY, Math.min(maxY, slope * x1 + intercept));
        const y2 = Math.max(minY, Math.min(maxY, slope * x2 + intercept));
        trendLine = `<line x1="${xFor(x1).toFixed(1)}" y1="${yFor(y1).toFixed(1)}" x2="${xFor(x2).toFixed(1)}" y2="${yFor(y2).toFixed(1)}" stroke="#f59e0b" stroke-width="1.8" stroke-dasharray="5 4" />`;
      }
    }

    const dots = points
      .map((p, i) => {
        const cx = xFor(xs[i]).toFixed(1);
        const cy = yFor(ys[i]).toFixed(1);
        const r = Math.max(4, Math.min(8, 3.2 + Math.sqrt(Number(p.distance_mi) || 1) * 0.8)).toFixed(1);
        const col = p.speed_class === "highway" ? "#38bdf8" : "#4ade80";
        const tip = `${this._fmtDateTime(p.t)} • ${xs[i].toFixed(0)}${tUnit} • ${ys[i].toFixed(2)} ${eUnit} • ${Number(p.distance_mi).toFixed(1)} mi (max ${p.max_speed_mph} mph)`;
        return `<circle cx="${cx}" cy="${cy}" r="${r}" fill="${col}" fill-opacity="0.84" stroke="#070b12" stroke-width="1.2" data-tip="${this._esc(tip)}"></circle>`;
      })
      .join("");

    return `
      <svg class="chart" viewBox="0 0 520 200">
        ${yGrid}
        ${trendLine}
        ${dots}
        <text x="${padL}" y="194" fill="#94a3b8" font-size="10">${minX.toFixed(0)}${tUnit}</text>
        <text x="${padL + w / 2}" y="194" fill="#94a3b8" font-size="10" text-anchor="middle">${((minX + maxX) / 2).toFixed(0)}${tUnit}</text>
        <text x="${520 - padR}" y="194" fill="#94a3b8" font-size="10" text-anchor="end">${maxX.toFixed(0)}${tUnit}</text>
      </svg>`;
  }

  _render12vVerdictBadge(b12) {
    if (!b12 || !b12.verdict) return "";
    const v = String(b12.verdict);
    const cls =
      v === "Check battery" ? "danger" : v === "Watch" ? "warn" : v === "Normal" ? "good" : "muted";
    return `<span class="b12-pill ${cls}">${this._esc(v)}</span>`;
  }

  _render12vHealthCard(b12) {
    if (!b12) return "";
    const ibs = b12.ibs || {};
    const bvm = b12.bvm02 || {};
    const hasBvm = !!b12.bvm02_available;
    const verdict = String(b12.verdict || "No data");
    const vCls =
      verdict === "Check battery" ? "danger" : verdict === "Watch" ? "warn" : verdict === "Normal" ? "good" : "muted";

    const ibsStatusBadge = b12.ibs_fault
      ? `<span class="b12-pill danger">IBS Fault</span>`
      : `<span class="b12-pill good">IBS OK</span>`;
    const bvmBadge = hasBvm
      ? `<span class="b12-pill good">BVM02 24/7 Active (${bvm.sample_count || 0} pts)</span>`
      : `<span class="b12-pill muted">IBS Only</span>`;
    const provBadge =
      b12.provisional && (ibs.drive_count || 0) > 0
        ? `<span class="b12-pill muted">Provisional (${ibs.span_days || 0}d / ${ibs.baseline_days || 14}d baseline)</span>`
        : "";

    const fmtPair = (val, base, suffix, signed = false) => {
      if (val == null) return "—";
      const s = signed && Number(val) > 0 ? `+${Number(val).toFixed(2)}` : Number(val).toFixed(suffix === "%" ? 0 : 1);
      return `${s}${suffix}`;
    };
    const fmtBase = (base, suffix, signed = false) => {
      if (base == null) return "Learning baseline";
      const s = signed && Number(base) > 0 ? `+${Number(base).toFixed(2)}` : Number(base).toFixed(suffix === "%" ? 0 : 1);
      return `Usual: ${s}${suffix}`;
    };

    const tiles = [
      {
        lbl: "Parked Drain (7d)",
        val: fmtPair(ibs.parked_drain_7d_pct_day, ibs.parked_drain_baseline_pct_day, "%/day"),
        sub: fmtBase(ibs.parked_drain_baseline_pct_day, "%/day"),
        cls: ibs.parked_drain_7d_pct_day != null && ibs.parked_drain_7d_pct_day > 5 ? "warn" : "",
      },
      {
        lbl: "Charge Acceptance (7d)",
        val:
          ibs.acceptance_7d_pts_10m != null
            ? `${Number(ibs.acceptance_7d_pts_10m) >= 0 ? "+" : ""}${Number(ibs.acceptance_7d_pts_10m).toFixed(2)} pts/10m`
            : "—",
        sub: fmtBase(ibs.acceptance_baseline_pts_10m, " pts/10m", true),
        cls: "",
      },
      {
        lbl: "Long-Drive Ceiling",
        val: ibs.ceiling_7d_pct != null ? `${Number(ibs.ceiling_7d_pct).toFixed(0)}%` : "—",
        sub: fmtBase(ibs.ceiling_baseline_pct, "%"),
        cls: "",
      },
      {
        lbl: "ICCU / Collapses",
        val: `${ibs.non_recovery_drives_7d || 0} / ${ibs.collapses_30d || 0}`,
        sub: `Non-recovery (7d) • Collapses (30d)`,
        cls: (ibs.non_recovery_drives_7d || 0) >= 2 || (ibs.collapses_30d || 0) >= 1 ? "danger" : "",
      },
    ];

    if (hasBvm) {
      const ocvCls =
        bvm.resting_ocv_min_7d_v != null && bvm.resting_ocv_min_7d_v < (bvm.is_24v ? 23.6 : 11.8)
          ? "danger"
          : bvm.resting_ocv_min_7d_v != null && bvm.resting_ocv_min_7d_v < (bvm.is_24v ? 24.2 : 12.1)
          ? "warn"
          : "good";
      const driftTxt =
        bvm.ibs_vs_ocv_drift_pts != null
          ? ` • IBS ${bvm.ibs_vs_ocv_drift_pts >= 0 ? "+" : ""}${Number(bvm.ibs_vs_ocv_drift_pts).toFixed(0)} pts`
          : "";
      tiles.push({
        lbl: "Resting OCV (BVM02 7d)",
        val: bvm.resting_ocv_7d_v != null ? `${Number(bvm.resting_ocv_7d_v).toFixed(2)} V` : "—",
        sub:
          (bvm.resting_ocv_min_7d_v != null ? `Min ${Number(bvm.resting_ocv_min_7d_v).toFixed(2)}V` : "Cold-soak ≥1h") +
          driftTxt,
        cls: ocvCls,
      });
      const topupCls =
        (bvm.topups_24h || 0) >= 6 || (bvm.topups_per_day_7d || 0) >= 4
          ? "danger"
          : (bvm.topups_24h || 0) >= 3 || (bvm.topups_per_day_7d || 0) >= 2
          ? "warn"
          : "";
      tiles.push({
        lbl: "Parked ICCU Top-Ups",
        val: `${bvm.topups_24h || 0} (24h) / ${bvm.topups_7d || 0} (7d)`,
        sub:
          bvm.topups_per_day_7d != null
            ? `${Number(bvm.topups_per_day_7d).toFixed(1)} pulses/day ≥${bvm.is_24v ? "27.6" : "13.8"}V`
            : `Pulses ≥${bvm.is_24v ? "27.6" : "13.8"}V while parked`,
        cls: topupCls,
      });
      tiles.push({
        lbl: "Drive Charging Voltage",
        val: bvm.drive_charge_v_median != null ? `${Number(bvm.drive_charge_v_median).toFixed(2)} V` : "—",
        sub:
          bvm.drive_charge_v_min != null && bvm.drive_charge_v_max != null
            ? `Range ${Number(bvm.drive_charge_v_min).toFixed(2)}–${Number(bvm.drive_charge_v_max).toFixed(2)}V`
            : "ICCU/LDC while driving",
        cls:
          bvm.drive_charge_v_median != null && bvm.drive_charge_v_median < (bvm.is_24v ? 24.9 : 12.45)
            ? "danger"
            : bvm.drive_charge_v_median != null && bvm.drive_charge_v_median < (bvm.is_24v ? 25.3 : 12.65)
            ? "warn"
            : "",
      });
      tiles.push({
        lbl: "BVM02 Live / Sync",
        val:
          (bvm.live_voltage_v != null ? `${Number(bvm.live_voltage_v).toFixed(2)} V` : "—") +
          (bvm.live_temp_c != null ? ` • ${this._fmtTemp(bvm.live_temp_c, 0)}` : ""),
        sub: bvm.synced_at_ms ? `Synced ${this._fmtDateTime(bvm.synced_at_ms)}` : "Waiting for sync",
        cls: "",
      });
    }

    const reasonsHtml = (b12.reasons || [])
      .map((r) => `<li>${this._esc(r)}</li>`)
      .join("");

    return `
      <div class="card">
        <div class="card-head">
          <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;">
            <div class="card-title">12V Battery Health &amp; Diagnostics</div>
            <span class="b12-pill ${vCls}">${this._esc(verdict)}</span>
            ${ibsStatusBadge}
            ${bvmBadge}
            ${provBadge}
          </div>
          <div class="sub">${ibs.drive_count || 0} drives • ${ibs.park_count || 0} parks analyzed</div>
        </div>
        ${reasonsHtml ? `<ul class="b12-reasons">${reasonsHtml}</ul>` : ""}
        <div class="b12-grid">
          ${tiles
            .map(
              (t) => `
            <div class="b12-tile">
              <div class="b12-t-lbl">${this._esc(t.lbl)}</div>
              <div class="b12-t-val ${t.cls}">${this._esc(t.val)}</div>
              <div class="b12-t-sub">${this._esc(t.sub)}</div>
            </div>`
            )
            .join("")}
        </div>
        <div class="b12-foot">
          <span>${this._esc(b12.attribution || "")}</span>
          ${ibs.saver_12v != null ? `<span>Aux Battery Saver+: <b>${ibs.saver_12v ? "Enabled" : "Disabled"}</b></span>` : ""}
        </div>
      </div>`;
  }

  _render12vChartSection(d) {
    const b12 = d.battery_12v || {};
    const bvm = b12.bvm02 || {};
    const hasBvmSeries = !!(b12.bvm02_available && bvm.voltage_series && bvm.voltage_series.length >= 2);
    const activeMode =
      hasBvmSeries && (this._b12ChartMode === "bvm02" || this._b12ChartMode === "auto") ? "bvm02" : "ibs";

    const toggleHtml = hasBvmSeries
      ? `<div class="seg-track">
           <button class="pill-btn ${activeMode === "bvm02" ? "active" : ""}" data-b12mode="bvm02">24/7 Voltage (BVM02)</button>
           <button class="pill-btn ${activeMode === "ibs" ? "active" : ""}" data-b12mode="ibs">IBS Min SoC %</button>
         </div>`
      : "";

    if (activeMode === "bvm02") {
      const threshTopup = bvm.is_24v ? "27.6V" : "13.8V";
      const threshLow = bvm.is_24v ? "24.2V" : "12.1V";
      return `
        <div class="card-head">
          <div class="card-title">24/7 12V Terminal Voltage (BVM02)</div>
          <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;">
            ${toggleHtml}
            <div class="legend">
              <span><span class="lg-dot" style="background:#38bdf8;"></span>Voltage</span>
              <span><span class="lg-dot" style="background:#fbbf24;"></span>ICCU Top-Up (≥${threshTopup})</span>
              <span><span class="lg-dot" style="background:#f87171;"></span>Low Rest (${threshLow})</span>
            </div>
          </div>
        </div>
        <div class="chart-well">
          <div class="chart-tip"></div>
          ${this._renderBvm02VoltageSvg(bvm)}
        </div>`;
    }

    return `
      <div class="card-head">
        <div class="card-title">12V Auxiliary Min SoC Trend</div>
        <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;">
          ${toggleHtml}
          <div class="legend">
            <span><span class="lg-dot" style="background:#f59e0b;"></span>Session Min 12V %</span>
            <span><span class="lg-dot" style="background:#f87171;"></span>75% Watch Line</span>
          </div>
        </div>
      </div>
      <div class="chart-well">
        <div class="chart-tip"></div>
        ${this._render12vTrendSvg(d.health_series || [])}
      </div>`;
  }

  _renderBvm02VoltageSvg(bvm) {
    const pts = (bvm && bvm.voltage_series) || [];
    if (pts.length < 2) {
      return `<svg class="chart" viewBox="0 0 520 200"><text x="260" y="105" fill="#64748b" font-size="13" text-anchor="middle">Waiting for 24/7 BVM02 history samples</text></svg>`;
    }
    const scale = bvm.is_24v ? 2.0 : 1.0;
    const vals = pts.map((p) => Number(p.v));
    const tMin = Number(pts[0].t);
    const tMax = Math.max(tMin + 60_000, Number(pts[pts.length - 1].t));
    const minY = Math.min(11.4 * scale, Math.floor((Math.min(...vals) - 0.2 * scale) * 5) / 5);
    const maxY = Math.max(14.8 * scale, Math.ceil((Math.max(...vals) + 0.2 * scale) * 5) / 5);

    const padL = 42, padR = 14, padT = 16, padB = 26;
    const w = 520 - padL - padR;
    const h = 200 - padT - padB;
    const xFor = (t) => padL + ((Number(t) - tMin) / (tMax - tMin)) * w;
    const yFor = (v) => padT + h - ((Math.max(minY, Math.min(maxY, Number(v))) - minY) / (maxY - minY)) * h;

    const topupY = yFor(13.8 * scale).toFixed(1);
    const lowY = yFor(12.1 * scale).toFixed(1);
    const midV = (12.6 * scale);
    const midY = yFor(midV).toFixed(1);

    const poly = pts.map((p) => `${xFor(p.t).toFixed(1)},${yFor(p.v).toFixed(1)}`).join(" ");
    const area = `${xFor(pts[0].t).toFixed(1)},${(padT + h).toFixed(1)} ${poly} ${xFor(pts[pts.length - 1].t).toFixed(1)},${(padT + h).toFixed(1)}`;

    // Highlight discrete parked ICCU top-up pulses
    const topupMarkers = ((bvm.topup_events || [])).map((ev) => {
      const cx = xFor(ev.start_ms);
      if (cx < padL || cx > 520 - padR) return "";
      const cy = yFor(ev.peak_v);
      const tip = `${this._fmtDateTime(ev.start_ms)} • Parked ICCU Top-Up • Peak ${Number(ev.peak_v).toFixed(2)}V (~${ev.duration_min}m)`;
      return `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4.3" fill="#fbbf24" stroke="#070b12" stroke-width="1.2" data-tip="${this._esc(tip)}"></circle>`;
    }).join("");

    // Interactive hover points (cap visual circles to keep SVG crisp)
    const stride = Math.max(1, Math.floor(pts.length / 90));
    const hoverDots = pts
      .filter((_, idx) => idx % stride === 0 || idx === pts.length - 1)
      .map((p) => {
        const mode = p.topup ? "Parked Top-Up" : p.parked ? "Parked" : "Driving/Charging";
        const tStr = p.temp_c != null ? ` • ${this._fmtTemp(p.temp_c, 0)}` : "";
        const tip = `${this._fmtDateTime(p.t)} • ${Number(p.v).toFixed(2)}V (${mode})${tStr}`;
        return `<circle cx="${xFor(p.t).toFixed(1)}" cy="${yFor(p.v).toFixed(1)}" r="3.2" fill="#38bdf8" fill-opacity="0.01" data-tip="${this._esc(tip)}"></circle>`;
      })
      .join("");

    const firstLbl = new Date(tMin).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });
    const lastLbl = new Date(tMax).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });

    return `
      <svg class="chart" viewBox="0 0 520 200">
        <defs>
          <linearGradient id="bvm02-v-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.24" />
            <stop offset="100%" stop-color="#38bdf8" stop-opacity="0.01" />
          </linearGradient>
        </defs>
        <line x1="${padL}" y1="${topupY}" x2="${520 - padR}" y2="${topupY}" stroke="#fbbf24" stroke-width="1.1" stroke-dasharray="4 3" />
        <line x1="${padL}" y1="${midY}" x2="${520 - padR}" y2="${midY}" stroke="rgba(148,163,184,0.14)" />
        <line x1="${padL}" y1="${lowY}" x2="${520 - padR}" y2="${lowY}" stroke="#f87171" stroke-width="1.2" stroke-dasharray="4 3" />
        <text x="${padL - 5}" y="${Number(topupY) + 4}" fill="#fbbf24" font-size="9.5" text-anchor="end">${(13.8 * scale).toFixed(1)}V</text>
        <text x="${padL - 5}" y="${Number(midY) + 4}" fill="#94a3b8" font-size="9.5" text-anchor="end">${midV.toFixed(1)}V</text>
        <text x="${padL - 5}" y="${Number(lowY) + 4}" fill="#f87171" font-size="9.5" text-anchor="end">${(12.1 * scale).toFixed(1)}V</text>
        <polygon fill="url(#bvm02-v-grad)" points="${area}" />
        <polyline fill="none" stroke="#38bdf8" stroke-width="1.8" stroke-linejoin="round" points="${poly}" />
        ${hoverDots}
        ${topupMarkers}
        <text x="${padL}" y="194" fill="#94a3b8" font-size="10">${firstLbl}</text>
        <text x="${520 - padR}" y="194" fill="#94a3b8" font-size="10" text-anchor="end">${lastLbl}</text>
      </svg>`;
  }

  _render12vTrendSvg(series) {
    const pts = (series || []).filter((p) => p.min_12v_soc != null);
    if (pts.length < 2) {
      return `<svg class="chart" viewBox="0 0 520 200"><text x="260" y="105" fill="#64748b" font-size="13" text-anchor="middle">Need at least 2 sessions for 12V trend</text></svg>`;
    }
    const vals = pts.map((p) => Number(p.min_12v_soc));
    const minY = Math.min(70, Math.floor((Math.min(...vals) - 3) / 5) * 5);
    const maxY = 100;
    const padL = 38, padR = 14, padT = 16, padB = 26;
    const w = 520 - padL - padR;
    const h = 200 - padT - padB;
    const xFor = (i) => padL + (i / (pts.length - 1)) * w;
    const yFor = (v) => padT + h - ((Math.max(minY, Math.min(maxY, v)) - minY) / (maxY - minY)) * h;

    const watchY = yFor(75).toFixed(1);
    const poly = vals.map((v, i) => `${xFor(i).toFixed(1)},${yFor(v).toFixed(1)}`).join(" ");
    const area = `${padL},${(padT + h).toFixed(1)} ${poly} ${(padL + w).toFixed(1)},${(padT + h).toFixed(1)}`;
    const dots = pts
      .map((p, i) => {
        const col = vals[i] < 75 ? "#f87171" : vals[i] < 82 ? "#fbbf24" : "#4ade80";
        const tip = `${this._fmtDateTime(p.t)} (${p.kind}) • Min 12V: ${vals[i]}%`;
        return `<circle cx="${xFor(i).toFixed(1)}" cy="${yFor(vals[i]).toFixed(1)}" r="3.6" fill="${col}" stroke="#070b12" stroke-width="1.1" data-tip="${this._esc(tip)}"></circle>`;
      })
      .join("");

    const firstLbl = new Date(pts[0].t).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });
    const lastLbl = new Date(pts[pts.length - 1].t).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });

    return `
      <svg class="chart" viewBox="0 0 520 200">
        <defs>
          <linearGradient id="v12-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#f59e0b" stop-opacity="0.22" />
            <stop offset="100%" stop-color="#f59e0b" stop-opacity="0.01" />
          </linearGradient>
        </defs>
        <line x1="${padL}" y1="${yFor(100).toFixed(1)}" x2="${520 - padR}" y2="${yFor(100).toFixed(1)}" stroke="rgba(148,163,184,0.14)" />
        <line x1="${padL}" y1="${yFor(85).toFixed(1)}" x2="${520 - padR}" y2="${yFor(85).toFixed(1)}" stroke="rgba(148,163,184,0.14)" />
        <line x1="${padL}" y1="${watchY}" x2="${520 - padR}" y2="${watchY}" stroke="#f87171" stroke-width="1.3" stroke-dasharray="4 3" />
        <text x="${padL - 5}" y="${yFor(100) + 4}" fill="#94a3b8" font-size="10" text-anchor="end">100%</text>
        <text x="${padL - 5}" y="${yFor(85) + 4}" fill="#94a3b8" font-size="10" text-anchor="end">85%</text>
        <text x="${padL - 5}" y="${Number(watchY) + 4}" fill="#f87171" font-size="10" text-anchor="end">75%</text>
        <polygon fill="url(#v12-grad)" points="${area}" />
        <polyline fill="none" stroke="#f59e0b" stroke-width="2.1" stroke-linejoin="round" points="${poly}" />
        ${dots}
        <text x="${padL}" y="194" fill="#94a3b8" font-size="10">${firstLbl}</text>
        <text x="${520 - padR}" y="194" fill="#94a3b8" font-size="10" text-anchor="end">${lastLbl}</text>
      </svg>`;
  }

  _renderTempHealthSvg(series) {
    const isF = this._useFahrenheit();
    const tUnit = isF ? "°F" : "°C";
    const pts = (series || []).filter((p) => p.pack_temp_min_c != null || p.outside_temp_c != null);
    if (pts.length < 2) {
      return `<svg class="chart" viewBox="0 0 520 200"><text x="260" y="105" fill="#64748b" font-size="13" text-anchor="middle">Need at least 2 sessions for thermal trend</text></svg>`;
    }
    const allVals = [];
    pts.forEach((p) => {
      if (p.pack_temp_min_c != null) allVals.push(this._tempVal(p.pack_temp_min_c));
      if (p.outside_temp_c != null) allVals.push(this._tempVal(p.outside_temp_c));
    });
    const freezeVal = isF ? 32 : 0;
    const minY = Math.min(freezeVal - 5, Math.min(...allVals) - 4);
    const maxY = Math.max(freezeVal + 10, Math.max(...allVals) + 4);
    const padL = 40, padR = 14, padT = 16, padB = 26;
    const w = 520 - padL - padR;
    const h = 200 - padT - padB;
    const xFor = (i) => padL + (i / (pts.length - 1)) * w;
    const yFor = (v) => padT + h - ((v - minY) / (maxY - minY)) * h;

    const pkPoly = pts
      .map((p, i) => (p.pack_temp_min_c != null ? `${xFor(i).toFixed(1)},${yFor(this._tempVal(p.pack_temp_min_c)).toFixed(1)}` : null))
      .filter(Boolean)
      .join(" ");
    const outPoly = pts
      .map((p, i) => (p.outside_temp_c != null ? `${xFor(i).toFixed(1)},${yFor(this._tempVal(p.outside_temp_c)).toFixed(1)}` : null))
      .filter(Boolean)
      .join(" ");

    const freezeY = yFor(freezeVal).toFixed(1);
    const firstLbl = new Date(pts[0].t).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });
    const lastLbl = new Date(pts[pts.length - 1].t).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });
    const pkCoords = pts
      .map((p, i) => (p.pack_temp_min_c != null ? [xFor(i), yFor(this._tempVal(p.pack_temp_min_c)), p] : null))
      .filter(Boolean);
    const pkArea =
      pkCoords.length >= 2
        ? `${pkCoords[0][0].toFixed(1)},${(padT + h).toFixed(1)} ${pkPoly} ${pkCoords[pkCoords.length - 1][0].toFixed(1)},${(padT + h).toFixed(1)}`
        : "";
    const pkDots = pkCoords
      .map(([cx, cy, p]) => {
        const outStr = p.outside_temp_c != null ? ` • Out ${this._fmtTemp(p.outside_temp_c, 0)}` : "";
        const tip = `${this._fmtDateTime(p.t)} • Pack ${this._fmtTemp(p.pack_temp_min_c, 1)}${outStr}`;
        return `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="3.4" fill="#38bdf8" fill-opacity="0.8" stroke="#070b12" stroke-width="1" data-tip="${this._esc(tip)}"></circle>`;
      })
      .join("");

    return `
      <svg class="chart" viewBox="0 0 520 200">
        <defs>
          <linearGradient id="pack-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.22" />
            <stop offset="100%" stop-color="#38bdf8" stop-opacity="0.01" />
          </linearGradient>
        </defs>
        <line x1="${padL}" y1="${yFor(maxY).toFixed(1)}" x2="${520 - padR}" y2="${yFor(maxY).toFixed(1)}" stroke="rgba(148,163,184,0.12)" />
        <line x1="${padL}" y1="${freezeY}" x2="${520 - padR}" y2="${freezeY}" stroke="rgba(148,163,184,0.38)" stroke-dasharray="4 3" />
        <line x1="${padL}" y1="${yFor(minY).toFixed(1)}" x2="${520 - padR}" y2="${yFor(minY).toFixed(1)}" stroke="rgba(148,163,184,0.12)" />
        <text x="${padL - 5}" y="${yFor(maxY) + 4}" fill="#94a3b8" font-size="10" text-anchor="end">${maxY.toFixed(0)}${tUnit}</text>
        <text x="${padL - 5}" y="${Number(freezeY) + 4}" fill="#cbd5e1" font-size="10" text-anchor="end">${freezeVal}${tUnit}</text>
        <text x="${padL - 5}" y="${yFor(minY) + 4}" fill="#94a3b8" font-size="10" text-anchor="end">${minY.toFixed(0)}${tUnit}</text>
        ${pkArea ? `<polygon fill="url(#pack-grad)" points="${pkArea}" />` : ""}
        ${outPoly ? `<polyline fill="none" stroke="#94a3b8" stroke-width="1.6" stroke-dasharray="4 3" points="${outPoly}" />` : ""}
        ${pkPoly ? `<polyline fill="none" stroke="#38bdf8" stroke-width="2.2" stroke-linejoin="round" points="${pkPoly}" />` : ""}
        ${pkDots}
        <text x="${padL}" y="194" fill="#94a3b8" font-size="10">${firstLbl}</text>
        <text x="${520 - padR}" y="194" fill="#94a3b8" font-size="10" text-anchor="end">${lastLbl}</text>
      </svg>`;
  }

  _renderDailyChargingSvg(days) {
    if (!days || days.length === 0) {
      return `<svg class="chart" viewBox="0 0 520 200"><text x="260" y="105" fill="#64748b" font-size="13" text-anchor="middle">No Emporia charging history in this range</text></svg>`;
    }
    const maxV = Math.max(10, ...days.map((d) => Number(d.total_kwh) || 0)) * 1.15;
    const padL = 38, padR = 14, padT = 16, padB = 26;
    const w = 520 - padL - padR;
    const h = 200 - padT - padB;
    const step = w / days.length;
    const barW = Math.max(5, Math.min(26, step * 0.68));
    const yFor = (v) => padT + h - (Math.max(0, v) / maxV) * h;

    const bars = days
      .map((d, i) => {
        const p = Number(d.primary_kwh) || 0;
        const s = Number(d.secondary_kwh) || 0;
        const x = padL + i * step + (step - barW) / 2;
        const yP = yFor(p);
        const hP = Math.max(0, padT + h - yP);
        const yS = yFor(p + s);
        const hS = Math.max(0, yP - yS);
        const tip = `${d.date} • Black: ${p.toFixed(1)} kWh • White: ${s.toFixed(1)} kWh • Est. $${Number(d.est_cost_usd || 0).toFixed(2)} (@ ${d.avg_rate_cents}¢/kWh)`;
        const showLbl = days.length <= 10 || i === 0 || i === days.length - 1 || i % Math.ceil(days.length / 6) === 0;
        return `
          ${hP > 0 ? `<rect x="${x.toFixed(1)}" y="${yP.toFixed(1)}" width="${barW.toFixed(1)}" height="${hP.toFixed(1)}" rx="2.5" fill="url(#chg-black-grad)" data-tip="${this._esc(tip)}"></rect>` : ""}
          ${hS > 0 ? `<rect x="${x.toFixed(1)}" y="${yS.toFixed(1)}" width="${barW.toFixed(1)}" height="${hS.toFixed(1)}" rx="2.5" fill="url(#chg-white-grad)" data-tip="${this._esc(tip)}"></rect>` : ""}
          ${showLbl ? `<text x="${(x + barW / 2).toFixed(1)}" y="194" fill="#94a3b8" font-size="9.5" text-anchor="middle">${d.label}</text>` : ""}
        `;
      })
      .join("");

    return `
      <svg class="chart" viewBox="0 0 520 200">
        <defs>
          <linearGradient id="chg-black-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.95" />
            <stop offset="100%" stop-color="#0284c7" stop-opacity="0.45" />
          </linearGradient>
          <linearGradient id="chg-white-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#c084fc" stop-opacity="0.95" />
            <stop offset="100%" stop-color="#7e22ce" stop-opacity="0.5" />
          </linearGradient>
        </defs>
        <line x1="${padL}" y1="${yFor(maxV * 0.95).toFixed(1)}" x2="${520 - padR}" y2="${yFor(maxV * 0.95).toFixed(1)}" stroke="rgba(148,163,184,0.12)" />
        <line x1="${padL}" y1="${yFor(maxV * 0.5).toFixed(1)}" x2="${520 - padR}" y2="${yFor(maxV * 0.5).toFixed(1)}" stroke="rgba(148,163,184,0.14)" />
        <line x1="${padL}" y1="${(padT + h).toFixed(1)}" x2="${520 - padR}" y2="${(padT + h).toFixed(1)}" stroke="rgba(148,163,184,0.16)" />
        <text x="${padL - 5}" y="${yFor(maxV * 0.95) + 4}" fill="#94a3b8" font-size="10" text-anchor="end">${(maxV * 0.95).toFixed(0)}</text>
        <text x="${padL - 5}" y="${yFor(maxV * 0.5) + 4}" fill="#94a3b8" font-size="10" text-anchor="end">${(maxV * 0.5).toFixed(0)}</text>
        <text x="${padL - 5}" y="${padT + h + 4}" fill="#94a3b8" font-size="10" text-anchor="end">0</text>
        ${bars}
      </svg>`;
  }

  _renderChargeTable(charges) {
    if (!charges || charges.length === 0) {
      return `<div class="sub">No stitched charging sessions in this timeframe.</div>`;
    }
    return `
      <table>
        <thead>
          <tr>
            <th>Started</th>
            <th>SoC</th>
            <th class="num">Pack +kWh</th>
            <th class="num">Wall kWh</th>
            <th class="num">Eff %</th>
            <th class="num">Peak</th>
            <th class="num">Rate</th>
            <th class="num">Est. Cost</th>
          </tr>
        </thead>
        <tbody>
          ${charges
            .map(
              (c) => `
            <tr class="clickable" data-sid="${this._esc(c.primary_session_id)}">
              <td>${this._fmtDateTime(c.started_ms)}${c.segment_count > 1 ? `<span class="badge">${c.segment_count}×</span>` : ""}</td>
              <td>${c.hv_soc_start != null ? `${c.hv_soc_start}%→${c.hv_soc_end}%` : "—"}</td>
              <td class="num good">+${Number(c.energy_added_kwh || 0).toFixed(1)}</td>
              <td class="num">${c.wall_kwh != null ? `${Number(c.wall_kwh).toFixed(1)}` : "—"}</td>
              <td class="num">${c.wall_to_pack_pct != null ? `${c.wall_to_pack_pct}%` : "—"}</td>
              <td class="num">${c.max_charge_kw ? `${c.max_charge_kw} kW` : "—"}</td>
              <td class="num">${c.avg_rate_cents != null ? `${c.avg_rate_cents}¢` : "—"}</td>
              <td class="num"><b>${c.est_cost_usd != null ? `$${Number(c.est_cost_usd).toFixed(2)}` : "—"}</b><span class="row-arrow">→</span></td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>`;
  }

  _renderTripTable(trips) {
    if (!trips || trips.length === 0) {
      return `<div class="sub">No stitched trips in this timeframe.</div>`;
    }
    return `
      <table>
        <thead>
          <tr>
            <th>Date / Time</th>
            <th class="num">Distance</th>
            <th class="num">Duration</th>
            <th class="num">Efficiency</th>
            <th>SoC</th>
            <th class="num">Used</th>
            <th>Out / Pack</th>
            <th class="num">Max Speed</th>
            <th class="num">12V Min</th>
          </tr>
        </thead>
        <tbody>
          ${trips
            .map(
              (t) => `
            <tr class="clickable" data-sid="${this._esc(t.primary_session_id)}">
              <td>
                ${this._fmtDateTime(t.started_ms)}
                ${t.segment_count > 1 ? `<span class="badge">${t.segment_count}×</span>` : ""}
                <span class="badge ${t.speed_class === "highway" ? "hwy" : "city"}">${t.speed_class === "highway" ? "Hwy" : "City"}</span>
              </td>
              <td class="num"><b>${this._fmtDist(t.distance_km, 1)}</b></td>
              <td class="num">${this._fmtDur(t.duration_sec)}</td>
              <td class="num good"><b>${this._fmtEff(t.mi_per_kwh)}</b></td>
              <td>${t.hv_soc_start != null ? `${t.hv_soc_start}%→${t.hv_soc_end}%` : "—"}</td>
              <td class="num">${Number(t.energy_used_kwh || 0).toFixed(2)} kWh</td>
              <td>${this._fmtTemp(t.avg_outside_temp_c, 0)} / ${this._fmtTemp(t.pack_temp_min_c, 0)}</td>
              <td class="num">${this._fmtSpeedKmh(t.max_speed_kmh)}</td>
              <td class="num ${t.min_12v_soc != null && t.min_12v_soc < 82 ? "warn" : ""}">${t.min_12v_soc != null ? `${t.min_12v_soc}%` : "—"}<span class="row-arrow">→</span></td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>`;
  }

  _esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
}

if (!customElements.get("gen5w-analytics-card")) {
  customElements.define("gen5w-analytics-card", Gen5wAnalyticsCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "gen5w-analytics-card")) {
  window.customCards.push({
    type: "gen5w-analytics-card",
    name: "Gen5W EV Data & Analytics",
    description: "Stitched trips, efficiency vs temperature, charging cost & wall-to-pack efficiency, and 12V/HV battery health.",
  });
}
