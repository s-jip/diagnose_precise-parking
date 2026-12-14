(function () {
  const jiraState = {
    issue: null,
    pollTimer: null,
    downloading: false,
  };

  function escHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let val = bytes, idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function openJiraModal() {
    const mask = document.getElementById("jiraModal");
    if (!mask) return;
    mask.classList.add("open");
    const inp = document.getElementById("jiraIdInput");
    if (inp) inp.focus();
  }

  function closeJiraModal() {
    const mask = document.getElementById("jiraModal");
    if (mask) mask.classList.remove("open");
  }

  function showJiraError(msg) {
    const box = document.getElementById("jiraErrorBox");
    if (!box) return;
    if (!msg) {
      box.style.display = "none";
      box.textContent = "";
    } else {
      box.style.display = "block";
      box.textContent = msg;
    }
  }

  function updateDownloadBtnState() {
    const btnDlLoad = document.getElementById("btnJiraDownloadLoad");
    if (!btnDlLoad) return;
    const hasLog = !!getSelectedJiraFile();
    const hasDb3 = !!getSelectedDb3File();
    btnDlLoad.disabled = jiraState.downloading || (!hasLog && !hasDb3);
  }

  function renderFileDropdown() {
    const sel = document.getElementById("jiraFileSelect");
    const onlyLog = document.getElementById("jiraOnlyLogChk").checked;
    const countTip = document.getElementById("jiraFileCountTip");

    if (!jiraState.issue || !Array.isArray(jiraState.issue.files)) {
      sel.innerHTML = `<option value="">-- 请先查询问题单 --</option>`;
      updateDownloadBtnState();
      return;
    }

    const allFiles = jiraState.issue.files;
    let shown = onlyLog ? allFiles.filter(f => f.is_log_archive) : allFiles;
    if (onlyLog && shown.length === 0) {
      shown = allFiles.filter(f => f.has_log);
    }

    countTip.textContent = onlyLog
      ? `匹配含 log 压缩包 ${shown.length} 个（共发现 ${allFiles.length} 个文件）`
      : `显示全部文件 ${shown.length} 个`;

    if (!shown.length) {
      sel.innerHTML = `<option value="">[空]（未匹配到符合条件的日志包，可取消勾选查看全部）</option>`;
    } else {
      const opts = shown.map((f, idx) => {
        const tag = f.is_log_archive ? "[LOG压缩包] " : (f.is_archive ? "[压缩包] " : "[文件] ");
        return `<option value="${idx}" data-url="${escHtml(f.url)}" data-name="${escHtml(f.filename)}">${escHtml(tag + f.filename)}</option>`;
      });
      opts.push(`<option value="">[空]（不下载日志包，仅下载下方 .db3）</option>`);
      sel.innerHTML = opts.join("");
    }
    sel.onchange = updateDownloadBtnState;
    updateDownloadBtnState();
  }

  function renderDb3Dropdown() {
    const sel = document.getElementById("jiraDb3Select");
    const tip = document.getElementById("jiraDb3CountTip");
    if (!sel) return;

    if (!jiraState.issue || !Array.isArray(jiraState.issue.files)) {
      sel.innerHTML = `<option value="">[空]（不下载 .db3）</option>`;
      if (tip) tip.textContent = "";
      updateDownloadBtnState();
      return;
    }

    const db3Files = jiraState.issue.files
      .filter(f => (f.filename || "").toLowerCase().endsWith(".db3"))
      .slice()
      .sort((a, b) => {
        const score = (n) => {
          const low = (n || "").toLowerCase();
          if (low.includes("merge_sensor")) return 0;
          if (low.includes("sensor")) return 1;
          if (low.includes("merge_normal")) return 2;
          return 3;
        };
        const sa = score(a.filename), sb = score(b.filename);
        return sa !== sb ? sa - sb : (a.filename || "").localeCompare(b.filename || "");
      });

    if (tip) {
      tip.textContent = db3Files.length ? `共发现 ${db3Files.length} 个 .db3 文件` : "本单未发现 .db3 文件";
    }

    const opts = [`<option value="">[空]（不下载 .db3）</option>`];
    db3Files.forEach((f, idx) => {
      opts.push(`<option value="${idx}" data-url="${escHtml(f.url)}" data-name="${escHtml(f.filename)}">[DB3] ${escHtml(f.filename)}</option>`);
    });
    sel.innerHTML = opts.join("");
    sel.onchange = updateDownloadBtnState;
    updateDownloadBtnState();
  }

  function getSelectedJiraFile() {
    const sel = document.getElementById("jiraFileSelect");
    if (!sel || sel.selectedIndex < 0) return null;
    const opt = sel.options[sel.selectedIndex];
    if (!opt || !opt.dataset.url) return null;
    return { url: opt.dataset.url, filename: opt.dataset.name };
  }

  function getSelectedDb3File() {
    const sel = document.getElementById("jiraDb3Select");
    if (!sel || sel.selectedIndex < 0) return null;
    const opt = sel.options[sel.selectedIndex];
    if (!opt || !opt.dataset.url) return null;
    return { url: opt.dataset.url, filename: opt.dataset.name };
  }

  async function fetchJiraIssue() {
    const rawId = (document.getElementById("jiraIdInput").value || "").trim();
    if (!rawId) return showJiraError("请先输入问题单号，例如 HH-257699");

    const btn = document.getElementById("btnJiraFetch");
    const forceRelogin = document.getElementById("jiraForceReloginChk").checked;
    showJiraError("");
    btn.disabled = true;
    btn.textContent = "后台登录抓取中...";

    try {
      const resp = await fetch("/api/jira/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ jira_id: rawId, force_relogin: forceRelogin }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);

      jiraState.issue = data;
      document.getElementById("jiraForceReloginChk").checked = false;

      const infoCard = document.getElementById("jiraInfoCard");
      infoCard.style.display = "block";
      infoCard.innerHTML = `
        <div class="jira-info-title">${escHtml(data.jira_id)} · ${escHtml(data.title || "(未提取到标题)")}</div>
        <div style="color:#475569">
          项目: <strong>${escHtml(data.project_name || "-")}</strong> &nbsp;|&nbsp;
          车号: <strong>${escHtml(data.vehicle || "-")}</strong> &nbsp;|&nbsp;
          发生时间: <strong>${escHtml(data.occur_time || "-")}</strong> &nbsp;|&nbsp;
          <a href="${escHtml(data.detail_url)}" target="_blank" style="color:#2563eb">打开原问题单</a>
        </div>
      `;

      document.getElementById("jiraSelectWrap").style.display = "flex";
      document.getElementById("btnJiraSyncAi").style.display = "";
      renderFileDropdown();
      renderDb3Dropdown();
    } catch (e) {
      showJiraError(e.message || String(e));
    } finally {
      btn.disabled = false;
      btn.textContent = "拉取日志列表";
    }
  }

  async function downloadAndLoadSelected() {
    const file = getSelectedJiraFile();
    const db3File = getSelectedDb3File();
    if ((!file && !db3File) || !jiraState.issue || jiraState.downloading) return;

    const progWrap = document.getElementById("jiraProgressWrap");
    const progMsg = document.getElementById("jiraProgressMsg");
    const progFill = document.getElementById("jiraProgressFill");
    const progSub = document.getElementById("jiraProgressSub");

    const taskDesc = [file && file.filename, db3File && db3File.filename].filter(Boolean).join(" + ");
    showJiraError("");
    jiraState.downloading = true;
    updateDownloadBtnState();
    progWrap.style.display = "block";
    progMsg.textContent = `正在提交下载任务: ${taskDesc}`;
    progFill.style.width = "5%";
    progSub.textContent = "";

    try {
      const resp = await fetch("/api/jira/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          jira_id: jiraState.issue.jira_id,
          file_url: file ? file.url : "",
          filename: file ? file.filename : "",
          db3_url: db3File ? db3File.url : "",
          db3_filename: db3File ? db3File.filename : "",
          target_log_dir: (document.getElementById("logDir")?.value || "").trim(),
          auto_extract: true,
          project_name: jiraState.issue.project_name || "",
          vehicle: jiraState.issue.vehicle || "",
          occur_time: jiraState.issue.occur_time || "",
          title: jiraState.issue.title || "",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);

      const jobId = data.job_id;
      if (jiraState.pollTimer) clearInterval(jiraState.pollTimer);
      jiraState.pollTimer = setInterval(async () => {
        try {
          const r = await fetch(`/api/jira/download_status/${encodeURIComponent(jobId)}`);
          const st = await r.json();
          progMsg.textContent = st.message || st.status;
          if (st.percent > 0) progFill.style.width = `${Math.min(100, st.percent)}%`;
          if (st.downloaded_bytes > 0) {
            progSub.textContent = st.total_bytes > 0
              ? `${formatBytes(st.downloaded_bytes)} / ${formatBytes(st.total_bytes)} (${st.percent}%)`
              : `已下载 ${formatBytes(st.downloaded_bytes)}`;
          }

          if (st.status === "done") {
            clearInterval(jiraState.pollTimer);
            jiraState.pollTimer = null;
            jiraState.downloading = false;
            updateDownloadBtnState();

            const logDir = st.result && st.result.log_dir;
            const db3Path = st.result && st.result.db3_path;
            const doneParts = [];
            if (logDir) doneParts.push(`日志已归档: ${logDir}`);
            if (db3Path) doneParts.push(`.db3 已存入: workspace/${st.result.db3_rel_path || st.result.db3_filename}`);
            progMsg.textContent = doneParts.join(" | ") || "下载完成";

            if (db3Path && window.Db3Player && typeof window.Db3Player.refreshAndSelect === "function") {
              window.Db3Player.refreshAndSelect(db3Path, !logDir);
            }
            if (logDir) {
              closeJiraModal();
              if (typeof chooseAndLoadDir === "function") {
                chooseAndLoadDir(logDir);
              } else {
                const logInputEl = document.getElementById("logDir");
                if (logInputEl) logInputEl.value = logDir;
                if (typeof loadLogs === "function") loadLogs();
              }
            } else if (db3Path) {
              closeJiraModal();
            }
          } else if (st.status === "error") {
            clearInterval(jiraState.pollTimer);
            jiraState.pollTimer = null;
            jiraState.downloading = false;
            updateDownloadBtnState();
            showJiraError(st.error || "下载失败");
          }
        } catch (err) {
          clearInterval(jiraState.pollTimer);
          jiraState.pollTimer = null;
          jiraState.downloading = false;
          updateDownloadBtnState();
          showJiraError("查询下载进度失败: " + (err.message || err));
        }
      }, 600);
    } catch (e) {
      jiraState.downloading = false;
      updateDownloadBtnState();
      showJiraError(e.message || String(e));
    }
  }

  function syncIssueToAiDrawer() {
    if (!jiraState.issue) return;
    if (window.AiDrawer && typeof window.AiDrawer.toggle === "function") {
      window.AiDrawer.toggle(true);
    }
    const ta = document.getElementById("aiQuestionInput");
    if (ta) {
      const title = jiraState.issue.title || jiraState.issue.jira_id;
      const t = jiraState.issue.occur_time ? `（发生时间 ${jiraState.issue.occur_time}）` : "";
      ta.value = `${title}${t}\n这是测试那边反馈的问题，请结合对应时间点的任务和原文日志帮我定位原因。`;
      ta.focus();
    }
    closeJiraModal();
  }

  function mountJiraUi() {
    const header = document.querySelector("header");
    if (header && !document.getElementById("btnOpenJiraModal")) {
      const btn = document.createElement("button");
      btn.id = "btnOpenJiraModal";
      btn.type = "button";
      btn.className = "btn btn-success";
      btn.textContent = "拉取JIRA单";
      btn.onclick = openJiraModal;

      const aiBtn = document.getElementById("btnToggleAiDrawer");
      if (aiBtn) {
        header.insertBefore(btn, aiBtn);
      } else {
        header.appendChild(btn);
      }
    }

    if (document.getElementById("jiraModal")) return;

    const mask = document.createElement("div");
    mask.id = "jiraModal";
    mask.className = "modal-mask";
    mask.onclick = (e) => { if (e.target === mask) closeJiraModal(); };
    mask.innerHTML = `
      <div class="jira-modal-box">
        <div class="modal-head">
          <span>从JIRA单拉取日志压缩包（自动登录）</span>
          <button class="modal-close" id="jiraModalClose">&times;</button>
        </div>
        <div class="jira-modal-body">
          <div class="jira-input-row">
            <input type="text" id="jiraIdInput" placeholder="输入JIRA单号，如 HH-257699（或直接粘贴链接）" />
            <button type="button" class="btn" id="btnJiraFetch">拉取日志列表</button>
          </div>
          <div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;color:#475569">
            <label style="cursor:pointer;display:flex;align-items:center;gap:4px">
              <input type="checkbox" id="jiraForceReloginChk" /> 忽略缓存强制重新登录
            </label>
          </div>

          <div id="jiraErrorBox" class="jira-err-box" style="display:none"></div>
          <div id="jiraInfoCard" class="jira-info-card" style="display:none"></div>

          <div id="jiraSelectWrap" class="jira-select-group" style="display:none">
            <div style="display:flex;justify-content:space-between;align-items:center">
              <strong style="font-size:12.5px">选择要下载的日志压缩包：</strong>
              <label style="cursor:pointer;font-size:12px;color:#334155;display:flex;align-items:center;gap:4px">
                <input type="checkbox" id="jiraOnlyLogChk" checked /> 仅显示含 log 的压缩包
              </label>
            </div>
            <select id="jiraFileSelect"></select>
            <div id="jiraFileCountTip" style="font-size:11.5px;color:#64748b"></div>

            <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;padding-top:8px;border-top:1px dashed #cbd5e1">
              <strong style="font-size:12.5px">选择要下载的 .db3 数据包（可选，存入当前单号目录/-db3）：</strong>
              <span id="jiraDb3CountTip" style="font-size:11.5px;color:#64748b"></span>
            </div>
            <select id="jiraDb3Select">
              <option value="">[空]（不下载 .db3）</option>
            </select>
          </div>

          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;padding-top:4px;border-top:1px solid #e2e8f0">
            <span style="font-size:12px;color:#64748b">下载完成后将自动解压归档并加载解析</span>
            <div style="display:flex;gap:8px">
              <button type="button" class="btn btn-sm btn-outline" id="btnJiraSyncAi" style="display:none">同步问题给 AI</button>
              <button type="button" class="btn btn-sm btn-success" id="btnJiraDownloadLoad" disabled>下载到平台并解析</button>
            </div>
          </div>

          <div id="jiraProgressWrap" class="jira-progress-wrap" style="display:none">
            <div id="jiraProgressMsg" style="font-weight:500;color:#0f172a">准备中...</div>
            <div class="jira-progress-bar-bg"><div class="jira-progress-bar-fill" id="jiraProgressFill"></div></div>
            <div id="jiraProgressSub" style="color:#64748b;font-size:11.5px"></div>
          </div>
        </div>
      </div>
    `;
    document.body.appendChild(mask);

    document.getElementById("jiraModalClose").onclick = closeJiraModal;
    document.getElementById("btnJiraFetch").onclick = fetchJiraIssue;
    document.getElementById("jiraOnlyLogChk").onchange = renderFileDropdown;
    document.getElementById("btnJiraDownloadLoad").onclick = downloadAndLoadSelected;
    document.getElementById("btnJiraSyncAi").onclick = syncIssueToAiDrawer;
    document.getElementById("jiraIdInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") fetchJiraIssue();
    });
    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeJiraModal();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountJiraUi);
  } else {
    mountJiraUi();
  }

  window.JiraModal = Object.assign(window.JiraModal || {}, {
    openForDb3Only: async function (jiraId) {
      if (typeof openJiraModal === "function") {
        openJiraModal();
      }

      const idInput = document.getElementById("jiraIdInput");
      const cleanId = String(jiraId || "").trim();
      if (idInput) {
        idInput.value = cleanId;
      }
      if (!cleanId) return;

      if (typeof fetchJiraIssue === "function") {
        await fetchJiraIssue();
      }

      // 将日志压缩包下拉框强制置为空，仅保留 .db3 供选择下载
      const fileSel = document.getElementById("jiraFileSelect");
      if (fileSel) {
        const hasEmpty = Array.from(fileSel.options).some(o => o.value === "");
        if (!hasEmpty) {
          const opt = document.createElement("option");
          opt.value = "";
          opt.textContent = "（不下载日志，仅下载 .db3）";
          fileSel.insertBefore(opt, fileSel.firstChild);
        }
        fileSel.value = "";
        fileSel.dispatchEvent(new Event("change"));
      }

      const db3Sel = document.getElementById("jiraDb3Select");
      if (db3Sel) {
        db3Sel.focus();
      }
      if (typeof updateDownloadBtnState === "function") {
        updateDownloadBtnState();
      }
    },
  });
})();