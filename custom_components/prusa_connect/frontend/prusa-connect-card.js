/*
 * Prusa Connect card for Home Assistant
 *
 * A complete printer control panel for the prusa_connect integration:
 * status, camera / print preview, job control, printer dialogs, temperatures,
 * speed / flow, movement, filament, print queue, files on the printer,
 * history and cancel-object.
 *
 *   type: custom:prusa-connect-card
 *   device_id: <device id of the printer>     # required (pick it in the editor)
 *   name: Workshop MK4                        # optional title
 *   camera: camera.workshop_mk4_buddy3d_cam   # optional, default: first printer camera
 *   camera_refresh: 10                        # seconds between snapshots
 *   show_camera: true
 *   camera_position: top                      # top (above the status) | tab (in the Camera tab)
 *   tabs: [control, queue, files, history, objects]
 *   default_tab: control
 */

const CARD_VERSION = "4.4.0";
const DOMAIN = "prusa_connect";

const TABS = {
  control: { label: "Control", icon: "mdi:tune-variant" },
  queue: { label: "Queue", icon: "mdi:tray-full" },
  files: { label: "Files", icon: "mdi:folder-outline" },
  history: { label: "History", icon: "mdi:history" },
  objects: { label: "Objects", icon: "mdi:shape-outline" },
  camera: { label: "Camera", icon: "mdi:cctv" },
};

// Translation keys of the camera-device entities (camera settings).
const CAMERA_KEYS = new Set([
  "camera_mode", "video_quality", "stream_mode", "camera_rotation", "camera_light", "timelapse",
  "snapshot_interval", "timelapse_interval", "speaker_volume", "take_snapshot", "camera_reboot",
  "camera_wifi_signal", "camera_sd_free", "camera_mcu_temperature", "camera_temperature",
  "camera_humidity", "camera_connection", "pan_left", "pan_right", "tilt_up", "tilt_down", "pan_tilt_step",
]);
// Pan & tilt buttons: [translation key, icon, label, overlay position].
const PAN_TILT = [
  ["tilt_up", "mdi:chevron-up", "Up", "up"],
  ["pan_left", "mdi:chevron-left", "Left", "left"],
  ["pan_right", "mdi:chevron-right", "Right", "right"],
  ["tilt_down", "mdi:chevron-down", "Down", "down"],
];
const SNAPSHOT_INTERVALS = [10, 15, 20, 25, 30, 45, 60, 90];
const LIVE_TIMEOUT = 25000;

const STATUS = {
  printing: ["Printing", "var(--info-color, #039be5)", "mdi:printer-3d-nozzle"],
  paused: ["Paused", "var(--warning-color, #ff9800)", "mdi:pause-circle"],
  finished: ["Finished", "var(--success-color, #43a047)", "mdi:check-circle"],
  stopped: ["Stopped", "var(--warning-color, #ff9800)", "mdi:stop-circle"],
  ready: ["Ready", "var(--success-color, #43a047)", "mdi:check-circle-outline"],
  idle: ["Idle", "var(--secondary-text-color, #727272)", "mdi:sleep"],
  busy: ["Busy", "var(--info-color, #039be5)", "mdi:progress-clock"],
  manipulating: ["Busy", "var(--info-color, #039be5)", "mdi:progress-wrench"],
  attention: ["Attention", "var(--error-color, #db4437)", "mdi:alert"],
  error: ["Error", "var(--error-color, #db4437)", "mdi:alert-octagon"],
  offline: ["Offline", "var(--disabled-text-color, #9e9e9e)", "mdi:lan-disconnect"],
  unknown: ["Unknown", "var(--disabled-text-color, #9e9e9e)", "mdi:help-circle-outline"],
  unavailable: ["Unavailable", "var(--disabled-text-color, #9e9e9e)", "mdi:help-circle-outline"],
};

// nozzle / bed presets (°C)
const PRESETS = [
  ["PLA", 215, 60],
  ["PETG", 230, 85],
  ["ASA", 260, 100],
  ["ABS", 255, 100],
  ["PC", 275, 100],
  ["FLEX", 240, 50],
];

const XY_STEPS = [0.1, 1, 10, 50];
const E_STEPS = [1, 5, 10, 50];

const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]
  );

const isNum = (v) => v !== null && v !== undefined && v !== "" && !isNaN(Number(v));

function fmtDuration(seconds) {
  if (!isNum(seconds)) return "–";
  let s = Math.max(0, Math.round(Number(seconds)));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  return `${m}m`;
}

function toSeconds(stateObj) {
  if (!stateObj || !isNum(stateObj.state)) return null;
  const factor = { s: 1, min: 60, h: 3600, d: 86400 }[stateObj.attributes.unit_of_measurement] ?? 1;
  return Number(stateObj.state) * factor;
}

function fmtTemp(value) {
  return isNum(value) ? `${Math.round(Number(value))}°` : "–";
}

class PrusaConnectCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._tab = null;
    this._xyStep = 10;
    this._eStep = 10;
    this._files = null;
    this._filesLoading = false;
    this._filesError = null;
    this._camera = null;
    this._sig = "";
    this._mediaSig = "";
    this._previewSig = "";
    this._pendingRender = false;
    this._timer = null;
  }

  static getConfigElement() {
    return document.createElement("prusa-connect-card-editor");
  }

  static getStubConfig(hass) {
    const entity = Object.values(hass.entities || {}).find(
      (e) => e.platform === DOMAIN && e.device_id
    );
    return { device_id: entity ? entity.device_id : "" };
  }

  setConfig(config) {
    if (!config || (!config.device_id && !config.entity_prefix)) {
      throw new Error("Select a Prusa printer (device_id)");
    }
    this._config = {
      show_camera: true,
      camera_refresh: 10,
      camera_position: "top",
      tabs: Object.keys(TABS),
      ...config,
    };
    this._tab = this._config.default_tab || null;
    this._entityKey = null;
    this._sig = "";
    this._mediaSig = "";
    this._previewSig = "";
    if (this.isConnected) this._startTimer();
    if (this._hass) this._update();
  }

  set hass(hass) {
    this._hass = hass;
    this._update();
  }

  get hass() {
    return this._hass;
  }

  getCardSize() {
    return 10;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  connectedCallback() {
    this._startTimer();
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    this._timer = null;
    this._stopLive();
  }

  // -- entity resolution ------------------------------------------------------

  get _deviceId() {
    if (this._config.device_id) return this._config.device_id;
    const prefix = String(this._config.entity_prefix || "").replace(/\.$/, "");
    const match = Object.values(this._hass.entities || {}).find(
      (e) => e.platform === DOMAIN && e.entity_id.includes(prefix)
    );
    return match ? match.device_id : null;
  }

  _resolve() {
    const entities = this._hass.entities || {};
    const deviceId = this._deviceId;
    const devices = this._hass.devices || {};
    const key = `${deviceId}|${Object.keys(entities).length}|${Object.keys(devices).length}`;
    if (key === this._entityKey) return;
    this._entityKey = key;
    this._ents = {};
    this._cams = [];
    this._camEnts = [];
    for (const e of Object.values(entities)) {
      if (e.platform !== DOMAIN) continue;
      // Camera settings live on the camera's own device; matched by camera_id later.
      if (e.device_id !== deviceId) {
        if (CAMERA_KEYS.has(e.translation_key)) this._camEnts.push(e.entity_id);
        continue;
      }
      const tk = e.translation_key;
      if (tk === "printer_camera") this._cams.push(e.entity_id);
      else if (e.entity_id.startsWith("update.")) this._ents.firmware_update = e.entity_id;
      else if (tk) this._ents[tk] = e.entity_id;
    }
    this._cams.sort();
  }

  /** Setting entities (by translation key) of the camera shown by ``cameraEntity``. */
  _cameraSettings(cameraEntity) {
    const st = cameraEntity && this._hass.states[cameraEntity];
    const cameraId = st && st.attributes.camera_id;
    const out = {};
    if (cameraId === undefined || cameraId === null) return out;
    for (const id of this._camEnts || []) {
      const s = this._hass.states[id];
      const reg = this._hass.entities[id];
      if (!s || !reg || String(s.attributes.camera_id) !== String(cameraId)) continue;
      if (reg.translation_key) out[reg.translation_key] = id;
    }
    return out;
  }

  _st(key) {
    const id = this._ents && this._ents[key];
    return id ? this._hass.states[id] : undefined;
  }

  _has(key) {
    return Boolean(this._ents && this._ents[key] && this._hass.states[this._ents[key]]);
  }

  _ok(key) {
    const s = this._st(key);
    return Boolean(s && s.state !== "unavailable");
  }

  _val(key) {
    const s = this._st(key);
    return s && !["unknown", "unavailable"].includes(s.state) ? s.state : null;
  }

  _attr(key, attr) {
    const s = this._st(key);
    return s ? s.attributes[attr] : undefined;
  }

  // -- rendering -------------------------------------------------------------

  _update() {
    if (!this._config || !this._hass) return;
    if (!this.shadowRoot.querySelector("ha-card")) this._skeleton();
    this._resolve();
    this._renderMedia();
    this._renderPreview();
    this._renderCameraControls();
    const sig = this._signature();
    if (sig !== this._sig) {
      if (this._editing()) {
        this._pendingRender = true;
      } else {
        this._sig = sig;
        this._renderBody();
      }
    }
    this._placeMedia();
  }

  /** True when the camera picture lives in the Camera tab instead of above the status. */
  _camInTab() {
    if (!this._config.show_camera || this._config.camera_position !== "tab") return false;
    const tabs = Array.isArray(this._config.tabs) ? this._config.tabs : Object.keys(TABS);
    const old = ["control", "queue", "files", "history", "objects"];
    if (!tabs.includes("camera") && !old.every((t) => tabs.includes(t))) return false;
    return (this._cams || []).some((id) => Object.keys(this._cameraSettings(id)).length > 0);
  }

  /** Put the camera picture where it belongs: the Camera tab, or the top of the card. */
  _placeMedia() {
    const media = this._mediaEl;
    if (!media) return;
    let target = this.shadowRoot.querySelector("ha-card");
    let before = this.shadowRoot.getElementById("preview");
    if (this._camInTab()) {
      target = this.shadowRoot.querySelector("#body .cam-slot");
      before = null;
      if (!target) {
        // Not on the Camera tab: no hidden live stream, no snapshot polling.
        if (this._live) this._stopLive();
        if (media.isConnected) media.remove();
        this._mediaStale = true;
        return;
      }
    }
    if (media.parentNode === target) return;
    target.insertBefore(media, before);
    const video = media.querySelector("video");
    const img = media.querySelector("img");
    if (video) video.play().catch(() => {});
    else if (img && (this._mediaStale || !img.getAttribute("src"))) this._refreshImage(true);
    this._mediaStale = false;
  }

  _editing() {
    const active = this.shadowRoot.activeElement;
    return Boolean(active && ["INPUT", "SELECT", "TEXTAREA"].includes(active.tagName));
  }

  _signature() {
    const parts = [this._tab, this._xyStep, this._eStep, this._filesLoading, this._filesError];
    parts.push(this._files ? JSON.stringify(this._files) : "");
    for (const id of [...Object.values(this._ents || {}), ...(this._camEnts || []), ...(this._cams || [])]) {
      const s = this._hass.states[id];
      parts.push(s ? `${s.state}|${JSON.stringify(s.attributes)}` : "-");
    }
    parts.push(this._settingsCamera());
    return parts.join("¦");
  }

  _skeleton() {
    this.shadowRoot.innerHTML = `
      <style>${STYLE}</style>
      <ha-card>
        <div id="media"></div>
        <div id="preview"></div>
        <div id="camctl"></div>
        <div id="body"></div>
      </ha-card>`;
    const root = this.shadowRoot;
    this._mediaEl = root.getElementById("media");
    root.addEventListener("click", (ev) => this._onClick(ev));
    root.addEventListener("change", (ev) => this._onChange(ev));
    root.addEventListener(
      "focusout",
      () =>
        setTimeout(() => {
          if (this._pendingRender && !this._editing()) {
            this._pendingRender = false;
            this._sig = "";
            this._update();
          }
        }, 50),
      true
    );
  }

  _sources() {
    const sources = [...this._cams];
    if (this._config.camera && !sources.includes(this._config.camera)) sources.unshift(this._config.camera);
    if (this._ents.job_preview && !this._camInTab()) sources.push(this._ents.job_preview);
    return sources.filter((id) => this._hass.states[id]);
  }

  _currentSource() {
    const sources = this._sources();
    if (this._camera && sources.includes(this._camera)) return this._camera;
    const preferred = this._config.camera || this._cams[0];
    // While printing without a camera, show the G-code preview.
    if (preferred && this._hass.states[preferred]) return preferred;
    return sources[0] || null;
  }

  _renderMedia() {
    const media = this._mediaEl;
    if (!media) return;
    if (!this._config.show_camera) {
      media.innerHTML = "";
      this._mediaSig = "";
      return;
    }
    const sources = this._sources();
    const current = this._currentSource();
    const stateObj = current ? this._hass.states[current] : null;
    const available = stateObj && stateObj.state !== "unavailable" && stateObj.attributes.entity_picture;
    const liveMode = this._liveMode(current);
    const ptzEnts = current && current !== this._ents.job_preview ? this._cameraSettings(current) : {};
    const ptz = PAN_TILT.filter(([key]) => ptzEnts[key]);
    const ptzOk = ptz.some(([key]) => (this._hass.states[ptzEnts[key]] || {}).state !== "unavailable");
    const sig = `${sources.join(",")}|${current}|${available ? "1" : "0"}|${liveMode}|${this._live ? this._live.camera : ""}|${ptz.map(([k]) => ptzEnts[k]).join()}|${ptzOk}`;
    if (sig === this._mediaSig) {
      // Preview images only change with the job: follow entity_picture changes.
      if (available && current === this._ents.job_preview) {
        const img = media.querySelector("img");
        if (img && img.dataset.base !== stateObj.attributes.entity_picture) this._refreshImage(true);
      }
      return;
    }
    this._mediaSig = sig;
    if (!sources.length) {
      media.innerHTML = "";
      return;
    }
    const chips =
      sources.length > 1
        ? `<div class="sources">${sources
            .map((id) => {
              const s = this._hass.states[id];
              const isPreview = id === this._ents.job_preview;
              const device = this._deviceName();
              let label = s.attributes.friendly_name || "Camera";
              if (label.startsWith(device) && label.length > device.length) label = label.slice(device.length).trim();
              return `<button class="chip ${id === current ? "on" : ""}" data-action="source" data-id="${esc(id)}">
                  <ha-icon icon="${isPreview ? "mdi:image-outline" : "mdi:cctv"}"></ha-icon>${esc(isPreview ? "Preview" : label || "Camera")}</button>`;
            })
            .join("")}</div>`
        : "";
    if (this._live && this._live.camera !== current) this._stopLive();
    const liveOn = Boolean(this._live);
    const arrows = ptz
      .map(
        ([key, icon, label, pos]) => `<button class="ptz ptz-${pos}" data-action="cam-press" data-entity="${esc(ptzEnts[key])}"
            title="Move camera ${label.toLowerCase()}" ${ptzOk ? "" : "disabled"}><ha-icon icon="${icon}"></ha-icon></button>`
      )
      .join("");
    const rotation = Number((stateObj && stateObj.attributes.rotation) || 0) % 360;
    const liveButton = liveMode
      ? `<button class="chip live-btn ${liveOn ? "on" : ""}" data-action="live" title="${liveOn ? "Stop live view" : "Live view"}">
           <ha-icon icon="${liveOn ? "mdi:stop" : "mdi:play"}"></ha-icon>${liveOn ? "Stop" : "Live"}</button>`
      : "";
    media.innerHTML = liveOn
      ? `<div class="media live">
           <video autoplay muted playsinline style="${rotation ? `transform: rotate(${rotation}deg)` : ""}"></video>
           <span class="live-badge">${this._live.connected ? "LIVE" : "Connecting…"}</span>${chips}${liveButton}${arrows}
         </div>`
      : available
      ? `<div class="media" data-action="more-info" data-id="${esc(current)}">
           <img alt="" data-base="" />${chips}${liveButton}${arrows}
         </div>`
      : `<div class="media empty">
           <ha-icon icon="mdi:camera-off-outline"></ha-icon>
           <span>${current === this._ents.job_preview ? "No print preview" : "Camera unavailable"}</span>${chips}
         </div>`;
    if (liveOn) {
      const video = media.querySelector("video");
      if (this._live.stream) video.srcObject = this._live.stream;
    } else if (available) this._refreshImage(true);
  }

  // -- live view -------------------------------------------------------------------

  /** "prusa" (WebRTC via Prusa Connect), "ha" (Home Assistant stream) or "" */
  _liveMode(entityId) {
    const st = entityId && this._hass.states[entityId];
    if (!st || st.state === "unavailable" || entityId === this._ents.job_preview) return "";
    if (typeof window.RTCPeerConnection === "undefined") return "";
    if (st.attributes.live) return "prusa";
    return (st.attributes.supported_features || 0) & 2 ? "ha" : "";
  }

  async _startLive() {
    const camera = this._currentSource();
    const mode = this._liveMode(camera);
    if (!mode) return;
    this._stopLive();
    const live = { camera, mode, pc: null, unsub: null, stream: null, connected: false, queue: [] };
    this._live = live;
    this._mediaSig = "";
    this._renderMedia();
    live.timer = setTimeout(() => {
      if (this._live === live && !live.connected) this._liveFailed("The live view did not start.");
    }, LIVE_TIMEOUT);
    try {
      if (mode === "prusa") await this._startPrusaLive(live);
      else await this._startHaLive(live);
    } catch (err) {
      if (this._live === live) this._liveFailed((err && err.message) || String(err));
    }
  }

  _newPeer(live, configuration) {
    const pc = new RTCPeerConnection(configuration || {});
    live.pc = pc;
    pc.ontrack = (ev) => {
      if (this._live !== live) return;
      live.stream = ev.streams && ev.streams[0] ? ev.streams[0] : new MediaStream([ev.track]);
      live.connected = true;
      const video = this._mediaEl && this._mediaEl.querySelector("video");
      if (video) video.srcObject = live.stream;
      const badge = this._mediaEl && this._mediaEl.querySelector(".live-badge");
      if (badge) badge.textContent = "LIVE";
    };
    pc.oniceconnectionstatechange = () => {
      if (this._live === live && pc.iceConnectionState === "failed") this._liveFailed("The live connection failed.");
    };
    return pc;
  }

  async _startPrusaLive(live) {
    const cameraId = this._hass.states[live.camera].attributes.camera_id;
    const signal = (data) =>
      this._hass.callWS({ type: "prusa_connect/camera_live_signal", camera_id: String(cameraId), ...data });
    const addCandidate = (c) =>
      live.pc.addIceCandidate({ candidate: c.candidate, sdpMid: c.mid || "0", sdpMLineIndex: 0 }).catch(() => {});
    live.unsub = await this._hass.connection.subscribeMessage(
      async (ev) => {
        if (this._live !== live) return;
        try {
          if (ev.type === "config") {
            const pc = this._newPeer(live, ev.configuration);
            pc.onicecandidate = (e) => {
              if (e.candidate && e.candidate.candidate)
                signal({ kind: "candidate", candidate: e.candidate.candidate, mid: e.candidate.sdpMid || "0" }).catch(() => {});
            };
          } else if (ev.type === "offer" && live.pc) {
            await live.pc.setRemoteDescription({ type: "offer", sdp: ev.sdp });
            for (const c of live.queue.splice(0)) await addCandidate(c);
            const answer = await live.pc.createAnswer();
            await live.pc.setLocalDescription(answer);
            await signal({ kind: "answer", sdp: answer.sdp });
          } else if (ev.type === "candidate") {
            if (live.pc && live.pc.remoteDescription) await addCandidate(ev);
            else live.queue.push(ev);
          }
        } catch (err) {
          this._liveFailed((err && err.message) || String(err));
        }
      },
      { type: "prusa_connect/camera_live", camera_id: String(cameraId) }
    );
  }

  async _startHaLive(live) {
    const entity_id = live.camera;
    const config = await this._hass.callWS({ type: "camera/webrtc/get_client_config", entity_id });
    const pc = this._newPeer(live, config && config.configuration);
    pc.addTransceiver("video", { direction: "recvonly" });
    pc.addTransceiver("audio", { direction: "recvonly" });
    const sendCandidate = (candidate) =>
      this._hass
        .callWS({ type: "camera/webrtc/candidate", entity_id, session_id: live.session, candidate })
        .catch(() => {});
    pc.onicecandidate = (e) => {
      if (!e.candidate || !e.candidate.candidate) return;
      const c = e.candidate.toJSON ? e.candidate.toJSON() : e.candidate;
      if (live.session) sendCandidate(c);
      else live.queue.push(c);
    };
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    live.unsub = await this._hass.connection.subscribeMessage(
      async (ev) => {
        if (this._live !== live) return;
        try {
          if (ev.type === "session") {
            live.session = ev.session_id;
            for (const c of live.queue.splice(0)) sendCandidate(c);
          } else if (ev.type === "answer") {
            await pc.setRemoteDescription({ type: "answer", sdp: ev.answer });
          } else if (ev.type === "candidate") {
            await pc.addIceCandidate(ev.candidate).catch(() => {});
          } else if (ev.type === "error") {
            this._liveFailed(ev.message || ev.code);
          }
        } catch (err) {
          this._liveFailed((err && err.message) || String(err));
        }
      },
      { type: "camera/webrtc/offer", entity_id, offer: offer.sdp }
    );
  }

  _liveFailed(message) {
    this._stopLive();
    this._toast(`Live view: ${message}`);
  }

  _stopLive() {
    const live = this._live;
    if (!live) return;
    this._live = null;
    clearTimeout(live.timer);
    try {
      if (live.unsub) Promise.resolve(live.unsub()).catch(() => {});
    } catch (err) {
      /* already closed */
    }
    if (live.pc) live.pc.close();
    if (live.stream) live.stream.getTracks().forEach((t) => t.stop());
    this._mediaSig = "";
    if (this.shadowRoot && this._hass) this._renderMedia();
  }

  /** With the camera in its tab, the top shows the print preview while a job runs. */
  _renderPreview() {
    const box = this.shadowRoot.getElementById("preview");
    if (!box) return;
    const id = this._ents.job_preview;
    const st = id && this._hass.states[id];
    const picture = this._config.show_camera && this._camInTab() && st && st.state !== "unavailable" ? st.attributes.entity_picture : "";
    if (picture === this._previewSig) return;
    this._previewSig = picture;
    box.innerHTML = picture
      ? `<div class="media preview" data-action="more-info" data-id="${esc(id)}"><img alt="Print preview" src="${esc(picture)}" /></div>`
      : "";
  }

  _renderCameraControls() {
    const box = this.shadowRoot.getElementById("camctl");
    if (!box) return;
    const current = this._config.show_camera && !this._camInTab() ? this._currentSource() : null;
    const ents = current && current !== this._ents.job_preview ? this._cameraSettings(current) : {};
    const mode = ents.camera_mode && this._hass.states[ents.camera_mode];
    const light = ents.camera_light && this._hass.states[ents.camera_light];
    const usable = (s) => s && s.state !== "unavailable";
    const sig = [current, mode && mode.state, light && light.state, Object.keys(ents).join()].join("|");
    if (sig === this._camCtlSig) return;
    this._camCtlSig = sig;
    if (!mode && !light) {
      box.innerHTML = "";
      return;
    }
    const modes = { auto: ["mdi:brightness-auto", "Auto"], day: ["mdi:white-balance-sunny", "Day"], night: ["mdi:weather-night", "Night"] };
    const anyEntity = ents.camera_mode || ents.camera_light;
    box.innerHTML = `
      <div class="camctl">
        ${
          mode
            ? `<div class="row wrap">${Object.entries(modes)
                .map(
                  ([opt, [icon, label]]) => `<button class="chip ${mode.state === opt ? "on" : ""}" ${usable(mode) ? "" : "disabled"}
                    data-action="cam-mode" data-entity="${esc(ents.camera_mode)}" data-option="${opt}" title="Camera ${label.toLowerCase()} mode">
                    <ha-icon icon="${icon}"></ha-icon>${label}</button>`
                )
                .join("")}</div>`
            : ""
        }
        <div class="grow"></div>
        ${
          light
            ? `<button class="chip ${light.state === "on" ? "on" : ""}" ${usable(light) ? "" : "disabled"}
                 data-action="cam-toggle" data-entity="${esc(ents.camera_light)}" title="Camera light">
                 <ha-icon icon="mdi:lightbulb${light.state === "on" ? "" : "-outline"}"></ha-icon>Light</button>`
            : ""
        }
        <button class="icon" data-action="more-info" data-id="${esc(anyEntity)}" title="Camera settings">
          <ha-icon icon="mdi:cog-outline"></ha-icon></button>
      </div>`;
  }

  _refreshImage(force = false) {
    if (this._live) return;
    const img = this._mediaEl && this._mediaEl.querySelector("img");
    if (img && !img.isConnected) return;
    const current = this._currentSource();
    const stateObj = current && this._hass ? this._hass.states[current] : null;
    if (!img || !stateObj || !stateObj.attributes.entity_picture) return;
    const isPreview = current === this._ents.job_preview;
    if (!force && (isPreview || document.hidden)) return;
    const base = stateObj.attributes.entity_picture;
    const url = `${base}${base.includes("?") ? "&" : "?"}t=${Date.now()}`;
    const loader = new Image();
    loader.onload = () => {
      img.src = url;
      img.dataset.base = base;
    };
    loader.src = url;
  }

  _startTimer() {
    clearInterval(this._timer);
    const seconds = Math.max(2, Number((this._config && this._config.camera_refresh) || 10));
    this._timer = setInterval(() => this._refreshImage(false), seconds * 1000);
  }

  _status() {
    const raw = this._st("status");
    const key = raw ? raw.state : "unavailable";
    return [key, ...(STATUS[key] || STATUS.unknown)];
  }

  _deviceName() {
    if (this._config.name) return this._config.name;
    const dev = this._hass.devices && this._hass.devices[this._deviceId];
    return (dev && (dev.name_by_user || dev.name)) || "Prusa printer";
  }

  _availableTabs() {
    let wanted = Array.isArray(this._config.tabs) ? this._config.tabs : Object.keys(TABS);
    // Configs saved before the Camera tab existed list all old tabs: show it too.
    const old = ["control", "queue", "files", "history", "objects"];
    if (!wanted.includes("camera") && old.every((t) => wanted.includes(t))) wanted = [...wanted, "camera"];
    return wanted.filter((tab) => {
      if (!TABS[tab]) return false;
      if (tab === "queue") return this._has("queue");
      if (tab === "history") return this._has("last_job");
      if (tab === "objects") return (this._attr("project_name", "cancelable_objects") || []).length > 0;
      if (tab === "camera") return Object.keys(this._cameraSettings(this._settingsCamera())).length > 0;
      return true;
    });
  }

  _renderBody() {
    const body = this.shadowRoot.getElementById("body");
    if (!body) return;
    if (!this._deviceId || !this._has("status")) {
      body.innerHTML = `<div class="warning">Printer not found. Select a Prusa Connect printer in the card editor.</div>`;
      return;
    }
    const tabs = this._availableTabs();
    if (!this._tab || !tabs.includes(this._tab)) this._tab = tabs[0];
    body.innerHTML = `
      ${this._header()}
      ${this._attention()}
      ${this._firmware()}
      ${this._job()}
      ${this._temps()}
      ${
        tabs.length
          ? `<div class="tabs">${tabs
              .map(
                (t) => `<button class="tab ${t === this._tab ? "on" : ""}" data-action="tab" data-tab="${t}">
                  <ha-icon icon="${TABS[t].icon}"></ha-icon><span>${TABS[t].label}${
                    t === "queue" && isNum(this._val("queue")) && Number(this._val("queue")) > 0
                      ? ` (${this._val("queue")})`
                      : ""
                  }</span></button>`
              )
              .join("")}</div>
             <div class="tab-body">${this._tabContent()}</div>`
          : ""
      }`;
    if (this._tab === "files" && !this._files && !this._filesLoading && !this._filesError) this._loadFiles();
  }

  _header() {
    const [, label, color, icon] = this._status();
    const online = this._val("online") === "on";
    const material = this._val("material");
    const nozzle = this._val("nozzle_diameter");
    const sub = [this._modelName(), material, nozzle ? `${nozzle} mm` : null].filter(Boolean).join(" · ");
    return `
      <div class="header">
        <div class="title">
          <div class="name" data-action="more-info" data-id="${esc(this._ents.status)}">${esc(this._deviceName())}</div>
          <div class="sub">${esc(sub)}</div>
        </div>
        <div class="status" style="--c:${color}" data-action="more-info" data-id="${esc(this._ents.status)}">
          <ha-icon icon="${icon}"></ha-icon><span>${esc(label)}</span>
          ${this._has("online") ? `<i class="dot ${online ? "on" : ""}" title="${online ? "Online" : "Offline"}"></i>` : ""}
        </div>
      </div>`;
  }

  _modelName() {
    const dev = this._hass.devices && this._hass.devices[this._deviceId];
    return dev ? dev.model : "";
  }

  _attention() {
    const text = this._val("attention");
    if (!text) return "";
    const attrs = this._st("attention").attributes;
    const buttons = attrs.buttons || [];
    return `
      <div class="attention">
        <ha-icon icon="mdi:alert"></ha-icon>
        <div class="grow">
          <div class="att-title">${esc(attrs.title || text)}${attrs.code ? ` <small>#${esc(attrs.code)}</small>` : ""}</div>
          ${attrs.text && attrs.text !== attrs.title ? `<div class="att-text">${esc(attrs.text)}</div>` : ""}
          <div class="row wrap">
            ${buttons
              .map((b) => `<button class="btn" data-action="dialog" data-button="${esc(b)}">${esc(b)}</button>`)
              .join("")}
          </div>
        </div>
      </div>`;
  }

  /** The camera whose settings the Camera tab shows: the one on screen, else the first. */
  _settingsCamera() {
    const current = this._config.show_camera ? this._currentSource() : null;
    if (current && current !== this._ents.job_preview && this._hass.states[current]) return current;
    return (this._cams || []).find((id) => Object.keys(this._cameraSettings(id)).length) || this._cams?.[0] || "";
  }

  _cameraTab() {
    const camera = this._settingsCamera();
    const ents = this._cameraSettings(camera);
    const st = (key) => (ents[key] ? this._hass.states[ents[key]] : undefined);
    const ok = (key) => st(key) && st(key).state !== "unavailable";
    const conn = st("camera_connection");
    const camState = this._hass.states[camera];
    const name = camState ? camState.attributes.friendly_name : "Camera";
    const chips = (key, labels, icons = {}) => {
      const s = st(key);
      if (!s) return "";
      return (s.attributes.options || Object.keys(labels))
        .map(
          (opt) => `<button class="chip ${s.state === opt ? "on" : ""}" ${ok(key) ? "" : "disabled"}
            data-action="cam-select" data-entity="${esc(ents[key])}" data-option="${esc(opt)}">
            ${icons[opt] ? `<ha-icon icon="${icons[opt]}"></ha-icon>` : ""}${esc(labels[opt] || opt)}</button>`
        )
        .join("");
    };
    const toggle = (key, label, icon) => {
      const s = st(key);
      if (!s) return "";
      return `<button class="chip ${s.state === "on" ? "on" : ""}" ${ok(key) ? "" : "disabled"}
          data-action="cam-toggle" data-entity="${esc(ents[key])}"><ha-icon icon="${icon}"></ha-icon>${label}</button>`;
    };
    const row = (label, content) => (content ? `<div class="cam-row"><span class="label">${label}</span><div class="row wrap">${content}</div></div>` : "");
    const val = (key, unit = "") => {
      const s = st(key);
      return s && !["unknown", "unavailable"].includes(s.state) ? `${esc(s.state)}${unit}` : null;
    };
    const interval = st("snapshot_interval");
    const tlInterval = st("timelapse_interval");
    const volume = st("speaker_volume");
    const info = [
      val("camera_wifi_signal") && `<span><ha-icon icon="mdi:wifi"></ha-icon>${val("camera_wifi_signal", " %")}</span>`,
      val("camera_sd_free") && `<span><ha-icon icon="mdi:micro-sd"></ha-icon>${val("camera_sd_free", " GB free")}</span>`,
      val("camera_mcu_temperature") && `<span><ha-icon icon="mdi:thermometer"></ha-icon>${val("camera_mcu_temperature", " °C")}</span>`,
      val("camera_temperature") && `<span><ha-icon icon="mdi:home-thermometer"></ha-icon>${val("camera_temperature", " °C")}</span>`,
      val("camera_humidity") && `<span><ha-icon icon="mdi:water-percent"></ha-icon>${val("camera_humidity", " %")}</span>`,
    ].filter(Boolean);
    const stream = st("stream_mode");
    const rtspUrl = stream && stream.attributes.rtsp_url;
    return `
      <div class="cam-tab">
        ${this._camInTab() ? `<div class="cam-slot"></div>` : ""}
        <div class="row"><div class="grow"><b>${esc(name)}</b></div>
          ${ents.camera_mode || ents.camera_light ? `<button class="icon" data-action="more-info" data-id="${esc(ents.camera_mode || ents.camera_light)}" title="All camera settings"><ha-icon icon="mdi:cog-outline"></ha-icon></button>` : ""}
        </div>
        ${
          conn && conn.state !== "on"
            ? `<div class="cam-warning"><ha-icon icon="mdi:lan-disconnect"></ha-icon>
                 ${conn.attributes.signalling_connected ? "The camera is offline." : "Not connected to the camera."}
                 ${conn.attributes.last_error ? `<small>${esc(conn.attributes.last_error)}</small>` : ""}</div>`
            : ""
        }
        ${row("Mode", chips("camera_mode", { auto: "Auto", day: "Day", night: "Night" }, { auto: "mdi:brightness-auto", day: "mdi:white-balance-sunny", night: "mdi:weather-night" }))}
        ${row("Camera", [toggle("camera_light", "Light", "mdi:lightbulb"), toggle("timelapse", "Timelapse", "mdi:timelapse")].join(""))}
        ${row("Quality", chips("video_quality", { sd: "SD", hd: "HD", fhd: "Full HD" }))}
        ${row("Stream", chips("stream_mode", { off: "Off", rtsp: "RTSP", webrtc: "WebRTC" }))}
        ${rtspUrl ? `<div class="cam-row"><span class="label"></span><code class="url">${esc(rtspUrl)}</code></div>` : ""}
        ${row("Rotation", chips("camera_rotation", { 0: "0°", 90: "90°", 180: "180°", 270: "270°" }))}
        ${row(
          "Pan & tilt",
          PAN_TILT.filter(([key]) => ents[key])
            .map(
              ([key, icon, label]) => `<button class="btn" data-action="cam-press" data-entity="${esc(ents[key])}" ${ok(key) ? "" : "disabled"}
                  title="Move camera ${label.toLowerCase()}"><ha-icon icon="${icon}"></ha-icon><span>${label}</span></button>`
            )
            .join("")
        )}
        ${row("Step", chips("pan_tilt_step", Object.fromEntries((st("pan_tilt_step")?.attributes.options || []).map((o) => [o, `${o}°`]))))}
        ${
          interval
            ? row(
                "Snapshot",
                `<select data-cam-number="${esc(ents.snapshot_interval)}" ${ok("snapshot_interval") ? "" : "disabled"}>${SNAPSHOT_INTERVALS.map(
                  (v) => `<option value="${v}" ${Number(interval.state) === v ? "selected" : ""}>every ${v} s</option>`
                ).join("")}</select>`
              )
            : ""
        }
        ${
          tlInterval
            ? row(
                "Timelapse",
                `<input type="number" min="1" max="600" value="${esc(isNum(tlInterval.state) ? Number(tlInterval.state) : "")}"
                   data-cam-number="${esc(ents.timelapse_interval)}" ${ok("timelapse_interval") ? "" : "disabled"} /> s interval`
              )
            : ""
        }
        ${
          volume
            ? row(
                "Volume",
                `<input type="range" min="5" max="100" step="1" value="${esc(isNum(volume.state) ? Number(volume.state) : 50)}"
                   data-cam-number="${esc(ents.speaker_volume)}" ${ok("speaker_volume") ? "" : "disabled"} />`
              )
            : ""
        }
        <div class="row wrap end">
          ${ents.take_snapshot ? `<button class="btn" data-action="cam-press" data-entity="${esc(ents.take_snapshot)}" ${ok("take_snapshot") ? "" : "disabled"}><ha-icon icon="mdi:camera-iris"></ha-icon> Snapshot</button>` : ""}
          ${ents.camera_reboot ? `<button class="btn danger" data-action="cam-press" data-entity="${esc(ents.camera_reboot)}" data-confirm="Restart the camera?" ${ok("camera_reboot") ? "" : "disabled"}><ha-icon icon="mdi:restart"></ha-icon> Restart</button>` : ""}
        </div>
        ${info.length ? `<div class="cam-info">${info.join("")}</div>` : ""}
      </div>`;
  }

  _firmware() {
    const st = this._st("firmware_update");
    if (!st) return "";
    const a = st.attributes;
    if (a.in_progress) {
      const pct = isNum(a.update_percentage) ? ` ${Math.round(a.update_percentage)} %` : "";
      const what = a.update_phase === "install" ? "Installing firmware – the printer restarts" : `Sending firmware to the printer${pct}`;
      return `
        <div class="notice">
          <ha-icon icon="mdi:progress-download"></ha-icon>
          <div class="grow">${esc(what)} (${esc(a.latest_version || "")})…</div>
        </div>`;
    }
    if (st.state !== "on") return "";
    const canInstall = (a.supported_features || 0) & 1;
    return `
      <div class="notice">
        <ha-icon icon="mdi:package-up"></ha-icon>
        <div class="grow">
          <div>Firmware <b>${esc(a.latest_version)}</b> is available
            <small>(installed ${esc(String(a.installed_version || "?").split("+")[0])})</small></div>
          ${a.release_url ? `<a href="${esc(a.release_url)}" target="_blank" rel="noreferrer">What's new?</a>` : ""}
        </div>
        ${
          canInstall
            ? `<button class="btn primary" data-action="fw-install"
                 data-confirm="Install firmware ${esc(a.latest_version)}? It is copied to the printer's USB drive, then the printer restarts to install it.">Install</button>`
            : `<button class="btn" data-action="more-info" data-id="${esc(this._ents.firmware_update)}">Details</button>`
        }
      </div>`;
  }

  _job() {
    const name = this._val("project_name");
    const [state] = this._status();
    const controls = this._jobButtons();
    if (!name) return controls ? `<div class="job"><div class="row end">${controls}</div></div>` : "";
    const progress = isNum(this._val("progress")) ? Number(this._val("progress")) : null;
    const remaining = toSeconds(this._st("time_remaining"));
    const printing = toSeconds(this._st("time_printing"));
    const end = this._val("print_end");
    let eta = "";
    if (end) {
      const date = new Date(end);
      const lang = (this._hass.locale && this._hass.locale.language) || undefined;
      const sameDay = date.toDateString() === new Date().toDateString();
      eta = date.toLocaleString(lang, sameDay ? { hour: "2-digit", minute: "2-digit" } : { weekday: "short", hour: "2-digit", minute: "2-digit" });
    }
    return `
      <div class="job">
        <div class="job-name" data-action="more-info" data-id="${esc(this._ents.project_name)}">
          <ha-icon icon="mdi:file-cad-box"></ha-icon><span>${esc(name)}</span>
        </div>
        ${
          progress !== null
            ? `<div class="progress"><div class="bar ${state}" style="width:${Math.min(100, Math.max(0, progress))}%"></div></div>`
            : ""
        }
        <div class="row stats">
          ${progress !== null ? `<div><b>${Math.round(progress)}%</b><span>Progress</span></div>` : ""}
          <div><b>${fmtDuration(remaining)}</b><span>Remaining</span></div>
          <div><b>${esc(eta || "–")}</b><span>Finish</span></div>
          <div><b>${fmtDuration(printing)}</b><span>Elapsed</span></div>
        </div>
        ${controls ? `<div class="row end">${controls}</div>` : ""}
      </div>`;
  }

  _jobButtons() {
    const out = [];
    if (this._ok("pause")) out.push(this._btn("press", "pause", "mdi:pause", "Pause"));
    if (this._ok("resume")) out.push(this._btn("press", "resume", "mdi:play", "Resume", "primary"));
    if (this._ok("stop")) out.push(this._btn("press", "stop", "mdi:stop", "Stop", "danger", "Stop the current print?"));
    if (this._ok("set_ready")) out.push(this._btn("press", "set_ready", "mdi:check-circle-outline", "Set ready"));
    if (this._ok("cancel_ready")) out.push(this._btn("press", "cancel_ready", "mdi:close-circle-outline", "Cancel ready"));
    return out.join("");
  }

  _btn(action, key, icon, label, cls = "", confirmText = "") {
    return `<button class="btn ${cls}" data-action="${action}" data-key="${key}" ${
      confirmText ? `data-confirm="${esc(confirmText)}"` : ""
    }><ha-icon icon="${icon}"></ha-icon><span>${esc(label)}</span></button>`;
  }

  _temps() {
    const items = [
      ["mdi:printer-3d-nozzle-heat-outline", "Nozzle", this._val("nozzle_temperature"), this._val("nozzle_target_temperature"), "nozzle_temperature"],
      ["mdi:radiator", "Bed", this._val("bed_temperature"), this._val("bed_target_temperature"), "bed_temperature"],
    ];
    if (this._has("chamber_temperature")) {
      const target = this._st("set_chamber_temperature");
      items.push(["mdi:home-thermometer-outline", "Chamber", this._val("chamber_temperature"), target ? target.state : null, "chamber_temperature"]);
    }
    const extra = [];
    if (this._has("print_speed") && isNum(this._val("print_speed"))) extra.push(["mdi:speedometer", "Speed", `${Math.round(this._val("print_speed"))}%`, "print_speed"]);
    if (this._has("z_height") && isNum(this._val("z_height"))) extra.push(["mdi:arrow-expand-vertical", "Z", `${Number(this._val("z_height")).toFixed(2)}`, "z_height"]);
    return `
      <div class="temps">
        ${items
          .map(
            ([icon, label, cur, target, key]) => `
          <div class="temp" data-action="more-info" data-id="${esc(this._ents[key])}">
            <ha-icon icon="${icon}"></ha-icon>
            <div><b>${fmtTemp(cur)}</b>${isNum(target) && Number(target) > 0 ? `<small> / ${fmtTemp(target)}</small>` : ""}<span>${label}</span></div>
          </div>`
          )
          .join("")}
        ${extra
          .map(
            ([icon, label, value, key]) => `
          <div class="temp" data-action="more-info" data-id="${esc(this._ents[key])}">
            <ha-icon icon="${icon}"></ha-icon><div><b>${esc(value)}</b><span>${label}</span></div>
          </div>`
          )
          .join("")}
      </div>`;
  }

  _tabContent() {
    switch (this._tab) {
      case "control":
        return this._controlTab();
      case "queue":
        return this._queueTab();
      case "files":
        return this._filesTab();
      case "history":
        return this._historyTab();
      case "objects":
        return this._objectsTab();
      case "camera":
        return this._cameraTab();
      default:
        return "";
    }
  }

  // -- control tab -----------------------------------------------------------

  _numberInput(key, label, icon) {
    if (!this._has(key)) return "";
    const s = this._st(key);
    const disabled = s.state === "unavailable";
    const value = isNum(s.state) ? Math.round(Number(s.state)) : "";
    return `
      <label class="field">
        <ha-icon icon="${icon}"></ha-icon><span>${label}</span>
        <input type="number" inputmode="numeric" data-number="${key}" min="${s.attributes.min ?? 0}" max="${
          s.attributes.max ?? 300
        }" step="1" value="${value}" ${disabled ? "disabled" : ""} />
        <em>°C</em>
      </label>`;
  }

  _slider(key, label, icon) {
    if (!this._has(key)) return "";
    const s = this._st(key);
    const disabled = s.state === "unavailable";
    const value = isNum(s.state) ? Math.round(Number(s.state)) : s.attributes.min ?? 0;
    return `
      <div class="slider ${disabled ? "disabled" : ""}">
        <ha-icon icon="${icon}"></ha-icon><span>${label}</span>
        <input type="range" data-number="${key}" min="${s.attributes.min ?? 0}" max="${s.attributes.max ?? 100}" step="${
          s.attributes.step ?? 1
        }" value="${value}" ${disabled ? "disabled" : ""} />
        <b>${isNum(s.state) ? `${value}%` : "–"}</b>
      </div>`;
  }

  _controlTab() {
    const sections = [];
    const tempInputs = [
      this._numberInput("set_nozzle_temperature", "Nozzle", "mdi:printer-3d-nozzle-heat-outline"),
      this._numberInput("set_bed_temperature", "Bed", "mdi:radiator"),
      this._numberInput("set_chamber_temperature", "Chamber", "mdi:home-thermometer-outline"),
    ].join("");
    if (tempInputs) {
      const presetsOk = this._ok("set_nozzle_temperature") && this._ok("set_bed_temperature");
      sections.push(`
        <div class="section">
          <div class="section-title">Temperatures</div>
          <div class="fields">${tempInputs}</div>
          <div class="row wrap">
            ${PRESETS.map(
              ([name, nozzle, bed]) =>
                `<button class="chip" data-action="preset" data-nozzle="${nozzle}" data-bed="${bed}" ${presetsOk ? "" : "disabled"} title="${nozzle}° / ${bed}°">${name}</button>`
            ).join("")}
            <button class="chip" data-action="preset" data-nozzle="0" data-bed="0" ${presetsOk ? "" : "disabled"}>
              <ha-icon icon="mdi:snowflake"></ha-icon>Cool down</button>
          </div>
        </div>`);
    }
    const sliders = [
      this._slider("set_print_speed", "Speed", "mdi:speedometer"),
      this._slider("set_flow", "Flow", "mdi:water-percent"),
      this._slider("set_chamber_light", "Light", "mdi:led-on"),
    ].join("");
    if (sliders) sections.push(`<div class="section"><div class="section-title">Print</div>${sliders}</div>`);

    if (this._has("home_xy")) {
      const can = this._ok("home_xy");
      const d = can ? "" : "disabled";
      const step = this._xyStep;
      sections.push(`
        <div class="section">
          <div class="section-title">Movement ${can ? "" : "<small>(not while printing)</small>"}</div>
          <div class="row wrap steps">
            ${XY_STEPS.map(
              (s) => `<button class="chip ${s === step ? "on" : ""}" data-action="xystep" data-step="${s}">${s} mm</button>`
            ).join("")}
          </div>
          <div class="jog">
            <div class="pad">
              <span></span>
              <button class="key" data-action="move" data-axis="y" data-dir="1" ${d}><ha-icon icon="mdi:chevron-up"></ha-icon>Y+</button>
              <span></span>
              <button class="key" data-action="move" data-axis="x" data-dir="-1" ${d}><ha-icon icon="mdi:chevron-left"></ha-icon>X-</button>
              <button class="key home" data-action="press" data-key="home_xy" ${d}><ha-icon icon="mdi:home"></ha-icon>XY</button>
              <button class="key" data-action="move" data-axis="x" data-dir="1" ${d}>X+<ha-icon icon="mdi:chevron-right"></ha-icon></button>
              <span></span>
              <button class="key" data-action="move" data-axis="y" data-dir="-1" ${d}><ha-icon icon="mdi:chevron-down"></ha-icon>Y-</button>
              <span></span>
            </div>
            <div class="zcol">
              <button class="key" data-action="move" data-axis="z" data-dir="1" ${d}><ha-icon icon="mdi:arrow-up-bold"></ha-icon>Z+</button>
              <button class="key home" data-action="press" data-key="home_z" ${this._ok("home_z") ? "" : "disabled"}><ha-icon icon="mdi:home"></ha-icon>Z</button>
              <button class="key" data-action="move" data-axis="z" data-dir="-1" ${d}><ha-icon icon="mdi:arrow-down-bold"></ha-icon>Z-</button>
            </div>
          </div>
          <div class="section-title">Extruder</div>
          <div class="row wrap steps">
            ${E_STEPS.map(
              (s) => `<button class="chip ${s === this._eStep ? "on" : ""}" data-action="estep" data-step="${s}">${s} mm</button>`
            ).join("")}
          </div>
          <div class="row wrap">
            <button class="btn" data-action="extrude" data-dir="-1" ${d}><ha-icon icon="mdi:arrow-up"></ha-icon><span>Retract</span></button>
            <button class="btn" data-action="extrude" data-dir="1" ${d}><ha-icon icon="mdi:arrow-down"></ha-icon><span>Extrude</span></button>
            ${this._has("unload_filament") ? this._btnState("unload_filament", "mdi:tray-arrow-up", "Unload filament", "Unload the filament?") : ""}
            ${this._has("disable_steppers") ? this._btnState("disable_steppers", "mdi:engine-off-outline", "Motors off") : ""}
          </div>
          <div class="hint">Extruding needs a hot nozzle.</div>
        </div>`);
    }
    if (!sections.length) {
      return `<div class="empty-list">Remote controls need a Prusa Connect (cloud) connection. Pause / resume / stop are available above.</div>`;
    }
    return sections.join("");
  }

  _btnState(key, icon, label, confirmText = "") {
    return `<button class="btn" data-action="press" data-key="${key}" ${this._ok(key) ? "" : "disabled"} ${
      confirmText ? `data-confirm="${esc(confirmText)}"` : ""
    }><ha-icon icon="${icon}"></ha-icon><span>${esc(label)}</span></button>`;
  }

  // -- queue tab ----------------------------------------------------------------

  _queueTab() {
    const jobs = this._attr("queue", "jobs") || [];
    if (!jobs.length) {
      return `<div class="empty-list">The queue is empty. Add files from the <a href="#" data-action="tab" data-tab="files">Files</a> tab.</div>`;
    }
    const rows = jobs
      .map((job, i) => {
        const meta = [
          job.material,
          isNum(job.estimated_print_time) ? fmtDuration(job.estimated_print_time) : null,
          job.start_at ? `starts ${new Date(Number(job.start_at) * 1000).toLocaleString()}` : null,
          job.set_ready ? "sets ready" : null,
        ]
          .filter(Boolean)
          .join(" · ");
        return `
        <div class="item ${job.rejected ? "rejected" : ""}">
          <div class="pos">${i + 1}</div>
          <div class="grow">
            <div class="item-name">${esc(job.name || job.path)}</div>
            <div class="item-meta">${job.rejected ? "<b>Rejected by printer</b> · " : ""}${esc(meta)}</div>
          </div>
          ${job.rejected ? `<button class="icon" title="Retry" data-action="queue" data-op="queue_retry" data-job="${job.id}"><ha-icon icon="mdi:refresh"></ha-icon></button>` : ""}
          <button class="icon" title="Move up" data-action="queue" data-op="queue_move" data-job="${job.id}" data-position="${i - 1}" ${i === 0 ? "disabled" : ""}><ha-icon icon="mdi:arrow-up"></ha-icon></button>
          <button class="icon" title="Move down" data-action="queue" data-op="queue_move" data-job="${job.id}" data-position="${i + 1}" ${i === jobs.length - 1 ? "disabled" : ""}><ha-icon icon="mdi:arrow-down"></ha-icon></button>
          <button class="icon danger" title="Remove" data-action="queue" data-op="queue_remove" data-job="${job.id}" data-confirm="Remove ${esc(job.name || "this job")} from the queue?"><ha-icon icon="mdi:delete-outline"></ha-icon></button>
        </div>`;
      })
      .join("");
    const total = Number(this._val("queue") || jobs.length);
    return `
      <div class="list">${rows}</div>
      ${total > jobs.length ? `<div class="hint">${total - jobs.length} more not shown</div>` : ""}
      <div class="row end">
        <button class="btn danger" data-action="queue" data-op="queue_clear" data-confirm="Remove all jobs from the queue?"><ha-icon icon="mdi:playlist-remove"></ha-icon><span>Clear queue</span></button>
      </div>`;
  }

  // -- files tab ----------------------------------------------------------------

  async _loadFiles(path) {
    this._filesLoading = true;
    this._filesError = null;
    this._sig = "";
    this._update();
    try {
      const data = { device_id: this._deviceId };
      if (path) data.path = path;
      const res = await this._hass.callWS({
        type: "call_service",
        domain: DOMAIN,
        service: "list_files",
        service_data: data,
        return_response: true,
      });
      this._files = (res && res.response) || { files: [], storages: [] };
    } catch (err) {
      this._filesError = (err && err.message) || String(err);
    }
    this._filesLoading = false;
    this._sig = "";
    this._update();
  }

  _filesTab() {
    if (this._filesLoading && !this._files) return `<div class="empty-list">Loading files…</div>`;
    if (this._filesError)
      return `<div class="empty-list">Could not load files: ${esc(this._filesError)}
        <div class="row end"><button class="btn" data-action="files" data-path="">Retry</button></div></div>`;
    const data = this._files || { files: [], storages: [] };
    const path = data.path || "";
    const storages = data.storages || [];
    const canQueue = this._has("queue");
    const isRoot = !path || storages.some((s) => s.path === path);
    const parent = isRoot ? "" : path.split("/").slice(0, -1).join("/");
    const files = [...(data.files || [])].sort(
      (a, b) => (a.type === "FOLDER" ? 0 : 1) - (b.type === "FOLDER" ? 0 : 1) || (b.m_timestamp || 0) - (a.m_timestamp || 0)
    );
    const rows = files
      .map((f) => {
        if (f.type === "FOLDER") {
          return `<div class="item clickable" data-action="files" data-path="${esc(f.path)}">
              <ha-icon icon="mdi:folder"></ha-icon>
              <div class="grow"><div class="item-name">${esc(f.name)}</div></div>
              <ha-icon icon="mdi:chevron-right"></ha-icon></div>`;
        }
        const meta = [
          f.material,
          isNum(f.estimated_print_time) ? fmtDuration(f.estimated_print_time) : null,
          isNum(f.layer_height) ? `${f.layer_height} mm` : null,
          f.m_timestamp ? new Date(f.m_timestamp * 1000).toLocaleDateString() : null,
        ]
          .filter(Boolean)
          .join(" · ");
        return `<div class="item">
            <ha-icon icon="mdi:file-cad-box"></ha-icon>
            <div class="grow"><div class="item-name">${esc(f.name)}</div><div class="item-meta">${esc(meta)}</div></div>
            ${
              canQueue
                ? `<button class="icon" title="Add to queue" data-action="file-queue" data-path="${esc(f.path)}"><ha-icon icon="mdi:playlist-plus"></ha-icon></button>`
                : ""
            }
            <button class="icon primary" title="Print now" data-action="file-print" data-path="${esc(f.path)}" data-name="${esc(f.name)}"><ha-icon icon="mdi:printer-3d"></ha-icon></button>
          </div>`;
      })
      .join("");
    return `
      <div class="row wrap">
        ${storages
          .map(
            (s) => `<button class="chip ${path && path.startsWith(s.path) ? "on" : ""}" data-action="files" data-path="${esc(s.path)}">
              <ha-icon icon="${String(s.type).toUpperCase() === "USB" ? "mdi:usb-flash-drive-outline" : "mdi:harddisk"}"></ha-icon>${esc(s.name || s.path)}</button>`
          )
          .join("")}
        <span class="grow"></span>
        <button class="icon" title="Reload" data-action="files" data-path="${esc(path)}"><ha-icon icon="mdi:refresh"></ha-icon></button>
      </div>
      ${path ? `<div class="crumb">${isRoot ? "" : `<a href="#" data-action="files" data-path="${esc(parent)}">‹ back</a> `}${esc(path)}</div>` : ""}
      <div class="list">${rows || `<div class="empty-list">No printable files here.</div>`}</div>`;
  }

  // -- history / objects ------------------------------------------------------

  _historyTab() {
    const jobs = this._attr("last_job", "jobs") || [];
    if (!jobs.length) return `<div class="empty-list">No finished prints yet.</div>`;
    const icons = {
      completed: ["mdi:check-circle", "var(--success-color, #43a047)"],
      failed: ["mdi:alert-circle", "var(--error-color, #db4437)"],
      stopped: ["mdi:stop-circle", "var(--warning-color, #ff9800)"],
    };
    return `<div class="list">${jobs
      .map((job) => {
        const [icon, color] = icons[job.state] || ["mdi:help-circle", "var(--secondary-text-color)"];
        const end = job.end ? new Date(Number(job.end) * 1000).toLocaleString() : "";
        const meta = [job.state, end, isNum(job.time_printing) ? fmtDuration(job.time_printing) : null].filter(Boolean).join(" · ");
        return `<div class="item"><ha-icon icon="${icon}" style="color:${color}"></ha-icon>
          <div class="grow"><div class="item-name">${esc(job.name)}</div><div class="item-meta">${esc(meta)}</div></div></div>`;
      })
      .join("")}</div>`;
  }

  _objectsTab() {
    const objects = this._attr("project_name", "cancelable_objects") || [];
    const can = ["printing", "paused"].includes(this._status()[0]);
    return `<div class="list">${objects
      .map(
        (o) => `<div class="item ${o.canceled ? "canceled" : ""}">
          <ha-icon icon="${o.canceled ? "mdi:cancel" : "mdi:cube-outline"}"></ha-icon>
          <div class="grow"><div class="item-name">${esc(o.name || `Object ${o.id}`)}</div></div>
          ${
            o.canceled
              ? `<span class="item-meta">canceled</span>`
              : `<button class="btn danger" data-action="cancel-object" data-object="${o.id}" data-confirm="Cancel ${esc(
                  o.name || `object ${o.id}`
                )}? It will not be printed any further." ${can ? "" : "disabled"}><ha-icon icon="mdi:close"></ha-icon><span>Cancel</span></button>`
          }
        </div>`
      )
      .join("")}</div>`;
  }

  // -- actions -------------------------------------------------------------------

  async _onClick(ev) {
    const el = ev.composedPath().find((n) => n.dataset && n.dataset.action);
    if (!el || el.disabled) return;
    ev.preventDefault();
    const a = el.dataset;
    if (a.confirm && !window.confirm(a.confirm)) return;
    const device_id = this._deviceId;
    switch (a.action) {
      case "tab":
        this._tab = a.tab;
        this._update();
        return;
      case "source":
        ev.stopPropagation();
        this._camera = a.id;
        this._mediaSig = "";
        this._renderMedia();
        return;
      case "more-info":
        if (a.id) this._fire("hass-more-info", { entityId: a.id });
        return;
      case "xystep":
        this._xyStep = Number(a.step);
        this._update();
        return;
      case "estep":
        this._eStep = Number(a.step);
        this._update();
        return;
      case "files":
        this._loadFiles(a.path || undefined);
        return;
      case "live":
        ev.stopPropagation();
        if (this._live) this._stopLive();
        else this._startLive();
        return;
    }
    el.classList.add("busy");
    try {
      switch (a.action) {
        case "press":
          await this._hass.callService("button", "press", { entity_id: this._ents[a.key] });
          break;
        case "dialog":
          await this._hass.callService(DOMAIN, "dialog_action", { device_id, button: a.button });
          break;
        case "preset":
          await Promise.all([
            this._setNumber("set_nozzle_temperature", Number(a.nozzle)),
            this._setNumber("set_bed_temperature", Number(a.bed)),
          ]);
          break;
        case "move":
          await this._hass.callService(DOMAIN, "move", { device_id, [a.axis]: Number(a.dir) * this._xyStep });
          break;
        case "extrude":
          await this._hass.callService(DOMAIN, "extrude", { device_id, length: Number(a.dir) * this._eStep });
          break;
        case "queue": {
          const data = { device_id };
          if (a.job) data.job_id = Number(a.job);
          if (a.position !== undefined) data.position = Number(a.position);
          await this._hass.callService(DOMAIN, a.op, data);
          break;
        }
        case "file-print":
          if (!window.confirm(`Print ${a.name} now?`)) break;
          await this._hass.callService(DOMAIN, "print_file", { device_id, path: a.path });
          break;
        case "file-queue":
          await this._hass.callService(DOMAIN, "queue_add", { device_id, path: a.path });
          this._toast("Added to the queue");
          break;
        case "cancel-object":
          await this._hass.callService(DOMAIN, "cancel_object", { device_id, object_id: Number(a.object) });
          break;
        case "cam-select":
          await this._hass.callService("select", "select_option", { entity_id: a.entity, option: a.option });
          break;
        case "cam-press":
          await this._hass.callService("button", "press", { entity_id: a.entity });
          break;
        case "cam-mode":
          await this._hass.callService("select", "select_option", { entity_id: a.entity, option: a.option });
          break;
        case "cam-toggle":
          await this._hass.callService("switch", "toggle", { entity_id: a.entity });
          break;
        case "fw-install":
          this._toast("Firmware update started");
          await this._hass.callService("update", "install", { entity_id: this._ents.firmware_update });
          break;
      }
    } catch (err) {
      // Home Assistant already shows a notification for failed actions.
      console.warn("prusa-connect-card:", err);
    } finally {
      el.classList.remove("busy");
    }
  }

  async _onChange(ev) {
    const el = ev.target;
    if (el && el.dataset && el.dataset.camNumber) {
      if (el.value === "") return;
      try {
        await this._hass.callService("number", "set_value", { entity_id: el.dataset.camNumber, value: Number(el.value) });
      } catch (err) {
        console.warn("prusa-connect-card:", err);
      }
      return;
    }
    const key = el && el.dataset && el.dataset.number;
    if (!key || el.value === "") return;
    try {
      await this._setNumber(key, Number(el.value));
    } catch (err) {
      console.warn("prusa-connect-card:", err);
    }
  }

  _setNumber(key, value) {
    if (!this._ents[key]) return Promise.resolve();
    return this._hass.callService("number", "set_value", { entity_id: this._ents[key], value });
  }

  _fire(type, detail) {
    this.dispatchEvent(new CustomEvent(type, { detail, bubbles: true, composed: true }));
  }

  _toast(message) {
    this._fire("hass-notification", { message });
  }
}

