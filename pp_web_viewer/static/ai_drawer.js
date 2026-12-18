(function () {
  const STORAGE_MODEL_KEY = "pp_ai_model";
  const STORAGE_OPEN_KEY = "pp_ai_drawer_open";

  const state = {
    open: localStorage.getItem(STORAGE_OPEN_KEY) === "1",
    sessionId: "",
    activeModel: localStorage.getItem(STORAGE_MODEL_KEY) || "opencode/deepseek-v4.1-flash-free",
    running: false,
    abortCtrl: null,
    models: [],
    available: true,
  };

  function escHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function stripLeadingPreamble(mdText) {
    const raw = String(mdText || "");
    if (!raw) return "";
    // 命中「核心结论」标题时，直接截掉前方所有英文提示和路由开场白
    const m = raw.match(/(?:^|\n)[ \t]*(?:#{1,4}[ \t]+核心结论[^\n]*|(?:\*\*)?核心结论(?:\*\*)?[ \t]*[:：]?[ \t]*(?:\n|$))/);
    if (m && m.index >= 0) {
      const idx = raw[m.index] === "\n" ? m.index + 1 : m.index;
      return raw.slice(idx);
    }
    // 普通定向问答无「核心结论」时，只去掉英文过渡句
    return raw.replace(/^(?:[ \t]*(?:I'll|I will|Let me|I am going to|I'm going to)[^\n]*(?:\n+|$))+/i, "");
  }

  function renderLightweightMarkdown(mdText) {
    const codeBlocks = [];
    let safe = escHtml(mdText || "");

    // 提取围栏代码块
    safe = safe.replace(/```([\w-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push(`<pre><code>${code}</code></pre>`);
      return `@@CODEBLOCK_${idx}@@`;
    });

    // 行内代码
    safe = safe.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    // 粗体
    safe = safe.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");

    // 交互式跳转标签：[行 12345] 和 [任务 #24]
    safe = safe.replace(/\[行\s*(\d+)\]/g, (_, ln) =>
      `<button type="button" class="ai-jump-chip" data-jump-line="${ln}" title="点击跳转至原文日志第 ${ln} 行">行 ${ln}</button>`
    );
    safe = safe.replace(/\[任务\s*#?(\d+)\]/g, (_, seq) =>
      `<button type="button" class="ai-jump-chip" data-jump-task="${seq}" title="点击切换至第 #${seq} 次任务">任务 #${seq}</button>`
    );

    const lines = safe.split("\n");
    const html = [];
    let inUl = false;
    let inOl = false;

    const closeLists = () => {
      if (inUl) { html.push("</ul>"); inUl = false; }
      if (inOl) { html.push("</ol>"); inOl = false; }
    };

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        closeLists();
        continue;
      }
      if (/^@@CODEBLOCK_\d+@@$/.test(line)) {
        closeLists();
        html.push(line);
        continue;
      }
      const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        closeLists();
        const lv = hMatch[1].length;
        html.push(`<h${lv}>${hMatch[2]}</h${lv}>`);
        continue;
      }
      const ulMatch = line.match(/^[-*]\s+(.+)$/);
      if (ulMatch) {
        if (inOl) { html.push("</ol>"); inOl = false; }
        if (!inUl) { html.push("<ul>"); inUl = true; }
        html.push(`<li>${ulMatch[1]}</li>`);
        continue;
      }
      const olMatch = line.match(/^\d+\.\s+(.+)$/);
      if (olMatch) {
        if (inUl) { html.push("</ul>"); inUl = false; }
        if (!inOl) { html.push("<ol>"); inOl = true; }
        html.push(`<li>${olMatch[1]}</li>`);
        continue;
      }
      closeLists();
      html.push(`<p>${line}</p>`);
    }
    closeLists();

    let result = html.join("");
    codeBlocks.forEach((blk, idx) => {
      result = result.replace(`@@CODEBLOCK_${idx}@@`, blk);
    });
    return result;
  }

  function collectPageContext() {
    const tasks = typeof allTasks !== "undefined" && Array.isArray(allTasks) ? allTasks : [];
    const resultCounts = {};
    const abnormalSamples = [];
    for (const t of tasks) {
      const res = t.Precise_Parking_Results || "NULL";
      resultCounts[res] = (resultCounts[res] || 0) + 1;
      if (!String(res).startsWith("Success")) {
        abnormalSamples.push({
          task_seq: t.task_seq,
          time: t.task_begin_time,
          device: t.target_device_id,
          result: res,
          reset_reason: t.reset_reason,
          match_x_afterDisable: t.match_x_afterDisable,
        });
      }
    }

    const curTask = typeof currentTask !== "undefined" ? currentTask : null;
    const nextLine = (curTask && typeof findNextTaskLineNum === "function") ? findNextTaskLineNum(curTask) : 0;

    let compInfo = null;
    if (typeof getActiveCompValues === "function") {
      const active = getActiveCompValues();
      compInfo = {
        enabled: typeof afterDisableCompEnabled !== "undefined" ? !!afterDisableCompEnabled : false,
        applied_x_cm: active.xCm,
        applied_yaw_deg: active.yawDeg,
        extracted: typeof extractedComp !== "undefined" ? extractedComp : null,
      };
    }

    const pcdSummary = [];
    if (typeof pcdObjects !== "undefined" && Array.isArray(pcdObjects)) {
      for (const o of pcdObjects) {
        const l = o.layer || {};
        pcdSummary.push({
          role: l.role,
          filename: l.filename,
          checked: !!o.checked,
          point_count: l.point_count,
          front_count: l.front_count,
          rear_count: l.rear_count,
          centroid: l.centroid,
        });
      }
    }

    const rawLog = typeof rawLogState !== "undefined" && rawLogState
      ? {
          log_path: rawLogState.logPath || (curTask ? curTask.log_path : "") || "",
          total_lines: rawLogState.totalLines || 0,
          anchor: rawLogState.anchor || (curTask ? curTask.task_line_num : 1) || 1,
        }
      : {};

    return {
      log_dir: typeof currentLogDir !== "undefined" ? currentLogDir : "",
      tool_dir: document.getElementById("toolDir") ? document.getElementById("toolDir").value.trim() : "",
      has_csv: typeof currentHasCsv !== "undefined" ? !!currentHasCsv : true,
      current_tab: typeof currentTab !== "undefined" ? currentTab : "",
      dataset_summary: {
        total_tasks: tasks.length,
        result_counts: resultCounts,
        abnormal_samples: abnormalSamples.slice(0, 20),
      },
      current_task: curTask,
      next_task_line_num: nextLine,
      raw_log: rawLog,
      compensation: compInfo,
      pcd_layers: pcdSummary,
    };
  }

  function updateContextBanner() {
    const el = document.getElementById("aiContextBanner");
    if (!el) return;
    const dir = typeof currentLogDir !== "undefined" ? currentLogDir : "";
    const cur = typeof currentTask !== "undefined" ? currentTask : null;
    if (!dir) {
      el.textContent = "现场同步：尚未加载日志目录（加载后 AI 可自动读取目录与当前任务）";
      return;
    }
    const shortDir = dir.split("/").slice(-2).join("/");
    if (!cur) {
      el.textContent = `现场同步：目录 ${shortDir} | 未选中具体任务（可直接汇总整包日志）`;
      return;
    }
    el.textContent = `现场同步：${shortDir} | 任务 #${cur.task_seq} (${cur.Precise_Parking_Results || "NULL"}) | 行 ${cur.task_line_num || "-"}`;
  }

  function appendMessageEl(role, text) {
    const box = document.getElementById("aiMessages");
    const div = document.createElement("div");
    div.className = `ai-msg ai-msg-${role}`;
    if (role === "user") {
      div.textContent = text;
    } else {
      div.innerHTML = `
        <div class="ai-msg-meta">
          <span class="ai-model-tag">AI 诊断助手</span>
          <span class="ai-token-tag"></span>
        </div>
        <div class="ai-msg-status" style="display:none"></div>
        <details class="ai-tools-box" style="display:none">
          <summary>检索与核对步骤 (0)</summary>
          <div class="ai-tool-list"></div>
        </details>
        <div class="ai-md"></div>
        <div class="ai-msg-error" style="display:none"></div>
      `;
    }
    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
    return div;
  }

  function resetSession(showNotice = true) {
    if (state.running && state.abortCtrl) {
      state.abortCtrl.abort();
    }
    state.sessionId = "";
    const box = document.getElementById("aiMessages");
    if (box && showNotice) {
      box.innerHTML = `
        <div class="ai-msg ai-msg-assistant">
          <div class="ai-md">
            <p>已就绪。我会按排查规则，结合当前选中的任务、原文日志、统计 CSV 和点云信息自主查证。</p>
            <p>可直接点击上方快捷问题，或在下方输入具体现象（如：“帮我查第 #24 次为什么判定异常，并核对 disable_flag=1 前后的原文日志”）。</p>
          </div>
        </div>
      `;
    }
  }

  function setRunningUi(running) {
    state.running = running;
    const sendBtn = document.getElementById("aiSendBtn");
    const stopBtn = document.getElementById("aiStopBtn");
    if (sendBtn) sendBtn.disabled = running;
    if (stopBtn) stopBtn.style.display = running ? "" : "none";
  }

  async function sendQuestion(presetText) {
    const input = document.getElementById("aiQuestionInput");
    const q = (typeof presetText === "string" ? presetText : (input ? input.value : "")).trim();
    if (!q || state.running) return;
    if (input && typeof presetText !== "string") input.value = "";

    updateContextBanner();
    appendMessageEl("user", q);
    const botEl = appendMessageEl("assistant", "");
    const statusEl = botEl.querySelector(".ai-msg-status");
    const toolsBox = botEl.querySelector(".ai-tools-box");
    const toolsSummary = toolsBox.querySelector("summary");
    const toolListEl = toolsBox.querySelector(".ai-tool-list");
    const mdEl = botEl.querySelector(".ai-md");
    const errEl = botEl.querySelector(".ai-msg-error");
    const modelTag = botEl.querySelector(".ai-model-tag");
    const tokenTag = botEl.querySelector(".ai-token-tag");
    const box = document.getElementById("aiMessages");

    const modelSel = document.getElementById("aiModelSelect");
    const fallbackChk = document.getElementById("aiAutoFallback");
    const chosenModel = (modelSel && modelSel.value) || state.activeModel;
    const autoFallback = fallbackChk ? fallbackChk.checked : true;

    let accText = "";
    let toolCount = 0;
    state.abortCtrl = new AbortController();
    setRunningUi(true);

    statusEl.style.display = "";
    statusEl.textContent = "已发送请求，等待 AI 响应...";

    try {
      const resp = await fetch("/api/agent/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: state.abortCtrl.signal,
        body: JSON.stringify({
          question: q,
          model: chosenModel,
          session_id: state.sessionId,
          auto_fallback: autoFallback,
          context: collectPageContext(),
        }),
      });

      if (!resp.ok || !resp.body) {
        throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let autoOpened = false;

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        const frames = buffer.split("\n\n");
        buffer = frames.pop() || "";

        for (const frame of frames) {
          const dataLine = frame
            .split("\n")
            .filter(l => l.startsWith("data:"))
            .map(l => l.slice(5).trim())
            .join("");
          if (!dataLine) continue;

          let evt;
          try {
            evt = JSON.parse(dataLine);
          } catch {
            continue;
          }

          if (evt.type === "status") {
            statusEl.style.display = "";
            statusEl.textContent = evt.text || "";
          } else if (evt.type === "session") {
            if (evt.session_id) state.sessionId = evt.session_id;
            if (evt.model) modelTag.textContent = evt.model;
          } else if (evt.type === "tool") {
            toolCount += 1;
            toolsBox.style.display = "";
            toolsSummary.textContent = `检索与核对步骤 (${toolCount})`;
            const row = document.createElement("div");
            row.className = "ai-tool-item";
            row.textContent = `${toolCount}. ${evt.summary || "调用工具"}`;
            toolListEl.appendChild(row);
          } else if (evt.type === "delta") {
            accText += evt.text || "";
            const cleaned = stripLeadingPreamble(accText);
            if (cleaned.trim()) {
              statusEl.style.display = "none";
              mdEl.innerHTML = renderLightweightMarkdown(cleaned);
            }
          } else if (evt.type === "meta") {
            if (evt.model) modelTag.textContent = evt.model;
            if (evt.tokens && evt.tokens.output) {
              tokenTag.textContent = `in:${evt.tokens.input || 0} / out:${evt.tokens.output}`;
            }
          } else if (evt.type === "error") {
            statusEl.style.display = "none";
            errEl.style.display = "";
            errEl.textContent = evt.message || "调用异常";
            if (!autoOpened && !state.open) {
              autoOpened = true;
              toggleDrawer(true);
            }
          } else if (evt.type === "done") {
            statusEl.style.display = "none";
            const cleaned = stripLeadingPreamble(accText);
            if (cleaned.trim()) {
              mdEl.innerHTML = renderLightweightMarkdown(cleaned);
            } else if (accText.trim()) {
              mdEl.innerHTML = renderLightweightMarkdown(accText);
            }
            if (evt.model) modelTag.textContent = evt.model;
            if (evt.session_id) state.sessionId = evt.session_id;
            if (!autoOpened && !state.open) {
              autoOpened = true;
              toggleDrawer(true);
              requestAnimationFrame(() => {
                box.scrollTop += botEl.getBoundingClientRect().top - box.getBoundingClientRect().top - 8;
              });
            }
          }
          if (state.open && evt.type !== "done") {
            box.scrollTop = box.scrollHeight;
          }
        }
      }
      if (!autoOpened && !state.open && accText.trim()) {
        autoOpened = true;
        toggleDrawer(true);
        requestAnimationFrame(() => {
          box.scrollTop += botEl.getBoundingClientRect().top - box.getBoundingClientRect().top - 8;
        });
      }
    } catch (e) {
      statusEl.style.display = "none";
      if (e.name === "AbortError") {
        errEl.style.display = "";
        errEl.textContent = "已手动停止本次分析。";
      } else {
        if (!state.open) toggleDrawer(true);
        errEl.style.display = "";
        errEl.textContent = "请求失败: " + (e.message || String(e));
      }
    } finally {
      state.abortCtrl = null;
      setRunningUi(false);
      setBannerDiagnoseState(false);
    }
  }

  function handleJumpClick(e) {
    const btn = e.target.closest(".ai-jump-chip");
    if (!btn) return;
    if (btn.dataset.jumpLine) {
      const ln = Number(btn.dataset.jumpLine);
      const tabRaw = document.getElementById("tab-rawlog");
      if (typeof switchTab === "function" && tabRaw) {
        switchTab("rawlog", tabRaw);
      }
      setTimeout(() => {
        if (typeof jumpToLogLine === "function") jumpToLogLine(ln);
      }, 60);
      return;
    }
    if (btn.dataset.jumpTask && typeof allTasks !== "undefined" && typeof selectTask === "function") {
      const seq = btn.dataset.jumpTask;
      const target = allTasks.find(t => String(t.task_seq) === String(seq));
      if (target) {
        selectTask(target);
        updateContextBanner();
      } else {
        alert(`未在当前日志包中找到任务 #${seq}`);
      }
    }
  }

  function toggleDrawer(forceOpen) {
    const drawer = document.getElementById("aiDrawer");
    const headerBtn = document.getElementById("btnToggleAiDrawer");
    if (!drawer) return;
    state.open = typeof forceOpen === "boolean" ? forceOpen : !state.open;
    drawer.classList.toggle("collapsed", !state.open);
    localStorage.setItem(STORAGE_OPEN_KEY, state.open ? "1" : "0");
    if (headerBtn) {
      headerBtn.textContent = state.open ? "收起 AI 助手" : "AI 诊断助手";
      headerBtn.className = state.open ? "btn btn-success" : "btn";
    }
    if (state.open) updateContextBanner();
    if (typeof resizeActiveViews === "function") resizeActiveViews();
  }

  let bannerDiagnosing = false;

  function setBannerDiagnoseState(running) {
    bannerDiagnosing = !!running;
    const btn = document.getElementById("btnBannerAiDiagnose");
    if (!btn) return;
    if (bannerDiagnosing) {
      btn.disabled = true;
      btn.textContent = "诊断中";
      btn.title = "AI 正在后台诊断，出结果后将自动弹出右侧诊断框";
      btn.style.background = "#16a34a";
      btn.style.borderColor = "#15803d";
      btn.style.color = "#ffffff";
      btn.style.cursor = "wait";
    } else {
      btn.disabled = false;
      btn.textContent = "AI一键诊断";
      btn.title = "一键诊断当前问题，出结果后自动弹出 AI 诊断助手";
      btn.style.background = "#fffbeb";
      btn.style.borderColor = "#f59e0b";
      btn.style.color = "#b45309";
      btn.style.cursor = "pointer";
    }
  }

  function syncBannerBtn() {
    setBannerDiagnoseState(bannerDiagnosing || !!state.abortCtrl);
  }

  function buildCurrentIssueQuestion() {
    const banner = document.getElementById("issueBanner");
    const issueText = banner && !banner.classList.contains("muted")
      ? (banner.title || "").trim()
      : "";
    const occ = (typeof currentJiraOccurTime !== "undefined" && currentJiraOccurTime)
      ? String(currentJiraOccurTime).trim()
      : "";

    if (issueText && !issueText.includes("正在读取")) {
      const timeNote = occ
        ? `（注意：若标题/描述中人工标注的时间与发生时间 ${occ} 不一致，一律以发生时间 ${occ} 为准）`
        : "";
      return `请结合当前问题单描述分析本次精停任务原因：${issueText}${timeNote}`;
    }
    return "根据问题单当前信息，分析精停任务状况";
  }

  function diagnoseCurrentIssue() {
    if (state.abortCtrl) {
      setBannerDiagnoseState(true);
      return;
    }
    setBannerDiagnoseState(true);
    const p = sendQuestion(buildCurrentIssueQuestion());
    Promise.resolve(p).finally(() => {
      if (!state.abortCtrl) setBannerDiagnoseState(false);
    });
  }

  async function loadModels(forceRefresh = false) {
    const sel = document.getElementById("aiModelSelect");
    const refreshBtn = document.getElementById("aiRefreshModelsBtn");
    if (!sel) return;
    if (refreshBtn) {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "...";
    }
    try {
      const url = "/api/agent/models" + (forceRefresh ? "?refresh=1" : "");
      const resp = await fetch(url);
      const data = await resp.json();
      state.available = !!data.available;
      state.models = data.models || [];
      sel.innerHTML = state.models
        .map(m => `<option value="${escHtml(m.id)}">${escHtml(m.label || m.id)}</option>`)
        .join("");

      const validSaved = state.models.some(m => m.id === state.activeModel);
      state.activeModel = validSaved ? state.activeModel : (data.default_model || state.activeModel);
      sel.value = state.activeModel;
      localStorage.setItem(STORAGE_MODEL_KEY, state.activeModel);

      if (!state.available) {
        const banner = document.getElementById("aiContextBanner");
        if (banner) banner.textContent = "警告：后端未检测到 opencode 可执行文件，AI 功能暂不可用";
      }
    } catch (e) {
      sel.innerHTML = `<option value="${escHtml(state.activeModel)}">${escHtml(state.activeModel)}</option>`;
    } finally {
      if (refreshBtn) {
        refreshBtn.disabled = false;
        refreshBtn.textContent = "↻";
      }
    }
  }

  function mountUi() {
    // 1. 在顶部 header 插入折叠开关按钮
    const header = document.querySelector("header");
    if (header && !document.getElementById("btnToggleAiDrawer")) {
      const btn = document.createElement("button");
      btn.id = "btnToggleAiDrawer";
      btn.type = "button";
      btn.className = state.open ? "btn btn-success" : "btn";
      btn.style.marginLeft = "auto";
      btn.textContent = state.open ? "收起 AI 助手" : "AI 诊断助手";
      btn.onclick = () => toggleDrawer();
      header.appendChild(btn);
    }

    // 2. 在 .main 右侧插入可折叠抽屉
    const main = document.querySelector(".main");
    if (!main || document.getElementById("aiDrawer")) return;

    const aside = document.createElement("aside");
    aside.id = "aiDrawer";
    aside.className = "ai-drawer" + (state.open ? "" : " collapsed");
    aside.innerHTML = `
      <div class="ai-drawer-head">
        <div class="ai-drawer-head-left">
          <span>AI 精停诊断助手</span>
        </div>
        <div class="ai-drawer-head-right">
          <button type="button" class="btn btn-sm btn-secondary" id="aiNewChatBtn" title="清空当前多轮上下文">新对话</button>
          <button type="button" class="btn btn-sm btn-secondary" id="aiCloseBtn">收起</button>
        </div>
      </div>
      <div class="ai-drawer-bar">
        <select id="aiModelSelect" title="选择 OpenCode 模型（免费池 + 已绑定 API）"></select>
        <button type="button" class="btn btn-sm btn-outline" id="aiRefreshModelsBtn" title="重新读取 opencode models">↻</button>
        <label style="display:flex;align-items:center;gap:3px;cursor:pointer;white-space:nowrap" title="当前模型限流或报错时自动切备选（429 将跳过同免费池）">
          <input type="checkbox" id="aiAutoFallback" checked /> 自动切备选
        </label>
      </div>
      <div class="ai-context-pill" id="aiContextBanner">现场同步中...</div>
      <div class="ai-quick-bar">
        <button type="button" class="ai-quick-btn" data-q="分析此次任务曲线，给出清晰简洁结论">诊断当前任务曲线</button>
        <button type="button" class="ai-quick-btn" data-q="分析此次任务日志，给出清晰简洁结论">诊断当前任务日志</button>
        <button type="button" class="ai-quick-btn" data-q="__CURRENT_ISSUE__">诊断当前问题</button>
      </div>
      <div class="ai-messages" id="aiMessages"></div>
      <div class="ai-input-area">
        <textarea id="aiQuestionInput" placeholder="输入排查问题（Enter 发送，Shift+Enter 换行）..."></textarea>
        <div class="ai-input-actions">
          <span>只读模式 · 支持 [行号] / [任务] 点击跳转</span>
          <div style="display:flex;gap:6px">
            <button type="button" class="btn btn-sm btn-secondary" id="aiStopBtn" style="display:none">停止</button>
            <button type="button" class="btn btn-sm" id="aiSendBtn">发送</button>
          </div>
        </div>
      </div>
    `;
    main.appendChild(aside);

    // 绑定事件
    document.getElementById("aiCloseBtn").onclick = () => toggleDrawer(false);
    document.getElementById("aiNewChatBtn").onclick = () => resetSession(true);
    document.getElementById("aiSendBtn").onclick = () => sendQuestion();
    document.getElementById("aiStopBtn").onclick = () => {
      if (state.abortCtrl) state.abortCtrl.abort();
    };
    document.getElementById("aiMessages").addEventListener("click", handleJumpClick);

    document.getElementById("aiModelSelect").addEventListener("change", (e) => {
      state.activeModel = e.target.value;
      localStorage.setItem(STORAGE_MODEL_KEY, state.activeModel);
    });

    document.getElementById("aiQuestionInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendQuestion();
      }
    });

    aside.querySelectorAll(".ai-quick-btn").forEach(btn => {
      btn.onclick = () => {
        let q = btn.getAttribute("data-q") || "";
        if (q === "__CURRENT_ISSUE__") {
          diagnoseCurrentIssue();
          return;
        }
        sendQuestion(q);
      };
    });

    resetSession(true);
    loadModels();
    updateContextBanner();
    setInterval(updateContextBanner, 1500);
  }

  window.AiDrawer = {
    toggle: toggleDrawer,
    reset: resetSession,
    send: sendQuestion,
    diagnoseCurrentIssue,
    syncBannerBtn,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountUi);
  } else {
    mountUi();
    document.getElementById("aiRefreshModelsBtn").onclick = () => loadModels(true);
  }
})();