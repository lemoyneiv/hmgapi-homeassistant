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
    this._chartDefaults = this._readChartDefaults();
    this._overviewOverrides = { bvm02: {}, analytics: {} };
    this._includeShort = false;
    this._data = null;
    this._loading = false;
    this._error = "";
    this._initialized = false;
    this._modal = {
      open: false,
      kind: "",
      b12Mode: "bvm02",
      range: "30d",
      yMode: "auto",
      yMin: "",
      yMax: "",
      zoomStart: null,
      zoomEnd: null,
      scatterFilter: "all",
      showTopups: true,
      showTemp: false,
      loading: false,
      error: "",
      reqSeq: 0,
      analyticsCache: {},
      bvmSlice: null,
    };
    this._modalPoints = [];
    this._modalMeta = null;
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

  _readChartDefaults() {
    try {
      const raw = window.localStorage.getItem("gen5w_chart_default_ranges");
      if (!raw) return {};
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (_) {
      return {};
    }
  }

  _saveChartDefaults() {
    try {
      window.localStorage.setItem("gen5w_chart_default_ranges", JSON.stringify(this._chartDefaults || {}));
    } catch (_) {}
  }

  _chartDefaultKey(kind, b12Mode) {
    if (kind === "battery_12v") {
      return b12Mode === "ibs" ? "battery_12v_ibs" : "battery_12v_bvm02";
    }
    return kind;
  }

  _getChartDefault(kind, b12Mode) {
    const k = this._chartDefaultKey(kind, b12Mode);
    return (this._chartDefaults && this._chartDefaults[k]) || "";
  }

  _setChartDefault(kind, b12Mode, rangeKey) {
    const k = this._chartDefaultKey(kind, b12Mode);
    if (!this._chartDefaults) this._chartDefaults = {};
    if (rangeKey) {
      this._chartDefaults[k] = String(rangeKey).toLowerCase();
    } else {
      delete this._chartDefaults[k];
    }
    this._saveChartDefaults();
  }

  _dataForOverviewChart(kind) {
    const defRange = this._getChartDefault(kind, kind === "battery_12v" ? "ibs" : "");
    if (defRange && defRange !== this._range && this._overviewOverrides.analytics[defRange]) {
      return this._overviewOverrides.analytics[defRange];
    }
    return this._data;
  }

  async _loadOverviewOverrides() {
    if (!this._selectedVid || !this._data) return;
    const vid = this._selectedVid;
    const defs = this._chartDefaults || {};
    const neededAnalytics = new Set();
    for (const [k, rk] of Object.entries(defs)) {
      if (!rk || k === "battery_12v_bvm02") continue;
      if (rk !== this._range && !this._overviewOverrides.analytics[rk]) {
        neededAnalytics.add(rk);
      }
    }

    const tasks = [];
    for (const rk of neededAnalytics) {
      tasks.push(
        (async () => {
          try {
            const q = `range=${encodeURIComponent(rk)}&include_short=${this._includeShort ? "1" : "0"}`;
            const res = await this._apiFetch(`/api/gen5w/admin/analytics/${encodeURIComponent(vid)}?${q}`);
            const json = await res.json();
            if (this._selectedVid === vid && res.ok && json && json.ok) {
              this._overviewOverrides.analytics[rk] = json;
            }
          } catch (_) {}
        })()
      );
    }

    const bvmDef = defs.battery_12v_bvm02;
    const b12 = this._data.battery_12v || {};
    if (bvmDef && b12.bvm02_available && !this._overviewOverrides.bvm02[bvmDef]) {
      tasks.push(
        (async () => {
          try {
            const params = new URLSearchParams();
            params.set("max_points", "480");
            const span = this._rangeToMs(bvmDef);
            if (span != null) {
              const refEnd = (b12.bvm02 && b12.bvm02.synced_at_ms) || Date.now();
              const endMs = Math.max(Date.now(), refEnd);
              params.set("start_ms", String(Math.round(endMs - span)));
              params.set("end_ms", String(Math.round(endMs)));
            }
            const res = await this._apiFetch(
              `/api/gen5w/admin/analytics/${encodeURIComponent(vid)}/bvm02?${params.toString()}`
            );
            const json = await res.json();
            if (this._selectedVid === vid && res.ok && json && json.ok) {
              this._overviewOverrides.bvm02[bvmDef] = json;
            }
          } catch (_) {}
        })()
      );
    }

    if (tasks.length > 0) {
      await Promise.all(tasks);
      if (this._selectedVid === vid) {
        this._updateView();
      }
    }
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
      this._overviewOverrides.analytics[this._range] = json;
    } catch (err) {
      this._error = String(err);
    } finally {
      this._loading = false;
      this._updateView();
      this._loadOverviewOverrides();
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
          transition: border-color 0.16s ease, box-shadow 0.16s ease;
        }
        .chart-well.expandable { cursor: zoom-in; }
        .chart-well:hover { border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 46%, transparent); }
        .expand-btn {
          background: transparent;
          color: var(--secondary-text-color, #94a3b8);
          border: 1px solid var(--divider-color, rgba(148,163,184,0.22));
          border-radius: 8px;
          padding: 3px 8px;
          font-size: 11px;
          font-weight: 600;
          cursor: pointer;
          display: inline-flex;
          align-items: center;
          gap: 4px;
          transition: color 0.14s ease, border-color 0.14s ease, background 0.14s ease;
        }
        .expand-btn:hover {
          color: var(--primary-text-color, #fff);
          border-color: var(--primary-color, #38bdf8);
          background: color-mix(in srgb, var(--primary-color, #38bdf8) 14%, transparent);
        }
        .card-head-right { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

        /* Full-size interactive chart inspector modal */
        dialog.chart-modal {
          width: min(1240px, 95vw);
          max-width: 95vw;
          max-height: 92vh;
          margin: auto;
          padding: 0;
          border: 1px solid var(--gen5w-card-border, rgba(148,163,184,0.26));
          border-radius: 18px;
          background: var(--card-background-color, #131924);
          color: var(--primary-text-color, #f1f5f9);
          box-shadow: 0 24px 70px rgba(0, 0, 0, 0.68);
          overflow: hidden;
          opacity: 0;
          transform: scale(0.97) translateY(6px);
          transition: opacity 0.18s ease, transform 0.18s ease, display 0.18s allow-discrete, overlay 0.18s allow-discrete;
        }
        dialog.chart-modal[open] {
          display: flex;
          flex-direction: column;
          opacity: 1;
          transform: scale(1) translateY(0);
        }
        @starting-style {
          dialog.chart-modal[open] {
            opacity: 0;
            transform: scale(0.97) translateY(6px);
          }
        }
        dialog.chart-modal::backdrop {
          background: rgba(5, 9, 16, 0.74);
          backdrop-filter: blur(5px);
        }
        .cm-head {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding: 14px 18px;
          border-bottom: 1px solid var(--divider-color, rgba(148,163,184,0.16));
          background: var(--secondary-background-color, #0f1520);
        }
        .cm-title { font-size: 17px; font-weight: 750; letter-spacing: -0.015em; }
        .cm-sub { font-size: 12px; color: var(--secondary-text-color, #94a3b8); margin-top: 2px; font-variant-numeric: tabular-nums; }
        .cm-close {
          background: transparent;
          color: var(--secondary-text-color, #94a3b8);
          border: 1px solid var(--divider-color, rgba(148,163,184,0.25));
          border-radius: 10px;
          width: 34px;
          height: 34px;
          font-size: 18px;
          line-height: 1;
          cursor: pointer;
          display: inline-flex;
          align-items: center;
          justify-content: center;
        }
        .cm-close:hover { color: #fff; border-color: var(--primary-color, #38bdf8); background: rgba(56,189,248,0.14); }
        .cm-toolbar {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding: 10px 18px;
          border-bottom: 1px solid var(--divider-color, rgba(148,163,184,0.12));
          background: rgba(15, 23, 42, 0.35);
        }
        .cm-grp { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
        .cm-lbl { font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--secondary-text-color, #8ba0bc); margin-right: 2px; }
        .cm-num {
          width: 68px;
          background: var(--secondary-background-color, #0d131d);
          color: var(--primary-text-color, #f1f5f9);
          border: 1px solid var(--divider-color, rgba(148,163,184,0.28));
          border-radius: 8px;
          padding: 4px 7px;
          font-size: 12px;
          font-variant-numeric: tabular-nums;
        }
        .cm-num:focus { outline: none; border-color: var(--primary-color, #38bdf8); }
        .cm-body {
          padding: 14px 18px 16px;
          overflow-y: auto;
          display: flex;
          flex-direction: column;
          gap: 12px;
        }
        .cm-stage {
          position: relative;
          background: var(--gen5w-well-bg, var(--secondary-background-color, #0d121b));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.16));
          border-radius: 14px;
          padding: 8px 10px 6px;
          user-select: none;
          touch-action: pan-y;
        }
        svg.cm-svg {
          width: 100%;
          height: clamp(290px, 50vh, 470px);
          display: block;
          cursor: crosshair;
        }
        .cm-readout {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          padding: 8px 12px;
          border-radius: 10px;
          background: var(--secondary-background-color, #0f1520);
          border: 1px solid var(--divider-color, rgba(148,163,184,0.14));
          font-size: 12.5px;
          font-variant-numeric: tabular-nums;
          min-height: 36px;
        }
        .cm-readout-hint { color: var(--secondary-text-color, #8ba0bc); font-size: 11.5px; }
        .cm-stats {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
          gap: 8px;
        }
        .cm-stat {
          background: var(--secondary-background-color, #0f1520);
          border: 1px solid var(--divider-color, rgba(148,163,184,0.13));
          border-radius: 10px;
          padding: 8px 11px;
        }
        .cm-stat-k { font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--secondary-text-color, #8ba0bc); }
        .cm-stat-v { font-size: 15px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
        .cm-loading-overlay {
          position: absolute;
          top: 12px;
          right: 14px;
          background: rgba(15, 23, 42, 0.88);
          border: 1px solid var(--primary-color, #38bdf8);
          color: #7dd3fc;
          font-size: 11px;
          font-weight: 650;
          padding: 3px 9px;
          border-radius: 999px;
          pointer-events: none;
        }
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
      <dialog id="chart-modal" class="chart-modal" aria-label="Interactive Chart Inspector"></dialog>
    `;
    const dlg = this.shadowRoot.getElementById("chart-modal");
    if (dlg) {
      dlg.addEventListener("click", (ev) => {
        if (ev.target === dlg) dlg.close();
      });
      dlg.addEventListener("close", () => {
        this._modal.open = false;
      });
    }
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

    const effDef = this._getChartDefault("eff_trend");
    const effData = this._dataForOverviewChart("eff_trend") || d;
    const scatDef = this._getChartDefault("temp_scatter");
    const scatData = this._dataForOverviewChart("temp_scatter") || d;
    const packDef = this._getChartDefault("pack_temp");
    const packData = this._dataForOverviewChart("pack_temp") || d;
    const chgDef = this._getChartDefault("daily_charging");
    const chgData = this._dataForOverviewChart("daily_charging") || d;

    const dailyTotalKwh = (chgData.daily_charging || []).reduce((acc, r) => acc + (Number(r.total_kwh) || 0), 0);
    const dailyTotalCost = (chgData.daily_charging || []).reduce((acc, r) => acc + (Number(r.est_cost_usd) || 0), 0);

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
            <div class="card-title">Efficiency Over Time (Per Stitched Trip)${effDef ? `<span class="badge" title="Pinned card default">${this._esc(effDef.toUpperCase())}</span>` : ""}</div>
            <div class="card-head-right">
              <div class="legend">
                <span><span class="lg-dot" style="background:#38bdf8;"></span>Trip ${isImp ? "mi/kWh" : "km/kWh"}</span>
                <span><span class="lg-dot" style="background:#fbbf24;"></span>Rolling Avg</span>
              </div>
              <button class="expand-btn" data-expand-chart="eff_trend" title="Open large interactive chart">⤢ Expand</button>
            </div>
          </div>
          <div class="chart-well expandable" data-expand-chart="eff_trend" title="Click to open interactive chart">
            <div class="chart-tip"></div>
            ${this._renderEfficiencyTrendSvg(effData.trips || [])}
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <div class="card-title">Efficiency vs. Outside Temperature${scatDef ? `<span class="badge" title="Pinned card default">${this._esc(scatDef.toUpperCase())}</span>` : ""}</div>
            <div class="card-head-right">
              <div class="legend">
                <span><span class="lg-dot" style="background:#38bdf8;"></span>Highway (≥55 mph)</span>
                <span><span class="lg-dot" style="background:#4ade80;"></span>City / Mixed</span>
                <span><span class="lg-dot" style="background:#f59e0b;"></span>Trend</span>
              </div>
              <button class="expand-btn" data-expand-chart="temp_scatter" title="Open large interactive chart">⤢ Expand</button>
            </div>
          </div>
          <div class="chart-well expandable" data-expand-chart="temp_scatter" title="Click to open interactive chart">
            <div class="chart-tip"></div>
            ${this._renderTempScatterSvg(scatData.temp_scatter || [])}
          </div>
        </div>
      </div>

      <div class="two-col">
        <div class="card">
          ${this._render12vChartSection(d)}
        </div>

        <div class="card">
          <div class="card-head">
            <div class="card-title">HV Pack Min Temp vs. Outside Temp${packDef ? `<span class="badge" title="Pinned card default">${this._esc(packDef.toUpperCase())}</span>` : ""}</div>
            <div class="card-head-right">
              <div class="legend">
                <span><span class="lg-dot" style="background:#38bdf8;"></span>Pack Min (${isF ? "°F" : "°C"})</span>
                <span><span class="lg-dot" style="background:#94a3b8;"></span>Outside (${isF ? "°F" : "°C"})</span>
              </div>
              <button class="expand-btn" data-expand-chart="pack_temp" title="Open large interactive chart">⤢ Expand</button>
            </div>
          </div>
          <div class="chart-well expandable" data-expand-chart="pack_temp" title="Click to open interactive chart">
            <div class="chart-tip"></div>
            ${this._renderTempHealthSvg(packData.health_series || [])}
          </div>
        </div>
      </div>

      <div class="two-col">
        <div class="card">
          <div class="card-head">
            <div class="card-title">Household EV Charging (Emporia Wall kWh)${chgDef ? `<span class="badge" title="Pinned card default">${this._esc(chgDef.toUpperCase())}</span>` : ""}</div>
            <div class="card-head-right">
              <div class="legend">
                <span><span class="lg-dot" style="background:#38bdf8;"></span>Black EV</span>
                <span><span class="lg-dot" style="background:#a855f7;"></span>White EV</span>
                <span>Total: ${dailyTotalKwh.toFixed(1)} kWh (~$${dailyTotalCost.toFixed(2)})</span>
              </div>
              <button class="expand-btn" data-expand-chart="daily_charging" title="Open large interactive chart">⤢ Expand</button>
            </div>
          </div>
          <div class="chart-well expandable" data-expand-chart="daily_charging" title="Click to open interactive chart">
            <div class="chart-tip"></div>
            ${this._renderDailyChargingSvg(chgData.daily_charging || [])}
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
        this._modal.analyticsCache = {};
        this._modal.bvmSlice = null;
        this._overviewOverrides = { bvm02: {}, analytics: {} };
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
    if (refBtn) {
      refBtn.onclick = () => {
        this._overviewOverrides = { bvm02: {}, analytics: {} };
        this._loadAll();
      };
    }
    const garBtn = root.querySelector("#btn-garage");
    if (garBtn) garBtn.onclick = () => this._openInGarage("");
    const chkShort = root.querySelector("#chk-short");
    if (chkShort) {
      chkShort.onchange = (e) => {
        this._includeShort = !!e.target.checked;
        this._overviewOverrides.analytics = {};
        this._modal.analyticsCache = {};
        this._loadAnalytics();
      };
    }
    root.querySelectorAll("tr[data-sid]").forEach((tr) => {
      tr.onclick = () => this._openInGarage(tr.dataset.sid);
    });
    root.querySelectorAll("[data-expand-chart]").forEach((el) => {
      el.onclick = (ev) => {
        if (ev.target && ev.target.closest && ev.target.closest("[data-b12mode]")) return;
        ev.stopPropagation();
        this._openChartModal(el.dataset.expandChart);
      };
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

    const monLabel = bvm.protocol_label || "BLE Monitor";
    const ibsStatusBadge = b12.ibs_fault
      ? `<span class="b12-pill danger">IBS Fault</span>`
      : `<span class="b12-pill good">IBS OK</span>`;
    const bvmBadge = hasBvm
      ? `<span class="b12-pill good">${this._esc(monLabel)} 24/7 (${bvm.sample_count || 0} pts)</span>`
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
        lbl: "Resting OCV (BLE 7d)",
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
        lbl: "BLE Monitor Live / Sync",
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

    const monLabel = bvm.protocol_label || "BLE Monitor";
    const toggleHtml = hasBvmSeries
      ? `<div class="seg-track">
           <button class="pill-btn ${activeMode === "bvm02" ? "active" : ""}" data-b12mode="bvm02">24/7 Voltage (BLE)</button>
           <button class="pill-btn ${activeMode === "ibs" ? "active" : ""}" data-b12mode="ibs">IBS Min SoC %</button>
         </div>`
      : "";

    if (activeMode === "bvm02") {
      const bvmDef = this._getChartDefault("battery_12v", "bvm02");
      const bvmSrc =
        bvmDef && this._overviewOverrides.bvm02[bvmDef]
          ? { ...bvm, ...this._overviewOverrides.bvm02[bvmDef] }
          : bvm;
      const threshTopup = bvmSrc.is_24v ? "27.6V" : "13.8V";
      const threshLow = bvmSrc.is_24v ? "24.2V" : "12.1V";
      return `
        <div class="card-head">
          <div class="card-title">24/7 12V Terminal Voltage (${this._esc(monLabel)})${bvmDef ? `<span class="badge" title="Pinned card default">${this._esc(bvmDef.toUpperCase())}</span>` : ""}</div>
          <div class="card-head-right">
            ${toggleHtml}
            <div class="legend">
              <span><span class="lg-dot" style="background:#38bdf8;"></span>Voltage</span>
              <span><span class="lg-dot" style="background:#fbbf24;"></span>ICCU Top-Up (≥${threshTopup})</span>
              <span><span class="lg-dot" style="background:#f87171;"></span>Low Rest (${threshLow})</span>
            </div>
            <button class="expand-btn" data-expand-chart="battery_12v" title="Open large interactive chart">⤢ Expand</button>
          </div>
        </div>
        <div class="chart-well expandable" data-expand-chart="battery_12v" title="Click to open interactive chart">
          <div class="chart-tip"></div>
          ${this._renderBvm02VoltageSvg(bvmSrc)}
        </div>`;
    }

    const ibsDef = this._getChartDefault("battery_12v", "ibs");
    const ibsData = this._dataForOverviewChart("battery_12v") || d;
    return `
      <div class="card-head">
        <div class="card-title">12V Auxiliary Min SoC Trend${ibsDef ? `<span class="badge" title="Pinned card default">${this._esc(ibsDef.toUpperCase())}</span>` : ""}</div>
        <div class="card-head-right">
          ${toggleHtml}
          <div class="legend">
            <span><span class="lg-dot" style="background:#f59e0b;"></span>Session Min 12V %</span>
            <span><span class="lg-dot" style="background:#f87171;"></span>75% Watch Line</span>
          </div>
          <button class="expand-btn" data-expand-chart="battery_12v" title="Open large interactive chart">⤢ Expand</button>
        </div>
      </div>
      <div class="chart-well expandable" data-expand-chart="battery_12v" title="Click to open interactive chart">
        <div class="chart-tip"></div>
        ${this._render12vTrendSvg(ibsData.health_series || [])}
      </div>`;
  }

  _renderBvm02VoltageSvg(bvm) {
    const pts = (bvm && bvm.voltage_series) || [];
    if (pts.length < 2) {
      return `<svg class="chart" viewBox="0 0 520 200"><text x="260" y="105" fill="#64748b" font-size="13" text-anchor="middle">Waiting for 24/7 BLE voltage history samples</text></svg>`;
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

    const spanMs = tMax - tMin;
    const firstLbl = this._fmtAxisTime(tMin, spanMs);
    const lastLbl = this._fmtAxisTime(tMax, spanMs);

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

  _openChartModal(kind) {
    if (!this._data) return;
    const dlg = this.shadowRoot.getElementById("chart-modal");
    if (!dlg) return;

    const b12 = this._data.battery_12v || {};
    const hasBvm = !!(b12.bvm02_available && b12.bvm02 && (b12.bvm02.voltage_series || []).length >= 2);
    const activeB12Mode =
      hasBvm && (this._b12ChartMode === "bvm02" || this._b12ChartMode === "auto") ? "bvm02" : "ibs";

    const m = this._modal;
    const savedDef = this._getChartDefault(kind, activeB12Mode);
    m.open = true;
    m.kind = kind;
    m.b12Mode = activeB12Mode;
    m.range = savedDef || this._range || "30d";
    m.yMode = "auto";
    m.yMin = "";
    m.yMax = "";
    m.zoomStart = null;
    m.zoomEnd = null;
    m.scatterFilter = "all";
    m.error = "";
    m.analyticsCache = { ...this._overviewOverrides.analytics, [this._range]: this._data };
    m.bvmSlice = null;

    this._renderModal();
    if (!dlg.open) {
      try {
        dlg.showModal();
      } catch (_) {
        dlg.setAttribute("open", "");
      }
    }
    this._loadModalData();
  }

  _closeChartModal() {
    const dlg = this.shadowRoot.getElementById("chart-modal");
    if (dlg && dlg.open) {
      dlg.close();
    }
    this._modal.open = false;
  }

  _rangeToMs(rk) {
    switch (String(rk || "").toLowerCase()) {
      case "6h": return 6 * 3600_000;
      case "24h":
      case "1d": return 24 * 3600_000;
      case "3d": return 3 * 86_400_000;
      case "7d": return 7 * 86_400_000;
      case "14d": return 14 * 86_400_000;
      case "30d": return 30 * 86_400_000;
      case "90d": return 90 * 86_400_000;
      default: return null;
    }
  }

  _getModalDataset() {
    const m = this._modal;
    return m.analyticsCache[m.range] || this._data;
  }

  async _loadModalData() {
    const m = this._modal;
    if (!m.open || !this._selectedVid) return;
    const seq = ++m.reqSeq;
    m.error = "";

    const isBvm = m.kind === "battery_12v" && m.b12Mode === "bvm02";
    if (isBvm) {
      m.loading = true;
      this._renderModal();
      try {
        const params = new URLSearchParams();
        params.set("max_points", "1000");
        if (m.zoomStart != null && m.zoomEnd != null) {
          params.set("start_ms", String(Math.round(m.zoomStart)));
          params.set("end_ms", String(Math.round(m.zoomEnd)));
        } else {
          const span = this._rangeToMs(m.range);
          if (span != null) {
            const refEnd =
              (m.bvmSlice && m.bvmSlice.all_max_ms) ||
              (this._data && this._data.battery_12v && this._data.battery_12v.bvm02 && this._data.battery_12v.bvm02.synced_at_ms) ||
              Date.now();
            const endMs = Math.max(Date.now(), refEnd);
            params.set("start_ms", String(Math.round(endMs - span)));
            params.set("end_ms", String(Math.round(endMs)));
          }
        }
        const res = await this._apiFetch(
          `/api/gen5w/admin/analytics/${encodeURIComponent(this._selectedVid)}/bvm02?${params.toString()}`
        );
        const json = await res.json();
        if (seq !== m.reqSeq) return;
        if (!res.ok || !json || !json.ok) {
          throw new Error((json && json.error) || `HTTP ${res.status}`);
        }
        m.bvmSlice = json;
        if (m.zoomStart == null && m.zoomEnd == null && this._getChartDefault("battery_12v", "bvm02") === m.range) {
          this._overviewOverrides.bvm02[m.range] = json;
          this._updateView();
        }
      } catch (err) {
        if (seq !== m.reqSeq) return;
        m.error = String(err);
      } finally {
        if (seq === m.reqSeq) {
          m.loading = false;
          this._renderModal();
        }
      }
      return;
    }

    // Non-BVM02 chart: use cached analytics payload for m.range or fetch it
    if (m.analyticsCache[m.range]) {
      m.loading = false;
      this._renderModal();
      return;
    }
    m.loading = true;
    this._renderModal();
    try {
      const q = `range=${encodeURIComponent(m.range)}&include_short=${this._includeShort ? "1" : "0"}`;
      const res = await this._apiFetch(`/api/gen5w/admin/analytics/${encodeURIComponent(this._selectedVid)}?${q}`);
      const json = await res.json();
      if (seq !== m.reqSeq) return;
      if (!res.ok || !json || !json.ok) {
        throw new Error((json && json.error) || `HTTP ${res.status}`);
      }
      m.analyticsCache[m.range] = json;
    } catch (err) {
      if (seq !== m.reqSeq) return;
      m.error = String(err);
    } finally {
      if (seq === m.reqSeq) {
        m.loading = false;
        this._renderModal();
      }
    }
  }

  _fmtAxisTime(ms, spanMs) {
    const d = new Date(ms);
    if (spanMs <= 18 * 3600_000) {
      return d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
    }
    if (spanMs <= 4 * 86_400_000) {
      return d.toLocaleString(undefined, { month: "numeric", day: "numeric", hour: "numeric" });
    }
    return d.toLocaleDateString(undefined, { month: "numeric", day: "numeric" });
  }

  _resolveModalYBounds(autoMin, autoMax, fixedMin, fixedMax) {
    const m = this._modal;
    let lo = autoMin;
    let hi = autoMax;
    if (m.yMode === "fixed") {
      lo = fixedMin;
      hi = fixedMax;
    } else if (m.yMode === "custom") {
      const pMin = m.yMin !== "" && !Number.isNaN(Number(m.yMin)) ? Number(m.yMin) : autoMin;
      const pMax = m.yMax !== "" && !Number.isNaN(Number(m.yMax)) ? Number(m.yMax) : autoMax;
      if (pMax > pMin) {
        lo = pMin;
        hi = pMax;
      }
    }
    if (!(hi > lo)) {
      hi = lo + 1;
    }
    return [lo, hi];
  }

  _zoomModalBy(factor) {
    const meta = this._modalMeta;
    if (!meta || !meta.draggable || !(meta.tMax > meta.tMin)) return;
    const m = this._modal;
    const curSpan = meta.tMax - meta.tMin;
    const mid = (meta.tMin + meta.tMax) / 2;
    const newSpan = Math.max(15 * 60_000, curSpan * factor);
    const fullMin = meta.fullMin != null ? meta.fullMin : meta.tMin;
    const fullMax = meta.fullMax != null ? meta.fullMax : meta.tMax;
    if (factor > 1 && newSpan >= (fullMax - fullMin) * 0.98) {
      m.zoomStart = null;
      m.zoomEnd = null;
    } else {
      let s = mid - newSpan / 2;
      let e = mid + newSpan / 2;
      if (s < fullMin) {
        e += fullMin - s;
        s = fullMin;
      }
      if (e > fullMax) {
        s -= e - fullMax;
        e = fullMax;
      }
      m.zoomStart = Math.max(fullMin, s);
      m.zoomEnd = Math.min(fullMax, e);
    }
    if (m.kind === "battery_12v" && m.b12Mode === "bvm02") {
      this._loadModalData();
    } else {
      this._renderModal();
    }
  }

  _panModal(dir) {
    const meta = this._modalMeta;
    if (!meta || !meta.draggable || !(meta.tMax > meta.tMin)) return;
    const m = this._modal;
    const span = meta.tMax - meta.tMin;
    const shift = span * 0.5 * dir;
    const fullMin = meta.fullMin != null ? meta.fullMin : meta.tMin;
    const fullMax = meta.fullMax != null ? meta.fullMax : meta.tMax;
    let s = meta.tMin + shift;
    let e = meta.tMax + shift;
    if (s < fullMin) {
      s = fullMin;
      e = Math.min(fullMax, s + span);
    }
    if (e > fullMax) {
      e = fullMax;
      s = Math.max(fullMin, e - span);
    }
    m.zoomStart = s;
    m.zoomEnd = e;
    if (m.kind === "battery_12v" && m.b12Mode === "bvm02") {
      this._loadModalData();
    } else {
      this._renderModal();
    }
  }

  _renderModal() {
    const dlg = this.shadowRoot.getElementById("chart-modal");
    if (!dlg) return;
    const m = this._modal;
    const d = this._getModalDataset();
    if (!d) return;

    const isImp = this._useImperial();
    const isF = this._useFahrenheit();
    const b12 = d.battery_12v || {};
    const hasBvm = !!(b12.bvm02_available && b12.bvm02);
    const isBvm = m.kind === "battery_12v" && m.b12Mode === "bvm02";

    const monLabel = (b12.bvm02 && b12.bvm02.protocol_label) || "BLE Monitor";
    const titles = {
      eff_trend: "Efficiency Over Time (Per Stitched Trip)",
      temp_scatter: "Efficiency vs. Outside Temperature",
      battery_12v: isBvm ? `24/7 12V Terminal Voltage (${monLabel})` : "12V Auxiliary Min SoC Trend (IBS)",
      pack_temp: "HV Pack Min Temp vs. Outside Temp",
      daily_charging: "Household EV Charging (Emporia Wall kWh)",
    };

    const ranges = isBvm
      ? ["6h", "24h", "3d", "7d", "14d", "30d", "90d", "all"]
      : ["24h", "3d", "7d", "14d", "30d", "90d", "all"];

    const built = this._buildModalChart(d);
    this._modalPoints = built.points || [];
    this._modalMeta = built.meta || null;

    const isTimeZoomable = !!(this._modalMeta && this._modalMeta.draggable);
    const isZoomed = m.zoomStart != null && m.zoomEnd != null;

    const rangePills = ranges
      .map(
        (rk) => `
      <button class="pill-btn ${!isZoomed && m.range === rk ? "active" : ""}" data-mrange="${rk}">
        ${rk.toUpperCase()}
      </button>`
      )
      .join("");

    const b12Switch =
      m.kind === "battery_12v" && hasBvm
        ? `<div class="seg-track">
             <button class="pill-btn ${m.b12Mode === "bvm02" ? "active" : ""}" data-mb12="bvm02">24/7 Voltage</button>
             <button class="pill-btn ${m.b12Mode === "ibs" ? "active" : ""}" data-mb12="ibs">IBS SoC %</button>
           </div>`
        : "";

    const extraControls = isBvm
      ? `<div class="cm-grp">
           <label class="chk"><input type="checkbox" id="cm-chk-topups" ${m.showTopups ? "checked" : ""} /> Top-ups</label>
           <label class="chk"><input type="checkbox" id="cm-chk-temp" ${m.showTemp ? "checked" : ""} /> Sensor Temp (${isF ? "°F" : "°C"})</label>
         </div>`
      : m.kind === "temp_scatter"
      ? `<div class="seg-track">
           <button class="pill-btn ${m.scatterFilter === "all" ? "active" : ""}" data-mscat="all">All</button>
           <button class="pill-btn ${m.scatterFilter === "highway" ? "active" : ""}" data-mscat="highway">Highway</button>
           <button class="pill-btn ${m.scatterFilter === "city" ? "active" : ""}" data-mscat="city">City / Mixed</button>
         </div>`
      : "";

    const zoomControls = isTimeZoomable
      ? `<div class="cm-grp">
           <span class="cm-lbl">Zoom</span>
           <button class="pill-btn" id="cm-pan-l" title="Pan earlier">◀</button>
           <button class="pill-btn" id="cm-zoom-in" title="Zoom in 2×">+</button>
           <button class="pill-btn" id="cm-zoom-out" title="Zoom out 2×">−</button>
           <button class="pill-btn" id="cm-pan-r" title="Pan later">▶</button>
           ${isZoomed ? `<button class="pill-btn primary" id="cm-zoom-reset">Reset Zoom</button>` : ""}
         </div>`
      : "";

    const yMinPlaceholder = built.yLo != null ? Number(built.yLo).toFixed(1) : "Min";
    const yMaxPlaceholder = built.yHi != null ? Number(built.yHi).toFixed(1) : "Max";

    dlg.innerHTML = `
      <div class="cm-head">
        <div>
          <div class="cm-title">${this._esc(titles[m.kind] || "Chart Inspector")}</div>
          <div class="cm-sub">${this._esc(d.vehicle_name || "")} • ${this._esc(built.subtitle || "")}</div>
        </div>
        <div class="cm-grp">
          ${b12Switch}
          ${extraControls}
          <button class="cm-close" id="cm-close" title="Close (Esc)" aria-label="Close">✕</button>
        </div>
      </div>

      <div class="cm-toolbar">
        <div class="cm-grp">
          <span class="cm-lbl">Timeframe</span>
          <div class="seg-track">${rangePills}</div>
          <label class="chk" style="margin-left:4px;opacity:${isZoomed ? "0.55" : "1"};" title="Save ${this._esc(m.range.toUpperCase())} as the default timeframe displayed on this card on the EV Analytics overview">
            <input type="checkbox" id="cm-chk-default" ${!isZoomed && this._getChartDefault(m.kind, m.b12Mode) === m.range ? "checked" : ""} ${isZoomed ? "disabled" : ""} />
            Default on overview (${this._esc(m.range.toUpperCase())})
          </label>
        </div>
        <div class="cm-grp">
          <span class="cm-lbl">Y-Scale</span>
          <div class="seg-track">
            <button class="pill-btn ${m.yMode === "auto" ? "active" : ""}" data-ymode="auto">Auto</button>
            <button class="pill-btn ${m.yMode === "fixed" ? "active" : ""}" data-ymode="fixed">Standard</button>
            <button class="pill-btn ${m.yMode === "custom" ? "active" : ""}" data-ymode="custom">Custom</button>
          </div>
          <input class="cm-num" id="cm-ymin" type="number" step="any" placeholder="${this._esc(yMinPlaceholder)}" value="${this._esc(m.yMin)}" title="Custom Y minimum" />
          <span class="sub">–</span>
          <input class="cm-num" id="cm-ymax" type="number" step="any" placeholder="${this._esc(yMaxPlaceholder)}" value="${this._esc(m.yMax)}" title="Custom Y maximum" />
        </div>
        ${zoomControls}
      </div>

      <div class="cm-body">
        ${m.error ? `<div class="err">${this._esc(m.error)}</div>` : ""}
        <div class="cm-stage" id="cm-stage">
          ${m.loading ? `<div class="cm-loading-overlay">Loading high-res data...</div>` : ""}
          ${built.svg}
        </div>
        <div class="cm-readout">
          <div id="cm-readout-text">${this._esc(built.defaultReadout || "Hover across the chart to inspect values.")}</div>
          <div class="cm-readout-hint">
            ${isTimeZoomable ? "Drag horizontally to zoom • Esc to close" : m.kind === "temp_scatter" ? "Click any trip dot to open in Garage • Esc to close" : "Esc to close"}
          </div>
        </div>
        <div class="cm-stats">
          ${(built.stats || [])
            .map(
              (st) => `
            <div class="cm-stat">
              <div class="cm-stat-k">${this._esc(st.k)}</div>
              <div class="cm-stat-v ${st.cls || ""}">${this._esc(st.v)}</div>
            </div>`
            )
            .join("")}
        </div>
      </div>
    `;

    this._bindModalEvents(dlg);
  }

  _bindModalEvents(dlg) {
    const m = this._modal;
    const closeBtn = dlg.querySelector("#cm-close");
    if (closeBtn) closeBtn.onclick = () => this._closeChartModal();

    dlg.querySelectorAll("[data-mrange]").forEach((btn) => {
      btn.onclick = () => {
        m.range = btn.dataset.mrange;
        m.zoomStart = null;
        m.zoomEnd = null;
        this._loadModalData();
      };
    });

    dlg.querySelectorAll("[data-mb12]").forEach((btn) => {
      btn.onclick = () => {
        m.b12Mode = btn.dataset.mb12;
        m.yMode = "auto";
        m.yMin = "";
        m.yMax = "";
        m.zoomStart = null;
        m.zoomEnd = null;
        const subDef = this._getChartDefault(m.kind, m.b12Mode);
        if (subDef) {
          m.range = subDef;
        } else if (m.b12Mode === "ibs" && m.range === "6h") {
          m.range = "7d";
        }
        this._loadModalData();
      };
    });

    const chkDefault = dlg.querySelector("#cm-chk-default");
    if (chkDefault) {
      chkDefault.onchange = (e) => {
        const checked = !!e.target.checked;
        if (checked) {
          this._setChartDefault(m.kind, m.b12Mode, m.range);
          if (m.kind === "battery_12v" && m.b12Mode === "bvm02" && m.bvmSlice) {
            this._overviewOverrides.bvm02[m.range] = m.bvmSlice;
          } else if (m.analyticsCache[m.range]) {
            this._overviewOverrides.analytics[m.range] = m.analyticsCache[m.range];
          }
        } else {
          this._setChartDefault(m.kind, m.b12Mode, "");
        }
        this._updateView();
        this._renderModal();
        if (checked) {
          this._loadOverviewOverrides();
        }
      };
    }

    dlg.querySelectorAll("[data-mscat]").forEach((btn) => {
      btn.onclick = () => {
        m.scatterFilter = btn.dataset.mscat;
        this._renderModal();
      };
    });

    dlg.querySelectorAll("[data-ymode]").forEach((btn) => {
      btn.onclick = () => {
        m.yMode = btn.dataset.ymode;
        if (m.yMode !== "custom") {
          m.yMin = "";
          m.yMax = "";
        }
        this._renderModal();
      };
    });

    const yMinEl = dlg.querySelector("#cm-ymin");
    const yMaxEl = dlg.querySelector("#cm-ymax");
    const applyCustomY = () => {
      m.yMin = yMinEl ? yMinEl.value.trim() : "";
      m.yMax = yMaxEl ? yMaxEl.value.trim() : "";
      m.yMode = m.yMin !== "" || m.yMax !== "" ? "custom" : "auto";
      this._renderModal();
    };
    if (yMinEl) yMinEl.onchange = applyCustomY;
    if (yMaxEl) yMaxEl.onchange = applyCustomY;

    const chkTopups = dlg.querySelector("#cm-chk-topups");
    if (chkTopups) {
      chkTopups.onchange = (e) => {
        m.showTopups = !!e.target.checked;
        this._renderModal();
      };
    }
    const chkTemp = dlg.querySelector("#cm-chk-temp");
    if (chkTemp) {
      chkTemp.onchange = (e) => {
        m.showTemp = !!e.target.checked;
        this._renderModal();
      };
    }

    const zIn = dlg.querySelector("#cm-zoom-in");
    if (zIn) zIn.onclick = () => this._zoomModalBy(0.5);
    const zOut = dlg.querySelector("#cm-zoom-out");
    if (zOut) zOut.onclick = () => this._zoomModalBy(2.0);
    const panL = dlg.querySelector("#cm-pan-l");
    if (panL) panL.onclick = () => this._panModal(-1);
    const panR = dlg.querySelector("#cm-pan-r");
    if (panR) panR.onclick = () => this._panModal(1);
    const zReset = dlg.querySelector("#cm-zoom-reset");
    if (zReset) {
      zReset.onclick = () => {
        m.zoomStart = null;
        m.zoomEnd = null;
        if (m.kind === "battery_12v" && m.b12Mode === "bvm02") {
          this._loadModalData();
        } else {
          this._renderModal();
        }
      };
    }

    // Crosshair tracking + horizontal drag-to-zoom on modal SVG
    const svg = dlg.querySelector("svg.cm-svg");
    const readout = dlg.querySelector("#cm-readout-text");
    const meta = this._modalMeta;
    const pts = this._modalPoints || [];
    if (!svg || !meta) return;

    const xhairV = svg.querySelector("#cm-xhair-v");
    const xhairDot = svg.querySelector("#cm-xhair-dot");
    const dragRect = svg.querySelector("#cm-drag-rect");

    const toSvgXY = (ev) => {
      const ctm = typeof svg.getScreenCTM === "function" ? svg.getScreenCTM() : null;
      if (ctm && typeof svg.createSVGPoint === "function") {
        const pt = svg.createSVGPoint();
        pt.x = ev.clientX;
        pt.y = ev.clientY;
        const mapped = pt.matrixTransform(ctm.inverse());
        return { x: mapped.x, y: mapped.y };
      }
      const rect = svg.getBoundingClientRect();
      if (!rect.width || !rect.height) return { x: 0, y: 0 };
      const scale = Math.min(rect.width / 960, rect.height / 440);
      const offX = (rect.width - 960 * scale) / 2;
      const offY = (rect.height - 440 * scale) / 2;
      return {
        x: (ev.clientX - rect.left - offX) / scale,
        y: (ev.clientY - rect.top - offY) / scale,
      };
    };

    let dragging = false;
    let dragStartX = 0;
    let dragMoved = false;
    let hoveredPt = null;

    const clampPlotX = (x) => Math.max(meta.padL, Math.min(meta.padL + meta.w, x));

    svg.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0 || !meta.draggable) return;
      const p = toSvgXY(ev);
      if (p.x < meta.padL || p.x > meta.padL + meta.w || p.y < meta.padT || p.y > meta.padT + meta.h) return;
      dragging = true;
      dragMoved = false;
      dragStartX = clampPlotX(p.x);
      if (svg.setPointerCapture) {
        try { svg.setPointerCapture(ev.pointerId); } catch (_) {}
      }
      if (dragRect) {
        dragRect.setAttribute("x", dragStartX.toFixed(1));
        dragRect.setAttribute("width", "0");
        dragRect.style.display = "block";
      }
    });

    svg.addEventListener("pointermove", (ev) => {
      const p = toSvgXY(ev);
      if (dragging && dragRect) {
        const curX = clampPlotX(p.x);
        const rx = Math.min(dragStartX, curX);
        const rw = Math.abs(curX - dragStartX);
        if (rw >= 6) dragMoved = true;
        dragRect.setAttribute("x", rx.toFixed(1));
        dragRect.setAttribute("width", rw.toFixed(1));
        if (readout && meta.tMax > meta.tMin) {
          const tA = meta.tMin + ((rx - meta.padL) / meta.w) * (meta.tMax - meta.tMin);
          const tB = meta.tMin + ((rx + rw - meta.padL) / meta.w) * (meta.tMax - meta.tMin);
          readout.textContent = `Zoom window: ${this._fmtDateTime(tA)} → ${this._fmtDateTime(tB)}`;
        }
        return;
      }

      if (!pts.length) return;
      if (p.x < meta.padL - 8 || p.x > meta.padL + meta.w + 8 || p.y < meta.padT - 8 || p.y > meta.padT + meta.h + 8) {
        if (xhairV) xhairV.style.display = "none";
        if (xhairDot) xhairDot.style.display = "none";
        hoveredPt = null;
        return;
      }

      // Find nearest point (2D distance for scatter, X-distance for time series / bars)
      let best = null;
      let bestDist = Infinity;
      const is2d = !!meta.is2d;
      for (let i = 0; i < pts.length; i++) {
        const pt = pts[i];
        const dx = pt.x - p.x;
        const dy = is2d ? pt.y - p.y : 0;
        const d2 = dx * dx + dy * dy;
        if (d2 < bestDist) {
          bestDist = d2;
          best = pt;
        }
      }
      if (best && (!is2d || Math.sqrt(bestDist) < 42)) {
        hoveredPt = best;
        if (xhairV) {
          xhairV.setAttribute("x1", best.x.toFixed(1));
          xhairV.setAttribute("x2", best.x.toFixed(1));
          xhairV.style.display = "block";
        }
        if (xhairDot) {
          xhairDot.setAttribute("cx", best.x.toFixed(1));
          xhairDot.setAttribute("cy", best.y.toFixed(1));
          if (best.color) xhairDot.setAttribute("stroke", best.color);
          xhairDot.style.display = "block";
        }
        if (readout) {
          readout.textContent = best.tip;
        }
      }
    });

    svg.addEventListener("pointerup", (ev) => {
      if (dragging) {
        dragging = false;
        if (dragRect) dragRect.style.display = "none";
        const curX = clampPlotX(toSvgXY(ev).x);
        const rx = Math.min(dragStartX, curX);
        const rw = Math.abs(curX - dragStartX);
        if (rw >= 14 && meta.tMax > meta.tMin) {
          const tA = meta.tMin + ((rx - meta.padL) / meta.w) * (meta.tMax - meta.tMin);
          const tB = meta.tMin + ((rx + rw - meta.padL) / meta.w) * (meta.tMax - meta.tMin);
          if (tB - tA >= 10 * 60_000) {
            m.zoomStart = tA;
            m.zoomEnd = tB;
            if (m.kind === "battery_12v" && m.b12Mode === "bvm02") {
              this._loadModalData();
            } else {
              this._renderModal();
            }
            return;
          }
        }
      }
      if (!dragMoved && hoveredPt && hoveredPt.sid) {
        this._closeChartModal();
        this._openInGarage(hoveredPt.sid);
      }
    });

    svg.addEventListener("pointerleave", () => {
      if (!dragging) {
        if (xhairV) xhairV.style.display = "none";
        if (xhairDot) xhairDot.style.display = "none";
      }
    });
  }

  _buildModalChart(d) {
    const m = this._modal;
    if (m.kind === "battery_12v") {
      return m.b12Mode === "bvm02" ? this._buildModalBvm02(d) : this._buildModal12vIbs(d);
    }
    if (m.kind === "pack_temp") return this._buildModalPackTemp(d);
    if (m.kind === "eff_trend") return this._buildModalEffTrend(d);
    if (m.kind === "temp_scatter") return this._buildModalTempScatter(d);
    if (m.kind === "daily_charging") return this._buildModalDailyCharging(d);
    return { svg: "", points: [], meta: null, stats: [], subtitle: "" };
  }

  _buildModalBvm02(d) {
    const m = this._modal;
    const sl = m.bvmSlice;
    const fallbackBvm = (d.battery_12v && d.battery_12v.bvm02) || {};
    const is24v = sl ? !!sl.is_24v : !!fallbackBvm.is_24v;
    const scale = is24v ? 2.0 : 1.0;
    const pts = (sl && sl.voltage_series) || fallbackBvm.voltage_series || [];
    const topups = (sl && sl.topup_events) || fallbackBvm.topup_events || [];

    const padL = 62, padR = m.showTemp ? 54 : 24, padT = 22, padB = 40;
    const w = 960 - padL - padR;
    const h = 440 - padT - padB;

    if (pts.length < 2) {
      return {
        svg: `<svg class="cm-svg" viewBox="0 0 960 440"><text x="480" y="220" fill="#64748b" font-size="16" text-anchor="middle">${m.loading ? "Loading BLE voltage history..." : "No BLE voltage samples in this window"}</text></svg>`,
        points: [],
        meta: { padL, padR, padT, padB, w, h, tMin: 0, tMax: 0, draggable: false },
        stats: [],
        subtitle: "No samples in selected window",
      };
    }

    const vals = pts.map((p) => Number(p.v));
    const tMin = Number(pts[0].t);
    const tMax = Math.max(tMin + 60_000, Number(pts[pts.length - 1].t));
    const spanMs = tMax - tMin;

    const autoMin = Math.floor((Math.min(...vals) - 0.15 * scale) * 10) / 10;
    const autoMax = Math.ceil((Math.max(...vals) + 0.15 * scale) * 10) / 10;
    const [yLo, yHi] = this._resolveModalYBounds(autoMin, autoMax, 11.2 * scale, 15.0 * scale);

    const xFor = (t) => padL + ((Number(t) - tMin) / spanMs) * w;
    const yFor = (v) => padT + h - ((Math.max(yLo, Math.min(yHi, Number(v))) - yLo) / (yHi - yLo)) * h;

    // 6 clean Y gridlines
    const yTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tv = yLo + ((yHi - yLo) * i) / 5;
      const y = yFor(tv);
      yTicks.push(
        `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${padL + w}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.13)" />` +
          `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" fill="#94a3b8" font-size="11.5" text-anchor="end">${tv.toFixed(2)}V</text>`
      );
    }

    // 6 X time gridlines
    const xTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tt = tMin + (spanMs * i) / 5;
      const x = xFor(tt);
      xTicks.push(
        `<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${padT + h}" stroke="rgba(148,163,184,0.08)" />` +
          `<text x="${x.toFixed(1)}" y="${padT + h + 22}" fill="#94a3b8" font-size="11" text-anchor="${i === 0 ? "start" : i === 5 ? "end" : "middle"}">${this._esc(this._fmtAxisTime(tt, spanMs))}</text>`
      );
    }

    // Reference lines (only if within visible Y scale)
    const refLines = [];
    const addRef = (v, col, lbl) => {
      if (v >= yLo && v <= yHi) {
        const y = yFor(v).toFixed(1);
        refLines.push(
          `<line x1="${padL}" y1="${y}" x2="${padL + w}" y2="${y}" stroke="${col}" stroke-width="1.2" stroke-dasharray="6 4" opacity="0.85" />` +
            `<text x="${padL + w - 4}" y="${Number(y) - 5}" fill="${col}" font-size="10.5" font-weight="600" text-anchor="end">${lbl}</text>`
        );
      }
    };
    addRef(13.8 * scale, "#fbbf24", `ICCU Top-Up ${(13.8 * scale).toFixed(1)}V`);
    addRef(12.6 * scale, "#4ade80", `Full Rest ${(12.6 * scale).toFixed(1)}V`);
    addRef(12.1 * scale, "#f87171", `Low Rest ${(12.1 * scale).toFixed(1)}V`);

    const poly = pts.map((p) => `${xFor(p.t).toFixed(1)},${yFor(p.v).toFixed(1)}`).join(" ");
    const area = `${xFor(pts[0].t).toFixed(1)},${(padT + h).toFixed(1)} ${poly} ${xFor(pts[pts.length - 1].t).toFixed(1)},${(padT + h).toFixed(1)}`;

    // Optional secondary temperature overlay
    let tempOverlay = "";
    if (m.showTemp) {
      const tPts = pts.filter((p) => p.temp_c != null);
      if (tPts.length >= 2) {
        const tVals = tPts.map((p) => this._tempVal(p.temp_c));
        const tLo = Math.min(...tVals) - 4;
        const tHi = Math.max(tLo + 10, Math.max(...tVals) + 4);
        const yT = (tv) => padT + h - ((tv - tLo) / (tHi - tLo)) * h;
        const tPoly = tPts.map((p) => `${xFor(p.t).toFixed(1)},${yT(this._tempVal(p.temp_c)).toFixed(1)}`).join(" ");
        const tUnit = this._useFahrenheit() ? "°F" : "°C";
        tempOverlay =
          `<polyline fill="none" stroke="#c084fc" stroke-width="1.5" stroke-dasharray="4 3" opacity="0.8" points="${tPoly}" />` +
          `<text x="${padL + w + 8}" y="${padT + 10}" fill="#c084fc" font-size="11">${tHi.toFixed(0)}${tUnit}</text>` +
          `<text x="${padL + w + 8}" y="${padT + h}" fill="#c084fc" font-size="11">${tLo.toFixed(0)}${tUnit}</text>`;
      }
    }

    const topupDots = m.showTopups
      ? topups
          .filter((ev) => ev.start_ms >= tMin && ev.start_ms <= tMax)
          .map((ev) => {
            const cx = xFor(ev.start_ms);
            const cy = yFor(ev.peak_v);
            return `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4.8" fill="#fbbf24" stroke="#070b12" stroke-width="1.3"></circle>`;
          })
          .join("")
      : "";

    const modalPts = pts.map((p) => {
      const mode = p.topup ? "Parked Top-Up" : p.parked ? "Parked" : "Driving / Charging";
      const tStr = p.temp_c != null ? ` • Sensor ${this._fmtTemp(p.temp_c, 0)}` : "";
      return {
        x: xFor(p.t),
        y: yFor(p.v),
        t: p.t,
        color: p.topup ? "#fbbf24" : "#38bdf8",
        tip: `${this._fmtDateTime(p.t)} • ${Number(p.v).toFixed(2)} V (${mode})${tStr}`,
      };
    });

    const statsObj = (sl && sl.stats) || {};
    const minV = statsObj.min_v != null ? statsObj.min_v : Math.min(...vals);
    const maxV = statsObj.max_v != null ? statsObj.max_v : Math.max(...vals);
    const medV =
      statsObj.median_v != null
        ? statsObj.median_v
        : [...vals].sort((a, b) => a - b)[Math.floor(vals.length / 2)];
    const restMed = statsObj.resting_median_v;
    const tuCount = statsObj.topup_count != null ? statsObj.topup_count : topups.length;
    const rawCount = sl ? sl.window_samples : pts.length;

    const svg = `
      <svg class="cm-svg" viewBox="0 0 960 440">
        <defs>
          <linearGradient id="cm-bvm-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.26" />
            <stop offset="100%" stop-color="#38bdf8" stop-opacity="0.01" />
          </linearGradient>
        </defs>
        ${yTicks.join("")}
        ${xTicks.join("")}
        ${refLines.join("")}
        <polygon fill="url(#cm-bvm-grad)" points="${area}" />
        <polyline fill="none" stroke="#38bdf8" stroke-width="2" stroke-linejoin="round" points="${poly}" />
        ${tempOverlay}
        ${topupDots}
        <rect id="cm-drag-rect" x="0" y="${padT}" width="0" height="${h}" fill="rgba(56,189,248,0.18)" stroke="#38bdf8" stroke-width="1.2" style="display:none;pointer-events:none;" />
        <line id="cm-xhair-v" x1="0" y1="${padT}" x2="0" y2="${padT + h}" stroke="rgba(248,250,252,0.45)" stroke-width="1" stroke-dasharray="3 3" style="display:none;pointer-events:none;" />
        <circle id="cm-xhair-dot" cx="0" cy="0" r="5.5" fill="#0b1220" stroke="#38bdf8" stroke-width="2.4" style="display:none;pointer-events:none;" />
      </svg>`;

    return {
      svg,
      yLo,
      yHi,
      points: modalPts,
      meta: {
        padL,
        padR,
        padT,
        padB,
        w,
        h,
        tMin,
        tMax,
        fullMin: (sl && sl.all_min_ms) || tMin,
        fullMax: (sl && sl.all_max_ms) || tMax,
        draggable: true,
      },
      subtitle: `${this._fmtDateTime(tMin)} → ${this._fmtDateTime(tMax)} (${rawCount.toLocaleString()} raw samples, ${pts.length} plotted)`,
      defaultReadout: `Window span: ${(spanMs / 3600_000).toFixed(spanMs < 48 * 3600_000 ? 1 : 0)}h • Hover for exact reading or drag horizontally to zoom into 1-min resolution.`,
      stats: [
        { k: "Window Min", v: `${Number(minV).toFixed(2)} V`, cls: minV < 12.1 * scale ? "danger" : "" },
        { k: "Window Median", v: `${Number(medV).toFixed(2)} V` },
        { k: "Window Max", v: `${Number(maxV).toFixed(2)} V` },
        { k: "Parked Rest Median", v: restMed != null ? `${Number(restMed).toFixed(2)} V` : "—" },
        { k: "Parked Top-Ups", v: `${tuCount}`, cls: tuCount >= 6 ? "warn" : "" },
      ],
    };
  }

  _buildModal12vIbs(d) {
    const m = this._modal;
    const allPts = (d.health_series || []).filter((p) => p.min_12v_soc != null);
    const padL = 58, padR = 24, padT = 22, padB = 40;
    const w = 960 - padL - padR;
    const h = 440 - padT - padB;

    if (allPts.length < 2) {
      return {
        svg: `<svg class="cm-svg" viewBox="0 0 960 440"><text x="480" y="220" fill="#64748b" font-size="16" text-anchor="middle">Need at least 2 sessions in this timeframe</text></svg>`,
        points: [],
        meta: { padL, padR, padT, padB, w, h, tMin: 0, tMax: 0, draggable: false },
        stats: [],
        subtitle: "Insufficient IBS sessions",
      };
    }

    const fullMin = Number(allPts[0].t);
    const fullMax = Math.max(fullMin + 60_000, Number(allPts[allPts.length - 1].t));
    const pts =
      m.zoomStart != null && m.zoomEnd != null
        ? allPts.filter((p) => p.t >= m.zoomStart && p.t <= m.zoomEnd)
        : allPts;
    const activePts = pts.length >= 2 ? pts : allPts;

    const vals = activePts.map((p) => Number(p.min_12v_soc));
    const tMin = m.zoomStart != null ? m.zoomStart : Number(activePts[0].t);
    const tMax = Math.max(tMin + 60_000, m.zoomEnd != null ? m.zoomEnd : Number(activePts[activePts.length - 1].t));
    const spanMs = tMax - tMin;

    const autoMin = Math.max(0, Math.min(72, Math.floor((Math.min(...vals) - 4) / 5) * 5));
    const autoMax = 100;
    const [yLo, yHi] = this._resolveModalYBounds(autoMin, autoMax, 50, 100);

    const xFor = (t) => padL + ((Number(t) - tMin) / spanMs) * w;
    const yFor = (v) => padT + h - ((Math.max(yLo, Math.min(yHi, Number(v))) - yLo) / (yHi - yLo)) * h;

    const yTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tv = yLo + ((yHi - yLo) * i) / 5;
      const y = yFor(tv);
      yTicks.push(
        `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${padL + w}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.13)" />` +
          `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" fill="#94a3b8" font-size="11.5" text-anchor="end">${tv.toFixed(0)}%</text>`
      );
    }
    const xTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tt = tMin + (spanMs * i) / 5;
      const x = xFor(tt);
      xTicks.push(
        `<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${padT + h}" stroke="rgba(148,163,184,0.08)" />` +
          `<text x="${x.toFixed(1)}" y="${padT + h + 22}" fill="#94a3b8" font-size="11" text-anchor="${i === 0 ? "start" : i === 5 ? "end" : "middle"}">${this._esc(this._fmtAxisTime(tt, spanMs))}</text>`
      );
    }

    const watchLine =
      75 >= yLo && 75 <= yHi
        ? `<line x1="${padL}" y1="${yFor(75).toFixed(1)}" x2="${padL + w}" y2="${yFor(75).toFixed(1)}" stroke="#f87171" stroke-width="1.4" stroke-dasharray="6 4" />` +
          `<text x="${padL + w - 4}" y="${(yFor(75) - 5).toFixed(1)}" fill="#f87171" font-size="10.5" font-weight="600" text-anchor="end">75% Watch Line</text>`
        : "";

    const poly = activePts.map((p) => `${xFor(p.t).toFixed(1)},${yFor(p.min_12v_soc).toFixed(1)}`).join(" ");
    const area = `${xFor(activePts[0].t).toFixed(1)},${(padT + h).toFixed(1)} ${poly} ${xFor(activePts[activePts.length - 1].t).toFixed(1)},${(padT + h).toFixed(1)}`;
    const dots = activePts
      .map((p) => {
        const v = Number(p.min_12v_soc);
        const col = v < 75 ? "#f87171" : v < 82 ? "#fbbf24" : "#4ade80";
        return `<circle cx="${xFor(p.t).toFixed(1)}" cy="${yFor(v).toFixed(1)}" r="4.5" fill="${col}" stroke="#070b12" stroke-width="1.2"></circle>`;
      })
      .join("");

    const modalPts = activePts.map((p) => {
      const v = Number(p.min_12v_soc);
      return {
        x: xFor(p.t),
        y: yFor(v),
        t: p.t,
        color: v < 75 ? "#f87171" : v < 82 ? "#fbbf24" : "#4ade80",
        tip: `${this._fmtDateTime(p.t)} (${p.kind}) • Session Min 12V: ${v}%`,
      };
    });

    const minV = Math.min(...vals);
    const maxV = Math.max(...vals);
    const avgV = vals.reduce((a, b) => a + b, 0) / vals.length;

    return {
      svg: `
        <svg class="cm-svg" viewBox="0 0 960 440">
          <defs>
            <linearGradient id="cm-v12-grad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#f59e0b" stop-opacity="0.24" />
              <stop offset="100%" stop-color="#f59e0b" stop-opacity="0.01" />
            </linearGradient>
          </defs>
          ${yTicks.join("")}
          ${xTicks.join("")}
          ${watchLine}
          <polygon fill="url(#cm-v12-grad)" points="${area}" />
          <polyline fill="none" stroke="#f59e0b" stroke-width="2.3" stroke-linejoin="round" points="${poly}" />
          ${dots}
          <rect id="cm-drag-rect" x="0" y="${padT}" width="0" height="${h}" fill="rgba(56,189,248,0.18)" stroke="#38bdf8" stroke-width="1.2" style="display:none;pointer-events:none;" />
          <line id="cm-xhair-v" x1="0" y1="${padT}" x2="0" y2="${padT + h}" stroke="rgba(248,250,252,0.45)" stroke-width="1" stroke-dasharray="3 3" style="display:none;pointer-events:none;" />
          <circle id="cm-xhair-dot" cx="0" cy="0" r="6" fill="#0b1220" stroke="#fbbf24" stroke-width="2.4" style="display:none;pointer-events:none;" />
        </svg>`,
      yLo,
      yHi,
      points: modalPts,
      meta: { padL, padR, padT, padB, w, h, tMin, tMax, fullMin, fullMax, draggable: true },
      subtitle: `${activePts.length} sessions • ${this._fmtDateTime(tMin)} → ${this._fmtDateTime(tMax)}`,
      stats: [
        { k: "Sessions", v: String(activePts.length) },
        { k: "Period Low", v: `${minV}%`, cls: minV < 75 ? "danger" : minV < 82 ? "warn" : "good" },
        { k: "Average", v: `${avgV.toFixed(1)}%` },
        { k: "Period High", v: `${maxV}%` },
      ],
    };
  }

  _buildModalPackTemp(d) {
    const m = this._modal;
    const isF = this._useFahrenheit();
    const tUnit = isF ? "°F" : "°C";
    const allPts = (d.health_series || []).filter((p) => p.pack_temp_min_c != null || p.outside_temp_c != null);
    const padL = 62, padR = 24, padT = 22, padB = 40;
    const w = 960 - padL - padR;
    const h = 440 - padT - padB;

    if (allPts.length < 2) {
      return {
        svg: `<svg class="cm-svg" viewBox="0 0 960 440"><text x="480" y="220" fill="#64748b" font-size="16" text-anchor="middle">Need at least 2 sessions for thermal trend</text></svg>`,
        points: [],
        meta: { padL, padR, padT, padB, w, h, tMin: 0, tMax: 0, draggable: false },
        stats: [],
        subtitle: "Insufficient thermal data",
      };
    }

    const fullMin = Number(allPts[0].t);
    const fullMax = Math.max(fullMin + 60_000, Number(allPts[allPts.length - 1].t));
    const filtered =
      m.zoomStart != null && m.zoomEnd != null
        ? allPts.filter((p) => p.t >= m.zoomStart && p.t <= m.zoomEnd)
        : allPts;
    const pts = filtered.length >= 2 ? filtered : allPts;

    const tMin = m.zoomStart != null ? m.zoomStart : Number(pts[0].t);
    const tMax = Math.max(tMin + 60_000, m.zoomEnd != null ? m.zoomEnd : Number(pts[pts.length - 1].t));
    const spanMs = tMax - tMin;

    const allVals = [];
    const pkVals = [];
    const outVals = [];
    pts.forEach((p) => {
      if (p.pack_temp_min_c != null) {
        const v = this._tempVal(p.pack_temp_min_c);
        allVals.push(v);
        pkVals.push(v);
      }
      if (p.outside_temp_c != null) {
        const v = this._tempVal(p.outside_temp_c);
        allVals.push(v);
        outVals.push(v);
      }
    });

    const freezeVal = isF ? 32 : 0;
    const autoMin = Math.floor(Math.min(freezeVal - 4, ...allVals) - 3);
    const autoMax = Math.ceil(Math.max(freezeVal + 8, ...allVals) + 3);
    const [yLo, yHi] = this._resolveModalYBounds(autoMin, autoMax, isF ? -10 : -25, isF ? 100 : 40);

    const xFor = (t) => padL + ((Number(t) - tMin) / spanMs) * w;
    const yFor = (v) => padT + h - ((Math.max(yLo, Math.min(yHi, v)) - yLo) / (yHi - yLo)) * h;

    const yTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tv = yLo + ((yHi - yLo) * i) / 5;
      const y = yFor(tv);
      yTicks.push(
        `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${padL + w}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.13)" />` +
          `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" fill="#94a3b8" font-size="11.5" text-anchor="end">${tv.toFixed(0)}${tUnit}</text>`
      );
    }
    const xTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tt = tMin + (spanMs * i) / 5;
      const x = xFor(tt);
      xTicks.push(
        `<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${padT + h}" stroke="rgba(148,163,184,0.08)" />` +
          `<text x="${x.toFixed(1)}" y="${padT + h + 22}" fill="#94a3b8" font-size="11" text-anchor="${i === 0 ? "start" : i === 5 ? "end" : "middle"}">${this._esc(this._fmtAxisTime(tt, spanMs))}</text>`
      );
    }

    const freezeLine =
      freezeVal >= yLo && freezeVal <= yHi
        ? `<line x1="${padL}" y1="${yFor(freezeVal).toFixed(1)}" x2="${padL + w}" y2="${yFor(freezeVal).toFixed(1)}" stroke="rgba(226,232,240,0.45)" stroke-dasharray="5 4" />` +
          `<text x="${padL + w - 4}" y="${(yFor(freezeVal) - 5).toFixed(1)}" fill="#cbd5e1" font-size="10.5" text-anchor="end">Freezing (${freezeVal}${tUnit})</text>`
        : "";

    const pkPts = pts.filter((p) => p.pack_temp_min_c != null);
    const outPts = pts.filter((p) => p.outside_temp_c != null);
    const pkPoly = pkPts.map((p) => `${xFor(p.t).toFixed(1)},${yFor(this._tempVal(p.pack_temp_min_c)).toFixed(1)}`).join(" ");
    const outPoly = outPts.map((p) => `${xFor(p.t).toFixed(1)},${yFor(this._tempVal(p.outside_temp_c)).toFixed(1)}`).join(" ");
    const pkArea =
      pkPts.length >= 2
        ? `${xFor(pkPts[0].t).toFixed(1)},${(padT + h).toFixed(1)} ${pkPoly} ${xFor(pkPts[pkPts.length - 1].t).toFixed(1)},${(padT + h).toFixed(1)}`
        : "";
    const pkDots = pkPts
      .map((p) => `<circle cx="${xFor(p.t).toFixed(1)}" cy="${yFor(this._tempVal(p.pack_temp_min_c)).toFixed(1)}" r="4" fill="#38bdf8" stroke="#070b12" stroke-width="1.1"></circle>`)
      .join("");

    const modalPts = pts.map((p) => {
      const mainY = p.pack_temp_min_c != null ? yFor(this._tempVal(p.pack_temp_min_c)) : yFor(this._tempVal(p.outside_temp_c));
      const pkStr = p.pack_temp_min_c != null ? `Pack Min ${this._fmtTemp(p.pack_temp_min_c, 1)}` : "";
      const outStr = p.outside_temp_c != null ? `Outside ${this._fmtTemp(p.outside_temp_c, 0)}` : "";
      const deltaStr =
        p.pack_temp_min_c != null && p.outside_temp_c != null
          ? ` (Δ ${(this._tempVal(p.pack_temp_min_c) - this._tempVal(p.outside_temp_c)).toFixed(1)}${tUnit})`
          : "";
      return {
        x: xFor(p.t),
        y: mainY,
        t: p.t,
        color: "#38bdf8",
        tip: `${this._fmtDateTime(p.t)} • ${[pkStr, outStr].filter(Boolean).join(" • ")}${deltaStr}`,
      };
    });

    return {
      svg: `
        <svg class="cm-svg" viewBox="0 0 960 440">
          <defs>
            <linearGradient id="cm-pack-grad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.24" />
              <stop offset="100%" stop-color="#38bdf8" stop-opacity="0.01" />
            </linearGradient>
          </defs>
          ${yTicks.join("")}
          ${xTicks.join("")}
          ${freezeLine}
          ${pkArea ? `<polygon fill="url(#cm-pack-grad)" points="${pkArea}" />` : ""}
          ${outPoly ? `<polyline fill="none" stroke="#94a3b8" stroke-width="1.8" stroke-dasharray="5 4" points="${outPoly}" />` : ""}
          ${pkPoly ? `<polyline fill="none" stroke="#38bdf8" stroke-width="2.4" stroke-linejoin="round" points="${pkPoly}" />` : ""}
          ${pkDots}
          <rect id="cm-drag-rect" x="0" y="${padT}" width="0" height="${h}" fill="rgba(56,189,248,0.18)" stroke="#38bdf8" stroke-width="1.2" style="display:none;pointer-events:none;" />
          <line id="cm-xhair-v" x1="0" y1="${padT}" x2="0" y2="${padT + h}" stroke="rgba(248,250,252,0.45)" stroke-width="1" stroke-dasharray="3 3" style="display:none;pointer-events:none;" />
          <circle id="cm-xhair-dot" cx="0" cy="0" r="6" fill="#0b1220" stroke="#38bdf8" stroke-width="2.4" style="display:none;pointer-events:none;" />
        </svg>`,
      yLo,
      yHi,
      points: modalPts,
      meta: { padL, padR, padT, padB, w, h, tMin, tMax, fullMin, fullMax, draggable: true },
      subtitle: `${pts.length} sessions • ${this._fmtDateTime(tMin)} → ${this._fmtDateTime(tMax)}`,
      stats: [
        { k: "Pack Min Low", v: pkVals.length ? `${Math.min(...pkVals).toFixed(1)}${tUnit}` : "—" },
        { k: "Pack Min High", v: pkVals.length ? `${Math.max(...pkVals).toFixed(1)}${tUnit}` : "—" },
        { k: "Outside Low", v: outVals.length ? `${Math.min(...outVals).toFixed(0)}${tUnit}` : "—" },
        { k: "Outside High", v: outVals.length ? `${Math.max(...outVals).toFixed(0)}${tUnit}` : "—" },
      ],
    };
  }

  _buildModalEffTrend(d) {
    const m = this._modal;
    const isImp = this._useImperial();
    const scale = isImp ? 1.0 : 1.0 / 0.621371192;
    const unit = isImp ? "mi/kWh" : "km/kWh";
    const allPts = [...(d.trips || [])].reverse().filter((t) => t.mi_per_kwh != null);
    const padL = 62, padR = 24, padT = 22, padB = 40;
    const w = 960 - padL - padR;
    const h = 440 - padT - padB;

    if (!allPts.length) {
      return {
        svg: `<svg class="cm-svg" viewBox="0 0 960 440"><text x="480" y="220" fill="#64748b" font-size="16" text-anchor="middle">No efficiency trips in this timeframe</text></svg>`,
        points: [],
        meta: { padL, padR, padT, padB, w, h, tMin: 0, tMax: 0, draggable: false },
        stats: [],
        subtitle: "No trips in timeframe",
      };
    }

    const fullMin = Number(allPts[0].started_ms);
    const fullMax = Math.max(fullMin + 3600_000, Number(allPts[allPts.length - 1].started_ms));
    const filtered =
      m.zoomStart != null && m.zoomEnd != null
        ? allPts.filter((p) => p.started_ms >= m.zoomStart && p.started_ms <= m.zoomEnd)
        : allPts;
    const pts = filtered.length >= 1 ? filtered : allPts;

    const vals = pts.map((p) => Number(p.mi_per_kwh) * scale);
    const autoMin = 0;
    const autoMax = Math.ceil(Math.max(4.0 * scale, ...vals) * 1.12 * 10) / 10;
    const [yLo, yHi] = this._resolveModalYBounds(autoMin, autoMax, 0, 5.0 * scale);

    const tMin = m.zoomStart != null ? m.zoomStart : Number(pts[0].started_ms);
    const tMax = Math.max(tMin + 3600_000, m.zoomEnd != null ? m.zoomEnd : Number(pts[pts.length - 1].started_ms));
    const spanMs = tMax - tMin;

    const step = w / Math.max(1, pts.length);
    const barW = Math.max(5, Math.min(34, step * 0.66));
    const xIdx = (i) => padL + i * step + step / 2;
    const yFor = (v) => padT + h - ((Math.max(yLo, Math.min(yHi, v)) - yLo) / (yHi - yLo)) * h;

    const yTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tv = yLo + ((yHi - yLo) * i) / 5;
      const y = yFor(tv);
      yTicks.push(
        `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${padL + w}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.13)" />` +
          `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" fill="#94a3b8" font-size="11.5" text-anchor="end">${tv.toFixed(1)}</text>`
      );
    }

    const bars = pts
      .map((p, i) => {
        const v = vals[i];
        const cx = xIdx(i);
        const x = cx - barW / 2;
        const y = yFor(v);
        const bh = Math.max(2, padT + h - y);
        const showLbl = pts.length <= 12 || i === 0 || i === pts.length - 1 || i % Math.ceil(pts.length / 7) === 0;
        const lbl = new Date(p.started_ms).toLocaleDateString(undefined, { month: "numeric", day: "numeric" });
        return (
          `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="4" fill="url(#cm-eff-grad)" fill-opacity="0.9"></rect>` +
          (showLbl ? `<text x="${cx.toFixed(1)}" y="${padT + h + 22}" fill="#94a3b8" font-size="11" text-anchor="middle">${lbl}</text>` : "")
        );
      })
      .join("");

    const avgPoly = vals
      .map((_, i) => {
        const sl = vals.slice(Math.max(0, i - 3), i + 1);
        const avg = sl.reduce((a, b) => a + b, 0) / sl.length;
        return `${xIdx(i).toFixed(1)},${yFor(avg).toFixed(1)}`;
      })
      .join(" ");

    const modalPts = pts.map((p, i) => ({
      x: xIdx(i),
      y: yFor(vals[i]),
      t: p.started_ms,
      sid: p.primary_session_id,
      color: "#38bdf8",
      tip: `${this._fmtDateTime(p.started_ms)} • ${vals[i].toFixed(2)} ${unit} • ${this._fmtDist(p.distance_km, 1)} • Out ${this._fmtTemp(p.avg_outside_temp_c, 0)} (click to open in Garage)`,
    }));

    const totDist = pts.reduce((a, p) => a + (Number(p.distance_mi) || 0), 0);
    const totKwh = pts.reduce((a, p) => a + (Number(p.energy_used_kwh) || 0), 0);
    const wAvg = totKwh > 0.05 ? (totDist / totKwh) * scale : null;

    return {
      svg: `
        <svg class="cm-svg" viewBox="0 0 960 440">
          <defs>
            <linearGradient id="cm-eff-grad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.95" />
              <stop offset="100%" stop-color="#0284c7" stop-opacity="0.34" />
            </linearGradient>
          </defs>
          ${yTicks.join("")}
          ${bars}
          ${pts.length >= 2 ? `<polyline fill="none" stroke="#fbbf24" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" points="${avgPoly}" />` : ""}
          <rect id="cm-drag-rect" x="0" y="${padT}" width="0" height="${h}" fill="rgba(56,189,248,0.18)" stroke="#38bdf8" stroke-width="1.2" style="display:none;pointer-events:none;" />
          <line id="cm-xhair-v" x1="0" y1="${padT}" x2="0" y2="${padT + h}" stroke="rgba(248,250,252,0.45)" stroke-width="1" stroke-dasharray="3 3" style="display:none;pointer-events:none;" />
          <circle id="cm-xhair-dot" cx="0" cy="0" r="6" fill="#0b1220" stroke="#38bdf8" stroke-width="2.4" style="display:none;pointer-events:none;" />
        </svg>`,
      yLo,
      yHi,
      points: modalPts,
      meta: { padL, padR, padT, padB, w, h, tMin, tMax, fullMin, fullMax, draggable: true },
      subtitle: `${pts.length} stitched trips • ${this._fmtDateTime(tMin)} → ${this._fmtDateTime(tMax)}`,
      defaultReadout: "Hover any bar to inspect trip • Click a bar to open in Garage Panel • Drag to zoom timeframe.",
      stats: [
        { k: "Trips Shown", v: String(pts.length) },
        { k: "Weighted Avg", v: wAvg != null ? `${wAvg.toFixed(2)} ${unit}` : "—", cls: "good" },
        { k: "Best Trip", v: `${Math.max(...vals).toFixed(2)} ${unit}` },
        { k: "Lowest Trip", v: `${Math.min(...vals).toFixed(2)} ${unit}` },
      ],
    };
  }

  _buildModalTempScatter(d) {
    const m = this._modal;
    const isImp = this._useImperial();
    const isF = this._useFahrenheit();
    const eScale = isImp ? 1.0 : 1.0 / 0.621371192;
    const eUnit = isImp ? "mi/kWh" : "km/kWh";
    const tUnit = isF ? "°F" : "°C";
    const rawPts = d.temp_scatter || [];
    const pts = m.scatterFilter === "all" ? rawPts : rawPts.filter((p) => p.speed_class === m.scatterFilter);

    const padL = 62, padR = 24, padT = 22, padB = 42;
    const w = 960 - padL - padR;
    const h = 440 - padT - padB;

    if (!pts.length) {
      return {
        svg: `<svg class="cm-svg" viewBox="0 0 960 440"><text x="480" y="220" fill="#64748b" font-size="16" text-anchor="middle">No matching trips with outside temperature</text></svg>`,
        points: [],
        meta: { padL, padR, padT, padB, w, h, draggable: false, is2d: true },
        stats: [],
        subtitle: "No matching trips",
      };
    }

    const xs = pts.map((p) => this._tempVal(p.temp_c));
    const ys = pts.map((p) => Number(p.mi_per_kwh) * eScale);
    let minX = Math.min(...xs) - 5;
    let maxX = Math.max(...xs) + 5;
    if (maxX - minX < 15) {
      minX -= 8;
      maxX += 8;
    }
    const autoMin = Math.max(0, Math.floor((Math.min(...ys) - 0.3) * 10) / 10);
    const autoMax = Math.ceil(Math.max(autoMin + 1.2, Math.max(...ys) + 0.3) * 10) / 10;
    const [yLo, yHi] = this._resolveModalYBounds(autoMin, autoMax, 0, 5.0 * eScale);

    const xFor = (v) => padL + ((v - minX) / (maxX - minX)) * w;
    const yFor = (v) => padT + h - ((Math.max(yLo, Math.min(yHi, v)) - yLo) / (yHi - yLo)) * h;

    const yTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tv = yLo + ((yHi - yLo) * i) / 5;
      const y = yFor(tv);
      yTicks.push(
        `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${padL + w}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.13)" />` +
          `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" fill="#94a3b8" font-size="11.5" text-anchor="end">${tv.toFixed(1)}</text>`
      );
    }
    const xTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tv = minX + ((maxX - minX) * i) / 5;
      const x = xFor(tv);
      xTicks.push(
        `<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${padT + h}" stroke="rgba(148,163,184,0.08)" />` +
          `<text x="${x.toFixed(1)}" y="${padT + h + 24}" fill="#94a3b8" font-size="11.5" text-anchor="middle">${tv.toFixed(0)}${tUnit}</text>`
      );
    }

    let trendLine = "";
    let slopePer10 = null;
    if (pts.length >= 3) {
      const mx = xs.reduce((a, b) => a + b, 0) / xs.length;
      const my = ys.reduce((a, b) => a + b, 0) / ys.length;
      let num = 0, den = 0;
      for (let i = 0; i < xs.length; i++) {
        num += (xs[i] - mx) * (ys[i] - my);
        den += (xs[i] - mx) * (xs[i] - mx);
      }
      if (den > 1.0) {
        const slope = num / den;
        slopePer10 = slope * 10;
        const intercept = my - slope * mx;
        const x1 = minX + 1, x2 = maxX - 1;
        const y1 = Math.max(yLo, Math.min(yHi, slope * x1 + intercept));
        const y2 = Math.max(yLo, Math.min(yHi, slope * x2 + intercept));
        trendLine = `<line x1="${xFor(x1).toFixed(1)}" y1="${yFor(y1).toFixed(1)}" x2="${xFor(x2).toFixed(1)}" y2="${yFor(y2).toFixed(1)}" stroke="#f59e0b" stroke-width="2.2" stroke-dasharray="6 4" />`;
      }
    }

    const dots = pts
      .map((p, i) => {
        const cx = xFor(xs[i]);
        const cy = yFor(ys[i]);
        const r = Math.max(5.5, Math.min(11, 4.2 + Math.sqrt(Number(p.distance_mi) || 1) * 1.05));
        const col = p.speed_class === "highway" ? "#38bdf8" : "#4ade80";
        return `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${r.toFixed(1)}" fill="${col}" fill-opacity="0.86" stroke="#070b12" stroke-width="1.4"></circle>`;
      })
      .join("");

    const modalPts = pts.map((p, i) => ({
      x: xFor(xs[i]),
      y: yFor(ys[i]),
      sid: p.id,
      color: p.speed_class === "highway" ? "#38bdf8" : "#4ade80",
      tip: `${this._fmtDateTime(p.t)} • ${xs[i].toFixed(0)}${tUnit} • ${ys[i].toFixed(2)} ${eUnit} • ${Number(p.distance_mi).toFixed(1)} mi (${p.speed_class}, max ${p.max_speed_mph} mph) — click to open`,
    }));

    const avgY = ys.reduce((a, b) => a + b, 0) / ys.length;
    return {
      svg: `
        <svg class="cm-svg" viewBox="0 0 960 440">
          ${yTicks.join("")}
          ${xTicks.join("")}
          ${trendLine}
          ${dots}
          <line id="cm-xhair-v" x1="0" y1="${padT}" x2="0" y2="${padT + h}" stroke="rgba(248,250,252,0.35)" stroke-width="1" stroke-dasharray="3 3" style="display:none;pointer-events:none;" />
          <circle id="cm-xhair-dot" cx="0" cy="0" r="8" fill="none" stroke="#f8fafc" stroke-width="2.4" style="display:none;pointer-events:none;" />
        </svg>`,
      yLo,
      yHi,
      points: modalPts,
      meta: { padL, padR, padT, padB, w, h, draggable: false, is2d: true },
      subtitle: `${pts.length} trips • Temperature span ${Math.min(...xs).toFixed(0)}${tUnit} to ${Math.max(...xs).toFixed(0)}${tUnit}`,
      stats: [
        { k: "Trips Plotted", v: String(pts.length) },
        { k: "Mean Efficiency", v: `${avgY.toFixed(2)} ${eUnit}`, cls: "good" },
        { k: "Temp Sensitivity", v: slopePer10 != null ? `${slopePer10 >= 0 ? "+" : ""}${slopePer10.toFixed(2)} ${eUnit} / 10${tUnit}` : "—" },
        { k: "Temp Range", v: `${Math.min(...xs).toFixed(0)}–${Math.max(...xs).toFixed(0)}${tUnit}` },
      ],
    };
  }

  _buildModalDailyCharging(d) {
    const m = this._modal;
    const allDays = d.daily_charging || [];
    const padL = 62, padR = 24, padT = 22, padB = 40;
    const w = 960 - padL - padR;
    const h = 440 - padT - padB;

    if (!allDays.length) {
      return {
        svg: `<svg class="cm-svg" viewBox="0 0 960 440"><text x="480" y="220" fill="#64748b" font-size="16" text-anchor="middle">No Emporia charging history in this timeframe</text></svg>`,
        points: [],
        meta: { padL, padR, padT, padB, w, h, draggable: false },
        stats: [],
        subtitle: "No charging history",
      };
    }

    const withTs = allDays.map((day) => ({ ...day, t: new Date(`${day.date}T12:00:00`).getTime() }));
    const fullMin = withTs[0].t;
    const fullMax = Math.max(fullMin + 86_400_000, withTs[withTs.length - 1].t);
    const filtered =
      m.zoomStart != null && m.zoomEnd != null
        ? withTs.filter((day) => day.t >= m.zoomStart && day.t <= m.zoomEnd)
        : withTs;
    const days = filtered.length >= 1 ? filtered : withTs;

    const autoMax = Math.ceil(Math.max(10, ...days.map((day) => Number(day.total_kwh) || 0)) * 1.15);
    const [yLo, yHi] = this._resolveModalYBounds(0, autoMax, 0, Math.max(60, autoMax));

    const step = w / days.length;
    const barW = Math.max(8, Math.min(44, step * 0.68));
    const yFor = (v) => padT + h - ((Math.max(yLo, Math.min(yHi, v)) - yLo) / (yHi - yLo)) * h;

    const yTicks = [];
    for (let i = 0; i <= 5; i++) {
      const tv = yLo + ((yHi - yLo) * i) / 5;
      const y = yFor(tv);
      yTicks.push(
        `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${padL + w}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.13)" />` +
          `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" fill="#94a3b8" font-size="11.5" text-anchor="end">${tv.toFixed(0)} kWh</text>`
      );
    }

    const bars = days
      .map((day, i) => {
        const p = Number(day.primary_kwh) || 0;
        const s = Number(day.secondary_kwh) || 0;
        const cx = padL + i * step + step / 2;
        const x = cx - barW / 2;
        const yP = yFor(p);
        const hP = Math.max(0, padT + h - yP);
        const yS = yFor(p + s);
        const hS = Math.max(0, yP - yS);
        const showLbl = days.length <= 16 || i === 0 || i === days.length - 1 || i % Math.ceil(days.length / 10) === 0;
        return (
          (hP > 0 ? `<rect x="${x.toFixed(1)}" y="${yP.toFixed(1)}" width="${barW.toFixed(1)}" height="${hP.toFixed(1)}" rx="3" fill="url(#cm-chg-b)"></rect>` : "") +
          (hS > 0 ? `<rect x="${x.toFixed(1)}" y="${yS.toFixed(1)}" width="${barW.toFixed(1)}" height="${hS.toFixed(1)}" rx="3" fill="url(#cm-chg-w)"></rect>` : "") +
          (showLbl ? `<text x="${cx.toFixed(1)}" y="${padT + h + 22}" fill="#94a3b8" font-size="11" text-anchor="middle">${day.label}</text>` : "")
        );
      })
      .join("");

    const modalPts = days.map((day, i) => {
      const p = Number(day.primary_kwh) || 0;
      const s = Number(day.secondary_kwh) || 0;
      return {
        x: padL + i * step + step / 2,
        y: yFor(p + s),
        t: day.t,
        color: "#38bdf8",
        tip: `${day.date} • Total ${(p + s).toFixed(1)} kWh (Black ${p.toFixed(1)} • White ${s.toFixed(1)}) • Est. $${Number(day.est_cost_usd || 0).toFixed(2)} (@ ${day.avg_rate_cents}¢/kWh)`,
      };
    });

    const sumBlack = days.reduce((a, day) => a + (Number(day.primary_kwh) || 0), 0);
    const sumWhite = days.reduce((a, day) => a + (Number(day.secondary_kwh) || 0), 0);
    const sumCost = days.reduce((a, day) => a + (Number(day.est_cost_usd) || 0), 0);
    const tMin = m.zoomStart != null ? m.zoomStart : days[0].t;
    const tMax = Math.max(tMin + 86_400_000, m.zoomEnd != null ? m.zoomEnd : days[days.length - 1].t);

    return {
      svg: `
        <svg class="cm-svg" viewBox="0 0 960 440">
          <defs>
            <linearGradient id="cm-chg-b" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.95" />
              <stop offset="100%" stop-color="#0284c7" stop-opacity="0.45" />
            </linearGradient>
            <linearGradient id="cm-chg-w" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#c084fc" stop-opacity="0.95" />
              <stop offset="100%" stop-color="#7e22ce" stop-opacity="0.5" />
            </linearGradient>
          </defs>
          ${yTicks.join("")}
          ${bars}
          <rect id="cm-drag-rect" x="0" y="${padT}" width="0" height="${h}" fill="rgba(56,189,248,0.18)" stroke="#38bdf8" stroke-width="1.2" style="display:none;pointer-events:none;" />
          <line id="cm-xhair-v" x1="0" y1="${padT}" x2="0" y2="${padT + h}" stroke="rgba(248,250,252,0.45)" stroke-width="1" stroke-dasharray="3 3" style="display:none;pointer-events:none;" />
          <circle id="cm-xhair-dot" cx="0" cy="0" r="6" fill="#0b1220" stroke="#38bdf8" stroke-width="2.4" style="display:none;pointer-events:none;" />
        </svg>`,
      yLo,
      yHi,
      points: modalPts,
      meta: { padL, padR, padT, padB, w, h, tMin, tMax, fullMin, fullMax, draggable: true },
      subtitle: `${days.length} days (${days[0].date} → ${days[days.length - 1].date})`,
      stats: [
        { k: "Total Wall kWh", v: `${(sumBlack + sumWhite).toFixed(1)} kWh` },
        { k: "Black EV", v: `${sumBlack.toFixed(1)} kWh` },
        { k: "White EV", v: `${sumWhite.toFixed(1)} kWh` },
        { k: "Est. Cost", v: `$${sumCost.toFixed(2)}`, cls: "good" },
      ],
    };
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
