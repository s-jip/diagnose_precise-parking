(function () {
  "use strict";

  const LIDAR_PALETTE = [
    "#38bdf8", "#f472b6", "#4ade80", "#facc15", "#fb923c", "#a78bfa", "#2dd4bf", "#f87171"
  ];

  const CAM_LABELS = {
    bev_image: "BEV 环视",
    cam_flb_jpeg: "前左周视",
    cam_fcf_jpeg: "前中周视",
    cam_frb_jpeg: "前右周视",
    cam_blf_jpeg: "后左周视",
    cam_bcb_jpeg: "后中周视",
    cam_brf_jpeg: "后右周视",
    fisheye_fll_jpeg: "前左鱼眼",
    fisheye_fcf_jpeg: "前中鱼眼",
    fisheye_frr_jpeg: "前右鱼眼",
    fisheye_bll_jpeg: "后左鱼眼",
    fisheye_bcb_jpeg: "后中鱼眼",
    fisheye_brr_jpeg: "后右鱼眼",
  };

  const SURROUND_ORDER = ["cam_flb", "cam_fcf", "cam_frb", "cam_blf", "cam_bcb", "cam_brf"];
  const FISHEYE_ORDER = ["fisheye_fll", "fisheye_fcf", "fisheye_frr", "fisheye_bll", "fisheye_bcb", "fisheye_brr"];

  const DEFAULT_CAM_3D = { yaw: Math.PI + 0.52, pitch: 0.62, dist: 42, targetX: 0, targetY: 0, targetZ: 3.0 };

  const state = {
    mounted: false,
    bagInfo: null,
    db3Path: "",
    syncedLogDir: "",
    selectedLidars: new Set(),
    camGroups: { bev: [], surround: [], fisheye: [] },
    camMode: "bev",
    camCollapsed: true,
    enlargedCam: "",
    camBlobUrls: new Map(),
    odomSeries: [],
    curRelMs: 0,
    durationMs: 0,
    lidarRangeMs: null,
    onlyLidarRange: true,
    playing: false,
    speed: 1.0,
    loop: false,
    colorMode: "sensor",
    frameMode: "world", // world(车动背景静) | ego(车静原点)
    maxPoints: 12000,
    rafId: 0,
    lastRafTs: 0,
    lastTickPush: 0,
    lidarInflight: false,
    lidarPendingMs: null,
    lastLidarSig: "",
    camInflight: false,
    camPendingMs: null,
    lastCamSig: "",
    latestClouds: [],
    cam: Object.assign({}, DEFAULT_CAM_3D),
    drag: { active: false, mode: "orbit", x: 0, y: 0 },
  };

  function injectStyles() {
    if (document.getElementById("db3PlayerStyles")) return;
    const style = document.createElement("style");
    style.id = "db3PlayerStyles";
    style.textContent = `
      #tab-db3 {
        background: #ecfdf5;
        color: #047857;
        border: 1px solid #a7f3d0;
        font-weight: 600;
      }
      #tab-db3:hover {
        background: #d1fae5;
        border-color: #6ee7b7;
      }
      #tab-db3.active {
        background: #059669;
        color: #ffffff;
        border-color: #059669;
        box-shadow: 0 1px 3px rgba(5, 150, 105, 0.35);
      }

      #panel-db3 { flex-direction: column; height: 100%; overflow: hidden; background: #0b1120; color: #e2e8f0; }
      #panel-db3.active { display: flex !important; }
      .db3-pane-head button.primary { background: #2563eb; border-color: #3b82f6; color: #ffffff; }
      .db3-pane-head button.primary:hover { background: #1d4ed8; }
      .db3-status {
        flex: 1 1 0; min-width: 0;
        color: #94a3b8; font-family: monospace; font-size: 11.5px;
        overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
      }
      .db3-main {
        flex: 1; min-height: 0; display: grid; grid-template-columns: 1.05fr 1.1fr; gap: 8px; padding: 8px;
        overflow: hidden;
      }
      .db3-main.cam-collapsed {
        grid-template-columns: 1fr;
      }
      .db3-main.cam-collapsed #db3CamPane {
        display: none;
      }
      .db3-pane {
        display: flex; flex-direction: column; min-height: 0; background: #0f172a;
        border: 1px solid #1e293b; border-radius: 6px; overflow: hidden;
      }
      .db3-pane-head {
        display: flex; flex-wrap: nowrap; align-items: center; gap: 6px; overflow: hidden;
        padding: 6px 10px; background: #1e293b; border-bottom: 1px solid #334155; font-size: 12px;
      }
      .db3-pane-head strong { color: #f8fafc; margin-right: 4px; flex-shrink: 0; white-space: nowrap; }
      .db3-pane-head button, .db3-pane-head select {
        background: #0f172a; color: #e2e8f0; border: 1px solid #475569;
        border-radius: 4px; padding: 3px 9px; font-size: 12px; cursor: pointer;
        flex-shrink: 0; white-space: nowrap;
      }
      .db3-pane-head button:hover { background: #334155; }
      .db3-pane-head button.cam-mode-btn.active {
        background: #2563eb; border-color: #60a5fa; color: #ffffff; font-weight: 600;
      }
      .db3-topic-chips {
        display: flex; flex-wrap: wrap; gap: 5px; padding: 5px 8px;
        background: #111827; border-bottom: 1px solid #1e293b;
      }
      .db3-chip {
        display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px;
        border-radius: 12px; font-size: 11px; cursor: pointer; user-select: none;
        background: #1e293b; border: 1px solid #334155; color: #cbd5e1;
      }
      .db3-chip.on { background: #1d4ed8; border-color: #60a5fa; color: #fff; }
      .db3-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
      .db3-canvas-wrap { position: relative; flex: 1; min-height: 0; overflow: hidden; }
      #db3LidarCanvas { width: 100%; height: 100%; display: block; cursor: grab; }
      #db3LidarCanvas:active { cursor: grabbing; }
      .db3-canvas-hud {
        position: absolute; left: 8px; bottom: 8px; pointer-events: none;
        background: rgba(15,23,42,0.84); padding: 4px 8px; border-radius: 4px;
        font-size: 11px; color: #cbd5e1; font-family: monospace;
      }
      .db3-lidar-notice {
        position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%);
        background: rgba(15, 23, 42, 0.9); border: 1px solid #334155; border-radius: 8px;
        padding: 10px 14px; text-align: center; color: #e2e8f0; font-size: 12px;
        display: none; pointer-events: none; max-width: 85%; white-space: pre-line;
      }
      .db3-cam-grid {
        flex: 1; min-height: 0; display: grid; gap: 6px; padding: 6px;
        grid-template-columns: repeat(3, 1fr); grid-auto-rows: minmax(0, 1fr); overflow: hidden;
      }
      .db3-cam-grid.cols-1 { grid-template-columns: 1fr; }
      .db3-cam-grid.cols-2 { grid-template-columns: repeat(2, 1fr); }
      .db3-cam-card {
        position: relative; background: #020617; border: 1px solid #1e293b; border-radius: 5px;
        display: flex; align-items: center; justify-content: center; overflow: hidden; cursor: pointer;
      }
      .db3-cam-card img { width: 100%; height: 100%; object-fit: contain; display: block; }
      .db3-cam-label {
        position: absolute; left: 6px; top: 5px; background: rgba(2,6,23,0.82);
        color: #f8fafc; font-size: 11px; padding: 2px 6px; border-radius: 4px; font-family: monospace;
      }
      .db3-empty {
        flex: 1; grid-column: 1 / -1; display: flex; align-items: center; justify-content: center;
        color: #64748b; font-size: 13px; padding: 20px; text-align: center;
      }
      .db3-controls {
        padding: 8px 12px; background: #111827; border-top: 1px solid #1f2937;
        display: flex; flex-direction: column; gap: 6px;
      }
      .db3-ctrl-row { display: flex; align-items: center; gap: 8px; font-size: 12px; }
      .db3-ctrl-row button, .db3-ctrl-row select {
        background: #1e293b; color: #f8fafc; border: 1px solid #334155;
        border-radius: 5px; padding: 4px 10px; font-size: 12px; cursor: pointer;
      }
      .db3-ctrl-row button.playing { background: #dc2626; border-color: #ef4444; }
      .db3-scrub-wrap {
        position: relative; flex: 1; display: flex; align-items: center; height: 22px;
      }
      .db3-lidar-band {
        position: absolute; top: 15px; height: 4px; border-radius: 2px;
        background: #10b981; pointer-events: none; display: none;
      }
      #db3Scrubber { position: relative; z-index: 1; width: 100%; accent-color: #3b82f6; cursor: pointer; margin: 0; }
      .db3-telemetry {
        display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px;
        color: #93c5fd; font-family: monospace;
      }
    `;
    document.head.appendChild(style);
  }

  function getCurrentLogDir() {
    const el = document.getElementById("logDir");
    return el ? (el.value || "").trim() : "";
  }

  function fmtBeijingFromEpochMs(epochMs) {
    if (!Number.isFinite(epochMs) || epochMs <= 0) return "--:--:--.---";
    const d = new Date(Math.round(epochMs) + 8 * 3600 * 1000);
    const hh = String(d.getUTCHours()).padStart(2, "0");
    const mm = String(d.getUTCMinutes()).padStart(2, "0");
    const ss = String(d.getUTCSeconds()).padStart(2, "0");
    const mmm = String(d.getUTCMilliseconds()).padStart(3, "0");
    return `${hh}:${mm}:${ss}.${mmm}`;
  }

  function shortTopic(t) {
    return t.replace(/^\/hal\/sensor\//, "").replace(/^\/hal\/sensor_raw\//, "raw/").replace(/^\/perception\//, "");
  }

  function friendlyCamName(topic) {
    const tail = topic.split("/").pop() || topic;
    return CAM_LABELS[tail] ? `${CAM_LABELS[tail]} (${tail.replace(/_jpeg$/, "")})` : shortTopic(topic);
  }

  function sortByOrder(list, keys) {
    return list.slice().sort((a, b) => {
      const ia = keys.findIndex(k => a.includes(k));
      const ib = keys.findIndex(k => b.includes(k));
      const va = ia === -1 ? 999 : ia;
      const vb = ib === -1 ? 999 : ib;
      return va !== vb ? va - vb : a.localeCompare(b);
    });
  }

  function buildCamGroups(images) {
    const names = (images || []).map(x => x.name);
    const bev = names.filter(n => n.toLowerCase().includes("bev"));

    const primarySurround = names.filter(n => n.startsWith("/hal/sensor/cam_"));
    const fallbackSurround = names.filter(n => !n.startsWith("/hal/sensor/cam_") && /\/cam_/i.test(n));
    const surround = sortByOrder(primarySurround.length ? primarySurround : fallbackSurround, SURROUND_ORDER);

    const primaryFisheye = names.filter(n => n.startsWith("/hal/sensor/fisheye_"));
    const fallbackFisheye = names.filter(n => !n.startsWith("/hal/sensor/fisheye_") && /fisheye/i.test(n));
    const fisheye = sortByOrder(primaryFisheye.length ? primaryFisheye : fallbackFisheye, FISHEYE_ORDER);

    return { bev, surround, fisheye };
  }

  function getActiveCamTopics() {
    if (state.enlargedCam) return [state.enlargedCam];
    return state.camGroups[state.camMode] || [];
  }

  function clearCamBlobUrls() {
    for (const url of state.camBlobUrls.values()) {
      try { URL.revokeObjectURL(url); } catch (_) {}
    }
    state.camBlobUrls.clear();
  }

  function setCamCollapsed(collapsed) {
    state.camCollapsed = !!collapsed;
    const main = document.getElementById("db3MainGrid");
    const expandBtn = document.getElementById("db3BtnExpandCam");
    if (main) main.classList.toggle("cam-collapsed", state.camCollapsed);
    if (expandBtn) expandBtn.style.display = state.camCollapsed ? "inline-block" : "none";
    renderLidarCanvas();
    if (!state.camCollapsed && state.bagInfo) {
      state.lastCamSig = "";
      requestCameraFrame(state.curRelMs);
    }
  }

  function resetPlayerView(statusText) {
    stopPlay();
    clearCamBlobUrls();
    state.db3Path = "";
    state.bagInfo = null;
    state.selectedLidars = new Set();
    state.camGroups = { bev: [], surround: [], fisheye: [] };
    state.enlargedCam = "";
    state.odomSeries = [];
    state.curRelMs = 0;
    state.durationMs = 0;
    state.lidarRangeMs = null;
    state.onlyLidarRange = true;
    state.lidarPendingMs = null;
    state.camPendingMs = null;
    state.lastLidarSig = "";
    state.lastCamSig = "";
    state.latestClouds = [];

    const lBox = document.getElementById("db3LidarChips");
    if (lBox) lBox.innerHTML = "";

    const grid = document.getElementById("db3CamGrid");
    if (grid) {
      grid.className = "db3-cam-grid cols-1";
      grid.innerHTML = `<div class="db3-empty">当前单号目录暂无 .db3 文件，请点击「上传 .db3」或通过「拉取JIRA单」下载</div>`;
    }

    const bevBtn = document.getElementById("db3CamModeBev");
    const surBtn = document.getElementById("db3CamModeSurround");
    const fishBtn = document.getElementById("db3CamModeFisheye");
    if (bevBtn) bevBtn.textContent = "BEV";
    if (surBtn) surBtn.textContent = "周视";
    if (fishBtn) fishBtn.textContent = "环视";

    const bandEl = document.getElementById("db3LidarBand");
    if (bandEl) bandEl.style.display = "none";
    const notice = document.getElementById("db3LidarNotice");
    if (notice) notice.style.display = "none";

    const scrubber = document.getElementById("db3Scrubber");
    if (scrubber) {
      scrubber.max = "1000";
      scrubber.value = "0";
    }
    const curLbl = document.getElementById("db3CurTimeLabel");
    if (curLbl) curLbl.textContent = "0.0s";
    const endLbl = document.getElementById("db3EndTimeLabel");
    if (endLbl) endLbl.textContent = "0.0s";

    const onlyChk = document.getElementById("db3OnlyLidarChk");
    if (onlyChk) {
      onlyChk.checked = true;
      onlyChk.disabled = false;
    }

    const tele = document.getElementById("db3Telemetry");
    if (tele) {
      tele.innerHTML = `<span>时间: --:--:--.---</span><span>车速: -- m/s</span><span>航向: --°</span><span>坐标: --</span>`;
    }

    setStatus(statusText || "未加载 .db3（请点击「上传 .db3」或通过「拉取JIRA单」下载）");
    renderLidarCanvas();
  }

  function mountUI() {
    if (state.mounted) return;
    const firstTab = document.querySelector(".tab");
    const logPanel = document.getElementById("panel-log") || document.querySelector(".panel:last-of-type");
    if (!firstTab || !logPanel) return;

    injectStyles();

    const tabEl = document.createElement("div");
    tabEl.className = "tab";
    tabEl.id = "tab-db3";
    tabEl.textContent = "4. .db3 播包回放";
    tabEl.onclick = function () {
      if (typeof window.switchTab === "function") {
        window.switchTab("db3", tabEl);
      }
      onActivate();
    };
    firstTab.parentElement.appendChild(tabEl);

    const panel = document.createElement("div");
    panel.className = "panel";
    panel.id = "panel-db3";
    panel.innerHTML = `
      <div class="db3-main cam-collapsed" id="db3MainGrid">
        <div class="db3-pane" id="db3LidarPane">
          <div class="db3-pane-head">
            <select id="db3ColorMode">
              <option value="sensor">按雷达着色</option>
              <option value="height">按高度(Z)着色</option>
              <option value="intensity">按强度着色</option>
            </select>
            <select id="db3FrameMode" title="世界视角：场桥静止、3D车框沿轨迹运动；自车视角：车框固定原点">
              <option value="world">世界视角(车动)</option>
              <option value="ego">自车视角(车静)</option>
            </select>
            <button type="button" id="db3ViewTop">俯视(BEV)</button>
            <button type="button" id="db3View3D">3D高位</button>
            <button type="button" id="db3ViewChase">后跟视角</button>
            <button type="button" id="db3ViewReset">重置</button>
            <button type="button" id="db3BtnUpload" class="primary">上传 .db3</button>
            <input type="file" id="db3FileInput" accept=".db3" style="display:none" />
            <span class="db3-status" id="db3StatusText" title="未加载 .db3（请点击「上传 .db3」或通过「拉取JIRA单」下载）">未加载 .db3（请点击「上传 .db3」或通过「拉取JIRA单」下载）</span>
            <button type="button" id="db3BtnExpandCam" style="display:inline-block" title="展开摄像头同步画面">❮ 展开摄像头画面</button>
          </div>
          <div class="db3-topic-chips" id="db3LidarChips"></div>
          <div class="db3-canvas-wrap">
            <canvas id="db3LidarCanvas"></canvas>
            <div class="db3-lidar-notice" id="db3LidarNotice">
              <div id="db3LidarNoticeText">当前时刻无激光雷达数据</div>
            </div>
            <div class="db3-canvas-hud" id="db3LidarHud">左键旋转 | 右键平移 | 滚轮缩放</div>
          </div>
        </div>

        <div class="db3-pane" id="db3CamPane">
          <div class="db3-pane-head">
            <strong>摄像头同步画面</strong>
            <button type="button" class="cam-mode-btn active" data-cam-mode="bev" id="db3CamModeBev">BEV</button>
            <button type="button" class="cam-mode-btn" data-cam-mode="surround" id="db3CamModeSurround">周视</button>
            <button type="button" class="cam-mode-btn" data-cam-mode="fisheye" id="db3CamModeFisheye">环视</button>
            <span style="margin-left:auto;color:#94a3b8;font-size:11px">点击单画面放大</span>
            <button type="button" id="db3BtnCollapseCam" title="收起摄像头画面，放大3D点云">收起画面 ❯</button>
          </div>
          <div class="db3-cam-grid cols-1" id="db3CamGrid">
            <div class="db3-empty">当前单号目录暂无 .db3 文件，请点击「上传 .db3」或通过「拉取JIRA单」下载</div>
          </div>
        </div>
      </div>

      <div class="db3-controls">
        <div class="db3-telemetry" id="db3Telemetry">
          <span>时间: --:--:--.---</span>
          <span>车速: -- m/s</span>
          <span>航向: --°</span>
          <span>坐标: --</span>
        </div>
        <div class="db3-ctrl-row">
          <button type="button" id="db3BtnPrev" title="后退 0.2s">⏮ -0.2s</button>
          <button type="button" id="db3BtnPlay">▶ 播放</button>
          <button type="button" id="db3BtnNext" title="前进 0.2s">+0.2s ⏭</button>
          <select id="db3SpeedSel">
            <option value="0.25">0.25x</option>
            <option value="0.5">0.5x</option>
            <option value="1" selected>1.0x</option>
            <option value="2">2.0x</option>
            <option value="4">4.0x</option>
          </select>
          <label style="display:inline-flex;align-items:center;gap:4px;color:#cbd5e1;cursor:pointer">
            <input type="checkbox" id="db3LoopChk" />循环
          </label>
          <label style="display:inline-flex;align-items:center;gap:4px;color:#34d399;cursor:pointer" title="仅在雷达有录包的时间段内循环播放">
            <input type="checkbox" id="db3OnlyLidarChk" checked />仅播点云段
          </label>
          <span id="db3CurTimeLabel" style="font-family:monospace;min-width:56px;text-align:right">0.0s</span>
          <div class="db3-scrub-wrap">
            <input type="range" id="db3Scrubber" min="0" max="1000" value="0" step="10" />
            <div class="db3-lidar-band" id="db3LidarBand" title="绿色区间为激光雷达有效录包时间段"></div>
          </div>
          <span id="db3EndTimeLabel" style="font-family:monospace;min-width:56px">0.0s</span>
        </div>
      </div>
    `;
    logPanel.parentElement.insertBefore(panel, logPanel.nextSibling);
    bindEvents();
    state.mounted = true;
  }

  function setStatus(msg) {
    const el = document.getElementById("db3StatusText");
    if (el) {
      el.textContent = msg;
      el.title = msg;
    }
  }

  function setCamMode(mode) {
    state.camMode = mode;
    state.enlargedCam = "";
    state.lastCamSig = "";
    document.querySelectorAll("#panel-db3 .cam-mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.camMode === mode);
    });
    rebuildCamGrid();
    requestCameraFrame(state.curRelMs);
  }

  function bindEvents() {
    document.querySelectorAll("#panel-db3 .cam-mode-btn").forEach((btn) => {
      btn.onclick = () => setCamMode(btn.dataset.camMode);
    });

    document.getElementById("db3BtnCollapseCam").onclick = () => setCamCollapsed(true);
    document.getElementById("db3BtnExpandCam").onclick = () => setCamCollapsed(false);

    const fileInput = document.getElementById("db3FileInput");
    document.getElementById("db3BtnUpload").onclick = () => fileInput.click();
    fileInput.onchange = async () => {
      const f = fileInput.files && fileInput.files[0];
      if (!f) return;
      fileInput.value = "";
      const curLogDir = getCurrentLogDir();
      setStatus(`正在上传 ${f.name} ...`);
      try {
        const fd = new FormData();
        fd.append("file", f);
        fd.append("log_dir", curLogDir);
        const res = await fetch("/api/db3/upload", { method: "POST", body: fd });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.statusText);
        state.syncedLogDir = curLogDir;
        await loadBag(data.path);
      } catch (err) {
        setStatus(`上传失败: ${err.message}`);
      }
    };

    document.getElementById("db3BtnPlay").onclick = togglePlay;
    document.getElementById("db3BtnPrev").onclick = () => seekToMs(state.curRelMs - 200);
    document.getElementById("db3BtnNext").onclick = () => seekToMs(state.curRelMs + 200);
    document.getElementById("db3SpeedSel").onchange = (e) => { state.speed = parseFloat(e.target.value) || 1.0; };
    document.getElementById("db3LoopChk").onchange = (e) => { state.loop = !!e.target.checked; };
    document.getElementById("db3OnlyLidarChk").onchange = (e) => {
      state.onlyLidarRange = !!e.target.checked;
      if (state.onlyLidarRange && state.lidarRangeMs) {
        const [ls, le] = state.lidarRangeMs;
        if (state.curRelMs < ls || state.curRelMs > le) seekToMs(ls);
      }
    };
    document.getElementById("db3ColorMode").onchange = (e) => {
      state.colorMode = e.target.value;
      renderLidarCanvas();
    };
    document.getElementById("db3FrameMode").onchange = (e) => {
      state.frameMode = e.target.value;
      const p = getRenderVehiclePose();
      state.cam.targetX = p.x_m;
      state.cam.targetY = p.y_m;
      renderLidarCanvas();
    };
    document.getElementById("db3Scrubber").oninput = (e) => {
      seekToMs(parseFloat(e.target.value) || 0);
    };

    document.getElementById("db3ViewTop").onclick = () => {
      const p = getRenderVehiclePose();
      state.cam = { yaw: Math.PI + p.rel_yaw, pitch: 1.55, dist: 46, targetX: p.x_m, targetY: p.y_m, targetZ: 0 };
      renderLidarCanvas();
    };
    document.getElementById("db3View3D").onclick = () => {
      const p = getRenderVehiclePose();
      state.cam = Object.assign({}, DEFAULT_CAM_3D, { yaw: DEFAULT_CAM_3D.yaw + p.rel_yaw, targetX: p.x_m, targetY: p.y_m });
      renderLidarCanvas();
    };
    document.getElementById("db3ViewChase").onclick = () => {
      const p = getRenderVehiclePose();
      state.cam = { yaw: Math.PI + p.rel_yaw, pitch: 0.30, dist: 28, targetX: p.x_m, targetY: p.y_m, targetZ: 3.0 };
      renderLidarCanvas();
    };
    document.getElementById("db3ViewReset").onclick = () => {
      const p = getRenderVehiclePose();
      state.cam = Object.assign({}, DEFAULT_CAM_3D, { yaw: DEFAULT_CAM_3D.yaw + p.rel_yaw, targetX: p.x_m, targetY: p.y_m });
      renderLidarCanvas();
    };

    const canvas = document.getElementById("db3LidarCanvas");
    canvas.addEventListener("contextmenu", (e) => e.preventDefault());
    canvas.addEventListener("mousedown", (e) => {
      state.drag.active = true;
      state.drag.mode = (e.button === 2 || e.shiftKey) ? "pan" : "orbit";
      state.drag.x = e.clientX;
      state.drag.y = e.clientY;
    });
    window.addEventListener("mousemove", (e) => {
      if (!state.drag.active) return;
      const dx = e.clientX - state.drag.x;
      const dy = e.clientY - state.drag.y;
      state.drag.x = e.clientX;
      state.drag.y = e.clientY;

      if (state.drag.mode === "orbit") {
        state.cam.yaw -= dx * 0.008;
        state.cam.pitch = Math.max(-0.35, Math.min(1.56, state.cam.pitch + dy * 0.008));
      } else {
        const { yaw, pitch, dist } = state.cam;
        const cy = Math.cos(yaw), sy = Math.sin(yaw);
        const cp = Math.cos(pitch), sp = Math.sin(pitch);
        const scale = dist * 0.0022;
        state.cam.targetX += (-(-sy) * dx + (-sp * cy) * dy) * scale;
        state.cam.targetY += (-(cy) * dx + (-sp * sy) * dy) * scale;
        state.cam.targetZ += (cp * dy) * scale;
      }
      renderLidarCanvas();
    });
    window.addEventListener("mouseup", () => { state.drag.active = false; });
    canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      state.cam.dist = Math.max(4, Math.min(180, state.cam.dist * (e.deltaY > 0 ? 1.12 : 0.89)));
      renderLidarCanvas();
    }, { passive: false });

    window.addEventListener("resize", () => {
      if (isPanelActive()) renderLidarCanvas();
    });
  }

  function isPanelActive() {
    const p = document.getElementById("panel-db3");
    return !!(p && p.classList.contains("active"));
  }

  function extractJiraIdForFallback(logDir, hintJiraId) {
    const pat = /([A-Z]{2,10}-\d{3,8})/i;
    // 1. 优先从刚加载的日志单号参数匹配
    const h = String(hintJiraId || "").trim();
    if (h && h !== "未说明") {
      const mh = h.match(pat);
      if (mh) return mh[1].toUpperCase();
    }
    // 2. 从目录名匹配（兼容 HH-259056_215919 这类带后缀目录）
    const dir = String(logDir || "").trim();
    if (dir) {
      const base = dir.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || "";
      const md = base.match(pat) || dir.match(pat);
      if (md) return md[1].toUpperCase();
    }
    return "";
  }

  async function loadDb3FromIssueDir(logDir, hintJiraId) {
    const dir = (logDir || "").trim();
    if (!dir) {
      resetPlayerView("未选择日志单号目录");
      return;
    }
    try {
      const res = await fetch(`/api/db3/for_dir?log_dir=${encodeURIComponent(dir)}`);
      if (!res.ok) {
        resetPlayerView("读取当前目录 -db3 失败");
        return;
      }
      const data = await res.json();
      const files = data.files || [];
      if (files.length > 0) {
        await loadBag(files[0].path);
        return;
      }

      const jiraId = extractJiraIdForFallback(dir, hintJiraId);
      resetPlayerView(
        jiraId
          ? `当前目录暂无 .db3，已自动打开「拉取JIRA单」检索 ${jiraId} 的 .db3`
          : "当前单号目录的 -db3 文件夹中暂无 .db3 文件"
      );
      if (window.JiraModal && typeof window.JiraModal.openForDb3Only === "function") {
        window.JiraModal.openForDb3Only(jiraId);
      }
    } catch (_) {
      resetPlayerView("读取当前目录 -db3 失败");
    }
  }

  function onActivate() {
    renderLidarCanvas();
  }

  async function loadBag(db3Path) {
    stopPlay();
    state.db3Path = db3Path;
    state.latestClouds = [];
    state.odomSeries = [];
    state.enlargedCam = "";
    state.lastLidarSig = "";
    state.lastCamSig = "";
    state.lidarRangeMs = null;
    clearCamBlobUrls();
    setStatus("正在读取 .db3 索引...");
    try {
      const res = await fetch(`/api/db3/info?db3_path=${encodeURIComponent(db3Path)}`);
      const info = await res.json();
      if (!res.ok) throw new Error((info && info.detail) || res.statusText);
      state.bagInfo = info;
      state.durationMs = Math.max(0, Number(info.duration_ms || Math.round((info.duration_s || 0) * 1000)));
      state.lidarRangeMs = Array.isArray(info.lidar_range_ms) && info.lidar_range_ms.length === 2
        ? [Number(info.lidar_range_ms[0]), Number(info.lidar_range_ms[1])]
        : null;

      const bandEl = document.getElementById("db3LidarBand");
      const onlyChk = document.getElementById("db3OnlyLidarChk");
      let initRelMs = 0;
      let rangeHint = "";

      if (state.lidarRangeMs && state.durationMs > 0) {
        const [ls, le] = state.lidarRangeMs;
        const leftPct = Math.max(0, Math.min(100, (ls / state.durationMs) * 100));
        const widthPct = Math.max(1.5, Math.min(100 - leftPct, ((le - ls) / state.durationMs) * 100));
        bandEl.style.left = `${leftPct.toFixed(2)}%`;
        bandEl.style.width = `${widthPct.toFixed(2)}%`;
        bandEl.style.display = "block";

        initRelMs = ls;
        state.onlyLidarRange = true;
        if (onlyChk) {
          onlyChk.checked = true;
          onlyChk.disabled = false;
        }
        const isPartialLidar = ls > 2000 || (state.durationMs - le) > 2000;
        if (isPartialLidar) {
          rangeHint = ` | 点云 ${(ls / 1000).toFixed(1)}s~${(le / 1000).toFixed(1)}s`;
        }
      } else {
        bandEl.style.display = "none";
        state.onlyLidarRange = false;
        if (onlyChk) {
          onlyChk.checked = false;
          onlyChk.disabled = true;
        }
      }

      state.curRelMs = initRelMs;
      const scrubber = document.getElementById("db3Scrubber");
      scrubber.max = String(Math.max(100, state.durationMs));
      scrubber.value = String(Math.round(initRelMs));
      document.getElementById("db3CurTimeLabel").textContent = `${(initRelMs / 1000).toFixed(1)}s`;
      document.getElementById("db3EndTimeLabel").textContent = `${(state.durationMs / 1000).toFixed(1)}s`;

      state.selectedLidars = new Set();
      const xt32s = (info.lidars || []).filter(t => t.name.includes("xt32"));
      const initLidars = xt32s.length ? xt32s : (info.lidars || []).slice(0, 2);
      initLidars.forEach(t => state.selectedLidars.add(t.name));

      state.camGroups = buildCamGroups(info.images || []);
      document.getElementById("db3CamModeBev").textContent = `BEV (${state.camGroups.bev.length})`;
      document.getElementById("db3CamModeSurround").textContent = `周视 (${state.camGroups.surround.length})`;
      document.getElementById("db3CamModeFisheye").textContent = `环视 (${state.camGroups.fisheye.length})`;

      const defaultMode = state.camGroups.bev.length ? "bev" : (state.camGroups.surround.length ? "surround" : "fisheye");
      state.camMode = defaultMode;
      document.querySelectorAll("#panel-db3 .cam-mode-btn").forEach((b) => {
        b.classList.toggle("active", b.dataset.camMode === defaultMode);
      });

      renderLidarChips();
      rebuildCamGrid();
      updateTelemetry(initRelMs);
      const shortName = db3Path.split("/").pop() || db3Path;
      setStatus(`${shortName} | ${info.duration_s}s | ${info.lidars.length}雷达 / ${info.images.length}相机${rangeHint}`);

      if (info.odoms && info.odoms.length) {
        fetch(`/api/db3/odom?db3_path=${encodeURIComponent(db3Path)}&topic=${encodeURIComponent(info.odoms[0].name)}&step_ms=100`)
          .then(r => r.json())
          .then(d => {
            state.odomSeries = d.series || [];
            updateTelemetry(state.curRelMs);
            if (state.frameMode === "world") {
              const p = getRenderVehiclePose();
              state.cam.targetX = p.x_m;
              state.cam.targetY = p.y_m;
            }
            renderLidarCanvas();
          })
          .catch(() => {});
      }

      requestLidarFrame(initRelMs);
      requestCameraFrame(initRelMs);
    } catch (err) {
      setStatus(`加载失败: ${err.message}`);
    }
  }

  function renderLidarChips() {
    const info = state.bagInfo;
    const lBox = document.getElementById("db3LidarChips");
    if (!info || !lBox) return;
    lBox.innerHTML = "";
    (info.lidars || []).forEach((t, idx) => {
      const color = LIDAR_PALETTE[idx % LIDAR_PALETTE.length];
      const chip = document.createElement("span");
      chip.className = "db3-chip" + (state.selectedLidars.has(t.name) ? " on" : "");
      chip.innerHTML = `<span class="db3-dot" style="background:${color}"></span>${shortTopic(t.name)} (${t.count})`;
      chip.onclick = () => {
        if (state.selectedLidars.has(t.name)) state.selectedLidars.delete(t.name);
        else state.selectedLidars.add(t.name);
        state.lastLidarSig = "";
        renderLidarChips();
        requestLidarFrame(state.curRelMs);
      };
      lBox.appendChild(chip);
    });
  }

  function rebuildCamGrid() {
    clearCamBlobUrls();
    const grid = document.getElementById("db3CamGrid");
    const cams = getActiveCamTopics();
    grid.className = "db3-cam-grid" + (cams.length <= 1 ? " cols-1" : (cams.length <= 4 ? " cols-2" : ""));
    grid.innerHTML = "";
    if (!cams.length) {
      grid.innerHTML = `<div class="db3-empty">当前数据包中无该分组的相机话题</div>`;
      return;
    }
    for (const topic of cams) {
      const card = document.createElement("div");
      card.className = "db3-cam-card";
      card.dataset.topic = topic;
      card.innerHTML = `<span class="db3-cam-label">${friendlyCamName(topic)}</span><img alt="${topic}" />`;
      card.onclick = () => {
        state.enlargedCam = (state.enlargedCam === topic) ? "" : topic;
        state.lastCamSig = "";
        rebuildCamGrid();
        requestCameraFrame(state.curRelMs);
      };
      grid.appendChild(card);
    }
  }

  function getPlayBounds() {
    if (state.onlyLidarRange && state.lidarRangeMs) {
      return [state.lidarRangeMs[0], state.lidarRangeMs[1]];
    }
    return [0, state.durationMs];
  }

  function togglePlay() {
    if (!state.bagInfo) return;
    if (state.playing) stopPlay();
    else startPlay();
  }

  function startPlay() {
    const [bStart, bEnd] = getPlayBounds();
    if (state.curRelMs < bStart || state.curRelMs >= bEnd) {
      state.curRelMs = bStart;
    }
    state.playing = true;
    state.lastRafTs = performance.now();
    state.lastTickPush = 0;
    const btn = document.getElementById("db3BtnPlay");
    btn.textContent = "⏸ 暂停";
    btn.classList.add("playing");
    state.rafId = requestAnimationFrame(tickPlay);
  }

  function stopPlay() {
    state.playing = false;
    if (state.rafId) cancelAnimationFrame(state.rafId);
    state.rafId = 0;
    const btn = document.getElementById("db3BtnPlay");
    if (btn) {
      btn.textContent = "▶ 播放";
      btn.classList.remove("playing");
    }
  }

  function tickPlay(now) {
    if (!state.playing || !state.bagInfo) return;
    const [bStart, bEnd] = getPlayBounds();
    const dt = Math.min(250, now - state.lastRafTs);
    state.lastRafTs = now;
    let nextMs = state.curRelMs + dt * state.speed;
    if (nextMs >= bEnd) {
      if (state.loop) nextMs = bStart;
      else {
        nextMs = bEnd;
        stopPlay();
      }
    }
    state.curRelMs = nextMs;
    document.getElementById("db3Scrubber").value = String(Math.round(nextMs));
    document.getElementById("db3CurTimeLabel").textContent = `${(nextMs / 1000).toFixed(1)}s`;
    updateTelemetry(nextMs);
    if (state.frameMode === "world" && state.odomSeries.length) renderLidarCanvas();

    if (now - state.lastTickPush >= 50) {
      state.lastTickPush = now;
      requestLidarFrame(nextMs);
      requestCameraFrame(nextMs);
    }
    if (state.playing) state.rafId = requestAnimationFrame(tickPlay);
  }

  function seekToMs(ms) {
    if (!state.bagInfo) return;
    const clamped = Math.max(0, Math.min(state.durationMs, ms));
    state.curRelMs = clamped;
    document.getElementById("db3Scrubber").value = String(Math.round(clamped));
    document.getElementById("db3CurTimeLabel").textContent = `${(clamped / 1000).toFixed(1)}s`;
    updateTelemetry(clamped);
    if (state.frameMode === "world" && state.odomSeries.length) renderLidarCanvas();
    requestLidarFrame(clamped);
    requestCameraFrame(clamped);
  }


  function updateTelemetry(relMs) {
    const el = document.getElementById("db3Telemetry");
    if (!el || !state.bagInfo) return;
    const epochMs = Number(state.bagInfo.start_epoch_ms || 0) + relMs;
    const timeStr = fmtBeijingFromEpochMs(epochMs);
    const s = state.odomSeries;
    if (!s || !s.length) {
      el.innerHTML = `<span>时间: ${timeStr}</span><span>车速: --</span><span>航向: --</span>`;
      return;
    }
    let lo = 0, hi = s.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (s[mid].rel_ms < relMs) lo = mid + 1;
      else hi = mid;
    }
    const o = s[lo];
    el.innerHTML = `
      <span>时间: ${timeStr}</span>
      <span>车速: ${o.speed.toFixed(2)} m/s (vx=${o.vx.toFixed(2)})</span>
      <span>航向: ${o.yaw_deg.toFixed(1)}°</span>
      <span>坐标: (${o.px.toFixed(6)}, ${o.py.toFixed(6)}, z=${o.pz.toFixed(2)})</span>
    `;
  }

  async function requestLidarFrame(relMs) {
    if (!state.bagInfo || !state.db3Path) return;
    if (state.lidarInflight) {
      state.lidarPendingMs = relMs;
      return;
    }
    const lidarTopics = Array.from(state.selectedLidars);
    if (!lidarTopics.length) {
      state.latestClouds = [];
      state.lastLidarSig = "";
      renderLidarCanvas();
      return;
    }
    state.lidarInflight = true;
    try {
      const url = `/api/db3/lidars?db3_path=${encodeURIComponent(state.db3Path)}&topics=${encodeURIComponent(lidarTopics.join(","))}&rel_ms=${encodeURIComponent(relMs.toFixed(1))}&max_points=${state.maxPoints}&prev_sig=${encodeURIComponent(state.lastLidarSig)}&max_gap_ms=1500`;
      const res = await fetch(url);
      if (res.status === 200) {
        const sig = res.headers.get("X-Frame-Sig") || "";
        const buf = await res.arrayBuffer();
        state.lastLidarSig = sig;
        state.latestClouds = parseLidarsBinary(buf);
        renderLidarCanvas();
      }
    } catch (_) {
    } finally {
      state.lidarInflight = false;
      if (state.lidarPendingMs !== null) {
        const next = state.lidarPendingMs;
        state.lidarPendingMs = null;
        requestLidarFrame(next);
      }
    }
  }

  async function requestCameraFrame(relMs) {
    if (state.camCollapsed || !state.bagInfo || !state.db3Path) return;
    if (state.camInflight) {
      state.camPendingMs = relMs;
      return;
    }
    const camTopics = getActiveCamTopics();
    if (!camTopics.length) return;
    state.camInflight = true;
    try {
      const url = `/api/db3/cameras_batch?db3_path=${encodeURIComponent(state.db3Path)}&topics=${encodeURIComponent(camTopics.join(","))}&rel_ms=${encodeURIComponent(relMs.toFixed(1))}&prev_sig=${encodeURIComponent(state.lastCamSig)}`;
      const res = await fetch(url);
      if (res.status === 200) {
        const sig = res.headers.get("X-Frame-Sig") || "";
        const buf = await res.arrayBuffer();
        state.lastCamSig = sig;
        applyCamerasBatch(buf);
      }
    } catch (_) {
    } finally {
      state.camInflight = false;
      if (state.camPendingMs !== null) {
        const next = state.camPendingMs;
        state.camPendingMs = null;
        requestCameraFrame(next);
      }
    }
  }

  function applyCamerasBatch(buf) {
    const dv = new DataView(buf);
    if (buf.byteLength < 4) return;
    let off = 0;
    const numCams = dv.getUint32(off, true);
    off += 4;
    const dec = new TextDecoder("utf-8");

    for (let i = 0; i < numCams; i++) {
      if (off + 4 > buf.byteLength) break;
      const nameLen = dv.getUint32(off, true);
      off += 4;
      const topic = dec.decode(new Uint8Array(buf, off, nameLen));
      off += nameLen + ((4 - (nameLen & 3)) & 3);

      const mimeCode = dv.getUint32(off, true);
      const frameIdx = dv.getUint32(off + 4, true);
      const totalFrames = dv.getUint32(off + 8, true);
      const actualTsS = dv.getFloat64(off + 12, true);
      const imgLen = dv.getUint32(off + 20, true);
      off += 24;

      const imgBytes = new Uint8Array(buf, off, imgLen);
      off += imgLen + ((4 - (imgLen & 3)) & 3);

      const card = document.querySelector(`#db3CamGrid .db3-cam-card[data-topic="${CSS.escape(topic)}"]`);
      if (!card) continue;
      const img = card.querySelector("img");
      const lbl = card.querySelector(".db3-cam-label");
      if (lbl) {
        lbl.textContent = `${friendlyCamName(topic)} · #${frameIdx + 1}/${totalFrames} · ${fmtBeijingFromEpochMs(actualTsS * 1000)}`;
      }
      if (img) {
        const blob = new Blob([imgBytes], { type: mimeCode === 1 ? "image/png" : "image/jpeg" });
        const newUrl = URL.createObjectURL(blob);
        const oldUrl = state.camBlobUrls.get(topic);
        state.camBlobUrls.set(topic, newUrl);
        img.onload = () => {
          if (oldUrl) {
            try { URL.revokeObjectURL(oldUrl); } catch (_) {}
          }
        };
        img.src = newUrl;
      }
    }
  }

  function parseLidarsBinary(buf) {
    const dv = new DataView(buf);
    if (buf.byteLength < 4) return [];
    let off = 0;
    const numClouds = dv.getUint32(off, true);
    off += 4;
    const dec = new TextDecoder("utf-8");
    const clouds = [];

    for (let i = 0; i < numClouds; i++) {
      if (off + 4 > buf.byteLength) break;
      const nameLen = dv.getUint32(off, true);
      off += 4;
      const name = dec.decode(new Uint8Array(buf, off, nameLen));
      off += nameLen + ((4 - (nameLen & 3)) & 3);

      const numPts = dv.getUint32(off, true);
      const frameType = dv.getUint32(off + 4, true);
      const frameIdx = dv.getUint32(off + 8, true);
      const totalFrames = dv.getUint32(off + 12, true);
      const actualTsS = dv.getFloat64(off + 16, true);
      off += 24;

      const byteLen = numPts * 16;
      const pts = new Float32Array(buf, off, numPts * 4);
      off += byteLen;
      clouds.push({ name, numPts, frameType, frameIdx, totalFrames, actualTsS, pts });
    }
    return clouds;
  }

  function colorForHeight(z) {
    const t = Math.max(0, Math.min(1, (z + 0.5) / 6.0));
    const r = Math.round(Math.min(255, Math.max(0, 510 * (t - 0.5))));
    const g = Math.round(255 * (1 - Math.abs(2 * t - 1)));
    const b = Math.round(Math.min(255, Math.max(0, 510 * (0.5 - t))));
    return `rgb(${r},${g},${b})`;
  }

  function updateLidarNotice() {
    const notice = document.getElementById("db3LidarNotice");
    const txt = document.getElementById("db3LidarNoticeText");
    if (!notice || !txt) return;

    if (state.bagInfo && state.selectedLidars.size > 0 && state.latestClouds.length === 0 && state.lidarRangeMs) {
      const [ls, le] = state.lidarRangeMs;
      const s0 = fmtBeijingFromEpochMs(Number(state.bagInfo.start_epoch_ms || 0) + ls);
      const s1 = fmtBeijingFromEpochMs(Number(state.bagInfo.start_epoch_ms || 0) + le);
      txt.textContent = `当前时刻 (${(state.curRelMs / 1000).toFixed(1)}s) 无激光雷达录包数据\n本包点云有效区间：${(ls / 1000).toFixed(1)}s ~ ${(le / 1000).toFixed(1)}s (${s0} ~ ${s1})`;
      notice.style.display = "block";
    } else {
      notice.style.display = "none";
    }
  }

  function getPoseAtRelMs(relMs) {
    const s = state.odomSeries;
    if (!s || !s.length) return { x_m: 0, y_m: 0, z_m: 0, rel_yaw: 0 };
    if (relMs <= s[0].rel_ms) return s[0];
    const last = s[s.length - 1];
    if (relMs >= last.rel_ms) return last;

    let lo = 0, hi = s.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (s[mid].rel_ms < relMs) lo = mid + 1;
      else hi = mid;
    }
    const a = s[lo - 1], b = s[lo];
    const span = b.rel_ms - a.rel_ms;
    const t = span > 1e-6 ? Math.max(0, Math.min(1, (relMs - a.rel_ms) / span)) : 0;
    let dyaw = (b.rel_yaw || 0) - (a.rel_yaw || 0);
    while (dyaw > Math.PI) dyaw -= 2 * Math.PI;
    while (dyaw < -Math.PI) dyaw += 2 * Math.PI;
    return {
      x_m: (a.x_m || 0) + ((b.x_m || 0) - (a.x_m || 0)) * t,
      y_m: (a.y_m || 0) + ((b.y_m || 0) - (a.y_m || 0)) * t,
      z_m: (a.z_m || 0) + ((b.z_m || 0) - (a.z_m || 0)) * t,
      rel_yaw: (a.rel_yaw || 0) + dyaw * t,
    };
  }

  function getRenderVehiclePose() {
    if (state.frameMode === "world" && state.odomSeries.length) {
      return getPoseAtRelMs(state.curRelMs);
    }
    return { x_m: 0, y_m: 0, z_m: 0, rel_yaw: 0 };
  }

  function drawVehicle3DBox(ctx, project, pose, vcfg) {
    const px = pose.x_m || 0, py = pose.y_m || 0;
    const cy = Math.cos(pose.rel_yaw || 0), sy = Math.sin(pose.rel_yaw || 0);
    const toWorld = (lx, ly, lz) => [px + lx * cy - ly * sy, py + lx * sy + ly * cy, lz];
    const seg = (a, b) => {
      const pa = project(a[0], a[1], a[2]), pb = project(b[0], b[1], b[2]);
      if (pa && pb) { ctx.moveTo(pa[0], pa[1]); ctx.lineTo(pb[0], pb[1]); }
    };

    const drawBox = (fx, rx, hw, h, bottomColor, topColor) => {
      const b0 = toWorld(rx, -hw, 0), b1 = toWorld(fx, -hw, 0), b2 = toWorld(fx, hw, 0), b3 = toWorld(rx, hw, 0);
      const t0 = toWorld(rx, -hw, h), t1 = toWorld(fx, -hw, h), t2 = toWorld(fx, hw, h), t3 = toWorld(rx, hw, h);

      ctx.strokeStyle = bottomColor;
      ctx.lineWidth = 1.8;
      ctx.beginPath();
      seg(b0, b1); seg(b1, b2); seg(b2, b3); seg(b3, b0);
      ctx.stroke();

      ctx.strokeStyle = topColor;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      seg(t0, t1); seg(t1, t2); seg(t2, t3); seg(t3, t0);
      seg(b0, t0); seg(b1, t1); seg(b2, t2); seg(b3, t3);
      ctx.stroke();
      return { b1, b2, t1, t2 };
    };

    if (vcfg) {
      // 有挂车段时分色绘制：天蓝色挂车板 + 琥珀黄色牵引车头；单车体直接画整车框
      if (vcfg.trailer) {
        drawBox(
          vcfg.trailer.front_x,
          vcfg.trailer.rear_x,
          vcfg.trailer.half_width,
          vcfg.trailer.height,
          "#38bdf8",
          "rgba(56, 189, 248, 0.55)"
        );
      }

      const main = vcfg.tractor || vcfg;
      const frontFace = drawBox(
        main.front_x,
        main.rear_x,
        main.half_width,
        main.height,
        "#f59e0b",
        "rgba(250, 204, 21, 0.72)"
      );

      // 车头前脸交叉线与前进方向箭头
      ctx.strokeStyle = "#fb923c";
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      seg(frontFace.b1, frontFace.t2);
      seg(frontFace.b2, frontFace.t1);
      const fx = main.front_x;
      const headBase = toWorld(fx, 0, 0.4);
      const tip = toWorld(fx + 2.2, 0, 0.4);
      const wingL = toWorld(fx + 1.2, 0.75, 0.4);
      const wingR = toWorld(fx + 1.2, -0.75, 0.4);
      seg(headBase, tip); seg(tip, wingL); seg(tip, wingR);
      ctx.stroke();
    }

    // 随车原点 XYZ 坐标轴（红X前 绿Y左 蓝Z上）
    const o = toWorld(0, 0, 0.05);
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = "#ef4444"; ctx.beginPath(); seg(o, toWorld(4.5, 0, 0.05)); ctx.stroke();
    ctx.strokeStyle = "#22c55e"; ctx.beginPath(); seg(o, toWorld(0, 4.5, 0.05)); ctx.stroke();
    ctx.strokeStyle = "#3b82f6"; ctx.beginPath(); seg(o, toWorld(0, 0, 3.2)); ctx.stroke();
  }

  function renderLidarCanvas() {
    const canvas = document.getElementById("db3LidarCanvas");
    if (!canvas) return;
    const wrap = canvas.parentElement;
    const w = Math.max(100, wrap.clientWidth);
    const h = Math.max(100, wrap.clientHeight);
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = "#020617";
    ctx.fillRect(0, 0, w, h);

    const { yaw, pitch, dist, targetX, targetY, targetZ } = state.cam;
    const cy = Math.cos(yaw), sy = Math.sin(yaw);
    const cp = Math.cos(pitch), sp = Math.sin(pitch);
    const ux = cp * cy, uy = cp * sy, uz = sp;
    const rxVec = -sy, ryVec = cy;
    const upX = -sp * cy, upY = -sp * sy, upZ = cp;
    const fov = Math.min(w, h) * 1.05;
    const cx0 = w * 0.5, cy0 = h * 0.5;

    function project(wx, wy, wz) {
      const dx = wx - targetX;
      const dy = wy - targetY;
      const dz = wz - targetZ;
      const depth = dist - (dx * ux + dy * uy + dz * uz);
      if (depth <= 0.4) return null;
      const sx = dx * rxVec + dy * ryVec;
      const syVal = dx * upX + dy * upY + dz * upZ;
      const k = fov / depth;
      return [cx0 + sx * k, cy0 - syVal * k];
    }

    const useWorld = state.frameMode === "world" && state.odomSeries.length > 0;
    const curPose = getRenderVehiclePose();

    // 1. 地面 5m 网格（围绕当前观察中心铺开，支持车辆长距离行驶）
    const gx0 = Math.round(targetX / 5) * 5;
    const gy0 = Math.round(targetY / 5) * 5;
    ctx.strokeStyle = "#1e293b";
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let g = -35; g <= 35; g += 5) {
      const a1 = project(gx0 + g, gy0 - 35, 0), a2 = project(gx0 + g, gy0 + 35, 0);
      if (a1 && a2) { ctx.moveTo(a1[0], a1[1]); ctx.lineTo(a2[0], a2[1]); }
      const b1 = project(gx0 - 35, gy0 + g, 0), b2 = project(gx0 + 35, gy0 + g, 0);
      if (b1 && b2) { ctx.moveTo(b1[0], b1[1]); ctx.lineTo(b2[0], b2[1]); }
    }
    ctx.stroke();

    // 2. 世界视角下绘制整段行驶轨迹线（淡绿全轨迹 + 亮绿已行驶段）
    if (useWorld && state.odomSeries.length >= 2) {
      ctx.strokeStyle = "rgba(16, 185, 129, 0.38)";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      let started = false;
      for (const o of state.odomSeries) {
        const p = project(o.x_m || 0, o.y_m || 0, 0.08);
        if (!p) { started = false; continue; }
        if (!started) { ctx.moveTo(p[0], p[1]); started = true; }
        else ctx.lineTo(p[0], p[1]);
      }
      ctx.stroke();

      ctx.strokeStyle = "#34d399";
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      started = false;
      for (const o of state.odomSeries) {
        if (o.rel_ms > state.curRelMs) break;
        const p = project(o.x_m || 0, o.y_m || 0, 0.1);
        if (!p) { started = false; continue; }
        if (!started) { ctx.moveTo(p[0], p[1]); started = true; }
        else ctx.lineTo(p[0], p[1]);
      }
      const pCur = project(curPose.x_m, curPose.y_m, 0.1);
      if (started && pCur) ctx.lineTo(pCur[0], pCur[1]);
      ctx.stroke();
    }

    // 3. 仅在加载 .db3 后按包内实车参数绘制车体框（未加载时保持空白网格）
    if (state.bagInfo) {
      drawVehicle3DBox(ctx, project, curPose, state.bagInfo.vehicle_config || null);
    }

    // 4. 渲染实时点云（世界视角下按对应雷达帧时刻的位姿转到世界坐标系）
    const allLidars = (state.bagInfo && state.bagInfo.lidars) ? state.bagInfo.lidars.map(x => x.name) : [];
    const startEpochMs = state.bagInfo ? Number(state.bagInfo.start_epoch_ms || 0) : 0;
    let totalPts = 0;

    for (const cloud of state.latestClouds) {
      totalPts += cloud.numPts;
      const pts = cloud.pts;
      const cIdx = Math.max(0, allLidars.indexOf(cloud.name));
      const baseColor = LIDAR_PALETTE[cIdx % LIDAR_PALETTE.length];

      const transformWorld = useWorld && cloud.frameType === 1;
      let ox = 0, oy = 0, oc = 1, os = 0;
      if (transformWorld) {
        const cPose = getPoseAtRelMs(cloud.actualTsS * 1000 - startEpochMs);
        ox = cPose.x_m || 0;
        oy = cPose.y_m || 0;
        oc = Math.cos(cPose.rel_yaw || 0);
        os = Math.sin(cPose.rel_yaw || 0);
      }

      if (state.colorMode === "sensor") {
        ctx.fillStyle = baseColor;
        for (let i = 0; i < pts.length; i += 4) {
          const lx = pts[i], ly = pts[i + 1], lz = pts[i + 2];
          const p = transformWorld
            ? project(ox + lx * oc - ly * os, oy + lx * os + ly * oc, lz)
            : project(lx, ly, lz);
          if (p && p[0] >= 0 && p[0] <= w && p[1] >= 0 && p[1] <= h) {
            ctx.fillRect(p[0], p[1], 1.8, 1.8);
          }
        }
      } else {
        const buckets = Array.from({ length: 12 }, () => []);
        for (let i = 0; i < pts.length; i += 4) {
          const lx = pts[i], ly = pts[i + 1], lz = pts[i + 2];
          const p = transformWorld
            ? project(ox + lx * oc - ly * os, oy + lx * os + ly * oc, lz)
            : project(lx, ly, lz);
          if (!p || p[0] < 0 || p[0] > w || p[1] < 0 || p[1] > h) continue;
          const t = state.colorMode === "height"
            ? Math.max(0, Math.min(0.999, (lz + 0.5) / 6.5))
            : Math.max(0, Math.min(0.999, pts[i + 3] / 120.0));
          buckets[(t * 12) | 0].push(p[0], p[1]);
        }
        for (let b = 0; b < 12; b++) {
          const arr = buckets[b];
          if (!arr.length) continue;
          ctx.fillStyle = colorForHeight(-0.5 + (b / 11) * 6.0);
          for (let j = 0; j < arr.length; j += 2) {
            ctx.fillRect(arr[j], arr[j + 1], 1.8, 1.8);
          }
        }
      }
    }

    updateLidarNotice();

    const hud = document.getElementById("db3LidarHud");
    if (hud) {
      const c0 = state.latestClouds[0];
      const frameInfo = !state.bagInfo
        ? "未加载点云"
        : (c0
          ? `帧 #${c0.frameIdx + 1}/${c0.totalFrames} (${fmtBeijingFromEpochMs(c0.actualTsS * 1000)})`
          : "当前时段无点云");
      const modeTag = useWorld ? "世界视角(车动)" : "自车视角(车静)";
      const vc = state.bagInfo && state.bagInfo.vehicle_config;
      const vehTag = vc ? ` | 实车 ${vc.length}×${vc.width}×${vc.height}m` : "";
      hud.textContent = `${modeTag}${vehTag} | 点云: ${state.latestClouds.length}路/${totalPts}点 | ${frameInfo} | 仰角 ${(pitch * 180 / Math.PI).toFixed(0)}°`;
    }
  }

  window.Db3Player = {
    refreshAndSelect: async function (db3Path, switchToTab) {
      if (!state.mounted) mountUI();
      if (switchToTab) {
        const tabEl = document.getElementById("tab-db3");
        if (tabEl && typeof window.switchTab === "function") {
          window.switchTab("db3", tabEl);
        }
      }
      if (db3Path) {
        state.syncedLogDir = getCurrentLogDir();
        await loadBag(db3Path);
      }
    },
    onLogDirLoaded: async function (logDir, syncDb3, hintJiraId) {
      if (!state.mounted) mountUI();
      state.syncedLogDir = (logDir || "").trim();
      if (!syncDb3) {
        resetPlayerView("未勾选同步 .db3（可在「选择文件夹」勾选同步 db3，或点击「上传 .db3」）");
        return;
      }
      await loadDb3FromIssueDir(state.syncedLogDir, hintJiraId);
    },
    reset: function (statusText, logDir) {
      if (!state.mounted) mountUI();
      if (typeof logDir === "string") {
        state.syncedLogDir = logDir.trim();
      }
      resetPlayerView(statusText || "未加载 .db3（请点击「上传 .db3」或通过「拉取JIRA单」下载）");
    },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountUI);
  } else {
    mountUI();
  }
})();
