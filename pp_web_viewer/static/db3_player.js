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
    files: [],
    bagInfo: null,
    db3Path: "",
    selectedLidars: new Set(),
    camGroups: { bev: [], surround: [], fisheye: [] },
    camMode: "bev",
    enlargedCam: "",
    camBlobUrls: new Map(),
    odomSeries: [],
    curRelMs: 0,
    durationMs: 0,
    lidarRangeMs: null, // [startMs, endMs]
    onlyLidarRange: false,
    playing: false,
    speed: 1.0,
    loop: true,
    colorMode: "sensor",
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
      /* 与前 3 个彩色页签保持一致的视觉样式（翡翠绿主题） */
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
      .db3-bar {
        display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
        padding: 8px 12px; background: #111827; border-bottom: 1px solid #1f2937; font-size: 12px;
      }
      .db3-bar select, .db3-bar button {
        background: #1e293b; color: #f1f5f9; border: 1px solid #334155;
        border-radius: 5px; padding: 4px 9px; font-size: 12px; cursor: pointer;
      }
      .db3-bar button:hover { background: #334155; }
      .db3-bar button.primary { background: #2563eb; border-color: #3b82f6; }
      .db3-bar button.primary:hover { background: #1d4ed8; }
      .db3-bar button.emerald { background: #059669; border-color: #10b981; }
      .db3-bar button.emerald:hover { background: #047857; }
      .db3-bar button.danger { background: #7f1d1d; border-color: #991b1b; }
      .db3-bar .db3-status { margin-left: auto; color: #94a3b8; font-family: monospace; }
      .db3-main {
        flex: 1; min-height: 0; display: grid; grid-template-columns: 1.05fr 1.1fr; gap: 8px; padding: 8px;
        overflow: hidden;
      }
      .db3-pane {
        display: flex; flex-direction: column; min-height: 0; background: #0f172a;
        border: 1px solid #1e293b; border-radius: 6px; overflow: hidden;
      }
      .db3-pane-head {
        display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
        padding: 6px 10px; background: #1e293b; border-bottom: 1px solid #334155; font-size: 12px;
      }
      .db3-pane-head strong { color: #f8fafc; margin-right: 4px; }
      .db3-pane-head button, .db3-pane-head select {
        background: #0f172a; color: #e2e8f0; border: 1px solid #475569;
        border-radius: 4px; padding: 3px 9px; font-size: 12px; cursor: pointer;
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
        padding: 12px 16px; text-align: center; color: #e2e8f0; font-size: 12px;
        display: none; flex-direction: column; align-items: center; gap: 8px; max-width: 85%;
      }
      .db3-lidar-notice button {
        background: #059669; color: #fff; border: 1px solid #10b981;
        border-radius: 5px; padding: 4px 12px; font-size: 12px; cursor: pointer;
      }
      .db3-lidar-notice button:hover { background: #047857; }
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

  function mountUI() {
    if (state.mounted) return;
    const firstTab = document.querySelector(".tab");
    const logPanel = document.getElementById("panel-log") || document.querySelector(".panel:last-of-type");
    if (!firstTab || !logPanel) return;

    injectStyles();

    const tabEl = document.createElement("div");
    tabEl.className = "tab";
    tabEl.id = "tab-db3";
    tabEl.textContent = "4. DB3 播包回放";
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
      <div class="db3-bar">
        <label style="color:#94a3b8">数据包 (workspace/.db3):</label>
        <select id="db3FileSelect" style="min-width:250px;max-width:400px"></select>
        <button type="button" id="db3BtnRefresh">刷新列表</button>
        <button type="button" id="db3BtnUpload" class="primary">上传 .db3</button>
        <input type="file" id="db3FileInput" accept=".db3" style="display:none" />
        <button type="button" id="db3BtnLink">关联本地 .db3</button>
        <button type="button" id="db3BtnJumpLidar" class="emerald" style="display:none">跳至点云有效段</button>
        <button type="button" id="db3BtnAlignTask">对齐当前任务时间</button>
        <button type="button" id="db3BtnDelete" class="danger">移除</button>
        <span class="db3-status" id="db3StatusText">就绪（存放目录: workspace/.db3）</span>
      </div>

      <div class="db3-main">
        <div class="db3-pane">
          <div class="db3-pane-head">
            <strong>3D 激光雷达点云</strong>
            <select id="db3ColorMode">
              <option value="sensor">按雷达着色</option>
              <option value="height">按高度(Z)着色</option>
              <option value="intensity">按强度着色</option>
            </select>
            <button type="button" id="db3ViewTop">俯视(BEV)</button>
            <button type="button" id="db3View3D">3D高位</button>
            <button type="button" id="db3ViewChase">后跟视角</button>
            <button type="button" id="db3ViewReset">重置</button>
          </div>
          <div class="db3-topic-chips" id="db3LidarChips"></div>
          <div class="db3-canvas-wrap">
            <canvas id="db3LidarCanvas"></canvas>
            <div class="db3-lidar-notice" id="db3LidarNotice">
              <div id="db3LidarNoticeText">当前时刻无激光雷达数据</div>
              <button type="button" id="db3NoticeJumpBtn">立即跳至点云有效段</button>
            </div>
            <div class="db3-canvas-hud" id="db3LidarHud">左键旋转 | 右键平移 | 滚轮缩放</div>
          </div>
        </div>

        <div class="db3-pane">
          <div class="db3-pane-head">
            <strong>摄像头同步画面</strong>
            <button type="button" class="cam-mode-btn active" data-cam-mode="bev" id="db3CamModeBev">BEV</button>
            <button type="button" class="cam-mode-btn" data-cam-mode="surround" id="db3CamModeSurround">周视</button>
            <button type="button" class="cam-mode-btn" data-cam-mode="fisheye" id="db3CamModeFisheye">环视</button>
            <span style="margin-left:auto;color:#94a3b8;font-size:11px">点击单画面可放大 / 还原</span>
          </div>
          <div class="db3-cam-grid cols-1" id="db3CamGrid">
            <div class="db3-empty">请在顶部选择、上传或关联本地 .db3 文件</div>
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
            <input type="checkbox" id="db3LoopChk" checked />循环
          </label>
          <label style="display:inline-flex;align-items:center;gap:4px;color:#34d399;cursor:pointer" title="仅在雷达有录包的时间段内循环播放">
            <input type="checkbox" id="db3OnlyLidarChk" />仅播点云段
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
    if (el) el.textContent = msg;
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

  function jumpToLidarStart() {
    if (!state.lidarRangeMs) return;
    seekToMs(state.lidarRangeMs[0]);
  }

  function bindEvents() {
    document.getElementById("db3BtnRefresh").onclick = () => refreshFileList(false);
    document.getElementById("db3FileSelect").onchange = (e) => {
      if (e.target.value) loadBag(e.target.value);
    };

    document.querySelectorAll("#panel-db3 .cam-mode-btn").forEach((btn) => {
      btn.onclick = () => setCamMode(btn.dataset.camMode);
    });

    const fileInput = document.getElementById("db3FileInput");
    document.getElementById("db3BtnUpload").onclick = () => fileInput.click();
    fileInput.onchange = async () => {
      const f = fileInput.files && fileInput.files[0];
      if (!f) return;
      fileInput.value = "";
      setStatus(`正在上传 ${f.name} 到 workspace/.db3 ...`);
      try {
        const fd = new FormData();
        fd.append("file", f);
        const res = await fetch("/api/db3/upload", { method: "POST", body: fd });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.statusText);
        setStatus(`上传完成: ${data.name}`);
        await refreshFileList(false, data.path);
      } catch (err) {
        setStatus(`上传失败: ${err.message}`);
      }
    };

    document.getElementById("db3BtnLink").onclick = async () => {
      const src = window.prompt(
        "输入本机 .db3 文件或所在目录路径（以软链接方式秒级挂载到 workspace/.db3，不占额外磁盘）:",
        "/home/uto/analysis_log/db3"
      );
      if (!src || !src.trim()) return;
      setStatus("正在关联本地 .db3 ...");
      try {
        const res = await fetch("/api/db3/link_local", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ source_path: src.trim() }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.statusText);
        const firstPath = data.linked && data.linked[0] ? data.linked[0].path : "";
        setStatus(`已关联 ${data.count} 个 .db3 文件`);
        await refreshFileList(false, firstPath);
      } catch (err) {
        setStatus(`关联失败: ${err.message}`);
      }
    };

    document.getElementById("db3BtnDelete").onclick = async () => {
      if (!state.db3Path) return;
      if (!window.confirm(`确认从 workspace/.db3 移除当前文件/软链接？\n${state.db3Path}\n（软链接不会删除原始文件）`)) return;
      try {
        stopPlay();
        const res = await fetch(`/api/db3/file?path=${encodeURIComponent(state.db3Path)}`, { method: "DELETE" });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.statusText);
        state.db3Path = "";
        state.bagInfo = null;
        setStatus("已移除");
        await refreshFileList(false);
      } catch (err) {
        setStatus(`移除失败: ${err.message}`);
      }
    };

    document.getElementById("db3BtnJumpLidar").onclick = jumpToLidarStart;
    document.getElementById("db3NoticeJumpBtn").onclick = jumpToLidarStart;
    document.getElementById("db3BtnAlignTask").onclick = alignToCurrentTask;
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
    document.getElementById("db3Scrubber").oninput = (e) => {
      seekToMs(parseFloat(e.target.value) || 0);
    };

    document.getElementById("db3ViewTop").onclick = () => {
      state.cam = { yaw: Math.PI, pitch: 1.55, dist: 46, targetX: 0, targetY: 0, targetZ: 0 };
      renderLidarCanvas();
    };
    document.getElementById("db3View3D").onclick = () => {
      state.cam = Object.assign({}, DEFAULT_CAM_3D);
      renderLidarCanvas();
    };
    document.getElementById("db3ViewChase").onclick = () => {
      state.cam = { yaw: Math.PI, pitch: 0.30, dist: 28, targetX: 2, targetY: 0, targetZ: 3.0 };
      renderLidarCanvas();
    };
    document.getElementById("db3ViewReset").onclick = () => {
      state.cam = Object.assign({}, DEFAULT_CAM_3D);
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

  async function onActivate() {
    if (!state.files.length) {
      await refreshFileList(true);
    } else {
      renderLidarCanvas();
    }
  }

  async function refreshFileList(autoLoadFirst, preferPath) {
    try {
      const res = await fetch("/api/db3/files");
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || res.statusText);
      state.files = data.files || [];
      const sel = document.getElementById("db3FileSelect");
      sel.innerHTML = "";
      if (!state.files.length) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "（workspace/.db3 暂无文件，请上传或点击「关联本地 .db3」）";
        sel.appendChild(opt);
        setStatus("workspace/.db3 为空");
        return;
      }
      for (const f of state.files) {
        const opt = document.createElement("option");
        opt.value = f.path;
        opt.textContent = `${f.name} (${f.size_mb} MB${f.is_symlink ? " · 软链" : ""})`;
        sel.appendChild(opt);
      }
      const target = preferPath || (state.db3Path && state.files.some(f => f.path === state.db3Path) ? state.db3Path : (autoLoadFirst ? state.files[0].path : ""));
      if (target) {
        sel.value = target;
        await loadBag(target);
      }
    } catch (err) {
      setStatus(`列表加载失败: ${err.message}`);
    }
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

      // 渲染进度条上的绿色点云有效区间提示条
      const bandEl = document.getElementById("db3LidarBand");
      const jumpBtn = document.getElementById("db3BtnJumpLidar");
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

        const isPartialLidar = ls > 2000 || (state.durationMs - le) > 2000;
        jumpBtn.style.display = isPartialLidar ? "inline-block" : "none";
        jumpBtn.textContent = `跳至点云段 (${(ls / 1000).toFixed(1)}s~${(le / 1000).toFixed(1)}s)`;

        if (isPartialLidar) {
          initRelMs = ls;
          state.onlyLidarRange = true;
          onlyChk.checked = true;
          rangeHint = ` | 点云仅录 ${(ls / 1000).toFixed(1)}s~${(le / 1000).toFixed(1)}s（已定位起点）`;
        } else {
          state.onlyLidarRange = false;
          onlyChk.checked = false;
        }
      } else {
        bandEl.style.display = "none";
        jumpBtn.style.display = "none";
        state.onlyLidarRange = false;
        onlyChk.checked = false;
      }

      state.curRelMs = initRelMs;
      const scrubber = document.getElementById("db3Scrubber");
      scrubber.max = String(Math.max(100, state.durationMs));
      scrubber.value = String(Math.round(initRelMs));
      document.getElementById("db3CurTimeLabel").textContent = `${(initRelMs / 1000).toFixed(1)}s`;
      document.getElementById("db3EndTimeLabel").textContent = `${(state.durationMs / 1000).toFixed(1)}s`;

      // 默认选中 2 颗 XT32（若无则选前 2 颗）
      state.selectedLidars = new Set();
      const xt32s = (info.lidars || []).filter(t => t.name.includes("xt32"));
      const initLidars = xt32s.length ? xt32s : (info.lidars || []).slice(0, 2);
      initLidars.forEach(t => state.selectedLidars.add(t.name));

      // 构建 BEV / 周视 / 环视三组相机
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
      setStatus(`已加载: ${info.duration_s}s | ${info.lidars.length}雷达 / ${info.images.length}相机${rangeHint}`);

      if (info.odoms && info.odoms.length) {
        fetch(`/api/db3/odom?db3_path=${encodeURIComponent(db3Path)}&topic=${encodeURIComponent(info.odoms[0].name)}&step_ms=200`)
          .then(r => r.json())
          .then(d => {
            state.odomSeries = d.series || [];
            updateTelemetry(state.curRelMs);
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

    // 20 Hz 实时追帧，匹配 10 Hz 激光雷达流畅变化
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
    requestLidarFrame(clamped);
    requestCameraFrame(clamped);
  }

  function alignToCurrentTask() {
    if (!state.bagInfo) return;
    const task = (typeof window.currentTask !== "undefined") ? window.currentTask : null;
    if (!task || !task.task_begin_time) {
      setStatus("左侧尚未选中包含开始时间的精停任务");
      return;
    }
    const m = String(task.task_begin_time).match(/(\d{4})-(\d{2})-(\d{2})[- T](\d{2}):(\d{2}):(\d{2})/);
    if (!m) {
      setStatus(`无法解析任务时间: ${task.task_begin_time}`);
      return;
    }
    const utcMs = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4] - 8, +m[5], +m[6]);
    const relMs = utcMs - Number(state.bagInfo.start_epoch_ms || 0);
    if (relMs < 0 || relMs > state.durationMs) {
      setStatus(`任务时间 ${task.task_begin_time} 不在当前 .db3 时间范围内`);
      return;
    }
    seekToMs(relMs);
    setStatus(`已定位到任务 #${task.task_seq} 开始时刻 (${task.task_begin_time})`);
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
    if (!state.bagInfo || !state.db3Path) return;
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
    const btn = document.getElementById("db3NoticeJumpBtn");
    if (!notice || !txt) return;

    if (state.bagInfo && state.selectedLidars.size > 0 && state.latestClouds.length === 0 && state.lidarRangeMs) {
      const [ls, le] = state.lidarRangeMs;
      const s0 = fmtBeijingFromEpochMs(Number(state.bagInfo.start_epoch_ms || 0) + ls);
      const s1 = fmtBeijingFromEpochMs(Number(state.bagInfo.start_epoch_ms || 0) + le);
      txt.textContent = `当前时刻 (${(state.curRelMs / 1000).toFixed(1)}s) 无激光雷达录包数据\n本包点云有效区间：${(ls / 1000).toFixed(1)}s ~ ${(le / 1000).toFixed(1)}s (${s0} ~ ${s1})`;
      txt.style.whiteSpace = "pre-line";
      btn.style.display = "inline-block";
      notice.style.display = "flex";
    } else {
      notice.style.display = "none";
    }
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

    ctx.strokeStyle = "#1e293b";
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let g = -30; g <= 30; g += 5) {
      const a1 = project(g, -30, 0), a2 = project(g, 30, 0);
      if (a1 && a2) { ctx.moveTo(a1[0], a1[1]); ctx.lineTo(a2[0], a2[1]); }
      const b1 = project(-30, g, 0), b2 = project(30, g, 0);
      if (b1 && b2) { ctx.moveTo(b1[0], b1[1]); ctx.lineTo(b2[0], b2[1]); }
    }
    ctx.stroke();

    ctx.strokeStyle = "#f59e0b";
    ctx.lineWidth = 1.6;
    const box = [[-7.5, -1.4, 0], [7.5, -1.4, 0], [7.5, 1.4, 0], [-7.5, 1.4, 0]];
    ctx.beginPath();
    box.forEach((pt, idx) => {
      const p = project(pt[0], pt[1], pt[2]);
      if (!p) return;
      if (idx === 0) ctx.moveTo(p[0], p[1]);
      else ctx.lineTo(p[0], p[1]);
    });
    const p0 = project(box[0][0], box[0][1], box[0][2]);
    if (p0) ctx.lineTo(p0[0], p0[1]);
    ctx.stroke();

    const origin = project(0, 0, 0);
    const xEnd = project(6, 0, 0), yEnd = project(0, 6, 0), zEnd = project(0, 0, 4);
    if (origin && xEnd) { ctx.strokeStyle = "#ef4444"; ctx.beginPath(); ctx.moveTo(origin[0], origin[1]); ctx.lineTo(xEnd[0], xEnd[1]); ctx.stroke(); }
    if (origin && yEnd) { ctx.strokeStyle = "#22c55e"; ctx.beginPath(); ctx.moveTo(origin[0], origin[1]); ctx.lineTo(yEnd[0], yEnd[1]); ctx.stroke(); }
    if (origin && zEnd) { ctx.strokeStyle = "#3b82f6"; ctx.beginPath(); ctx.moveTo(origin[0], origin[1]); ctx.lineTo(zEnd[0], zEnd[1]); ctx.stroke(); }

    const allLidars = (state.bagInfo && state.bagInfo.lidars) ? state.bagInfo.lidars.map(x => x.name) : [];
    let totalPts = 0;

    for (const cloud of state.latestClouds) {
      totalPts += cloud.numPts;
      const pts = cloud.pts;
      const cIdx = Math.max(0, allLidars.indexOf(cloud.name));
      const baseColor = LIDAR_PALETTE[cIdx % LIDAR_PALETTE.length];

      if (state.colorMode === "sensor") {
        ctx.fillStyle = baseColor;
        for (let i = 0; i < pts.length; i += 4) {
          const p = project(pts[i], pts[i + 1], pts[i + 2]);
          if (p && p[0] >= 0 && p[0] <= w && p[1] >= 0 && p[1] <= h) {
            ctx.fillRect(p[0], p[1], 1.8, 1.8);
          }
        }
      } else {
        const buckets = Array.from({ length: 12 }, () => []);
        for (let i = 0; i < pts.length; i += 4) {
          const p = project(pts[i], pts[i + 1], pts[i + 2]);
          if (!p || p[0] < 0 || p[0] > w || p[1] < 0 || p[1] > h) continue;
          const t = state.colorMode === "height"
            ? Math.max(0, Math.min(0.999, (pts[i + 2] + 0.5) / 6.5))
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
      const frameInfo = c0
        ? `帧 #${c0.frameIdx + 1}/${c0.totalFrames} (${fmtBeijingFromEpochMs(c0.actualTsS * 1000)})`
        : "当前时段无点云";
      hud.textContent = `点云: ${state.latestClouds.length}路/${totalPts}点 | ${frameInfo} | 仰角 ${(pitch * 180 / Math.PI).toFixed(0)}° | 高度Z=${targetZ.toFixed(1)}m`;
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountUI);
  } else {
    mountUI();
  }
})();
