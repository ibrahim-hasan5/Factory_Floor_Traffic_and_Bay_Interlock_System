/* ==========================================================================
   Factory Floor Traffic — console behaviour.
   Every simulation button talks to the real HTTP API. Nothing is faked in
   the browser: no local signal state, no invented ACKs, no queue counters.
   ========================================================================== */

(function () {
  "use strict";

  const body = document.body;
  const page = body.dataset.page || "console";
  const API = "/api";

  const $ = (selector, root) => (root || document).querySelector(selector);
  const $$ = (selector, root) => Array.from((root || document).querySelectorAll(selector));

  function junctionId() {
    const raw = Number(body.dataset.junctionId || 0);
    return Number.isFinite(raw) && raw > 0 ? raw : null;
  }

  /* ------------------------------------------------------------ feedback -- */

  function toast(title, message, variant) {
    const region = $("#toast-region");
    if (!region) return;
    while (region.children.length >= 4) region.firstElementChild.remove();
    const node = document.createElement("div");
    node.className = "toast toast-" + (variant || "info");
    node.setAttribute("role", "status");
    const copy = document.createElement("div");
    const strong = document.createElement("strong");
    strong.textContent = title;
    copy.appendChild(strong);
    if (message) {
      const span = document.createElement("span");
      span.textContent = message;
      copy.appendChild(span);
    }
    node.appendChild(copy);
    region.appendChild(node);
    window.setTimeout(() => {
      node.classList.add("is-leaving");
      window.setTimeout(() => node.remove(), 200);
    }, variant === "error" ? 6500 : 4200);
  }

  function announce(message) {
    const target = $("#sr-status");
    if (target) target.textContent = message;
  }

  function showGlobalError(message) {
    const banner = $("#global-error");
    const text = $("#global-error-text");
    if (!banner) return;
    if (text && message) text.textContent = message;
    banner.hidden = false;
  }

  function hideGlobalError() {
    const banner = $("#global-error");
    if (banner) banner.hidden = true;
  }

  document.addEventListener("click", (event) => {
    if (event.target.closest("[data-dismiss-error]")) hideGlobalError();
  });

  /* ---------------------------------------------------------------- clock -- */

  function tickClock() {
    const clock = $("#utc-clock");
    if (!clock) return;
    clock.textContent = new Date().toISOString().slice(11, 19) + " UTC";
  }

  function tickCountdowns() {
    const now = Date.now();
    $$("time[data-countdown]").forEach((node) => {
      const due = Date.parse(node.dataset.due || "");
      if (!Number.isFinite(due)) return;
      const seconds = Math.round((due - now) / 1000);
      if (seconds > 0) {
        node.textContent = "in " + seconds + "s";
      } else if (seconds > -5) {
        node.textContent = "due now";
      } else {
        node.textContent = "overdue " + Math.abs(seconds) + "s";
      }
    });
  }

  /* ------------------------------------------------------------------ API -- */

  class ApiError extends Error {
    constructor(message, status, payload) {
      super(message);
      this.name = "ApiError";
      this.status = status;
      this.payload = payload;
    }
  }

  function csrfToken() {
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function describeError(payload, fallback) {
    if (payload && payload.error) {
      const error = payload.error;
      if (typeof error === "string") return error;
      let message = error.message || fallback;
      const details = error.details;
      if (details && typeof details === "object") {
        const parts = [];
        Object.keys(details).forEach((key) => {
          const value = details[key];
          if (value == null || value === "" || (Array.isArray(value) && !value.length)) return;
          const text = Array.isArray(value) ? value.join(", ") : typeof value === "object" ? JSON.stringify(value) : String(value);
          parts.push(key + ": " + text);
        });
        if (parts.length) message += " (" + parts.join("; ") + ")";
      }
      return message;
    }
    return fallback;
  }

  function baseErrorMessage(payload, fallback) {
    if (payload && payload.error) {
      const error = payload.error;
      if (typeof error === "string") return error;
      return error.message || fallback;
    }
    return fallback;
  }

  async function api(method, path, payload) {
    const started = performance.now();
    let response;
    let raw;
    try {
      const headers = { Accept: "application/json" };
      if (payload !== undefined) headers["Content-Type"] = "application/json";
      const token = csrfToken();
      if (token) headers["X-CSRFToken"] = token;
      response = await fetch(API + path, {
        method,
        headers,
        credentials: "same-origin",
        body: payload === undefined ? undefined : JSON.stringify(payload),
      });
      raw = await response.text();
    } catch (networkError) {
      logRequest(method, path, "ERR", Math.round(performance.now() - started), false, networkError.message);
      showGlobalError("The backend did not respond. Is the Django server running?");
      throw new ApiError(networkError.message || "Network request failed.", 0, null);
    }

    let data = null;
    try {
      data = raw ? JSON.parse(raw) : null;
    } catch (parseError) {
      logRequest(method, path, response.status, Math.round(performance.now() - started), false, "Non-JSON response");
      throw new ApiError("The server returned a non-JSON response.", response.status, null);
    }

    const ok = response.ok && !(data && data.error);
    const elapsed = Math.round(performance.now() - started);
    const message = ok ? "" : describeError(data, response.statusText || "Request failed.");
    logRequest(method, path, response.status, elapsed, ok, message);
    if (!ok) {
      throw new ApiError(message, response.status, data);
    }
    hideGlobalError();
    return data;
  }

  /* -------------------------------------------------------------- API log -- */

  function appendLog(html, className, title) {
    const log = $("#api-log");
    if (!log) return;
    const empty = log.querySelector(".log-empty");
    if (empty) empty.remove();
    const item = document.createElement("li");
    if (className) item.className = className;
    if (title) item.title = title;
    item.innerHTML = html;
    log.appendChild(item);
    while (log.children.length > 80) log.firstElementChild.remove();
    log.scrollTop = log.scrollHeight;
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function logRequest(method, path, status, elapsed, ok, message) {
    const time = new Date().toISOString().slice(11, 19);
    const statusClass = ok ? "is-ok" : status === 0 || status >= 500 ? "is-error" : "is-warn";
    const label = method + " " + path.replace(/^\/api/, "");
    appendLog(
      '<span class="log-time">' + time + "</span>" +
        '<span class="log-method">' + escapeHtml(method) + "</span>" +
        '<span class="log-path">' + escapeHtml(label) + "</span>" +
        '<span class="log-status">' + escapeHtml(status) + " · " + elapsed + "ms</span>" +
        (message
          ? '<span class="log-summary">' + escapeHtml(message) + "</span>"
          : ""),
      statusClass,
      message || label
    );
  }

  function logNote(message, className) {
    appendLog(
      '<span class="log-summary">' + escapeHtml(message) + "</span>",
      className || ""
    );
  }

  /* ------------------------------------------------------------ simulator -- */

  let sequenceClock = 0;
  function nextSequence() {
    sequenceClock = Math.max(Date.now(), sequenceClock + 1);
    return sequenceClock;
  }

  function newEventId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return "console-" + window.crypto.randomUUID();
    }
    return "console-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  function newVehicleId(direction, vehicleType) {
    const prefix = String(vehicleType || "VEH").slice(0, 3);
    const suffix = Math.random().toString(36).slice(2, 7).toUpperCase();
    return prefix + "-" + String(direction || "N").slice(0, 1) + "-" + suffix;
  }

  function arrivalKey() {
    return "ft-console-arrivals-" + (junctionId() || "none");
  }

  function loadArrivals() {
    try {
      const parsed = JSON.parse(window.sessionStorage.getItem(arrivalKey()) || "{}");
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (error) {
      return {};
    }
  }

  function saveArrivals(value) {
    try {
      window.sessionStorage.setItem(arrivalKey(), JSON.stringify(value));
    } catch (error) {
      /* sessionStorage unavailable; the input field still works. */
    }
  }

  function rememberArrival(vehicleId, vehicleType, direction) {
    const all = loadArrivals();
    const rows = Array.isArray(all[direction]) ? all[direction] : [];
    rows.push({ id: vehicleId, type: vehicleType });
    all[direction] = rows.slice(-40);
    saveArrivals(all);
  }

  function forgetArrival(vehicleId, direction) {
    const all = loadArrivals();
    const rows = Array.isArray(all[direction]) ? all[direction] : [];
    all[direction] = rows.filter((row) => row.id !== vehicleId);
    saveArrivals(all);
  }

  function lastArrival(direction) {
    const rows = loadArrivals()[direction];
    return Array.isArray(rows) && rows.length ? rows[rows.length - 1] : null;
  }

  async function sendArrival(options) {
    const id = junctionId();
    if (!id) throw new ApiError("No junction selected.", 0, null);
    const direction = options.direction;
    const vehicleType = options.vehicleType;
    const vehicleId = options.vehicleId || newVehicleId(direction, vehicleType);
    const payload = {
      event_id: newEventId(),
      vehicle_id: vehicleId,
      vehicle_type: vehicleType,
      sequence_no: nextSequence(),
      timestamp: new Date().toISOString(),
      junction_id: id,
      direction: direction,
      event_type: "VEHICLE_ARRIVED",
    };
    const response = await api("POST", "/telemetry/events", payload);
    const meta = response.meta || {};
    const body = response.data || {};
    return {
      vehicleId: vehicleId,
      applied: Boolean(meta.applied),
      status: body.status || "UNKNOWN",
      response: response,
    };
  }

  async function sendClear(options) {
    const id = junctionId();
    if (!id) throw new ApiError("No junction selected.", 0, null);
    const direction = options.direction;
    let vehicleId = options.vehicleId;
    let vehicleType = options.vehicleType;
    if (!vehicleId) {
      const remembered = lastArrival(direction);
      if (!remembered) {
        throw new ApiError(
          "No vehicle ID to clear. Simulate an arrival first or type the ID of the queued vehicle.",
          0,
          null
        );
      }
      vehicleId = remembered.id;
      vehicleType = remembered.type || vehicleType;
    }
    const payload = {
      event_id: newEventId(),
      vehicle_id: vehicleId,
      vehicle_type: vehicleType,
      sequence_no: nextSequence(),
      timestamp: new Date().toISOString(),
      junction_id: id,
      direction: direction,
      event_type: "VEHICLE_CLEARED",
    };
    const response = await api("POST", "/telemetry/events", payload);
    const meta = response.meta || {};
    const body = response.data || {};
    if (meta.applied) forgetArrival(vehicleId, direction);
    return { vehicleId: vehicleId, applied: Boolean(meta.applied), status: body.status || "UNKNOWN", response: response };
  }

  async function sendCommand(commandType, direction) {
    const id = junctionId();
    if (!id) throw new ApiError("No junction selected.", 0, null);
    const payload = {
      command_type: commandType,
      operator_name: operatorName(),
    };
    if (direction) payload.direction = direction;
    return api("POST", "/junctions/" + id + "/commands", payload);
  }

  async function outstandingCommand() {
    const id = junctionId();
    if (!id) return null;
    const response = await api(
      "GET",
      "/controller/commands?junction_id=" + id + "&status=OUTSTANDING&limit=1"
    );
    return response.data && response.data.length ? response.data[0] : null;
  }

  async function sendControllerOutcome(outcome, options) {
    const settings = options || {};
    let command = await outstandingCommand();
    if (!command && settings.waitMs > 0) {
      const deadline = Date.now() + settings.waitMs;
      while (!command && Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 350));
        command = await outstandingCommand();
      }
    }
    if (!command) {
      return { skipped: true, reason: "No outstanding controller command. The worker has not dispatched a phase yet." };
    }
    const payload = {
      command_uid: command.command_uid,
      outcome: outcome,
      controller_id: "PLC-SIM-1",
    };
    if (outcome === "NACK") payload.reason = "Operator-simulated NACK from console.";
    if (outcome === "OFFLINE") payload.reason = "Operator-simulated controller outage from console.";
    if (outcome === "DELAYED") payload.delay_seconds = 3;
    const response = await api("POST", "/controller/ack", payload);
    return { command: command, response: response };
  }

  function operatorName() {
    const input = $("#sim-operator");
    const value = input ? input.value.trim() : "";
    return value || "console-operator";
  }

  function selectedDirection() {
    const select = $("#sim-direction");
    return select ? select.value : "NORTH";
  }

  function selectedVehicleType() {
    const select = $("#sim-vehicle-type");
    return select ? select.value : "TRUCK";
  }

  function typedVehicleId() {
    const input = $("#sim-vehicle-id");
    return input ? input.value.trim() : "";
  }

  function refreshDashboard() {
    const panel = $("#dashboard-panel");
    if (!panel || !window.htmx) return;
    const id = junctionId();
    if (!id) return;
    window.htmx.ajax("GET", "/console/partials/dashboard/?junction=" + id, {
      target: "#dashboard-panel",
      swap: "innerHTML",
    });
  }

  /* ------------------------------------------------------------- actions -- */

  function setBusy(button, busy) {
    if (!button) return;
    if (busy) {
      button.setAttribute("aria-busy", "true");
      button.dataset.wasDisabled = button.disabled ? "1" : "0";
      button.disabled = true;
    } else {
      button.removeAttribute("aria-busy");
      button.disabled = button.dataset.wasDisabled === "1";
    }
  }

  async function actionArrive(button) {
    const direction = selectedDirection();
    const vehicleType = selectedVehicleType();
    const typed = typedVehicleId();
    setBusy(button, true);
    try {
      const result = await sendArrival({ direction, vehicleType, vehicleId: typed });
      if (result.applied) {
        rememberArrival(result.vehicleId, vehicleType, direction);
        toast("Arrival accepted", vehicleType.replace(/_/g, " ").toLowerCase() + " " + result.vehicleId + " queued on " + direction + ".", "ok");
        announce("Arrival accepted for " + direction);
      } else {
        toast("Telemetry stored, queue unchanged", "Status: " + result.status + " (" + result.vehicleId + ").", "warn");
      }
      refreshDashboard();
    } catch (error) {
      toast("Arrival rejected", error.message, "error");
    } finally {
      setBusy(button, false);
    }
  }

  async function actionClear(button) {
    const direction = selectedDirection();
    setBusy(button, true);
    try {
      const result = await sendClear({
        direction,
        vehicleId: typedVehicleId(),
        vehicleType: selectedVehicleType(),
      });
      if (result.applied) {
        toast("Clearance accepted", "Vehicle " + result.vehicleId + " removed from " + direction + ".", "ok");
      } else {
        toast("Clear event stored, queue unchanged", "Status: " + result.status + " (" + result.vehicleId + ").", "warn");
      }
      refreshDashboard();
    } catch (error) {
      toast("Clearance rejected", error.message, "error");
    } finally {
      setBusy(button, false);
    }
  }

  async function actionEmergency(button) {
    const direction = selectedDirection();
    const typed = typedVehicleId();
    setBusy(button, true);
    try {
      const result = await sendArrival({
        direction,
        vehicleType: "EMERGENCY",
        vehicleId: typed || undefined,
      });
      if (result.applied) {
        rememberArrival(result.vehicleId, "EMERGENCY", direction);
        toast("EMERGENCY vehicle queued", "Emergency preemption requested on " + direction + ". Clearance sequence still applies.", "warn");
      } else {
        toast("Emergency telemetry stored", "Status: " + result.status + ".", "warn");
      }
      refreshDashboard();
    } catch (error) {
      toast("Emergency arrival rejected", error.message, "error");
    } finally {
      setBusy(button, false);
    }
  }

  async function actionManualGreen(button) {
    const direction = selectedDirection();
    setBusy(button, true);
    try {
      const response = await sendCommand("MANUAL_GREEN_REQUEST", direction);
      const data = response.data || {};
      const meta = response.meta || {};
      const status = data.status || "PENDING";
      if (response.error) {
        toast("Manual request rejected", response.error.message || "Command rejected.", "error");
      } else if (status === "QUEUED") {
        toast("Manual request queued", meta.message || "A transition is active; this request will be reconsidered by the worker.", "warn");
      } else if (status === "REJECTED" || status === "FAILED") {
        toast("Manual request rejected", data.rejection_reason || meta.message || "Rejected.", "error");
      } else {
        toast("Manual GREEN requested", direction + " · " + status + ". Safety clearance is still enforced.", "ok");
      }
      refreshDashboard();
    } catch (error) {
      toast("Manual request rejected", error.message, "error");
    } finally {
      setBusy(button, false);
    }
  }

  async function actionReturnAuto(button) {
    setBusy(button, true);
    try {
      const response = await sendCommand("RETURN_TO_AUTOMATIC");
      const data = response.data || {};
      const meta = response.meta || {};
      toast("Automatic mode requested", data.status ? data.status + " · " + (meta.message || "worker will arbitrate") : meta.message || "Request accepted.", "ok");
      refreshDashboard();
    } catch (error) {
      toast("Return to automatic rejected", error.message, "error");
    } finally {
      setBusy(button, false);
    }
  }

  async function actionController(button, outcome) {
    setBusy(button, true);
    try {
      const result = await sendControllerOutcome(outcome);
      if (result.skipped) {
        toast("No pending command", result.reason, "warn");
      } else {
        const label = {
          ACK: "ACK sent",
          NACK: "NACK sent",
          OFFLINE: "Controller marked OFFLINE",
          DELAYED: "Delayed ACK scheduled",
        }[outcome] || outcome;
        toast(label, "Command " + String(result.command.command_uid).slice(0, 8).toUpperCase() + " · real API response applied.", outcome === "ACK" ? "ok" : "warn");
      }
      refreshDashboard();
    } catch (error) {
      toast("Controller response rejected", error.message, "error");
    } finally {
      setBusy(button, false);
    }
  }

  async function actionControllerOnline(button) {
    const id = junctionId();
    if (!id) {
      toast("No junction", "Select a junction first.", "error");
      return;
    }
    setBusy(button, true);
    try {
      const response = await api("POST", "/controller/heartbeat", {
        junction_id: id,
        controller_id: "PLC-SIM-1",
        status: "ONLINE",
        reason: "Operator-simulated controller heartbeat from console.",
      });
      const data = response.data || {};
      toast("Controller heartbeat accepted", "Controller is " + (data.controller_status || "ONLINE") + " · mode remains " + (data.mode || "unchanged") + " until RETURN TO AUTOMATIC.", "ok");
      refreshDashboard();
    } catch (error) {
      toast("Heartbeat rejected", error.message, "error");
    } finally {
      setBusy(button, false);
    }
  }

  async function actionStress(button) {
    const id = junctionId();
    if (!id) {
      toast("No junction", "Select a junction before running the stress test.", "error");
      return;
    }
    setBusy(button, true);
    logNote("Concurrent stress run started: truck, emergency, manual override, forklift, controller response.", "is-warn");
    const started = performance.now();

    const jobs = [
      () => sendArrival({ direction: "NORTH", vehicleType: "TRUCK" }),
      () => sendArrival({ direction: "EAST", vehicleType: "EMERGENCY" }),
      () => sendCommand("MANUAL_GREEN_REQUEST", "SOUTH"),
      () => sendArrival({ direction: "WEST", vehicleType: "FORKLIFT" }),
    ];

    const settled = await Promise.allSettled(jobs.map((job) => job()));
    let controllerResult = null;
    try {
      controllerResult = await sendControllerOutcome("ACK", { waitMs: 1600 });
    } catch (error) {
      controllerResult = { error: error };
    }

    const elapsed = Math.round(performance.now() - started);
    const succeeded = settled.filter((row) => row.status === "fulfilled").length;
    settled.forEach((row, index) => {
      if (row.status === "fulfilled" && row.value) {
        if (row.value.vehicleId) {
          const direction = ["NORTH", "EAST", "WEST"][index] || "NORTH";
          rememberArrival(row.value.vehicleId, row.value.response?.data?.vehicle_type || "TRUCK", direction);
        }
      }
    });

    let controllerLabel = "controller response skipped (no outstanding command)";
    if (controllerResult && !controllerResult.skipped && !controllerResult.error) {
      controllerLabel = "controller ACK applied";
    } else if (controllerResult && controllerResult.error) {
      controllerLabel = "controller response failed: " + controllerResult.error.message;
    }

    logNote("Stress run finished in " + elapsed + "ms · " + succeeded + "/4 writes accepted · " + controllerLabel + ".", succeeded === 4 ? "is-ok" : "is-warn");
    toast(
      "Concurrent stress run complete",
      succeeded + "/4 concurrent writes accepted in " + elapsed + "ms. " + controllerLabel + ".",
      succeeded === 4 ? "ok" : "warn"
    );
    setBusy(button, false);
    refreshDashboard();
  }

  /* --------------------------------------------------------- dashboard sync -- */

  const MODE_CLASS = {
    AUTOMATIC: "mode-auto",
    MANUAL: "mode-manual",
    EMERGENCY: "mode-emergency",
    DEGRADED: "mode-degraded",
    FAIL_SAFE: "mode-failsafe",
  };

  function syncToolbar() {
    const items = $$("#dashboard-panel .status-item");
    if (!items.length) return;
    const value = (index) => {
      const node = items[index] ? items[index].querySelector(".status-value") : null;
      return node ? node.textContent.trim() : "";
    };
    const mode = value(0);
    const controller = value(1).split(" · ")[0];
    const worker = value(4).split(" · ")[0];
    const version = value(5).replace(/^v/i, "");

    const chip = $("#mode-chip");
    const modeLabel = $("#mode-label");
    if (modeLabel && mode) modeLabel.textContent = mode.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
    if (chip && mode) {
      Object.keys(MODE_CLASS).forEach((key) => chip.classList.remove(MODE_CLASS[key]));
      chip.classList.add(MODE_CLASS[mode] || "mode-unknown");
    }
    const controllerMini = $("#controller-mini");
    if (controllerMini && controller) controllerMini.textContent = controller;
    const workerMini = $("#worker-mini");
    if (workerMini && worker) workerMini.textContent = worker;
    const versionMini = $("#version-mini");
    if (versionMini && version) versionMini.textContent = version;
    const lastSync = $("#last-sync");
    if (lastSync) lastSync.textContent = "Updated " + new Date().toISOString().slice(11, 19) + " UTC";
  }

  /* --------------------------------------------------------------- HTMX -- */

  function wireHtmx() {
    if (!window.htmx) return;
    body.addEventListener("htmx:afterSwap", (event) => {
      const detail = event.detail || {};
      const target = detail.target || detail.elt || event.target;
      if (target && target.id === "dashboard-panel") {
        syncToolbar();
        tickCountdowns();
      }
    });
    body.addEventListener("htmx:responseError", (event) => {
      const xhr = event.detail && event.detail.xhr;
      const status = xhr ? xhr.status : "ERR";
      showGlobalError("Dashboard refresh failed (HTTP " + status + "). Retrying automatically.");
    });
    body.addEventListener("htmx:sendError", () => {
      showGlobalError("The backend is unreachable. Polling will keep retrying automatically.");
    });
    body.addEventListener("htmx:afterRequest", (event) => {
      if (event.detail && event.detail.successful) hideGlobalError();
    });
  }

  /* ----------------------------------------------------------- junctions -- */

  function collectErrors(payload) {
    const details = payload && payload.error ? payload.error.details : null;
    if (!details || typeof details !== "object") return [];
    const rows = [];
    Object.keys(details).forEach((key) => {
      const value = details[key];
      if (value == null || value === "" || (Array.isArray(value) && !value.length)) return;
      if (Array.isArray(value)) value.forEach((entry) => rows.push(key + ": " + entry));
      else if (typeof value === "object") rows.push(key + ": " + JSON.stringify(value));
      else rows.push(key + ": " + value);
    });
    return rows;
  }

  function wireJunctionForm() {
    const form = $("#create-junction-form");
    if (!form) return;
    const errorBox = $("#create-errors");
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.innerHTML = "";
      }
      const submit = form.querySelector('[type="submit"]');
      setBusy(submit, true);

      const values = new FormData(form);
      const payload = {
        code: String(values.get("code") || "").trim(),
        name: String(values.get("name") || "").trim(),
        location: String(values.get("location") || "").trim(),
        actor: String(values.get("actor") || "operator").trim() || "operator",
      };
      const timings = {};
      ["yellow_seconds", "all_red_seconds", "min_green_seconds", "max_green_seconds", "manual_override_seconds", "command_timeout_seconds"].forEach((field) => {
        const raw = values.get(field);
        if (raw !== null && String(raw).trim() !== "") timings[field] = Number(raw);
      });
      if (Object.keys(timings).length) payload.timings = timings;
      payload.enabled_directions = values.getAll("direction").map(String);

      try {
        const response = await api("POST", "/junctions", payload);
        const junction = response.data && response.data.junction ? response.data.junction : null;
        const target = junction ? "/?junction=" + junction.id : "/";
        toast("Junction created", (junction ? junction.code + " · " + junction.name : payload.code) + " is now available.", "ok");
        window.setTimeout(() => {
          window.location.href = target;
        }, 700);
      } catch (error) {
        const rows = collectErrors(error.payload);
        const headline = baseErrorMessage(error.payload, error.message);
        if (errorBox) {
          errorBox.hidden = false;
          const list = rows.length ? '<ul><li>' + rows.map(escapeHtml).join("</li><li>") + "</li></ul>" : "";
          errorBox.innerHTML = "<strong>Junction could not be created.</strong><p>" + escapeHtml(headline) + "</p>" + list;
        }
        toast("Junction not created", headline, "error");
        setBusy(submit, false);
      }
    });
  }

  /* --------------------------------------------------------------- wiring -- */

  function wireNavigation() {
    const selector = $("#junction-selector");
    if (!selector) return;
    selector.addEventListener("change", () => {
      const value = selector.value;
      if (!value) return;
      const base = page === "audit" ? "/audit/" : page === "junctions" ? "/junctions/" : "/";
      window.location.href = base + "?junction=" + encodeURIComponent(value);
    });
  }

  function wireActions() {
    document.addEventListener("click", async (event) => {
      const button = event.target.closest("[data-action]");
      if (!button) return;
      const action = button.dataset.action;
      if (action === "clear-log") {
        const log = $("#api-log");
        if (log) log.innerHTML = '<li class="log-empty">Request log cleared. New API calls will appear here.</li>';
        return;
      }
      switch (action) {
        case "arrive": return actionArrive(button);
        case "clear": return actionClear(button);
        case "emergency": return actionEmergency(button);
        case "manual-green": return actionManualGreen(button);
        case "return-auto": return actionReturnAuto(button);
        case "controller-ack": return actionController(button, "ACK");
        case "controller-nack": return actionController(button, "NACK");
        case "controller-offline": return actionController(button, "OFFLINE");
        case "controller-delayed": return actionController(button, "DELAYED");
        case "controller-online": return actionControllerOnline(button);
        case "stress": return actionStress(button);
        default: return undefined;
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    tickClock();
    window.setInterval(tickClock, 1000);
    tickCountdowns();
    window.setInterval(tickCountdowns, 500);
    wireNavigation();
    wireActions();
    wireHtmx();
    wireJunctionForm();
    syncToolbar();
  });
})();
