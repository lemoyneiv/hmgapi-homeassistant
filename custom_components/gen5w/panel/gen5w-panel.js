/**
 * Built-in Home Assistant Sidebar Panel (<gen5w-garage-panel>) for Hyundai / Kia / Genesis Gen5W.
 * Multi-vehicle switcher, HA US/Metric unit auto-detection, live Keep-Awake countdown,
 * scaled & interactive 1 Hz charts, true-aspect GPS route with scale bar,
 * persistent Activity Log, tabbed Session Logs, GitHub Uploader & Wireless ADB OTA.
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
    this._socZoomed = this._readSaved("gen5w_soc_zoomed", "1") !== "0";
    this._selectedSessionId = "";
    this._sessionDetail = null;
    this._sessionFilter = "all"; // "all" | "drive" | "charge" | "crash"
    this._drawerTab = "activity"; // "activity" | "logs" | "digest"
    this._drawerManual = false;
    this._activityFilter = "all"; // "all" | "command" | "car" | "tools"
    this._logPreset = "all"; // "all" | "crashes" | "errors" | "hmgha" | "wifi"
    this._logFilter = "";
    this._toast = null; // { kind: "ok"|"info"|"err", text: string }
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
    this._chartMeta = {};
    this._initialized = false;
    this._pollTimer = null;
    this._tickTimer = null;
  }

  connectedCallback() {
    if (!this._tickTimer) {
      this._tickTimer = window.setInterval(() => this._tickLiveBadges(), 1000);
    }
    if (!this._pollTimer) {
      this._pollTimer = window.setInterval(() => {
        if (document.visibilityState === "visible" && !this._busy && !this._ghBusy) {
          this._loadVehicles(true);
        }
      }, 15000);
    }
  }

  disconnectedCallback() {
    if (this._tickTimer) {
      window.clearInterval(this._tickTimer);
      this._tickTimer = null;
    }
    if (this._pollTimer) {
      window.clearInterval(this._pollTimer);
      this._pollTimer = null;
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

  set hass(hass) {
    this._hass = hass;
    if (!this._initialized && hass) {
      this._initialized = true;
      this._renderShell();
      this._loadVehicles(false);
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

  _fmtTimeShort(ms) {
    if (!ms || Number.isNaN(Number(ms))) return "";
    return new Date(Number(ms)).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }

  _fmtTimePrecise(ms) {
    if (!ms || Number.isNaN(Number(ms))) return "";
    return new Date(Number(ms)).toLocaleTimeString([], {
      hour: "numeric",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  _fmtDateTimeCompact(ms) {
    if (!ms || Number.isNaN(Number(ms))) return "—";
    const d = new Date(Number(ms));
    const now = new Date();
    const sameDay =
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate();
    if (sameDay) {
      return `Today, ${d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`;
    }
    return d.toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  }

  _fmtDuration(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60) return rem > 0 ? `${m}m ${rem}s` : `${m}m`;
    const h = Math.floor(m / 60);
    const rm = m % 60;
    return rm > 0 ? `${h}h ${rm}m` : `${h}h`;
  }

  _fmtCountdown(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m ${String(r).padStart(2, "0")}s`;
    return `${m}m ${String(r).padStart(2, "0")}s`;
  }

  _fmtPowerMode(mode) {
    const map = {
      dark_standby: "Dark Standby",
      driving: "Driving",
      charging: "Charging",
      parked: "Parked",
      accessory: "Accessory",
      asleep: "Asleep",
    };
    const key = String(mode || "").toLowerCase();
    return map[key] || (key ? key.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()) : "");
  }

  _hasFocusedInput() {
    const ae = this.shadowRoot && this.shadowRoot.activeElement;
    if (!ae) return false;
    const tag = (ae.tagName || "").toUpperCase();
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
  }

  _setToast(kind, text) {
    this._toast = { kind, text };
  }

  _navigateSpa(path) {
    try {
      window.history.pushState(null, "", path);
      window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
    } catch (_) {
      window.location.href = path;
    }
  }

  async _apiFetch(path, options = {}) {
    if (this._hass && typeof this._hass.fetchWithAuth === "function") {
      return this._hass.fetchWithAuth(path, options);
    }
    return fetch(path, options);
  }

  async _loadVehicles(silent = false) {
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
          if (!silent && !this._selectedSessionId) {
            try {
              const qp = new URLSearchParams(window.location.search || "");
              requestedSid = qp.get("session") || "";
            } catch (_) {}
          }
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
        if (silent && this._hasFocusedInput()) {
          this._tickLiveBadges();
          return;
        }
        this._updateView();
      }
    } catch (err) {
      if (!silent) {
        this._setToast("err", "Error loading Gen5W vehicles: " + err);
        this._updateView();
      }
    }
  }

  async _selectVehicle(vid) {
    if (!vid || vid === this._selectedVid) return;
    this._selectedVid = vid;
    this._writeSaved("gen5w_selected_vid", vid);
    this._selectedSessionId = "";
    this._sessionDetail = null;
    this._adbOutput = "";
    this._toast = null;
    this._ghIncludeAdb = null;
    this._ghScrub = null;
    this._ghStatus = "";
    this._ghResult = null;
    this._ghError = "";
    this._drawerManual = false;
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
        const crashes = Object.keys((data.detail && data.detail.crashes) || {}).length;
        const logLines = (data.detail && data.detail.logcat_line_count) || 0;
        if (crashes > 0) {
          this._drawerTab = "logs";
          this._logPreset = "crashes";
        } else if (!this._drawerManual) {
          this._drawerTab = logLines > 0 ? "logs" : "activity";
        }
      }
    } catch (err) {
      this._setToast("err", "Failed loading session detail: " + err);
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
      if (data.ok) {
        const mode = data.dispatched === "live" ? "Sent live to car" : "Queued for next Wi-Fi wake";
        this._setToast("ok", `${cmd.replace(/_/g, " ")} — ${mode}`);
      } else {
        this._setToast("err", `Command error: ${data.error || "failed"}`);
      }
      await this._loadVehicles(true);
      setTimeout(() => this._loadVehicles(true), 1800);
    } catch (err) {
      this._setToast("err", `Command failed: ${err}`);
      this._updateView();
    }
  }

  async _cancelQueuedCommand(cmdId) {
    const v = this._currentVehicle();
    if (!v || !cmdId) return;
    try {
      const res = await this._apiFetch(
        `/api/gen5w/admin/queue/${encodeURIComponent(v.vehicle_id)}/${encodeURIComponent(cmdId)}`,
        { method: "DELETE" }
      );
      const data = await res.json();
      if (data && data.ok) {
        this._setToast("info", "Cancelled queued wake command.");
      } else {
        this._setToast("err", `Cancel failed: ${(data && data.error) || "not found"}`);
      }
      await this._loadVehicles(false);
    } catch (err) {
      this._setToast("err", `Cancel failed: ${err}`);
      this._updateView();
    }
  }

  async _clearActionLog() {
    const v = this._currentVehicle();
    if (!v) return;
    try {
      const res = await this._apiFetch(`/api/gen5w/admin/action_log/${encodeURIComponent(v.vehicle_id)}`, {
        method: "DELETE",
      });
      const data = await res.json();
      if (data && data.ok) {
        this._setToast("info", "Activity log cleared.");
        await this._loadVehicles(false);
      }
    } catch (err) {
      this._setToast("err", `Clear log failed: ${err}`);
      this._updateView();
    }
  }

  async _downloadRawSession() {
    const v = this._currentVehicle();
    const det = this._sessionDetail;
    const rec = (det && det.record) || {};
    if (!v || !rec.id) return;
    try {
      const res = await this._apiFetch(
        `/api/gen5w/admin/session_download/${encodeURIComponent(v.vehicle_id)}/${encodeURIComponent(rec.id)}`
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = rec.filename || `${rec.id}.tar.gz`;
      a.click();
      URL.revokeObjectURL(url);
      this._setToast("ok", `Downloaded ${a.download}`);
      this._updateView();
    } catch (err) {
      this._setToast("err", `Session download failed: ${err}`);
      this._updateView();
    }
  }

  async _downloadScrubbedBundle() {
    const v = this._currentVehicle();
    if (!v) return;
    this._setToast("info", "Building PII/GPS-scrubbed diagnostic bundle...");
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
      this._setToast("ok", "Downloaded scrubbed diagnostic bundle (GPS, IPs, MACs, SSIDs & tokens stripped).");
    } catch (err) {
      this._setToast("err", "Scrubbed bundle export failed: " + err);
    }
    this._updateView();
  }

  async _copyText(text, label = "Copied to clipboard") {
    try {
      await navigator.clipboard.writeText(text || "");
      this._setToast("ok", label);
    } catch (_) {
      this._setToast("err", "Clipboard copy blocked by browser.");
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
      await this._loadVehicles(true);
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
      await this._loadVehicles(true);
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

  _awakeBadgeInfo(v) {
    if (!v || !v.online) return null;
    const veh = (v.state && v.state.vehicle) || {};
    const nowSec = Date.now() / 1000;
    const until = Number(v.keep_awake_until_ts || 0);
    if (until > nowSec) {
      const rem = Math.max(0, Math.floor(until - nowSec));
      const untilStr = this._fmtTimeShort(until * 1000);
      return {
        cls: "awake",
        text: `⏱ Awake Hold: ${this._fmtCountdown(rem)} (until ${untilStr})`,
        title: "Keep-Awake timer tracked from your last Keep Awake command",
      };
    }
    if (veh.pwrkeep_held) {
      return {
        cls: "awake-untracked",
        text: "⏱ Awake Hold Active",
        title: "Head unit reports pwrkeep held (timer started outside HA or before restart). Click Keep Awake to set a tracked countdown.",
      };
    }
    return null;
  }

  _tickLiveBadges() {
    const pill = this.shadowRoot && this.shadowRoot.getElementById("keep-awake-pill");
    if (!pill) return;
    const v = this._currentVehicle();
    const info = this._awakeBadgeInfo(v);
    if (!info) {
      pill.style.display = "none";
      return;
    }
    pill.style.display = "inline-flex";
    pill.className = `pill ${info.cls}`;
    pill.textContent = info.text;
    pill.title = info.title;
  }

  _renderShell() {
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          min-height: 100vh;
          background: var(--gen5w-host-bg, var(--lovelace-background, var(--primary-background-color, #111318)));
          color: var(--primary-text-color, #eef2f6);
          font-family: var(--primary-font-family, system-ui, -apple-system, Segoe UI, Roboto, sans-serif);
          padding: 20px 24px 52px;
          box-sizing: border-box;
          -webkit-font-smoothing: antialiased;
        }
        * { box-sizing: border-box; }
        ::-webkit-scrollbar { width: 7px; height: 7px; }
        ::-webkit-scrollbar-track { background: transparent; border-radius: 999px; }
        ::-webkit-scrollbar-thumb { background: rgba(148, 163, 184, 0.28); border-radius: 999px; }
        ::-webkit-scrollbar-thumb:hover { background: rgba(148, 163, 184, 0.48); }

        @keyframes pulseRing {
          0% { box-shadow: 0 0 0 0 rgba(74, 222, 128, 0.55); }
          70% { box-shadow: 0 0 0 7px rgba(74, 222, 128, 0); }
          100% { box-shadow: 0 0 0 0 rgba(74, 222, 128, 0); }
        }
        .live-dot {
          width: 7px;
          height: 7px;
          border-radius: 50%;
          display: inline-block;
          background: var(--success-color, #4ade80);
          animation: pulseRing 2.4s cubic-bezier(0.22, 1, 0.36, 1) infinite;
        }
        .live-dot.off {
          background: var(--disabled-text-color, #64748b);
          animation: none;
        }

        .vehicle-bar {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 8px;
          margin-bottom: 14px;
          padding-bottom: 12px;
          border-bottom: 1px solid var(--divider-color, rgba(148,163,184,0.14));
        }
        .veh-tab {
          background: var(--gen5w-btn-bg, var(--ha-card-background, #1e222a));
          color: var(--primary-text-color, #cbd5e1);
          border: 1px solid var(--gen5w-btn-border, var(--divider-color, rgba(148,163,184,0.22)));
          border-radius: 999px;
          padding: 7px 15px;
          font-size: 13px;
          font-weight: 600;
          cursor: pointer;
          display: inline-flex;
          align-items: center;
          gap: 7px;
          backdrop-filter: var(--gen5w-card-blur, none);
          transition: border-color 0.16s ease, background 0.16s ease, transform 0.16s ease;
        }
        .veh-tab:hover { border-color: var(--primary-color, #38bdf8); transform: translateY(-1px); }
        .veh-tab.active {
          background: color-mix(in srgb, var(--primary-color, #38bdf8) 22%, transparent);
          border-color: var(--primary-color, #38bdf8);
          color: var(--primary-text-color, #fff);
        }
        .dot-on { color: var(--success-color, #4ade80); }
        .dot-off { color: var(--disabled-text-color, #64748b); }

        .topbar {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          margin-bottom: 16px;
          padding: 16px 18px;
          border-radius: var(--gen5w-card-radius, var(--ha-card-border-radius, 16px));
          background: var(--gen5w-topbar-bg, var(--ha-card-background, var(--card-background-color, #1e222a)));
          border: var(--ha-card-border-width, 1px) solid var(--gen5w-card-border, var(--ha-card-border-color, transparent));
          box-shadow: var(--gen5w-card-shadow, var(--ha-card-box-shadow, none));
          backdrop-filter: var(--gen5w-card-blur, var(--ha-card-backdrop-filter, none));
        }
        .title-group h1 {
          margin: 0;
          font-size: 21px;
          font-weight: 750;
          letter-spacing: -0.02em;
          color: var(--primary-text-color, #f8fafc);
        }
        .subtitle {
          font-size: 12px;
          color: var(--secondary-text-color, #94a3b8);
          margin-top: 4px;
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 6px;
        }
        .subtitle code {
          background: var(--gen5w-well-bg, var(--secondary-background-color, rgba(15, 23, 42, 0.6)));
          border: 1px solid var(--divider-color, rgba(148, 163, 184, 0.15));
          padding: 1px 6px;
          border-radius: 6px;
          font-size: 11px;
          color: var(--primary-text-color, #cbd5e1);
        }

        .pill {
          display: inline-flex;
          align-items: center;
          gap: 7px;
          padding: 5px 11px;
          border-radius: var(--chip-border-radius, 999px);
          font-size: 12px;
          font-weight: 600;
          white-space: nowrap;
        }
        .pill.online { background: rgba(34,197,94,0.14); color: var(--success-color, #4ade80); border: 1px solid rgba(74,222,128,0.38); }
        .pill.offline { background: rgba(148,163,184,0.10); color: var(--secondary-text-color, #94a3b8); border: 1px solid rgba(148,163,184,0.24); }
        .pill.awake { background: rgba(245,158,11,0.16); color: var(--warning-color, #fbbf24); border: 1px solid rgba(251,191,36,0.45); font-variant-numeric: tabular-nums; }
        .pill.awake-untracked { background: rgba(245,158,11,0.12); color: var(--warning-color, #fcd34d); border: 1px dashed rgba(251,191,36,0.45); }
        .pill.mode { background: color-mix(in srgb, var(--primary-color, #38bdf8) 14%, transparent); color: var(--primary-color, #7dd3fc); border: 1px solid color-mix(in srgb, var(--primary-color, #38bdf8) 32%, transparent); }
        .pill.ldc { background: rgba(168,85,247,0.14); color: #d8b4fe; border: 1px solid rgba(168,85,247,0.36); }

        .kpi-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(156px, 1fr));
          gap: 12px;
          margin-bottom: 14px;
        }
        .card {
          background: var(--gen5w-card-bg, var(--ha-card-background, var(--card-background-color, #1e222a)));
          border: var(--ha-card-border-width, 1px) solid var(--gen5w-card-border, var(--ha-card-border-color, transparent));
          border-radius: var(--gen5w-card-radius, var(--ha-card-border-radius, 14px));
          padding: 15px 17px;
          box-shadow: var(--gen5w-card-shadow, var(--ha-card-box-shadow, none));
          backdrop-filter: var(--gen5w-card-blur, var(--ha-card-backdrop-filter, none));
        }
        .kpi-card {
          position: relative;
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
          font-weight: 600;
          text-transform: uppercase;
          letter-spacing: 0.06em;
          color: var(--secondary-text-color, #8ba0bc);
        }
        .kpi-val {
          font-size: 23px;
          font-weight: 750;
          margin-top: 5px;
          letter-spacing: -0.02em;
          font-variant-numeric: tabular-nums;
          color: var(--primary-text-color, #f8fafc);
        }
        .kpi-bar {
          margin-top: 8px;
          height: 4px;
          border-radius: 999px;
          background: var(--divider-color, rgba(148, 163, 184, 0.14));
          overflow: hidden;
        }
        .kpi-bar > span {
          display: block;
          height: 100%;
          border-radius: 999px;
          transition: width 0.35s cubic-bezier(0.22, 1, 0.36, 1);
        }

        .action-bar {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          margin-bottom: 14px;
          align-items: center;
          padding: 10px 14px;
          border-radius: var(--gen5w-card-radius, var(--ha-card-border-radius, 14px));
          background: var(--gen5w-card-bg, var(--ha-card-background, var(--card-background-color, #1e222a)));
          border: var(--ha-card-border-width, 1px) solid var(--gen5w-card-border, var(--ha-card-border-color, transparent));
          box-shadow: var(--gen5w-card-shadow, var(--ha-card-box-shadow, none));
          backdrop-filter: var(--gen5w-card-blur, var(--ha-card-backdrop-filter, none));
        }
        .action-sep {
          width: 1px;
          height: 22px;
          background: var(--divider-color, rgba(148, 163, 184, 0.18));
          margin: 0 2px;
        }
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
          background: var(--gen5w-btn-bg, var(--input-fill-color, #282c35));
          color: var(--primary-text-color, #f1f5f9);
          border: 1px solid var(--gen5w-btn-border, var(--divider-color, rgba(148, 163, 184, 0.24)));
          border-radius: var(--control-border-radius, 10px);
          padding: 7px 12px;
          font-size: 12.5px;
          font-weight: 600;
          cursor: pointer;
          display: inline-flex;
          align-items: center;
          gap: 6px;
          transition: border-color 0.15s ease, background 0.15s ease, transform 0.12s ease, filter 0.15s ease;
        }
        button:hover:not(:disabled), .file-label:hover {
          border-color: var(--primary-color, #38bdf8);
          filter: brightness(1.08);
          transform: translateY(-1px);
        }
        button:active:not(:disabled) { transform: translateY(0); }
        button.primary {
          background: var(--gen5w-primary-btn-bg, var(--primary-color, #0284c7));
          border-color: transparent;
          color: var(--gen5w-primary-btn-color, var(--text-primary-color, #fff));
        }
        button.primary:hover:not(:disabled) { filter: brightness(1.08); }
        button.accent-amber {
          border-color: rgba(251, 191, 36, 0.42);
          background: rgba(245, 158, 11, 0.18);
          color: var(--warning-color, #fde68a);
        }
        button.accent-amber:hover:not(:disabled) {
          border-color: rgba(251, 191, 36, 0.72);
          background: rgba(245, 158, 11, 0.28);
        }
        button.ghost {
          background: transparent;
          border-color: transparent;
          box-shadow: none;
          color: var(--secondary-text-color, #94a3b8);
          padding: 4px 9px;
          font-size: 11.5px;
          border-radius: 8px;
        }
        button.ghost:hover:not(:disabled) {
          background: rgba(148, 163, 184, 0.12);
          border-color: transparent;
          color: var(--primary-text-color, #e2e8f0);
          transform: none;
        }
        button.ghost.active {
          background: color-mix(in srgb, var(--primary-color, #38bdf8) 22%, transparent);
          border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 52%, transparent);
          color: var(--primary-text-color, #f8fafc);
        }
        .seg-track {
          display: inline-flex;
          flex-wrap: wrap;
          gap: 3px;
          padding: 3px;
          border-radius: 11px;
          background: var(--gen5w-seg-bg, var(--secondary-background-color, #16191f));
          border: 1px solid var(--divider-color, rgba(148, 163, 184, 0.14));
        }
        button.danger-sm {
          background: rgba(239,68,68,0.14);
          border-color: rgba(239,68,68,0.42);
          color: var(--error-color, #fca5a5);
          padding: 3px 8px;
          font-size: 11px;
        }
        button:disabled { opacity: 0.52; cursor: not-allowed; }

        .toast {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding: 9px 13px;
          border-radius: 12px;
          font-size: 12.5px;
          margin-bottom: 14px;
        }
        .toast.ok { background: rgba(34,197,94,0.13); border: 1px solid rgba(74,222,128,0.38); color: var(--success-color, #bbf7d0); }
        .toast.info { background: color-mix(in srgb, var(--primary-color, #38bdf8) 14%, transparent); border: 1px solid color-mix(in srgb, var(--primary-color, #38bdf8) 38%, transparent); color: var(--primary-text-color, #bae6fd); }
        .toast.err { background: rgba(239,68,68,0.15); border: 1px solid rgba(248,113,113,0.45); color: var(--error-color, #fecaca); }
        .toast-close {
          background: transparent;
          border: none;
          box-shadow: none;
          color: inherit;
          font-size: 16px;
          padding: 0 4px;
          opacity: 0.8;
        }
        .check-label {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          font-size: 12.5px;
          color: var(--primary-text-color, #cbd5e1);
          cursor: pointer;
          user-select: none;
        }
        .gh-banner {
          margin-top: 10px;
          padding: 10px 13px;
          border-radius: 10px;
          font-size: 12.5px;
          line-height: 1.48;
        }
        .gh-banner.ok { background: rgba(34,197,94,0.12); border: 1px solid rgba(74,222,128,0.38); color: var(--success-color, #bbf7d0); }
        .gh-banner.err { background: rgba(239,68,68,0.14); border: 1px solid rgba(248,113,113,0.45); color: var(--error-color, #fecaca); }
        .gh-banner.info { background: color-mix(in srgb, var(--primary-color, #38bdf8) 12%, transparent); border: 1px solid color-mix(in srgb, var(--primary-color, #38bdf8) 35%, transparent); color: var(--primary-text-color, #bae6fd); }
        .gh-banner a { color: var(--primary-color, #38bdf8); font-weight: 600; text-decoration: underline; }

        .split {
          display: grid;
          grid-template-columns: 320px 1fr;
          gap: 16px;
          margin-bottom: 16px;
          align-items: start;
        }
        @media (max-width: 1020px) { .split { grid-template-columns: 1fr; } }
        .filter-row { margin-bottom: 10px; }
        .session-list { max-height: 590px; overflow-y: auto; display: flex; flex-direction: column; gap: 7px; padding-right: 3px; }
        .session-item {
          padding: 10px 12px;
          border-radius: 12px;
          border: 1px solid var(--divider-color, rgba(148,163,184,0.13));
          cursor: pointer;
          background: var(--gen5w-well-bg, var(--secondary-background-color, #191c22));
          transition: border-color 0.14s ease, background 0.14s ease, transform 0.14s ease;
        }
        .session-item:hover {
          border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 55%, transparent);
          transform: translateX(2px);
        }
        .session-item.active {
          border-color: var(--primary-color, #38bdf8);
          background: color-mix(in srgb, var(--primary-color, #38bdf8) 16%, var(--gen5w-well-bg, var(--secondary-background-color, #191c22)));
          box-shadow: inset 3px 0 0 var(--primary-color, #38bdf8);
        }
        .kind-tag {
          display: inline-block;
          font-size: 10px;
          font-weight: 700;
          letter-spacing: 0.05em;
          padding: 2px 6px;
          border-radius: 6px;
          text-transform: uppercase;
        }
        .kind-drive { background: color-mix(in srgb, var(--primary-color, #38bdf8) 16%, transparent); color: var(--primary-color, #7dd3fc); border: 1px solid color-mix(in srgb, var(--primary-color, #38bdf8) 28%, transparent); }
        .kind-charge { background: rgba(34,197,94,0.16); color: var(--success-color, #4ade80); border: 1px solid rgba(74,222,128,0.25); }
        .kind-park { background: rgba(148,163,184,0.15); color: var(--secondary-text-color, #cbd5e1); border: 1px solid rgba(148,163,184,0.2); }

        .meta-chips {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
          margin: 10px 0 14px;
        }
        .meta-chip {
          background: var(--gen5w-well-bg, var(--secondary-background-color, #191c22));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.16));
          border-radius: 9px;
          padding: 4px 9px;
          font-size: 11.5px;
          color: var(--secondary-text-color, #94a3b8);
          display: inline-flex;
          align-items: center;
          gap: 5px;
          font-variant-numeric: tabular-nums;
        }
        .meta-chip b { color: var(--primary-text-color, #f1f5f9); font-weight: 650; }
        .meta-chip.warn { border-color: rgba(248,113,113,0.45); background: rgba(239,68,68,0.12); color: var(--error-color, #fca5a5); }

        .chart-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(290px, 1fr));
          gap: 12px;
          margin-bottom: 14px;
        }
        .chart-box {
          background: var(--gen5w-well-bg, var(--secondary-background-color, #16191f));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.14));
          border-radius: 14px;
          padding: 11px 11px 8px;
          position: relative;
          transition: border-color 0.16s ease;
        }
        .chart-box:hover { border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 40%, transparent); }
        .chart-head {
          display: flex;
          justify-content: space-between;
          align-items: center;
          gap: 6px;
          margin-bottom: 6px;
          min-height: 22px;
        }
        .chart-title { font-size: 12px; font-weight: 650; color: var(--primary-text-color, #e2e8f0); }
        .chart-sub { font-size: 11px; color: var(--secondary-text-color, #8ba0bc); font-variant-numeric: tabular-nums; }
        svg.chart { width: 100%; height: 195px; display: block; overflow: visible; cursor: crosshair; }
        .chart-tip {
          position: absolute;
          top: 34px;
          right: 12px;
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
          z-index: 4;
        }

        .drawer {
          border-top: 1px solid var(--divider-color, rgba(148,163,184,0.14));
          padding-top: 12px;
          margin-top: 4px;
        }
        .drawer-tabs {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          margin-bottom: 10px;
        }
        .tab-strip {
          display: inline-flex;
          flex-wrap: wrap;
          gap: 4px;
          padding: 3px;
          border-radius: 11px;
          background: var(--gen5w-seg-bg, var(--secondary-background-color, #16191f));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.14));
        }
        .tab-btn {
          background: transparent;
          border: 1px solid transparent;
          box-shadow: none;
          color: var(--secondary-text-color, #94a3b8);
          border-radius: 8px;
          padding: 6px 11px;
          font-size: 12px;
          font-weight: 600;
        }
        .tab-btn:hover:not(:disabled) {
          background: rgba(148, 163, 184, 0.1);
          color: var(--primary-text-color, #e2e8f0);
          transform: none;
        }
        .tab-btn.active {
          background: color-mix(in srgb, var(--primary-color, #38bdf8) 22%, transparent);
          border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 52%, transparent);
          color: var(--primary-text-color, #fff);
        }
        .badge-cnt {
          background: rgba(148,163,184,0.2);
          color: var(--primary-text-color, #e2e8f0);
          border-radius: 999px;
          padding: 1px 6px;
          font-size: 10.5px;
        }
        .badge-cnt.err { background: rgba(239,68,68,0.28); color: var(--error-color, #fecaca); }
        .queued-box {
          background: rgba(245,158,11,0.1);
          border: 1px solid rgba(251,191,36,0.35);
          border-radius: 10px;
          padding: 8px 11px;
          margin-bottom: 8px;
        }
        .queued-row {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          padding: 4px 0;
          font-size: 12px;
        }
        .activity-list {
          max-height: 240px;
          overflow-y: auto;
          display: flex;
          flex-direction: column;
          gap: 5px;
          padding-right: 2px;
        }
        .act-row {
          display: grid;
          grid-template-columns: 74px 66px 1fr auto;
          align-items: center;
          gap: 8px;
          padding: 7px 10px;
          border-radius: 9px;
          background: var(--gen5w-well-bg, var(--secondary-background-color, #191c22));
          border: 1px solid var(--divider-color, rgba(148,163,184,0.11));
          font-size: 12px;
          transition: border-color 0.14s ease;
        }
        .act-row:hover { border-color: color-mix(in srgb, var(--primary-color, #38bdf8) 38%, transparent); }
        @media (max-width: 720px) {
          .act-row { grid-template-columns: 1fr auto; }
        }
        .act-ts { color: var(--secondary-text-color, #64748b); font-size: 11px; font-variant-numeric: tabular-nums; white-space: nowrap; }
        .src-chip {
          font-size: 10.5px;
          font-weight: 700;
          padding: 2px 6px;
          border-radius: 5px;
          text-align: center;
          background: rgba(148,163,184,0.14);
          color: var(--primary-text-color, #cbd5e1);
        }
        .src-Sidebar { background: rgba(56,189,248,0.16); color: #7dd3fc; }
        .src-HA { background: rgba(99,102,241,0.2); color: #a5b4fc; }
        .src-Car { background: rgba(34,197,94,0.15); color: #86efac; }
        .src-ADB { background: rgba(245,158,11,0.16); color: #fcd34d; }
        .src-GitHub { background: rgba(168,85,247,0.16); color: #d8b4fe; }
        .st-pill {
          font-size: 10.5px;
          font-weight: 700;
          padding: 2px 8px;
          border-radius: 999px;
          white-space: nowrap;
        }
        .st-ok { background: rgba(34,197,94,0.16); color: var(--success-color, #4ade80); }
        .st-sent { background: rgba(56,189,248,0.16); color: var(--primary-color, #38bdf8); }
        .st-queued { background: rgba(245,158,11,0.18); color: var(--warning-color, #fbbf24); }
        .st-error { background: rgba(239,68,68,0.18); color: var(--error-color, #f87171); }
        .st-cancelled { background: rgba(148,163,184,0.16); color: var(--secondary-text-color, #94a3b8); }
        .st-info { background: rgba(148,163,184,0.13); color: var(--secondary-text-color, #cbd5e1); }
        .empty-note {
          background: var(--gen5w-well-bg, var(--secondary-background-color, #191c22));
          border: 1px dashed var(--divider-color, rgba(148,163,184,0.22));
          border-radius: 10px;
          padding: 13px 15px;
          font-size: 12.5px;
          color: var(--secondary-text-color, #94a3b8);
          line-height: 1.5;
        }
        pre.logbox {
          background: var(--gen5w-log-bg, var(--secondary-background-color, #111318));
          color: var(--primary-text-color, #cbd5e1);
          padding: 12px;
          border-radius: 10px;
          font-size: 11.5px;
          max-height: 240px;
          overflow: auto;
          white-space: pre-wrap;
          word-break: break-word;
          margin: 8px 0 0;
          border: 1px solid var(--divider-color, rgba(148,163,184,0.14));
        }
        input[type="text"] {
          background: var(--input-fill-color, rgba(7, 11, 18, 0.78));
          color: var(--input-ink-color, var(--primary-text-color, #f1f5f9));
          border: 1px solid var(--input-outlined-idle-border-color, rgba(148,163,184,0.26));
          border-radius: var(--control-border-radius, 9px);
          padding: 7px 10px;
          font-size: 12.5px;
          outline: none;
          transition: border-color 0.15s ease, box-shadow 0.15s ease;
        }
        input[type="text"]:focus, select:focus {
          border-color: var(--primary-color, #38bdf8);
          box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary-color, #38bdf8) 18%, transparent);
        }
        @media (prefers-reduced-motion: reduce) {
          *, *::before, *::after { animation: none !important; transition: none !important; }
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
    const allSessions = v.sessions || [];
    const det = this._sessionDetail;
    const isImp = this._useImperialLength();
    const isF = this._useFahrenheit();
    const unitBadge =
      this._unitOverride === "auto"
        ? `Units: HA (${isImp ? "mi" : "km"} / ${isF ? "°F" : "°C"})`
        : `Units: ${isImp ? "US (mi / °F)" : "Metric (km / °C)"}`;

    const climateLabelNormal = isF ? "Start Climate (71°F)" : "Start Climate (21.5°C)";
    const climateLabelDefrost = isF ? "Climate + Defrost (73°F)" : "Climate + Defrost (23.0°C)";

    const driveCnt = allSessions.filter((s) => s.kind === "drive").length;
    const chargeCnt = allSessions.filter((s) => s.kind === "charge").length;
    const crashSessCnt = allSessions.filter((s) => Number(s.crash_count || 0) > 0).length;
    const filteredSessions = allSessions.filter((s) => {
      if (this._sessionFilter === "drive") return s.kind === "drive";
      if (this._sessionFilter === "charge") return s.kind === "charge";
      if (this._sessionFilter === "crash") return Number(s.crash_count || 0) > 0;
      return true;
    });

    const awakeInfo = this._awakeBadgeInfo(v);
    const powerModeLabel = v.online ? this._fmtPowerMode(veh.power_mode) : "";
    const rssiStr = v.online && net.wifi_rssi != null ? ` (${net.wifi_rssi} dBm)` : "";
    const queuedCnt = (v.queued_commands || []).length;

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

    this._chartMeta = {};

    root.innerHTML = `
      ${switcherHtml}

      <div class="topbar">
        <div class="title-group">
          <h1>${this._esc(v.vehicle_name)} — Gen5W Garage & Telemetry</h1>
          <div class="subtitle">
            <span>ID: <code>${this._esc(v.vehicle_id)}</code></span> •
            <span>Wi-Fi: ${this._esc(net.wifi_ip || v.car_ip || "offline")}${this._esc(rssiStr)}</span> •
            <span>ADB: ${this._esc(net.adb_endpoint || (v.car_ip ? v.car_ip + ":" + v.adb_port : "closed"))}</span>
            ${
              queuedCnt > 0
                ? `• <span style="color:#fbbf24;font-weight:600;">Queued Wake Jobs: ${queuedCnt}</span>`
                : `• <span>Queued: 0</span>`
            }
          </div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:7px;align-items:center;">
          <span class="pill ${v.online ? "online" : "offline"}">
            <span class="live-dot ${v.online ? "" : "off"}"></span>
            ${v.online ? "Connected on Home Wi-Fi" : "Asleep / Away"}
          </span>
          <span
            id="keep-awake-pill"
            class="pill ${awakeInfo ? awakeInfo.cls : "awake"}"
            style="display:${awakeInfo ? "inline-flex" : "none"};"
            title="${this._esc((awakeInfo && awakeInfo.title) || "")}"
          >${this._esc((awakeInfo && awakeInfo.text) || "")}</span>
          ${powerModeLabel ? `<span class="pill mode">${this._esc(powerModeLabel)}</span>` : ""}
          ${v.online && veh.ldc_12v_charging ? `<span class="pill ldc">⚡ 12V LDC Charging</span>` : ""}
          <button id="btn-analytics" title="Open the full EV Analytics dashboard tab">EV Analytics →</button>
          <button id="btn-units" title="Toggle US / Metric / HA default units">${this._esc(unitBadge)}</button>
          <button id="btn-refresh">Refresh</button>
          <button id="btn-scrub" class="primary">Download Scrubbed Bundle</button>
        </div>
      </div>

      <div class="kpi-grid">
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#22c55e,rgba(34,197,94,0.12));">
          <div class="kpi-label">HV Battery</div>
          <div class="kpi-val">${fmt(veh.hv_soc, "%")}</div>
          <div class="kpi-bar"><span style="width:${Math.max(0, Math.min(100, Number(veh.hv_soc) || 0))}%;background:linear-gradient(90deg,#16a34a,#4ade80);"></span></div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#f59e0b,rgba(245,158,11,0.12));">
          <div class="kpi-label">12V Auxiliary</div>
          <div class="kpi-val">${fmt(veh.soc_12v, "%")}</div>
          <div class="kpi-bar"><span style="width:${Math.max(0, Math.min(100, Number(veh.soc_12v) || 0))}%;background:${Number(veh.soc_12v) < 75 ? "#f87171" : Number(veh.soc_12v) < 82 ? "#fbbf24" : "linear-gradient(90deg,#d97706,#fbbf24)"};"></span></div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#a855f7,rgba(168,85,247,0.12));">
          <div class="kpi-label">BMS Energy / SOH</div>
          <div class="kpi-val">${fmt(veh.hv_energy_kwh, " kWh")} <span style="font-size:13px;color:#8ba0bc;font-weight:600;">(${fmt(veh.hv_soh, "%")})</span></div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#38bdf8,rgba(56,189,248,0.12));">
          <div class="kpi-label">HV Pack Min Temp</div>
          <div class="kpi-val">${this._fmtTempFromC(veh.hv_pack_temp_min_c, 1)}</div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#0ea5e9,rgba(14,165,233,0.12));">
          <div class="kpi-label">Est. Range</div>
          <div class="kpi-val">${this._fmtDistFromKm(veh.dte_km, 0)}</div>
        </div>
        <div class="card kpi-card" style="--kpi-accent:linear-gradient(90deg,#64748b,rgba(100,116,139,0.12));">
          <div class="kpi-label">Odometer</div>
          <div class="kpi-val">${this._fmtDistFromKm(veh.odometer, 1)}</div>
        </div>
      </div>

      <div class="action-bar">
        <button data-cmd="lock">Lock Doors</button>
        <button data-cmd="climate_start" data-params='{"temp_c":21.5,"defrost":false}'>${climateLabelNormal}</button>
        <button data-cmd="climate_start" data-params='{"temp_c":23.0,"defrost":true}'>${climateLabelDefrost}</button>
        <button data-cmd="climate_stop">Stop Climate</button>
        <button data-cmd="wheel_heat" data-params='{"on":true}'>Wheel Heat On</button>
        <span class="action-sep"></span>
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
          <button id="btn-keep-awake" class="accent-amber" title="Hold car awake on Home Wi-Fi for the selected duration">Keep Awake</button>
        </span>
        <button data-cmd="sleep_now">Allow Sleep</button>
      </div>

      ${
        this._toast
          ? `<div class="toast ${this._toast.kind}">
              <span>${this._esc(this._toast.text)}</span>
              <button class="toast-close" id="btn-toast-close" title="Dismiss">×</button>
            </div>`
          : ""
      }

      <div class="split">
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
            <span style="font-weight:700;font-size:14px;">Sessions (${allSessions.length})</span>
          </div>
          <div class="filter-row">
            <div class="seg-track">
              <button class="ghost ${this._sessionFilter === "all" ? "active" : ""}" data-sfilt="all">All (${allSessions.length})</button>
              <button class="ghost ${this._sessionFilter === "drive" ? "active" : ""}" data-sfilt="drive">Drives (${driveCnt})</button>
              <button class="ghost ${this._sessionFilter === "charge" ? "active" : ""}" data-sfilt="charge">Charges (${chargeCnt})</button>
              <button class="ghost ${this._sessionFilter === "crash" ? "active" : ""}" data-sfilt="crash">Crashes (${crashSessCnt})</button>
            </div>
          </div>
          <div class="session-list">
            ${
              filteredSessions.length === 0
                ? `<div style="color:#94a3b8;font-size:12.5px;padding:8px 2px;">${
                    allSessions.length === 0
                      ? "No telemetry archives uploaded yet. Archives drain automatically within seconds of connecting to Home Wi-Fi."
                      : "No sessions match this filter."
                  }</div>`
                : filteredSessions
                    .map((s) => {
                      const kind = (s.kind || "park").toLowerCase();
                      const kindCls = kind === "drive" ? "kind-drive" : kind === "charge" ? "kind-charge" : "kind-park";
                      const distLabel = s.distance_km
                        ? this._fmtDistFromKm(s.distance_km, 1)
                        : s.energy_added_kwh
                        ? `+${Number(s.energy_added_kwh).toFixed(1)} kWh`
                        : this._fmtDuration(s.duration_sec || 0);
                      const effLabel = s.mi_per_kwh
                        ? isImp
                          ? `${s.mi_per_kwh} mi/kWh • `
                          : `${(s.mi_per_kwh / 0.621371192).toFixed(2)} km/kWh • `
                        : s.max_charge_kw
                        ? `Peak ${s.max_charge_kw} kW • `
                        : "";
                      return `
                <div class="session-item ${s.id === this._selectedSessionId ? "active" : ""}" data-sid="${this._esc(s.id)}">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;font-weight:600;font-size:12.5px;">
                    <span style="display:inline-flex;align-items:center;gap:6px;min-width:0;">
                      <span class="kind-tag ${kindCls}">${this._esc(kind)}</span>
                      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${this._esc(this._fmtDateTimeCompact(s.started_ms || s.ingested_at * 1000))}</span>
                    </span>
                    <span style="white-space:nowrap;font-variant-numeric:tabular-nums;">${this._esc(distLabel)}</span>
                  </div>
                  <div style="font-size:11.5px;color:#94a3b8;margin-top:4px;">
                    ${effLabel}${s.hv_soc_start != null ? `SoC ${s.hv_soc_start}%→${s.hv_soc_end}%` : ""}${
                        s.min_12v_soc != null ? ` • 12V ${s.min_12v_soc}%` : ""
                      }${
                        s.crash_count
                          ? ` • <span style="color:#f87171;font-weight:600;">${s.crash_count} crash</span>`
                          : s.logcat_lines
                          ? ` • ${s.logcat_lines} logs`
                          : ""
                      }
                  </div>
                </div>`;
                    })
                    .join("")
            }
          </div>
        </div>

        <div class="card">
          ${this._renderRightPane(v, det)}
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
            <input id="adb-ip-input" type="text" placeholder="Car IP (e.g. 192.168.1.44)" value="${this._esc(v.car_ip || "")}" />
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

    this._bindEvents(v, det);
  }

  _bindEvents(v, det) {
    this.shadowRoot.querySelectorAll("[data-vid]").forEach((tab) => {
      tab.onclick = () => this._selectVehicle(tab.dataset.vid);
    });
    const btnAnalytics = this.shadowRoot.getElementById("btn-analytics");
    if (btnAnalytics) btnAnalytics.onclick = () => this._navigateSpa("/energy-homelab/ev-analytics");
    const btnUnits = this.shadowRoot.getElementById("btn-units");
    if (btnUnits) btnUnits.onclick = () => this._cycleUnits();
    const btnRefresh = this.shadowRoot.getElementById("btn-refresh");
    if (btnRefresh) btnRefresh.onclick = () => this._loadVehicles(false);
    const btnScrub = this.shadowRoot.getElementById("btn-scrub");
    if (btnScrub) btnScrub.onclick = () => this._downloadScrubbedBundle();
    const btnToastClose = this.shadowRoot.getElementById("btn-toast-close");
    if (btnToastClose) {
      btnToastClose.onclick = () => {
        this._toast = null;
        this._updateView();
      };
    }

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

    const btnBoot = this.shadowRoot.getElementById("btn-adb-bootstrap");
    if (btnBoot) btnBoot.onclick = () => this._runAdbAction("bootstrap", { disable_openlink: true });
    const btnReport = this.shadowRoot.getElementById("btn-adb-report");
    if (btnReport) btnReport.onclick = () => this._runAdbAction("car_report");
    const btnLogcat = this.shadowRoot.getElementById("btn-adb-logcat");
    if (btnLogcat) btnLogcat.onclick = () => this._runAdbAction("logcat", { lines: 500 });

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

    this.shadowRoot.querySelectorAll("[data-sfilt]").forEach((btn) => {
      btn.onclick = () => {
        this._sessionFilter = btn.dataset.sfilt;
        this._updateView();
      };
    });

    this.shadowRoot.querySelectorAll("[data-sid]").forEach((el) => {
      el.onclick = () => this._loadSessionDetail(v.vehicle_id, el.dataset.sid);
    });

    const socZoomBtn = this.shadowRoot.getElementById("btn-soc-zoom");
    if (socZoomBtn) {
      socZoomBtn.onclick = () => {
        this._socZoomed = !this._socZoomed;
        this._writeSaved("gen5w_soc_zoomed", this._socZoomed ? "1" : "0");
        this._updateView();
      };
    }

    this.shadowRoot.querySelectorAll("[data-dtab]").forEach((btn) => {
      btn.onclick = () => {
        this._drawerTab = btn.dataset.dtab;
        this._drawerManual = true;
        this._updateView();
      };
    });

    this.shadowRoot.querySelectorAll("[data-afilt]").forEach((btn) => {
      btn.onclick = () => {
        this._activityFilter = btn.dataset.afilt;
        this._updateView();
      };
    });

    this.shadowRoot.querySelectorAll("[data-cancel-qid]").forEach((btn) => {
      btn.onclick = () => this._cancelQueuedCommand(btn.dataset.cancelQid);
    });

    const btnClearLog = this.shadowRoot.getElementById("btn-clear-act");
    if (btnClearLog) btnClearLog.onclick = () => this._clearActionLog();

    this.shadowRoot.querySelectorAll("[data-lpreset]").forEach((btn) => {
      btn.onclick = () => {
        this._logPreset = btn.dataset.lpreset;
        this._updateView();
      };
    });

    const logInput = this.shadowRoot.getElementById("log-filter-input");
    if (logInput) {
      logInput.oninput = (e) => {
        this._logFilter = e.target.value;
        const box = this.shadowRoot.getElementById("session-log-pre");
        if (box && det) box.textContent = this._filteredLogs(det);
      };
    }

    const btnCopyLogs = this.shadowRoot.getElementById("btn-copy-logs");
    if (btnCopyLogs && det) {
      btnCopyLogs.onclick = () => this._copyText(this._filteredLogs(det), "Session logs copied");
    }
    const btnDlRaw = this.shadowRoot.getElementById("btn-dl-session");
    if (btnDlRaw) btnDlRaw.onclick = () => this._downloadRawSession();

    const btnCopyDigest = this.shadowRoot.getElementById("btn-copy-digest");
    if (btnCopyDigest && det) {
      btnCopyDigest.onclick = () => this._copyText(det.summary_md || "", "Segment digest copied");
    }

    this._bindChartHover();
  }

  _renderRightPane(v, det) {
    if (!det) {
      return `
        <div style="color:#94a3b8;font-size:13px;margin-bottom:14px;">
          Select a trip or charging session on the left to inspect scaled 1 Hz curves, GPS route map, and diagnostic logs.
        </div>
        ${this._renderLowerDrawer(v, null)}
      `;
    }

    const rec = det.record || {};
    const sum = det.summary || {};
    const series = det.series || [];
    const gps = det.gps_track || [];
    const isImp = this._useImperialLength();
    const kind = (rec.kind || "session").toLowerCase();
    const kindLabel = kind === "drive" ? "Drive" : kind === "charge" ? "Charge" : "Park";

    const startMs = rec.started_ms || det.started_ms || 0;
    const endMs = rec.ended_ms || det.ended_ms || startMs + (rec.duration_sec || 0) * 1000;
    const headerTime = startMs
      ? `${new Date(startMs).toLocaleDateString([], { month: "short", day: "numeric" })}, ${this._fmtTimeShort(startMs)}${endMs > startMs ? ` – ${this._fmtTimeShort(endMs)}` : ""}`
      : rec.id || "";

    const daemonVer = sum.daemonVersion || sum.modVersion || "";
    const crashCnt = Object.keys(det.crashes || {}).length;
    const avgOutC = rec.avg_outside_temp_c != null ? rec.avg_outside_temp_c : det.avg_outside_temp_c;
    const packMinC = rec.pack_temp_min_c != null ? rec.pack_temp_min_c : det.pack_temp_min_c;

    const chips = [
      { k: "Duration", v: this._fmtDuration(rec.duration_sec || det.duration_sec || 0) },
    ];
    if (kind === "drive" || Number(rec.distance_km || 0) > 0) {
      chips.push({ k: "Distance", v: this._fmtDistFromKm(rec.distance_km || 0, 2) });
      chips.push({ k: "Max Speed", v: this._fmtSpeedFromKmh(det.max_speed_kmh || rec.max_speed_kmh || 0, 1) });
      if (rec.mi_per_kwh) {
        chips.push({
          k: "Efficiency",
          v: isImp ? `${rec.mi_per_kwh} mi/kWh` : `${(rec.mi_per_kwh / 0.621371192).toFixed(2)} km/kWh`,
        });
      }
    } else if (kind === "charge") {
      chips.push({ k: "Energy Added", v: `+${Number(rec.energy_added_kwh || det.energy_added_kwh || 0).toFixed(2)} kWh` });
      if (rec.max_charge_kw || det.max_charge_kw) {
        chips.push({ k: "Peak Power", v: `${Number(rec.max_charge_kw || det.max_charge_kw).toFixed(1)} kW` });
      }
    }
    if (avgOutC != null && avgOutC > -39.5) {
      chips.push({ k: "Outside", v: this._fmtTempFromC(avgOutC, 0) });
    }
    if (packMinC != null) {
      chips.push({ k: "Pack Min", v: this._fmtTempFromC(packMinC, 1) });
    }
    if (daemonVer) {
      chips.push({ k: "Daemon", v: String(daemonVer) });
    }
    chips.push({
      k: "Crashes",
      v: String(crashCnt),
      warn: crashCnt > 0,
    });

    // Build Chart 1 (Charge Power kW for charge sessions, else Speed)
    const chgPts = this._normalizeTimeSeries(
      series.filter((p) => p.chg_kw !== undefined && Number(p.chg_kw) >= 0),
      "chg_kw",
      1,
      startMs,
      endMs
    );
    const spdScale = isImp ? 0.621371192 : 1.0;
    const spdUnit = isImp ? "mph" : "km/h";
    const spdPts = this._normalizeTimeSeries(
      series.filter((p) => p.spd !== undefined),
      "spd",
      spdScale,
      startMs,
      endMs
    );
    const useChargeChart = kind === "charge" && chgPts.length >= 2;

    const socPts = this._normalizeTimeSeries(
      series.filter((p) => p.soc !== undefined),
      "soc",
      1,
      startMs,
      endMs
    );
    const s12Pts = this._normalizeTimeSeries(
      series.filter((p) => p.s12 !== undefined),
      "s12",
      1,
      startMs,
      endMs
    );

    const socStart = socPts.length ? socPts[0].v : rec.hv_soc_start;
    const socEnd = socPts.length ? socPts[socPts.length - 1].v : rec.hv_soc_end;
    const socDelta =
      socStart != null && socEnd != null ? Number((socEnd - socStart).toFixed(1)) : null;
    const s12Start = s12Pts.length ? s12Pts[0].v : null;
    const s12End = s12Pts.length ? s12Pts[s12Pts.length - 1].v : null;

    const c1Title = useChargeChart ? "Charge Power (kW)" : `Speed (${spdUnit}) — 1 Hz Dynamics`;
    const c1Sub = useChargeChart
      ? `Peak ${Math.max(...chgPts.map((p) => p.v)).toFixed(1)} kW • Avg ${(chgPts.reduce((a, b) => a + b.v, 0) / chgPts.length).toFixed(1)} kW`
      : spdPts.length
      ? `Max ${Math.max(...spdPts.map((p) => p.v)).toFixed(1)} • Avg ${(spdPts.reduce((a, b) => a + b.v, 0) / spdPts.length).toFixed(1)} ${spdUnit}`
      : "";

    const socSummaryParts = [];
    if (socStart != null && socEnd != null) {
      const sign = socDelta > 0 ? "+" : "";
      socSummaryParts.push(`HV ${socStart}%→${socEnd}% (${sign}${socDelta}%)`);
    }
    if (s12Start != null && s12End != null) {
      socSummaryParts.push(`12V ${s12Start}%→${s12End}%`);
    }

    const gpsTimeSpan =
      gps.length >= 2 && gps[0].t && gps[gps.length - 1].t
        ? `${this._fmtTimeShort(gps[0].t)} → ${this._fmtTimeShort(gps[gps.length - 1].t)}`
        : `${gps.length} fixes`;

    return `
      <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:8px;">
        <div>
          <span class="kind-tag ${kind === "drive" ? "kind-drive" : kind === "charge" ? "kind-charge" : "kind-park"}" style="vertical-align:2px;margin-right:6px;">${kindLabel}</span>
          <span style="font-weight:700;font-size:16px;">${this._esc(headerTime)}</span>
        </div>
        <code style="font-size:11px;color:#64748b;">${this._esc(rec.filename || rec.id)}</code>
      </div>

      <div class="meta-chips">
        ${chips
          .map(
            (c) => `<span class="meta-chip ${c.warn ? "warn" : ""}">${this._esc(c.k)}: <b>${this._esc(c.v)}</b></span>`
          )
          .join("")}
      </div>

      <div class="chart-grid">
        <div class="chart-box">
          <div class="chart-head">
            <span class="chart-title">${this._esc(c1Title)}</span>
            <span class="chart-sub">${this._esc(c1Sub)}</span>
          </div>
          <div class="chart-tip" id="tip-c1"></div>
          ${
            useChargeChart
              ? this._renderLineSvg("c1", chgPts, "#22c55e", "kW", startMs, endMs)
              : this._renderLineSvg("c1", spdPts, "#38bdf8", spdUnit, startMs, endMs)
          }
        </div>

        <div class="chart-box">
          <div class="chart-head">
            <span class="chart-title">HV SoC & 12V Aux (%)</span>
            <span style="display:inline-flex;align-items:center;gap:6px;">
              <span class="chart-sub">${this._esc(socSummaryParts.join(" • "))}</span>
              <button id="btn-soc-zoom" class="ghost" style="padding:2px 7px;font-size:10.5px;" title="Toggle auto-zoomed scale vs full 0–100% scale">
                ${this._socZoomed ? "Zoomed" : "0–100%"}
              </button>
            </span>
          </div>
          <div class="chart-tip" id="tip-c2"></div>
          ${this._renderDualSvg("c2", socPts, "#4ade80", s12Pts, "#f59e0b", startMs, endMs)}
        </div>

        <div class="chart-box">
          <div class="chart-head">
            <span class="chart-title">Local GPS Route</span>
            <span class="chart-sub">${this._esc(gpsTimeSpan)}</span>
          </div>
          <div class="chart-tip" id="tip-c3"></div>
          ${this._renderGpsSvg("c3", gps, isImp)}
        </div>
      </div>

      ${this._renderLowerDrawer(v, det)}
    `;
  }

  _renderLowerDrawer(v, det) {
    const actionLog = v.action_log || [];
    const queued = v.queued_commands || [];
    const crashCnt = det ? Object.keys(det.crashes || {}).length : 0;
    const logCnt = det ? Number(det.logcat_line_count || 0) : 0;
    const wifiLines = det && det.wifi_log ? det.wifi_log.split("\n").filter(Boolean).length : 0;
    const totalSessionLogItems = crashCnt + logCnt + wifiLines;

    let bodyHtml = "";
    if (this._drawerTab === "activity") {
      const filteredAct = actionLog.filter((item) => {
        if (this._activityFilter === "command") return item.category === "command";
        if (this._activityFilter === "car") return item.category === "car";
        if (this._activityFilter === "tools") return item.category === "adb" || item.category === "github";
        return true;
      });
      const queuedHtml =
        queued.length > 0
          ? `<div class="queued-box">
              <div style="font-size:11.5px;font-weight:700;color:#fbbf24;margin-bottom:4px;">Queued for Next Home Wi-Fi Wake (${queued.length})</div>
              ${queued
                .map(
                  (q) => `<div class="queued-row">
                    <span><b>${this._esc(q.command)}</b> ${q.params && Object.keys(q.params).length ? `<span style="color:var(--secondary-text-color,#cbd5e1);">${this._esc(JSON.stringify(q.params))}</span>` : ""} <span style="color:var(--secondary-text-color,#94a3b8);">• queued ${this._esc(this._fmtTimeShort((q.queued_at || 0) * 1000))}</span></span>
                    <button class="danger-sm" data-cancel-qid="${this._esc(q.id)}">Cancel</button>
                  </div>`
                )
                .join("")}
            </div>`
          : "";

      bodyHtml = `
        ${queuedHtml}
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;">
          <div class="seg-track">
            <button class="ghost ${this._activityFilter === "all" ? "active" : ""}" data-afilt="all">All (${actionLog.length})</button>
            <button class="ghost ${this._activityFilter === "command" ? "active" : ""}" data-afilt="command">Commands</button>
            <button class="ghost ${this._activityFilter === "car" ? "active" : ""}" data-afilt="car">Car Events</button>
            <button class="ghost ${this._activityFilter === "tools" ? "active" : ""}" data-afilt="tools">ADB & GitHub</button>
          </div>
          ${actionLog.length > 0 ? `<button id="btn-clear-act" class="ghost" title="Clear persisted activity history">Clear Log</button>` : ""}
        </div>
        ${
          filteredAct.length === 0
            ? `<div class="empty-note">No activity recorded yet for this filter. Commands you send from HA or this sidebar, car Wi-Fi check-ins, trip uploads, ADB installs, and GitHub uploads will appear here with live ACK status.</div>`
            : `<div class="activity-list">
                ${filteredAct
                  .map((item) => {
                    const st = item.status || "info";
                    const stLabel =
                      st === "ok"
                        ? "ACK OK"
                        : st === "sent"
                        ? "Sent"
                        : st === "queued"
                        ? "Queued"
                        : st === "error"
                        ? "Error"
                        : st === "cancelled"
                        ? "Cancelled"
                        : "Info";
                    return `
                    <div class="act-row">
                      <span class="act-ts" title="${this._esc(new Date(item.ts || 0).toLocaleString())}">${this._esc(this._fmtTimeShort(item.ts))}</span>
                      <span class="src-chip src-${this._esc(item.source || "HA")}">${this._esc(item.source || "HA")}</span>
                      <div style="min-width:0;">
                        <span style="font-weight:600;color:var(--primary-text-color,#f1f5f9);">${this._esc(item.summary || item.action)}</span>
                        ${item.detail ? `<span style="color:#94a3b8;margin-left:6px;font-size:11.5px;">— ${this._esc(item.detail)}</span>` : ""}
                      </div>
                      <span class="st-pill st-${this._esc(st)}">${this._esc(stLabel)}</span>
                    </div>`;
                  })
                  .join("")}
              </div>`
        }
      `;
    } else if (this._drawerTab === "logs") {
      if (!det) {
        bodyHtml = `<div class="empty-note">Select a session on the left to inspect its crash captures, logcat, and Wi-Fi session logs.</div>`;
      } else if (totalSessionLogItems === 0) {
        bodyHtml = `
          <div style="display:flex;justify-content:flex-end;margin-bottom:8px;">
            <button id="btn-dl-session" class="ghost">Download raw .tar.gz</button>
          </div>
          <div class="empty-note">
            <b>No crashes or diagnostic logcat lines were recorded in this segment</b> — this is normal for healthy standard drives.<br/>
            If you want live head-unit logs right now while connected on Home Wi-Fi, click <b>Pull Live Logcat</b> in the Wireless ADB bar below.
          </div>
        `;
      } else {
        bodyHtml = `
          <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;">
            <div style="display:flex;flex-wrap:wrap;gap:5px;">
              <button class="ghost ${this._logPreset === "all" ? "active" : ""}" data-lpreset="all">All</button>
              ${crashCnt > 0 ? `<button class="ghost ${this._logPreset === "crashes" ? "active" : ""}" data-lpreset="crashes">Crashes (${crashCnt})</button>` : ""}
              <button class="ghost ${this._logPreset === "errors" ? "active" : ""}" data-lpreset="errors">Errors/Warn</button>
              <button class="ghost ${this._logPreset === "hmgha" ? "active" : ""}" data-lpreset="hmgha">HmgHa</button>
              ${wifiLines > 0 ? `<button class="ghost ${this._logPreset === "wifi" ? "active" : ""}" data-lpreset="wifi">Wi-Fi (${wifiLines})</button>` : ""}
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
              <input id="log-filter-input" type="text" placeholder="Search logs..." value="${this._esc(this._logFilter)}" style="width:180px;" />
              <button id="btn-copy-logs" class="ghost">Copy</button>
              <button id="btn-dl-session" class="ghost">Download .tar.gz</button>
            </div>
          </div>
          <pre id="session-log-pre" class="logbox">${this._esc(this._filteredLogs(det))}</pre>
        `;
      }
    } else {
      const md = (det && det.summary_md) || "(no raw summary digest in this segment)";
      bodyHtml = `
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
          <span class="kpi-label">Raw archive summary.md</span>
          <div style="display:flex;gap:6px;">
            <button id="btn-copy-digest" class="ghost">Copy Digest</button>
            ${det ? `<button id="btn-dl-session" class="ghost">Download .tar.gz</button>` : ""}
          </div>
        </div>
        <pre class="logbox" style="max-height:190px;">${this._esc(md)}</pre>
      `;
    }

    return `
      <div class="drawer">
        <div class="drawer-tabs">
          <div class="tab-strip">
            <button class="tab-btn ${this._drawerTab === "activity" ? "active" : ""}" data-dtab="activity">
              Activity Log <span class="badge-cnt">${actionLog.length}</span>
            </button>
            <button class="tab-btn ${this._drawerTab === "logs" ? "active" : ""}" data-dtab="logs">
              Session Logs & Crashes <span class="badge-cnt ${crashCnt > 0 ? "err" : ""}">${crashCnt > 0 ? `${crashCnt} crash` : totalSessionLogItems}</span>
            </button>
            <button class="tab-btn ${this._drawerTab === "digest" ? "active" : ""}" data-dtab="digest">
              Raw Digest
            </button>
          </div>
        </div>
        ${bodyHtml}
      </div>
    `;
  }

  _filteredLogs(det) {
    const crashes = det.crashes || {};
    let combined = "";
    if (this._logPreset === "crashes") {
      Object.keys(crashes).forEach((k) => {
        combined += `=== CRASH: ${k} ===\n${crashes[k]}\n\n`;
      });
      if (!combined) return "(no crash captures in this segment)";
    } else if (this._logPreset === "wifi") {
      combined = det.wifi_log || "(no wifi-session.log in this segment)";
    } else {
      Object.keys(crashes).forEach((k) => {
        combined += `=== CRASH: ${k} ===\n${crashes[k]}\n\n`;
      });
      if (det.logcat) combined += det.logcat;
      if (det.wifi_log && !det.logcat) combined += det.wifi_log;
      if (!combined) return "(no logcat lines in this segment)";
    }

    let lines = combined.split("\n");
    if (this._logPreset === "errors") {
      lines = lines.filter((l) => /\b(E|W|ERR|ERROR|WARN|FATAL|CRASH|Exception)\b/i.test(l));
    } else if (this._logPreset === "hmgha") {
      lines = lines.filter((l) => /HmgHa|HaService|HaDaemon|HMG-API|gen5w/i.test(l));
    }

    const q = (this._logFilter || "").trim().toLowerCase();
    if (q) {
      lines = lines.filter((l) => l.toLowerCase().includes(q));
    }
    const out = lines.slice(-600).join("\n").trim();
    return out || "(no lines match the current filter)";
  }

  _normalizeTimeSeries(rows, key, scale, fallbackStartMs, fallbackEndMs) {
    if (!rows || rows.length === 0) return [];
    const n = rows.length;
    const span = Math.max(1000, (fallbackEndMs || 0) - (fallbackStartMs || 0));
    return rows.map((p, i) => {
      const rawT = Number(p.t || 0);
      const t = rawT > 1e12 ? rawT : (fallbackStartMs || 0) + (n > 1 ? (i / (n - 1)) * span : 0);
      return { t, v: Number(p[key]) * scale };
    });
  }

  _niceStep(range, targetTicks = 4) {
    if (range <= 0) return 1;
    const rough = range / targetTicks;
    const mag = Math.pow(10, Math.floor(Math.log10(rough)));
    const norm = rough / mag;
    let step = 1;
    if (norm <= 1.5) step = 1;
    else if (norm <= 3) step = 2;
    else if (norm <= 7) step = 5;
    else step = 10;
    return step * mag;
  }

  _renderLineSvg(id, pts, color, unit, startMs, endMs) {
    const W = 400, H = 195;
    const PL = 42, PR = 12, PT = 14, PB = 26;
    const PW = W - PL - PR;
    const PH = H - PT - PB;

    if (!pts || pts.length < 2) {
      return `<svg class="chart" viewBox="0 0 ${W} ${H}"><text x="${W / 2}" y="${H / 2}" fill="#64748b" font-size="12" text-anchor="middle">No ${this._esc(unit)} samples in segment</text></svg>`;
    }

    const rawMax = Math.max(...pts.map((p) => p.v), 0);
    const step = this._niceStep(Math.max(rawMax, 1), 4);
    const yMax = Math.max(step, Math.ceil(rawMax / step) * step);
    const yMin = 0;

    const t0 = pts[0].t || startMs || 0;
    const t1 = Math.max(t0 + 1, pts[pts.length - 1].t || endMs || t0 + 1);
    const mapX = (t) => PL + ((t - t0) / (t1 - t0)) * PW;
    const mapY = (v) => PT + PH - ((v - yMin) / (yMax - yMin)) * PH;

    const gridLines = [];
    for (let gv = yMin; gv <= yMax + 1e-6; gv += step) {
      const y = mapY(gv);
      const lbl = step < 1 ? gv.toFixed(1) : Math.round(gv).toString();
      gridLines.push(
        `<line x1="${PL}" y1="${y.toFixed(1)}" x2="${W - PR}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.14)" stroke-width="1" />` +
          `<text x="${PL - 6}" y="${(y + 3.5).toFixed(1)}" fill="#94a3b8" font-size="10" text-anchor="end">${lbl}</text>`
      );
    }

    // Downsample SVG polyline if huge while preserving peaks
    const coords = pts.map((p) => [mapX(p.t), mapY(p.v)]);
    const poly = coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
    const area = `${PL},${(PT + PH).toFixed(1)} ${poly} ${coords[coords.length - 1][0].toFixed(1)},${(PT + PH).toFixed(1)}`;
    const tMid = t0 + (t1 - t0) / 2;

    this._chartMeta[id] = {
      type: "line",
      pts,
      t0,
      t1,
      yMin,
      yMax,
      PL,
      PR,
      PT,
      PB,
      PW,
      PH,
      W,
      H,
      unit,
      color,
    };

    return `
      <svg class="chart" data-chart="${id}" viewBox="0 0 ${W} ${H}">
        <defs>
          <linearGradient id="grad-${id}" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${color}" stop-opacity="0.28" />
            <stop offset="100%" stop-color="${color}" stop-opacity="0.02" />
          </linearGradient>
        </defs>
        ${gridLines.join("")}
        <polygon fill="url(#grad-${id})" points="${area}" />
        <polyline fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" points="${poly}" />
        <text x="${PL}" y="${H - 7}" fill="#94a3b8" font-size="10" text-anchor="start">${this._esc(this._fmtTimeShort(t0))}</text>
        <text x="${(PL + PW / 2).toFixed(1)}" y="${H - 7}" fill="#64748b" font-size="10" text-anchor="middle">${this._esc(this._fmtTimeShort(tMid))}</text>
        <text x="${W - PR}" y="${H - 7}" fill="#94a3b8" font-size="10" text-anchor="end">${this._esc(this._fmtTimeShort(t1))}</text>
        <line class="hover-x" x1="0" y1="${PT}" x2="0" y2="${PT + PH}" stroke="rgba(226,232,240,0.45)" stroke-dasharray="3 3" style="display:none;" />
        <circle class="hover-dot" cx="0" cy="0" r="3.8" fill="${color}" stroke="#0b1017" stroke-width="1.5" style="display:none;" />
      </svg>`;
  }

  _renderDualSvg(id, ptsA, colorA, ptsB, colorB, startMs, endMs) {
    const W = 400, H = 195;
    const PL = 42, PR = 12, PT = 14, PB = 26;
    const PW = W - PL - PR;
    const PH = H - PT - PB;

    if ((!ptsA || ptsA.length < 2) && (!ptsB || ptsB.length < 2)) {
      return `<svg class="chart" viewBox="0 0 ${W} ${H}"><text x="${W / 2}" y="${H / 2}" fill="#64748b" font-size="12" text-anchor="middle">No battery samples in segment</text></svg>`;
    }

    const allVals = [...(ptsA || []).map((p) => p.v), ...(ptsB || []).map((p) => p.v)];
    let yMin = 0;
    let yMax = 100;
    let step = 25;
    if (this._socZoomed && allVals.length) {
      const lo = Math.min(...allVals);
      const hi = Math.max(...allVals);
      const pad = Math.max(4, (hi - lo) * 0.12);
      yMin = Math.max(0, Math.floor((lo - pad) / 5) * 5);
      yMax = Math.min(100, Math.ceil((hi + pad) / 5) * 5);
      if (yMax - yMin < 15) {
        const mid = (yMin + yMax) / 2;
        yMin = Math.max(0, Math.floor((mid - 8) / 5) * 5);
        yMax = Math.min(100, Math.ceil((mid + 8) / 5) * 5);
      }
      step = this._niceStep(yMax - yMin, 4);
      yMin = Math.max(0, Math.floor(yMin / step) * step);
      yMax = Math.min(100, Math.ceil(yMax / step) * step);
    }

    const allTs = [...(ptsA || []).map((p) => p.t), ...(ptsB || []).map((p) => p.t)];
    const t0 = Math.min(...allTs) || startMs || 0;
    const t1 = Math.max(t0 + 1, Math.max(...allTs) || endMs || t0 + 1);
    const mapX = (t) => PL + ((t - t0) / (t1 - t0)) * PW;
    const mapY = (v) => PT + PH - ((Math.max(yMin, Math.min(yMax, v)) - yMin) / Math.max(1, yMax - yMin)) * PH;

    const gridLines = [];
    for (let gv = yMin; gv <= yMax + 1e-6; gv += step) {
      const y = mapY(gv);
      gridLines.push(
        `<line x1="${PL}" y1="${y.toFixed(1)}" x2="${W - PR}" y2="${y.toFixed(1)}" stroke="rgba(148,163,184,0.14)" stroke-width="1" />` +
          `<text x="${PL - 6}" y="${(y + 3.5).toFixed(1)}" fill="#94a3b8" font-size="10" text-anchor="end">${Math.round(gv)}%</text>`
      );
    }

    const mkPoly = (arr) =>
      arr && arr.length >= 2
        ? arr.map((p) => `${mapX(p.t).toFixed(1)},${mapY(p.v).toFixed(1)}`).join(" ")
        : "";
    const pA = mkPoly(ptsA);
    const pB = mkPoly(ptsB);
    const tMid = t0 + (t1 - t0) / 2;

    this._chartMeta[id] = {
      type: "dual",
      ptsA,
      ptsB,
      t0,
      t1,
      yMin,
      yMax,
      PL,
      PR,
      PT,
      PB,
      PW,
      PH,
      W,
      H,
    };

    return `
      <svg class="chart" data-chart="${id}" viewBox="0 0 ${W} ${H}">
        ${gridLines.join("")}
        ${pA ? `<polyline fill="none" stroke="${colorA}" stroke-width="2.2" points="${pA}" />` : ""}
        ${pB ? `<polyline fill="none" stroke="${colorB}" stroke-width="1.9" stroke-dasharray="4 3" points="${pB}" />` : ""}
        <g font-size="10">
          <rect x="${PL + 4}" y="${PT + 2}" width="10" height="3" rx="1" fill="${colorA}" />
          <text x="${PL + 18}" y="${PT + 7}" fill="${colorA}">HV SoC</text>
          <line x1="${PL + 70}" y1="${PT + 3.5}" x2="${PL + 82}" y2="${PT + 3.5}" stroke="${colorB}" stroke-width="2" stroke-dasharray="3 2" />
          <text x="${PL + 86}" y="${PT + 7}" fill="${colorB}">12V Aux</text>
        </g>
        <text x="${PL}" y="${H - 7}" fill="#94a3b8" font-size="10" text-anchor="start">${this._esc(this._fmtTimeShort(t0))}</text>
        <text x="${(PL + PW / 2).toFixed(1)}" y="${H - 7}" fill="#64748b" font-size="10" text-anchor="middle">${this._esc(this._fmtTimeShort(tMid))}</text>
        <text x="${W - PR}" y="${H - 7}" fill="#94a3b8" font-size="10" text-anchor="end">${this._esc(this._fmtTimeShort(t1))}</text>
        <line class="hover-x" x1="0" y1="${PT}" x2="0" y2="${PT + PH}" stroke="rgba(226,232,240,0.45)" stroke-dasharray="3 3" style="display:none;" />
        <circle class="hover-dot-a" cx="0" cy="0" r="3.6" fill="${colorA}" stroke="#0b1017" stroke-width="1.5" style="display:none;" />
        <circle class="hover-dot-b" cx="0" cy="0" r="3.4" fill="${colorB}" stroke="#0b1017" stroke-width="1.5" style="display:none;" />
      </svg>`;
  }

  _renderGpsSvg(id, gps, isImp) {
    const W = 400, H = 195;
    if (!gps || gps.length < 2) {
      return `<svg class="chart" viewBox="0 0 ${W} ${H}"><text x="${W / 2}" y="${H / 2}" fill="#64748b" font-size="12" text-anchor="middle">No GPS route points (stationary / parked)</text></svg>`;
    }

    const padX = 24, padTop = 20, padBot = 28;
    const boxW = W - padX * 2;
    const boxH = H - padTop - padBot;

    const lats = gps.map((p) => Number(p.lat));
    const lons = gps.map((p) => Number(p.lon));
    const minLat = Math.min(...lats), maxLat = Math.max(...lats);
    const minLon = Math.min(...lons), maxLon = Math.max(...lons);
    const meanLat = (minLat + maxLat) / 2;
    const cosLat = Math.max(0.1, Math.cos((meanLat * Math.PI) / 180));

    // Convert to local planar kilometers to preserve true geographic aspect ratio
    const kmPerDegLat = 111.32;
    const kmPerDegLon = 111.32 * cosLat;
    const spanKmX = Math.max(0.05, (maxLon - minLon) * kmPerDegLon);
    const spanKmY = Math.max(0.05, (maxLat - minLat) * kmPerDegLat);
    const pxPerKm = Math.min(boxW / spanKmX, boxH / spanKmY);
    const usedW = spanKmX * pxPerKm;
    const usedH = spanKmY * pxPerKm;
    const offX = padX + (boxW - usedW) / 2;
    const offY = padTop + (boxH - usedH) / 2;

    const proj = gps.map((p) => {
      const x = offX + (Number(p.lon) - minLon) * kmPerDegLon * pxPerKm;
      const y = offY + (maxLat - Number(p.lat)) * kmPerDegLat * pxPerKm;
      return { x, y, t: p.t, spd: Number(p.spd || 0), lat: Number(p.lat), lon: Number(p.lon) };
    });

    const poly = proj.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
    const startP = proj[0];
    const endP = proj[proj.length - 1];

    // Pick a crisp distance scale bar (~50..115 px wide)
    const candidates = isImp
      ? [
          { label: "0.1 mi", km: 0.160934 },
          { label: "0.25 mi", km: 0.402336 },
          { label: "0.5 mi", km: 0.804672 },
          { label: "1 mi", km: 1.60934 },
          { label: "2 mi", km: 3.21869 },
          { label: "5 mi", km: 8.04672 },
          { label: "10 mi", km: 16.0934 },
          { label: "25 mi", km: 40.2336 },
        ]
      : [
          { label: "200 m", km: 0.2 },
          { label: "500 m", km: 0.5 },
          { label: "1 km", km: 1 },
          { label: "2 km", km: 2 },
          { label: "5 km", km: 5 },
          { label: "10 km", km: 10 },
          { label: "20 km", km: 20 },
          { label: "50 km", km: 50 },
        ];
    let bestBar = candidates[0];
    let bestErr = Infinity;
    for (const c of candidates) {
      const px = c.km * pxPerKm;
      if (px >= 34 && px <= 135) {
        const err = Math.abs(px - 75);
        if (err < bestErr) {
          bestErr = err;
          bestBar = c;
        }
      }
    }
    const barPx = Math.max(24, Math.min(135, bestBar.km * pxPerKm));
    const barX = 14;
    const barY = H - 12;

    this._chartMeta[id] = {
      type: "gps",
      pts: proj,
      W,
      H,
      isImp,
    };

    return `
      <svg class="chart" data-chart="${id}" viewBox="0 0 ${W} ${H}">
        <polyline fill="none" stroke="rgba(56,189,248,0.22)" stroke-width="6" stroke-linecap="round" stroke-linejoin="round" points="${poly}" />
        <polyline fill="none" stroke="#38bdf8" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" points="${poly}" />
        <circle cx="${startP.x.toFixed(1)}" cy="${startP.y.toFixed(1)}" r="4.5" fill="#22c55e" stroke="#0b1017" stroke-width="1.5" />
        <circle cx="${endP.x.toFixed(1)}" cy="${endP.y.toFixed(1)}" r="4.5" fill="#f43f5e" stroke="#0b1017" stroke-width="1.5" />
        <g font-size="10">
          <circle cx="16" cy="12" r="3" fill="#22c55e" />
          <text x="23" y="15.5" fill="#86efac">Start</text>
          <circle cx="60" cy="12" r="3" fill="#f43f5e" />
          <text x="67" y="15.5" fill="#fda4af">End</text>
        </g>
        <g transform="translate(${W - 22}, 14)" font-size="10" fill="#94a3b8" text-anchor="middle">
          <text x="0" y="0" font-weight="700">N</text>
          <path d="M0 3 L-3 10 L0 8 L3 10 Z" fill="#94a3b8" />
        </g>
        <g>
          <line x1="${barX}" y1="${barY}" x2="${(barX + barPx).toFixed(1)}" y2="${barY}" stroke="#94a3b8" stroke-width="1.6" />
          <line x1="${barX}" y1="${barY - 4}" x2="${barX}" y2="${barY + 2}" stroke="#94a3b8" stroke-width="1.4" />
          <line x1="${(barX + barPx).toFixed(1)}" y1="${barY - 4}" x2="${(barX + barPx).toFixed(1)}" y2="${barY + 2}" stroke="#94a3b8" stroke-width="1.4" />
          <text x="${(barX + barPx + 6).toFixed(1)}" y="${barY + 2.5}" fill="#94a3b8" font-size="10">${this._esc(bestBar.label)}</text>
        </g>
        <circle class="hover-dot" cx="0" cy="0" r="4.5" fill="#fde047" stroke="#0b1017" stroke-width="1.5" style="display:none;" />
      </svg>`;
  }

  _bindChartHover() {
    this.shadowRoot.querySelectorAll("svg[data-chart]").forEach((svg) => {
      const id = svg.dataset.chart;
      const meta = this._chartMeta[id];
      const tip = this.shadowRoot.getElementById(`tip-${id}`);
      if (!meta || !tip) return;

      const nearestByTime = (arr, targetT) => {
        if (!arr || !arr.length) return null;
        let lo = 0, hi = arr.length - 1;
        while (lo < hi) {
          const mid = (lo + hi) >> 1;
          if (arr[mid].t < targetT) lo = mid + 1;
          else hi = mid;
        }
        if (lo > 0 && Math.abs(arr[lo - 1].t - targetT) < Math.abs(arr[lo].t - targetT)) {
          return arr[lo - 1];
        }
        return arr[lo];
      };

      svg.onmousemove = (ev) => {
        const rect = svg.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const sx = ((ev.clientX - rect.left) / rect.width) * meta.W;
        const sy = ((ev.clientY - rect.top) / rect.height) * meta.H;

        if (meta.type === "line") {
          const frac = Math.max(0, Math.min(1, (sx - meta.PL) / meta.PW));
          const targetT = meta.t0 + frac * (meta.t1 - meta.t0);
          const p = nearestByTime(meta.pts, targetT);
          if (!p) return;
          const x = meta.PL + ((p.t - meta.t0) / (meta.t1 - meta.t0)) * meta.PW;
          const y = meta.PT + meta.PH - ((p.v - meta.yMin) / (meta.yMax - meta.yMin)) * meta.PH;
          const lx = svg.querySelector(".hover-x");
          const dot = svg.querySelector(".hover-dot");
          if (lx) { lx.setAttribute("x1", x.toFixed(1)); lx.setAttribute("x2", x.toFixed(1)); lx.style.display = ""; }
          if (dot) { dot.setAttribute("cx", x.toFixed(1)); dot.setAttribute("cy", y.toFixed(1)); dot.style.display = ""; }
          tip.textContent = `${this._fmtTimePrecise(p.t)} • ${p.v.toFixed(1)} ${meta.unit}`;
          tip.style.display = "block";
        } else if (meta.type === "dual") {
          const frac = Math.max(0, Math.min(1, (sx - meta.PL) / meta.PW));
          const targetT = meta.t0 + frac * (meta.t1 - meta.t0);
          const pA = nearestByTime(meta.ptsA, targetT);
          const pB = nearestByTime(meta.ptsB, targetT);
          const refT = (pA && pA.t) || (pB && pB.t) || targetT;
          const x = meta.PL + ((refT - meta.t0) / (meta.t1 - meta.t0)) * meta.PW;
          const lx = svg.querySelector(".hover-x");
          if (lx) { lx.setAttribute("x1", x.toFixed(1)); lx.setAttribute("x2", x.toFixed(1)); lx.style.display = ""; }
          const parts = [this._fmtTimePrecise(refT)];
          const dotA = svg.querySelector(".hover-dot-a");
          if (pA && dotA) {
            const yA = meta.PT + meta.PH - ((Math.max(meta.yMin, Math.min(meta.yMax, pA.v)) - meta.yMin) / Math.max(1, meta.yMax - meta.yMin)) * meta.PH;
            dotA.setAttribute("cx", (meta.PL + ((pA.t - meta.t0) / (meta.t1 - meta.t0)) * meta.PW).toFixed(1));
            dotA.setAttribute("cy", yA.toFixed(1));
            dotA.style.display = "";
            parts.push(`HV ${pA.v.toFixed(1)}%`);
          }
          const dotB = svg.querySelector(".hover-dot-b");
          if (pB && dotB) {
            const yB = meta.PT + meta.PH - ((Math.max(meta.yMin, Math.min(meta.yMax, pB.v)) - meta.yMin) / Math.max(1, meta.yMax - meta.yMin)) * meta.PH;
            dotB.setAttribute("cx", (meta.PL + ((pB.t - meta.t0) / (meta.t1 - meta.t0)) * meta.PW).toFixed(1));
            dotB.setAttribute("cy", yB.toFixed(1));
            dotB.style.display = "";
            parts.push(`12V ${Math.round(pB.v)}%`);
          }
          tip.textContent = parts.join(" • ");
          tip.style.display = "block";
        } else if (meta.type === "gps") {
          let best = null;
          let bestD2 = Infinity;
          for (const p of meta.pts) {
            const d2 = (p.x - sx) * (p.x - sx) + (p.y - sy) * (p.y - sy);
            if (d2 < bestD2) {
              bestD2 = d2;
              best = p;
            }
          }
          if (!best) return;
          const dot = svg.querySelector(".hover-dot");
          if (dot) { dot.setAttribute("cx", best.x.toFixed(1)); dot.setAttribute("cy", best.y.toFixed(1)); dot.style.display = ""; }
          const spd = meta.isImp ? `${(best.spd * 0.621371192).toFixed(1)} mph` : `${best.spd.toFixed(1)} km/h`;
          tip.textContent = `${best.t ? this._fmtTimePrecise(best.t) + " • " : ""}${spd}`;
          tip.style.display = "block";
        }
      };

      svg.onmouseleave = () => {
        tip.style.display = "none";
        svg.querySelectorAll(".hover-x, .hover-dot, .hover-dot-a, .hover-dot-b").forEach((el) => {
          el.style.display = "none";
        });
      };
    });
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