const STYLE = `
  :host { --pc-gap: 12px; --pc-radius: var(--ha-card-border-radius, 12px); }
  ha-card { overflow: hidden; }
  ha-icon { --mdc-icon-size: 20px; }
  button { font: inherit; color: inherit; cursor: pointer; }
  button[disabled] { opacity: .4; cursor: default; }
  .busy { opacity: .5; pointer-events: none; }
  .row { display: flex; gap: 8px; align-items: center; }
  .row.wrap { flex-wrap: wrap; }
  .row.end { justify-content: flex-end; flex-wrap: wrap; }
  .grow { flex: 1; min-width: 0; }
  .media { position: relative; background: #000; display: flex; justify-content: center; cursor: pointer; }
  .media img { width: 100%; max-height: 420px; object-fit: contain; display: block; min-height: 120px; }
  .media.empty { background: var(--secondary-background-color); color: var(--secondary-text-color); flex-direction: column;
    align-items: center; justify-content: center; min-height: 140px; gap: 6px; cursor: default; }
  .media.empty ha-icon { --mdc-icon-size: 40px; }
  .sources { position: absolute; top: 8px; left: 8px; display: flex; gap: 6px; flex-wrap: wrap; }
  .sources .chip { background: rgba(0,0,0,.55); color: #fff; border-color: transparent; }
  .sources .chip.on { background: var(--primary-color); }
  .header { display: flex; align-items: center; gap: var(--pc-gap); padding: 16px 16px 8px; }
  .title { flex: 1; min-width: 0; }
  .name { font-size: 1.3em; font-weight: 500; cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .sub { color: var(--secondary-text-color); font-size: .9em; }
  .status { display: flex; align-items: center; gap: 6px; padding: 4px 12px; border-radius: 16px; cursor: pointer;
    color: var(--c); background: color-mix(in srgb, var(--c) 15%, transparent); font-weight: 500; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--disabled-text-color, #9e9e9e); display: inline-block; }
  .dot.on { background: var(--success-color, #43a047); }
  .attention { display: flex; gap: 12px; margin: 0 16px 12px; padding: 12px; border-radius: var(--pc-radius);
    background: color-mix(in srgb, var(--error-color, #db4437) 12%, transparent); color: var(--primary-text-color); }
  .attention > ha-icon { color: var(--error-color, #db4437); }
  .att-title { font-weight: 500; }
  .notice { display: flex; gap: 12px; align-items: center; margin: 0 16px 12px; padding: 10px 12px; border-radius: var(--pc-radius);
    background: rgba(var(--rgb-primary-color, 3, 169, 244), .12); }
  .notice > ha-icon { color: var(--primary-color); }
  .notice a { color: var(--primary-color); font-size: .9em; }
  .camctl { display: flex; gap: 8px; align-items: center; padding: 8px 16px 0; }
  .media.live { cursor: default; overflow: hidden; }
  .media video { width: 100%; max-height: 420px; object-fit: contain; display: block; min-height: 120px; background: #000; }
  .media .live-btn { position: absolute; top: 8px; right: 8px; background: rgba(0,0,0,.6); color: #fff; border-color: transparent; }
  .media .live-btn.on { background: var(--error-color, #db4437); color: #fff; }
  .cam-slot { margin: -12px -16px 0; }
  .media .ptz { position: absolute; width: 36px; height: 36px; border-radius: 50%; padding: 0; display: flex;
    align-items: center; justify-content: center; background: rgba(0,0,0,.45); color: #fff; border: none; opacity: .75; }
  .media .ptz:hover { opacity: 1; background: rgba(0,0,0,.7); }
  .media .ptz ha-icon { --mdc-icon-size: 24px; }
  .ptz-up { top: 8px; left: 50%; transform: translateX(-50%); }
  .ptz-down { bottom: 8px; left: 50%; transform: translateX(-50%); }
  .ptz-left { left: 8px; top: 50%; transform: translateY(-50%); }
  .ptz-right { right: 8px; top: 50%; transform: translateY(-50%); }
  .cam-slot:empty { display: none; }
  .media.preview img { max-height: 220px; }
  .live-badge { position: absolute; bottom: 8px; left: 8px; background: var(--error-color, #db4437); color: #fff;
    font-size: .75em; font-weight: 700; padding: 2px 8px; border-radius: 4px; letter-spacing: .05em; }
  .cam-tab { display: flex; flex-direction: column; gap: 10px; }
  .cam-row { display: flex; gap: 12px; align-items: center; }
  .cam-row .label { width: 84px; flex: none; color: var(--secondary-text-color); font-size: .9em; }
  .cam-row input[type="range"] { flex: 1; }
  .cam-row input[type="number"] { width: 72px; }
  .cam-row select, .cam-row input { font: inherit; color: inherit; background: var(--card-background-color);
    border: 1px solid var(--divider-color); border-radius: 6px; padding: 4px 6px; }
  .cam-row .url { font-size: .8em; word-break: break-all; }
  .cam-warning { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; color: var(--warning-color, #ff9800); }
  .cam-warning small { color: var(--secondary-text-color); width: 100%; }
  .cam-info { display: flex; gap: 16px; flex-wrap: wrap; color: var(--secondary-text-color); font-size: .9em; }
  .cam-info ha-icon { --mdc-icon-size: 16px; margin-right: 4px; }
  .att-text { margin: 4px 0 8px; color: var(--secondary-text-color); white-space: pre-line; }
  .job { padding: 0 16px 8px; display: flex; flex-direction: column; gap: 8px; }
  .job-name { display: flex; gap: 8px; align-items: center; font-weight: 500; cursor: pointer; }
  .job-name span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .progress { height: 8px; background: var(--secondary-background-color); border-radius: 4px; overflow: hidden; }
  .bar { height: 100%; background: var(--primary-color); transition: width .5s; }
  .bar.paused { background: var(--warning-color, #ff9800); }
  .stats { justify-content: space-between; }
  .stats > div, .temp > div { display: flex; flex-direction: column; }
  .stats span, .temp span { font-size: .8em; color: var(--secondary-text-color); }
  .temps { display: flex; flex-wrap: wrap; gap: 8px; padding: 4px 16px 12px; }
  .temp { display: flex; align-items: center; gap: 8px; padding: 6px 12px; border-radius: var(--pc-radius); cursor: pointer;
    background: var(--secondary-background-color); flex: 1 1 90px; }
  .temp ha-icon { color: var(--state-icon-color, var(--secondary-text-color)); }
  .temp small { color: var(--secondary-text-color); }
  .tabs { display: flex; border-top: 1px solid var(--divider-color); border-bottom: 1px solid var(--divider-color); overflow-x: auto; }
  .tab { flex: 1; display: flex; align-items: center; justify-content: center; gap: 6px; padding: 10px 8px; border: 0;
    background: none; border-bottom: 2px solid transparent; color: var(--secondary-text-color); white-space: nowrap; }
  .tab.on { color: var(--primary-color); border-bottom-color: var(--primary-color); }
  .tab-body { padding: 12px 16px 16px; display: flex; flex-direction: column; gap: 12px; }
  .section { display: flex; flex-direction: column; gap: 10px; }
  .section + .section { border-top: 1px solid var(--divider-color); padding-top: 12px; }
  .section-title { font-weight: 500; color: var(--secondary-text-color); font-size: .9em; text-transform: uppercase; letter-spacing: .04em; }
  .section-title small { text-transform: none; letter-spacing: 0; }
  .fields { display: flex; flex-wrap: wrap; gap: 8px; }
  .field { display: flex; align-items: center; gap: 6px; padding: 4px 8px 4px 12px; border-radius: var(--pc-radius);
    background: var(--secondary-background-color); flex: 1 1 140px; }
  .field span { flex: 1; }
  .field input { width: 64px; padding: 6px; border-radius: 6px; border: 1px solid var(--divider-color); text-align: right;
    background: var(--card-background-color); color: var(--primary-text-color); font: inherit; }
  .field em { font-style: normal; color: var(--secondary-text-color); }
  .slider { display: grid; grid-template-columns: 24px 56px 1fr 48px; align-items: center; gap: 8px; }
  .slider.disabled { opacity: .5; }
  .slider input { width: 100%; accent-color: var(--primary-color); }
  .slider b { text-align: right; }
  .btn, .chip, .icon, .key { border: 1px solid var(--divider-color); background: var(--card-background-color);
    border-radius: 18px; display: inline-flex; align-items: center; gap: 6px; }
  .btn { padding: 6px 14px; }
  .btn.primary, .icon.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: transparent; }
  .btn.danger { color: var(--error-color, #db4437); }
  .icon.danger { color: var(--error-color, #db4437); }
  .chip { padding: 4px 12px; font-size: .9em; }
  .chip ha-icon { --mdc-icon-size: 16px; }
  .chip.on { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: transparent; }
  .icon { padding: 6px; border-radius: 50%; justify-content: center; }
  .jog { display: flex; gap: 16px; justify-content: center; flex-wrap: wrap; }
  .pad { display: grid; grid-template-columns: repeat(3, 64px); grid-auto-rows: 48px; gap: 6px; }
  .zcol { display: grid; grid-template-columns: 64px; grid-auto-rows: 48px; gap: 6px; }
  .key { justify-content: center; border-radius: 10px; padding: 0; gap: 2px; }
  .key.home { color: var(--primary-color); }
  .list { display: flex; flex-direction: column; gap: 6px; }
  .item { display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: var(--pc-radius);
    background: var(--secondary-background-color); }
  .item.clickable { cursor: pointer; }
  .item.rejected { outline: 1px solid var(--warning-color, #ff9800); }
  .item.canceled .item-name { text-decoration: line-through; color: var(--secondary-text-color); }
  .pos { width: 22px; height: 22px; border-radius: 50%; background: var(--primary-color); color: var(--text-primary-color, #fff);
    display: flex; align-items: center; justify-content: center; font-size: .8em; flex: none; }
  .item-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .item-meta, .hint, .crumb { font-size: .85em; color: var(--secondary-text-color); }
  .crumb a, .empty-list a { color: var(--primary-color); }
  .empty-list { color: var(--secondary-text-color); padding: 8px 0; }
  .warning { padding: 16px; color: var(--error-color, #db4437); }
  @media (max-width: 420px) { .pad { grid-template-columns: repeat(3, 54px); } .tab span { display: none; } }
`;

