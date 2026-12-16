/**
 * Built-in Home Assistant Sidebar Panel (<gen5w-garage-panel>) for Hyundai / Kia / Genesis Gen5W.
 * Multi-vehicle switcher, HA US/Metric unit auto-detection, 1 Hz charts, GPS route map, log viewer & Wireless ADB OTA.
 */
class Gen5wGaragePanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._vehicles = [];
    this._selectedVid = this._readSaved("gen5w_selected_vid", "");
    this._unitOverride = this._readSaved("gen5w_unit_override", "auto"); // "auto" | "us" | "metric"
    this._keepAwakeMins = this._readSaved("gen5w_keep_awake_mins", "30");
    this._selectedSessionId = "";
    this._sessionDetail = null;
    this._logFilter = "";
    this._adbOutput = "";
    this._busy = false;
    this._ghScope = "24h";
    this._ghNote = "";
    this._ghIncludeAdb = null;
    this._ghScrub = null;
    this._ghBusy = false;
    this._ghStatus = "";
    this._ghResult = null;
    this._ghError = "";
    this._initialized = false;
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

  set hass(hass) {
    this._hass = hass;
    if (!this._initialized && hass) {
      this._initialized = true;
      this._renderShell();
      this._loadVehicles();
    }
  }

  _useImperialLength() {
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

  _fmtDistFromKm(km, digits = 1) {
    if (km === undefined || km === null || Number.isNaN(Number(km))) return "—";
    const n = Number(km);
    if (this._useImperialLength()) {
      return `${(n * 0.621371192).toFixed(digits)} mi`;
    }
    return `${n.toFixed(digits)} km`;
  }

  _fmtTempFromC(c, digits = 1) {
    if (c === undefined || c === null || Number.isNaN(Number(c))) return "—";
    const n = Number(c);
    if (this._useFahrenheit()) {
      return `${((n * 9) / 5 + 32).toFixed(digits)} °F`;
    }
    return `${n.toFixed(digits)} °C`;
  }

  _fmtSpeedFromKmh(kmh, digits = 1) {
    if (kmh === undefined || kmh === null || Number.isNaN(Number(kmh))) return "0";
    const n = Number(kmh);
    if (this._useImperialLength()) {
      return `${(n * 0.621371192).toFixed(digits)} mph`;
    }
    return `${n.toFixed(digits)} km/h`;
  }

  async _apiFetch(path, options = {}) {
    if (this._hass && typeof this._hass.fetchWithAuth === "function") {
      return this._hass.fetchWithAuth(path, options);
    }
    return fetch(path, options);
  }

  async _loadVehicles() {
    try {
      const res = await this._apiFetch("/api/gen5w/admin/vehicles");
      const data = await res.json();
      if (data && data.ok) {
        this._vehicles = data.vehicles || [];
        if (
          this._vehicles.length > 0 &&
          (!this._selectedVid || !this._vehicles.some((v) => v.vehicle_id === this._selectedVid))
        ) {
          this._selectedVid = this._vehicles[0].vehicle_id;
          this._writeSaved("gen5w_selected_vid", this._selectedVid);
        }
        const cur = this._currentVehicle();
        if (cur && cur.sessions && cur.sessions.length > 0) {
          let requestedSid = "";
          try {
            const qp = new URLSearchParams(window.location.search || "");
            requestedSid = qp.get("session") || "";
          } catch (_) {}
          if (requestedSid && cur.sessions.some((s) => s.id === requestedSid)) {
            this._selectedSessionId = requestedSid;
            await this._loadSessionDetail(cur.vehicle_id, this._selectedSessionId, false);
          } else {
            const validSid = cur.sessions.some((s) => s.id === this._selectedSessionId);
            if (!this._selectedSessionId || !validSid) {
              this._selectedSessionId = cur.sessions[0].id;
              await this._loadSessionDetail(cur.vehicle_id, this._selectedSessionId, false);
            }
          }
        } else {
          this._selectedSessionId = "";
          this._sessionDetail = null;
        }
        this._updateView();
      }
    } catch (err) {
      this._adbOutput = "Error loading Gen5W vehicles: " + err;
      this._updateView();
    }
  }

  async _selectVehicle(vid) {
    if (!vid || vid === this._selectedVid) return;
    this._selectedVid = vid;
    this._writeSaved("gen5w_selected_vid", vid);
    this._selectedSessionId = "";
    this._sessionDetail = null;
    this._adbOutput = "";
    this._ghIncludeAdb = null;
    this._ghScrub = null;
    this._ghStatus = "";
    this._ghResult = null;
    this._ghError = "";
    const cur = this._currentVehicle();
    if (cur && cur.sessions && cur.sessions.length > 0) {
      this._selectedSessionId = cur.sessions[0].id;
      await this._loadSessionDetail(cur.vehicle_id, this._selectedSessionId, false);
    }
    this._updateView();
  }

  async _loadSessionDetail(vid, sid, rerender = true) {
    this._selectedSessionId = sid;
    try {
      const res = await this._apiFetch(
        `/api/gen5w/admin/session/${encodeURIComponent(vid)}/${encodeURIComponent(sid)}`
      );
      const data = await res.json();
      if (data && data.ok) {
        this._sessionDetail = data.detail;
      }
    } catch (err) {
      this._adbOutput = "Failed loading session detail: " + err;
    }
    if (rerender) this._updateView();
  }

  async _sendCommand(cmd, params = {}) {
    const v = this._currentVehicle();
    if (!v) return;
    try {
      const res = await this._apiFetch(`/api/gen5w/admin/command/${encodeURIComponent(v.vehicle_id)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ command: cmd, params }),
      });
      const data = await res.json();
      this._adbOutput = data.ok
        ? `Command '${cmd}' -> ${data.dispatched} (${data.id})`
        : `Command error: ${data.error}`;
      setTimeout(() => this._loadVehicles(), 900);
    } catch (err) {
      this._adbOutput = `Command failed: ${err}`;
    }
    this._updateView();
  }

  async _downloadScrubbedBundle() {
    const v = this._currentVehicle();
    if (!v) return;
    this._adbOutput = "Building PII/GPS-scrubbed diagnostic bundle...";
    this._updateView();
    try {
      const res = await this._apiFetch(
        `/api/gen5w/admin/export_scrubbed/${encodeURIComponent(v.vehicle_id)}`
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `gen5w-scrubbed-${v.vehicle_id}.tar.gz`;
      a.click();
      URL.revokeObjectURL(url);
      this._adbOutput = "Downloaded scrubbed diagnostic bundle (GPS, IPs, MACs, SSIDs, & tokens stripped).";
    } catch (err) {
      this._adbOutput = "Scrubbed bundle export failed: " + err;
    }
    this._updateView();
  }

  async _uploadLogsToGithub() {
    const v = this._currentVehicle();
    if (!v || this._ghBusy) return;
    const gh = v.github_upload || {};
    if (!gh.configured) {
      this._ghError =
        "GitHub upload is not configured yet. Open Settings → Devices & Services → Gen5W → Configure and enter your GitHub Logs Repository and Personal Access Token.";
      this._ghResult = null;
      this._updateView();
      return;
    }
    const scopeEl = this.shadowRoot.getElementById("gh-scope");
    const noteEl = this.shadowRoot.getElementById("gh-note");
    const adbEl = this.shadowRoot.getElementById("gh-adb");
    const scrubEl = this.shadowRoot.getElementById("gh-scrub");
    const ipInput = this.shadowRoot.getElementById("adb-ip-input");

    this._ghScope = (scopeEl && scopeEl.value) || this._ghScope || "24h";
    this._ghNote = (noteEl && noteEl.value) || "";
    this._ghIncludeAdb = adbEl ? !!adbEl.checked : Boolean(v.online);
    this._ghScrub = scrubEl ? !!scrubEl.checked : Boolean(gh.scrub_default);

    this._ghBusy = true;
    this._ghError = "";
    this._ghResult = null;
    this._ghStatus = `Packaging ${this._ghScope} logs${this._ghIncludeAdb ? " + pulling live ADB logs" : ""} and uploading to ${gh.repo}...`;
    this._updateView();

    try {
      const res = await this._apiFetch(`/api/gen5w/admin/upload_github/${encodeURIComponent(v.vehicle_id)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scope: this._ghScope,
          session_id: this._selectedSessionId || "",
          note: this._ghNote,
          include_adb: this._ghIncludeAdb,
          scrub_pii: this._ghScrub,
          car_ip: (ipInput && ipInput.value.trim()) || v.car_ip || "",
        }),
      });
      const data = await res.json();
      if (!res.ok || !data || !data.ok) {
        this._ghError = (data && data.error) || `Upload failed (HTTP ${res.status})`;
        this._ghStatus = "";
      } else {
        this._ghResult = data;
        this._ghStatus = "";
      }
    } catch (err) {
      this._ghError = `GitHub upload request failed: ${err}`;
      this._ghStatus = "";
    } finally {
      this._ghBusy = false;
      this._updateView();
    }
  }

  async _runAdbAction(action, extra = {}) {
    const v = this._currentVehicle();
    if (!v || this._busy) return;
    const ipInput = this.shadowRoot.getElementById("adb-ip-input");
    const carIp = (ipInput && ipInput.value.trim()) || v.car_ip || "";
    this._busy = true;
    this._adbOutput = `Running Wireless ADB '${action}' against ${carIp || "(no IP)"}:${v.adb_port}...`;
    this._updateView();
    try {
      const res = await this._apiFetch(`/api/gen5w/admin/adb/${encodeURIComponent(v.vehicle_id)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, car_ip: carIp, ...extra }),
      });
      const data = await res.json();
      if (!data.ok) {
        this._adbOutput = `ADB ${action} error: ${data.error || JSON.stringify(data)}`;
      } else if (action === "bootstrap") {
        this._adbOutput = "Wireless ADB Bootstrap complete:\n• " + (data.steps || []).join("\n• ");
      } else if (action === "logcat") {
        this._adbOutput = data.logcat || "(empty logcat)";
      } else if (action === "car_report") {
        this._adbOutput = `Pulled ${data.filename}:\n` + JSON.stringify(data.report, null, 2).slice(0, 6000);
      } else if (action === "install_zip") {
        const fmtLabel = data.package_format === "nemesis" ? "NEMESIS package" : "HMG-API mod";
        const pkgDesc = [data.package_id || data.filename, data.package_version].filter(Boolean).join(" ");
        const rebootNote = data.reboot_recommended
          ? "\n\n⚠ Reboot the head unit so the updated HMG-API core runtime loads."
          : "";
        this._adbOutput = `Installed (${fmtLabel}: ${pkgDesc}):\n${data.output || "OK"}${rebootNote}`;
      } else {
        this._adbOutput = JSON.stringify(data, null, 2);
      }
      await this._loadVehicles();
    } catch (err) {
      this._adbOutput = `ADB request failed: ${err}`;
    } finally {
      this._busy = false;
      this._updateView();
    }
  }

  async _uploadModZip(file) {
    if (!file) return;
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    const zipB64 = btoa(bin);
    await this._runAdbAction("install_zip", { filename: file.name, zip_b64: zipB64 });
  }

  _currentVehicle() {
    return this._vehicles.find((x) => x.vehicle_id === this._selectedVid) || this._vehicles[0] || null;
  }

  _cycleUnits() {
    const next = this._unitOverride === "auto" ? "us" : this._unitOverride === "us" ? "metric" : "auto";
    this._unitOverride = next;
    this._writeSaved("gen5w_unit_override", next);
    this._updateView();
  }

  _renderShell() {
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          min-height: 100vh;
          background: var(--primary-background-color, #0b1017);
          color: var(--primary-text-color, #eef2f6);
          font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
          padding: 20px 24px 48px;
          box-sizing: border-box;
        }
        .vehicle-bar {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 8px;
          margin-bottom: 14px;
          padding-bottom: 12px;
          border-bottom: 1px solid rgba(148,163,184,0.16);
        }
        .veh-tab {
          background: #131c27;
          color: #cbd5e1;
          border: 1px solid rgba(148,163,184,0.25);
          border-radius: 999px;
          padding: 7px 15px;
          font-size: 13px;
          font-weight: 600;
          cursor: pointer;
          display: inline-flex;
          align-items: center;
          gap: 7px;
        }
        .veh-tab.active {
          background: rgba(2,132,199,0.24);
          border-color: #38bdf8;
          color: #fff;
        }
        .dot-on { color: #4ade80; }
        .dot-off { color: #64748b; }
        .topbar {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          margin-bottom: 18px;
        }
        .title-group h1 {
          margin: 0;
          font-size: 22px;
          font-weight: 700;
          letter-spacing: -0.01em;
        }
        .subtitle {
          font-size: 13px;
          color: var(--secondary-text-color, #94a3b8);
          margin-top: 3px;
        }
        .pill {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          padding: 5px 12px;
          border-radius: 999px;
          font-size: 12px;
          font-weight: 600;
        }
        .pill.online { background: rgba(34,197,94,0.16); color: #4ade80; border: 1px solid rgba(34,197,94,0.4); }
        .pill.offline { background: rgba(148,163,184,0.12); color: #94a3b8; border: 1px solid rgba(148,163,184,0.28); }
        .kpi-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
          gap: 12px;
          margin-bottom: 16px;
        }
        .card {
          background: var(--card-background-color, #131c27);
          border: 1px solid rgba(148,163,184,0.16);
          border-radius: 12px;
          padding: 14px 16px;
        }
        .kpi-label { font-size: 12px; color: var(--secondary-text-color, #94a3b8); }
        .kpi-val { font-size: 22px; font-weight: 700; margin-top: 4px; }
        .btn-row { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; align-items: center; }
        .keep-awake-group {
          display: inline-flex;
          align-items: center;
          gap: 0;
        }
        .keep-awake-group select {
          border-top-right-radius: 0;
          border-bottom-right-radius: 0;
          border-right: none;
          padding-right: 8px;
        }
        .keep-awake-group button {
          border-top-left-radius: 0;
          border-bottom-left-radius: 0;
        }
        button, .file-label, select {
          background: #1a2636;
          color: #f1f5f9;
          border: 1px solid rgba(56,189,248,0.35);
          border-radius: 8px;
          padding: 8px 13px;
          font-size: 13px;
          font-weight: 600;
          cursor: pointer;
          display: inline-flex;
          align-items: center;
          gap: 6px;
        }
        button.primary { background: #0284c7; border-color: #38bdf8; color: #fff; }
        button:disabled { opacity: 0.55; cursor: not-allowed; }
        button:hover:not(:disabled), .file-label:hover { filter: brightness(1.12); }
        .check-label {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          font-size: 13px;
          color: #cbd5e1;
          cursor: pointer;
          user-select: none;
        }
        .gh-banner {
          margin-top: 10px;
          padding: 10px 12px;
          border-radius: 8px;
          font-size: 13px;
          line-height: 1.45;
        }
        .gh-banner.ok {
          background: rgba(34,197,94,0.12);
          border: 1px solid rgba(34,197,94,0.4);
          color: #bbf7d0;
        }
        .gh-banner.err {
          background: rgba(239,68,68,0.14);
          border: 1px solid rgba(239,68,68,0.45);
          color: #fecaca;
        }
        .gh-banner.info {
          background: rgba(56,189,248,0.12);
          border: 1px solid rgba(56,189,248,0.35);
          color: #bae6fd;
        }
        .gh-banner a {
          color: #38bdf8;
          font-weight: 600;
          text-decoration: underline;
        }
        .split {
          display: grid;
          grid-template-columns: 320px 1fr;
          gap: 16px;
          margin-bottom: 16px;
        }
        @media (max-width: 960px) { .split { grid-template-columns: 1fr; } }
        .session-list { max-height: 560px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; }
        .session-item {
          padding: 10px 12px;
          border-radius: 9px;
          border: 1px solid rgba(148,163,184,0.16);
          cursor: pointer;
          background: rgba(15,23,42,0.45);
        }
        .session-item.active { border-color: #38bdf8; background: rgba(2,132,199,0.18); }
        .chart-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
          gap: 12px;
          margin-bottom: 12px;
        }
        svg.chart { width: 100%; height: 185px; background: rgba(10,15,22,0.55); border-radius: 8px; }
        pre.logbox {
          background: #090d13;
          color: #cbd5e1;
          padding: 12px;
          border-radius: 8px;
          font-size: 12px;
          max-height: 280px;
          overflow: auto;
          white-space: pre-wrap;
          word-break: break-word;
          margin: 8px 0 0;
        }
        input[type="text"] {
          background: #0b1119;
          color: #f1f5f9;
          border: 1px solid rgba(148,163,184,0.3);
          border-radius: 7px;
          padding: 7px 10px;
          font-size: 13px;
        }
      </style>
      <div id="content">Loading Gen5W integration...</div>
    `;
  }

  _updateView() {
    const root = this.shadowRoot.getElementById("content");
    if (!root) return;
    const v = this._currentVehicle();
    if (!v) {
      root.innerHTML = `<div class="card">No Gen5W vehicle configured yet. Add <b>Hyundai / Kia / Genesis Gen5W</b> in Settings → Devices & Services.</div>`;
      return;
    }

    const veh = (v.state && v.state.vehicle) || {};
    const net = (v.state && v.state.network) || {};
    const fmt = (val, suf = "") => (val !== undefined && val !== null ? `${val}${suf}` : "—");
    const sessions = v.sessions || [];
    const det = this._sessionDetail;
    const isImp = this._useImperialLength();
    const isF = this._useFahrenheit();
    const unitBadge =
      this._unitOverride === "auto"
        ? `Units: HA (${isImp ? "mi" : "km"} / ${isF ? "°F" : "°C"})`
        : `Units: ${isImp ? "US (mi / °F)" : "Metric (km / °C)"}`;

    const climateLabelNormal = isF ? "Start Climate (71°F)" : "Start Climate (21.5°C)";
    const climateLabelDefrost = isF ? "Climate + Defrost (73°F)" : "Climate + Defrost (23.0°C)";

    const switcherHtml =
      this._vehicles.length > 1
        ? `
      <div class="vehicle-bar">
        <span style="font-size:12px;color:#94a3b8;font-weight:600;margin-right:4px;">VEHICLES (${this._vehicles.length}):</span>
        ${this._vehicles
          .map(
            (item) => `
          <button class="veh-tab ${item.vehicle_id === v.vehicle_id ? "active" : ""}" data-vid="${this._esc(item.vehicle_id)}">
            <span class="${item.online ? "dot-on" : "dot-off"}">●</span>
            ${this._esc(item.vehicle_name)}
            ${
              item.state && item.state.vehicle && item.state.vehicle.hv_soc != null
                ? `<span style="opacity:0.75;font-weight:500;">${item.state.vehicle.hv_soc}%</span>`
                : ""
            }
          </button>`
          )
          .join("")}
      </div>`
        : "";

    root.innerHTML = `
      ${switcherHtml}

      <div class="topbar">
        <div class="title-group">
          <h1>${this._esc(v.vehicle_name)} — Gen5W Garage & Telemetry</h1>
          <div class="subtitle">
            ID: <code>${this._esc(v.vehicle_id)}</code> •
            Wi-Fi: ${this._esc(net.wifi_ip || v.car_ip || "offline")} •
            Wireless ADB: ${this._esc(net.adb_endpoint || (v.car_ip ? v.car_ip + ":" + v.adb_port : "closed"))} •
            Queued Wake Jobs: ${v.queued_commands ? v.queued_commands.length : 0}
          </div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <span class="pill ${v.online ? "online" : "offline"}">
            ${v.online ? "● Connected on Home Wi-Fi" : "○ Asleep / Away (Commands Queue for Wake)"}
          </span>
          <button id="btn-units" title="Toggle US / Metric / HA default units">${this._esc(unitBadge)}</button>
          <button id="btn-refresh">Refresh</button>
          <button id="btn-scrub" class="primary">Download Scrubbed Bundle</button>
        </div>
      </div>

      <div class="kpi-grid">
        <div class="card"><div class="kpi-label">HV Battery</div><div class="kpi-val">${fmt(veh.hv_soc, "%")}</div></div>
        <div class="card"><div class="kpi-label">12V Auxiliary</div><div class="kpi-val">${fmt(veh.soc_12v, "%")}</div></div>
        <div class="card"><div class="kpi-label">BMS Energy / SOH</div><div class="kpi-val">${fmt(veh.hv_energy_kwh, " kWh")} <span style="font-size:13px;color:#94a3b8;">(${fmt(veh.hv_soh, "%")})</span></div></div>
        <div class="card"><div class="kpi-label">HV Pack Min Temp</div><div class="kpi-val">${this._fmtTempFromC(veh.hv_pack_temp_min_c, 1)}</div></div>
        <div class="card"><div class="kpi-label">Est. Range</div><div class="kpi-val">${this._fmtDistFromKm(veh.dte_km, 0)}</div></div>
        <div class="card"><div class="kpi-label">Odometer</div><div class="kpi-val">${this._fmtDistFromKm(veh.odometer, 1)}</div></div>
      </div>

      <div class="btn-row">
        <button data-cmd="lock">Lock Doors</button>
        <button data-cmd="climate_start" data-params='{"temp_c":21.5,"defrost":false}'>${climateLabelNormal}</button>
        <button data-cmd="climate_start" data-params='{"temp_c":23.0,"defrost":true}'>${climateLabelDefrost}</button>
        <button data-cmd="climate_stop">Stop Climate</button>
        <button data-cmd="wheel_heat" data-params='{"on":true}'>Wheel Heat On</button>
        <button data-cmd="sync_now">Flush & Sync Logs</button>
        <span class="keep-awake-group">
          <select id="keep-awake-mins" title="Keep-awake hold duration (resets timer to selected duration)">
            <option value="15" ${this._keepAwakeMins === "15" ? "selected" : ""}>15m</option>
            <option value="30" ${this._keepAwakeMins === "30" ? "selected" : ""}>30m</option>
            <option value="60" ${this._keepAwakeMins === "60" ? "selected" : ""}>1h</option>
            <option value="90" ${this._keepAwakeMins === "90" ? "selected" : ""}>1.5h</option>
            <option value="120" ${this._keepAwakeMins === "120" ? "selected" : ""}>2h</option>
            <option value="180" ${this._keepAwakeMins === "180" ? "selected" : ""}>3h</option>
            <option value="240" ${this._keepAwakeMins === "240" ? "selected" : ""}>4h</option>
          </select>
          <button id="btn-keep-awake" title="Hold car awake on Home Wi-Fi for the selected duration">Keep Awake</button>
        </span>
        <button data-cmd="sleep_now">Allow Sleep</button>
      </div>

      <div class="split">
        <div class="card">
          <div style="font-weight:700;margin-bottom:10px;">Recorded Trips & Parked Sessions (${sessions.length})</div>
          <div class="session-list">
            ${
              sessions.length === 0
                ? `<div style="color:#94a3b8;font-size:13px;">No telemetry archives uploaded yet. Archives drain automatically within seconds of connecting to Home Wi-Fi.</div>`
                : sessions
                    .map((s) => {
                      const distLabel = s.distance_km
                        ? this._fmtDistFromKm(s.distance_km, 1)
                        : s.energy_added_kwh
                        ? `+${Number(s.energy_added_kwh).toFixed(1)} kWh`
                        : `${Math.round((s.duration_sec || 0) / 60)}m`;
                      const effLabel = s.mi_per_kwh
                        ? isImp
                          ? `${s.mi_per_kwh} mi/kWh • `
                          : `${(s.mi_per_kwh / 0.621371192).toFixed(2)} km/kWh • `
                        : s.max_charge_kw
                        ? `Peak ${s.max_charge_kw} kW • `
                        : "";
                      return `
                <div class="session-item ${s.id === this._selectedSessionId ? "active" : ""}" data-sid="${this._esc(s.id)}">
                  <div style="display:flex;justify-content:space-between;font-weight:600;font-size:13px;">
                    <span>${this._esc((s.kind || "session").toUpperCase())} • ${new Date(s.started_ms || s.ingested_at * 1000).toLocaleString()}</span>
                    <span>${distLabel}</span>
                  </div>
                  <div style="font-size:12px;color:#94a3b8;margin-top:4px;">
                    ${effLabel}
                    ${s.hv_soc_start != null ? `SoC ${s.hv_soc_start}%→${s.hv_soc_end}% • ` : ""}
                    ${s.min_12v_soc != null ? `12V ${s.min_12v_soc}% • ` : ""}
                    ${s.crash_count ? `<span style="color:#f87171;">${s.crash_count} crash</span>` : `${s.logcat_lines || 0} log lines`}
                  </div>
                </div>`;
                    })
                    .join("")
            }
          </div>
        </div>

        <div class="card">
          ${det ? this._renderSessionDetail(det) : `<div style="color:#94a3b8;">Select a trip or parked session on the left to inspect 1 Hz curves, GPS route map, and system logs.</div>`}
        </div>
      </div>

      <div class="card" style="margin-bottom: 16px;">
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px;">
          <div>
            <div style="font-weight:700;">Package & Upload Diagnostic Logs to GitHub</div>
            <div class="subtitle">
              ${
                v.github_upload && v.github_upload.configured
                  ? `Target: <code>${this._esc(v.github_upload.repo)}</code> @ <code>${this._esc(v.github_upload.branch)}</code> / <code>${this._esc(v.github_upload.prefix)}/YYYY-MM-DD/${this._esc(v.vehicle_id)}/</code>`
                  : `Not configured yet — set <b>GitHub Logs Repository</b> & <b>Personal Access Token</b> in <b>Settings → Devices & Services → Gen5W → Configure</b>.`
              }
            </div>
          </div>
          <span class="pill ${v.github_upload && v.github_upload.configured ? "online" : "offline"}">
            ${v.github_upload && v.github_upload.configured ? "● GitHub Upload Ready" : "○ PAT Not Configured"}
          </span>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;">
          <select id="gh-scope" title="Which telemetry sessions to package">
            <option value="24h" ${this._ghScope === "24h" ? "selected" : ""}>Last 24 hours</option>
            <option value="selected" ${this._ghScope === "selected" ? "selected" : ""}>Selected session only</option>
            <option value="latest_10" ${this._ghScope === "latest_10" ? "selected" : ""}>Last 10 sessions</option>
            <option value="latest_25" ${this._ghScope === "latest_25" ? "selected" : ""}>Last 25 sessions</option>
          </select>
          <input
            id="gh-note"
            type="text"
            style="min-width:240px;flex:1;"
            placeholder="Optional note (e.g. Audio stutter on boot, screen blank on park)..."
            value="${this._esc(this._ghNote)}"
          />
          <label class="check-label" title="Pull live hmgapi, eq-engine, nemesis, and logcat files over Wireless ADB if the car is awake">
            <input id="gh-adb" type="checkbox" ${(this._ghIncludeAdb === null ? Boolean(v.online) : this._ghIncludeAdb) ? "checked" : ""} />
            Include live ADB logs (if awake)
          </label>
          <label class="check-label" title="Strip GPS coordinates, LAN IPs, MACs, SSIDs, and VINs before uploading">
            <input id="gh-scrub" type="checkbox" ${(this._ghScrub === null ? Boolean(v.github_upload && v.github_upload.scrub_default) : this._ghScrub) ? "checked" : ""} />
            Scrub GPS/PII
          </label>
          <button id="btn-gh-upload" class="primary" ${this._ghBusy || !(v.github_upload && v.github_upload.configured) ? "disabled" : ""}>
            ${this._ghBusy ? "Packaging & Uploading..." : "Package & Upload to GitHub"}
          </button>
        </div>
        ${this._ghStatus ? `<div class="gh-banner info">${this._esc(this._ghStatus)}</div>` : ""}
        ${this._ghError ? `<div class="gh-banner err">${this._esc(this._ghError)}</div>` : ""}
        ${
          this._ghResult
            ? `<div class="gh-banner ok">
                <b>Uploaded cleanly</b> (${this._ghResult.archive_count || 0} archive${this._ghResult.archive_count === 1 ? "" : "s"},
                ${this._ghResult.adb_file_count || 0} live ADB log${this._ghResult.adb_file_count === 1 ? "" : "s"},
                ${((this._ghResult.bundle_bytes || 0) / 1024).toFixed(1)} KB, commit <code>${this._esc(this._ghResult.commit_sha || "")}</code>) —
                <a href="${this._esc(this._ghResult.folder_url)}" target="_blank" rel="noopener noreferrer">Open GitHub Folder</a> •
                <a href="${this._esc(this._ghResult.readme_url)}" target="_blank" rel="noopener noreferrer">README.md</a> •
                <a href="${this._esc(this._ghResult.bundle_url)}" target="_blank" rel="noopener noreferrer">Bundle .tar.gz</a>
                ${this._ghResult.adb_status ? `<div style="margin-top:4px;opacity:0.85;">ADB capture: ${this._esc(this._ghResult.adb_status)}</div>` : ""}
              </div>`
            : ""
        }
      </div>

      <div class="card">
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;">
          <div>
            <div style="font-weight:700;">Wireless ADB (:5555) Zero-USB Mod Manager & Diagnostics</div>
            <div class="subtitle">Works automatically whenever Home Wi-Fi is connected with HMG-API ADB over TCP enabled.</div>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
            <input id="adb-ip-input" type="text" placeholder="Car IP (e.g. 192.168.1.88)" value="${this._esc(v.car_ip || "")}" />
            <button id="btn-adb-bootstrap" class="primary">Wireless Bootstrap & Pair</button>
            <label class="file-label" title="Auto-detects HMG-API (.hmgapi.zip) and NEMESIS (*-nemesis-package.zip) packages, including --update upgrades">
              Install Mod / NEMESIS .zip
              <input id="mod-zip-input" type="file" accept=".zip" style="display:none;" />
            </label>
            <button id="btn-adb-report">Pull HMG-API Car Report</button>
            <button id="btn-adb-logcat">Pull Live Logcat</button>
          </div>
        </div>
        ${this._adbOutput ? `<pre class="logbox">${this._esc(this._adbOutput)}</pre>` : ""}
      </div>
    `;

    this.shadowRoot.querySelectorAll("[data-vid]").forEach((tab) => {
      tab.onclick = () => this._selectVehicle(tab.dataset.vid);
    });
    this.shadowRoot.getElementById("btn-units").onclick = () => this._cycleUnits();
    this.shadowRoot.getElementById("btn-refresh").onclick = () => this._loadVehicles();
    this.shadowRoot.getElementById("btn-scrub").onclick = () => this._downloadScrubbedBundle();
    const ghScopeEl = this.shadowRoot.getElementById("gh-scope");
    if (ghScopeEl) ghScopeEl.onchange = (e) => { this._ghScope = e.target.value; };
    const ghNoteEl = this.shadowRoot.getElementById("gh-note");
    if (ghNoteEl) ghNoteEl.oninput = (e) => { this._ghNote = e.target.value; };
    const ghAdbEl = this.shadowRoot.getElementById("gh-adb");
    if (ghAdbEl) ghAdbEl.onchange = (e) => { this._ghIncludeAdb = !!e.target.checked; };
    const ghScrubEl = this.shadowRoot.getElementById("gh-scrub");
    if (ghScrubEl) ghScrubEl.onchange = (e) => { this._ghScrub = !!e.target.checked; };
    const ghBtn = this.shadowRoot.getElementById("btn-gh-upload");
    if (ghBtn) ghBtn.onclick = () => this._uploadLogsToGithub();
    this.shadowRoot.getElementById("btn-adb-bootstrap").onclick = () =>
      this._runAdbAction("bootstrap", { disable_openlink: true });
    this.shadowRoot.getElementById("btn-adb-report").onclick = () => this._runAdbAction("car_report");
    this.shadowRoot.getElementById("btn-adb-logcat").onclick = () => this._runAdbAction("logcat", { lines: 500 });

    const zipInput = this.shadowRoot.getElementById("mod-zip-input");
    if (zipInput) {
      zipInput.onchange = (ev) => {
        if (ev.target.files && ev.target.files[0]) this._uploadModZip(ev.target.files[0]);
      };
    }

    const keepMinsEl = this.shadowRoot.getElementById("keep-awake-mins");
    if (keepMinsEl) {
      keepMinsEl.onchange = (e) => {
        this._keepAwakeMins = e.target.value;
        this._writeSaved("gen5w_keep_awake_mins", this._keepAwakeMins);
      };
    }
    const keepBtn = this.shadowRoot.getElementById("btn-keep-awake");
    if (keepBtn) {
      keepBtn.onclick = () => {
        const mins = Math.max(1, Math.min(240, parseInt(this._keepAwakeMins, 10) || 30));
        this._sendCommand("keep_awake", { minutes: mins });
      };
    }

    this.shadowRoot.querySelectorAll("[data-cmd]").forEach((btn) => {
      btn.onclick = () => {
        const params = btn.dataset.params ? JSON.parse(btn.dataset.params) : {};
        this._sendCommand(btn.dataset.cmd, params);
      };
    });

    this.shadowRoot.querySelectorAll("[data-sid]").forEach((el) => {
      el.onclick = () => this._loadSessionDetail(v.vehicle_id, el.dataset.sid);
    });

    const logInput = this.shadowRoot.getElementById("log-filter-input");
    if (logInput) {
      logInput.oninput = (e) => {
        this._logFilter = e.target.value;
        const box = this.shadowRoot.getElementById("session-log-pre");
        if (box && det) box.textContent = this._filteredLogs(det);
      };
    }
  }

  _renderSessionDetail(det) {
    const rec = det.record || {};
    const series = det.series || [];
    const gps = det.gps_track || [];
    const isImp = this._useImperialLength();
    const spdScale = isImp ? 0.621371192 : 1.0;
    const spdUnit = isImp ? "mph" : "km/h";
    const spdPts = series
      .filter((p) => p.spd !== undefined)
      .map((p) => ({ spd: Number(p.spd) * spdScale }));
    const socPts = series.filter((p) => p.soc !== undefined);
    const s12Pts = series.filter((p) => p.s12 !== undefined);
    const effStr = rec.mi_per_kwh
      ? isImp
        ? ` • ${rec.mi_per_kwh} mi/kWh`
        : ` • ${(rec.mi_per_kwh / 0.621371192).toFixed(2)} km/kWh`
      : "";

    return `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
        <div>
          <span style="font-weight:700;font-size:16px;">${this._esc(rec.filename || rec.id)}</span>
          <span style="color:#94a3b8;font-size:13px;margin-left:8px;">
            ${this._fmtDistFromKm(rec.distance_km || 0, 2)} • Max ${this._fmtSpeedFromKmh(det.max_speed_kmh || 0, 1)}${effStr}
          </span>
        </div>
      </div>

      <div class="chart-grid">
        <div>
          <div class="kpi-label" style="margin-bottom:4px;">Speed (${spdUnit}) — 1 Hz Dynamics</div>
          ${this._renderLineSvg(spdPts, "spd", "#38bdf8", spdUnit)}
        </div>
        <div>
          <div class="kpi-label" style="margin-bottom:4px;">HV Battery SoC (%) & 12V Aux (%)</div>
          ${this._renderDualSvg(socPts, "soc", "#4ade80", s12Pts, "s12", "#f59e0b")}
        </div>
        <div>
          <div class="kpi-label" style="margin-bottom:4px;">Local GPS Trip Route (${gps.length} fixes)</div>
          ${this._renderGpsSvg(gps)}
        </div>
      </div>

      <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;">
        <div class="kpi-label">Diagnostic Logs & Crash Capture (${det.logcat_line_count || 0} lines)</div>
        <input id="log-filter-input" type="text" placeholder="Filter logcat (e.g. HmgHa, HMG-API, Wifi)..." value="${this._esc(this._logFilter)}" />
      </div>
      <pre id="session-log-pre" class="logbox">${this._esc(this._filteredLogs(det))}</pre>
    `;
  }

  _filteredLogs(det) {
    const crashes = det.crashes || {};
    let combined = "";
    Object.keys(crashes).forEach((k) => {
      combined += `=== CRASH: ${k} ===\n${crashes[k]}\n\n`;
    });
    if (det.summary_md) combined += det.summary_md + "\n\n";
    if (det.logcat) combined += det.logcat;
    if (!combined) return "(no logcat lines in this segment)";
    const q = (this._logFilter || "").trim().toLowerCase();
    if (!q) return combined.slice(-18000);
    return combined
      .split("\n")
      .filter((l) => l.toLowerCase().includes(q))
      .slice(-600)
      .join("\n");
  }

  _renderLineSvg(pts, key, color, unit) {
    if (!pts || pts.length < 2) {
      return `<svg class="chart" viewBox="0 0 400 160"><text x="200" y="85" fill="#64748b" font-size="12" text-anchor="middle">No ${unit} samples in segment</text></svg>`;
    }
    const vals = pts.map((p) => Number(p[key]) || 0);
    const minV = Math.min(...vals);
    const maxV = Math.max(minV + 1, ...vals);
    const poly = vals
      .map((v, i) => {
        const x = 16 + (i / (vals.length - 1)) * 368;
        const y = 140 - ((v - minV) / (maxV - minV)) * 116;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
    return `
      <svg class="chart" viewBox="0 0 400 160">
        <polyline fill="none" stroke="${color}" stroke-width="2" points="${poly}" />
        <text x="14" y="18" fill="${color}" font-size="11">Max ${maxV.toFixed(1)} ${unit}</text>
        <text x="14" y="152" fill="#94a3b8" font-size="11">Min ${minV.toFixed(1)} ${unit}</text>
      </svg>`;
  }

  _renderDualSvg(ptsA, keyA, colorA, ptsB, keyB, colorB) {
    if ((!ptsA || ptsA.length < 2) && (!ptsB || ptsB.length < 2)) {
      return `<svg class="chart" viewBox="0 0 400 160"><text x="200" y="85" fill="#64748b" font-size="12" text-anchor="middle">No battery samples in segment</text></svg>`;
    }
    const mkPoly = (arr, k) => {
      if (!arr || arr.length < 2) return "";
      return arr
        .map((p, i) => {
          const v = Math.max(0, Math.min(100, Number(p[k]) || 0));
          const x = 16 + (i / (arr.length - 1)) * 368;
          const y = 142 - (v / 100) * 118;
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        })
        .join(" ");
    };
    const pA = mkPoly(ptsA, keyA);
    const pB = mkPoly(ptsB, keyB);
    return `
      <svg class="chart" viewBox="0 0 400 160">
        ${pA ? `<polyline fill="none" stroke="${colorA}" stroke-width="2.2" points="${pA}" />` : ""}
        ${pB ? `<polyline fill="none" stroke="${colorB}" stroke-width="1.8" stroke-dasharray="4 3" points="${pB}" />` : ""}
        <text x="14" y="18" fill="${colorA}" font-size="11">HV SoC %</text>
        <text x="90" y="18" fill="${colorB}" font-size="11">12V Aux % (dashed)</text>
      </svg>`;
  }

  _renderGpsSvg(gps) {
    if (!gps || gps.length < 2) {
      return `<svg class="chart" viewBox="0 0 400 160"><text x="200" y="85" fill="#64748b" font-size="12" text-anchor="middle">No GPS route points (stationary / parked)</text></svg>`;
    }
    const lats = gps.map((p) => p.lat);
    const lons = gps.map((p) => p.lon);
    const minLat = Math.min(...lats), maxLat = Math.max(...lats);
    const minLon = Math.min(...lons), maxLon = Math.max(...lons);
    const dLat = Math.max(0.0002, maxLat - minLat);
    const dLon = Math.max(0.0002, maxLon - minLon);
    const pts = gps.map((p) => {
      const x = 24 + ((p.lon - minLon) / dLon) * 352;
      const y = 138 - ((p.lat - minLat) / dLat) * 114;
      return [x, y];
    });
    const poly = pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
    const [sx, sy] = pts[0];
    const [ex, ey] = pts[pts.length - 1];
    return `
      <svg class="chart" viewBox="0 0 400 160">
        <polyline fill="none" stroke="#38bdf8" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" points="${poly}" />
        <circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="4.5" fill="#22c55e" />
        <circle cx="${ex.toFixed(1)}" cy="${ey.toFixed(1)}" r="4.5" fill="#f43f5e" />
        <text x="14" y="18" fill="#22c55e" font-size="11">● Start</text>
        <text x="70" y="18" fill="#f43f5e" font-size="11">● End</text>
      </svg>`;
  }

  _esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
}

if (!customElements.get("gen5w-garage-panel")) {
  customElements.define("gen5w-garage-panel", Gen5wGaragePanel);
}