// -- editor ----------------------------------------------------------------------

const EDITOR_SCHEMA = [
  { name: "device_id", required: true, selector: { device: { filter: { integration: DOMAIN } } } },
  { name: "name", selector: { text: {} } },
  {
    type: "grid",
    name: "",
    schema: [
      { name: "show_camera", selector: { boolean: {} } },
      { name: "camera_refresh", selector: { number: { min: 2, max: 300, step: 1, mode: "box", unit_of_measurement: "s" } } },
    ],
  },
  {
    name: "camera_position",
    selector: {
      select: {
        mode: "dropdown",
        options: [
          { value: "top", label: "Above the status" },
          { value: "tab", label: "In the Camera tab" },
        ],
      },
    },
  },
  { name: "camera", selector: { entity: { filter: { domain: "camera", integration: DOMAIN } } } },
  {
    name: "tabs",
    selector: {
      select: { multiple: true, mode: "list", options: Object.entries(TABS).map(([value, t]) => ({ value, label: t.label })) },
    },
  },
  {
    name: "default_tab",
    selector: { select: { mode: "dropdown", options: Object.entries(TABS).map(([value, t]) => ({ value, label: t.label })) } },
  },
];

const EDITOR_LABELS = {
  device_id: "Printer",
  name: "Title (optional)",
  show_camera: "Show camera",
  camera_refresh: "Snapshot interval",
  camera_position: "Camera picture",
  camera: "Camera (optional, default: printer camera)",
  tabs: "Tabs",
  default_tab: "Default tab",
};

class PrusaConnectCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = { show_camera: true, camera_refresh: 10, camera_position: "top", tabs: Object.keys(TABS), ...config };
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  _render() {
    if (!this._hass || !this._config) return;
    if (!this._form) {
      this._form = document.createElement("ha-form");
      this._form.computeLabel = (s) => EDITOR_LABELS[s.name] || s.name;
      this._form.addEventListener("value-changed", (ev) => {
        const config = { ...ev.detail.value };
        for (const key of Object.keys(config)) {
          if (config[key] === "" || config[key] === undefined || config[key] === null) delete config[key];
        }
        this._config = config;
        this.dispatchEvent(new CustomEvent("config-changed", { detail: { config }, bubbles: true, composed: true }));
      });
      this.appendChild(this._form);
    }
    this._form.hass = this._hass;
    this._form.schema = EDITOR_SCHEMA;
    this._form.data = this._config;
  }
}

if (!customElements.get("prusa-connect-card")) {
  customElements.define("prusa-connect-card", PrusaConnectCard);
  customElements.define("prusa-connect-card-editor", PrusaConnectCardEditor);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "prusa-connect-card",
    name: "Prusa Connect printer",
    description: "Status, camera, job control, temperatures, movement, queue, files and history of a Prusa printer.",
    preview: true,
    documentationURL: "https://github.com/npolanosky/prusa_home_assistant",
  });
  console.info(`%c PRUSA-CONNECT-CARD %c ${CARD_VERSION} `, "color:#fff;background:#fa6831;font-weight:700", "color:#fa6831");
}
