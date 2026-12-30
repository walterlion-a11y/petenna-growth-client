/* Petenna Companion Extension Popup Controller
 * STRICT SAFETY INVARIANTS:
 *   - Human-in-the-loop ONLY: drafts are filled ONLY when user clicks the fill button.
 *   - ZERO background timers or periodic polling.
 *   - ZERO auto-publish actions.
 */
(function () {
  "use strict";

  const ASSIST_FILL_ONLY = true;
  const NEVER_AUTO_PUBLISH = true;
  const CONSOLE_BASE = "http://127.0.0.1:8787";
  const STORAGE_KEY_PROJECT = "petenna_selected_project_id";

  const state = {
    online: false,
    activeTabId: null,
    activeTabUrl: "",
    activePlatform: "",
    filterMode: "all", // "current" | "all"
    projectId: "",
    projects: [],
    drafts: [],
    platformCounts: {},
    totalPending: 0,
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function showNotice(text, kind) {
    const bar = byId("notice-bar");
    if (!bar) {
      return;
    }
    bar.textContent = text;
    bar.className = "notice-bar " + (kind === "warn" ? "notice-warn" : "notice-ok");
    bar.classList.remove("hidden");
  }

  function hideNotice() {
    const bar = byId("notice-bar");
    if (bar) {
      bar.classList.add("hidden");
    }
  }

  async function readStoredProjectId() {
    try {
      if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
        const res = await chrome.storage.local.get(STORAGE_KEY_PROJECT);
        return String((res && res[STORAGE_KEY_PROJECT]) || "").trim();
      }
    } catch (_err) {
      // Fallback ignored
    }
    return "";
  }

  async function saveStoredProjectId(pid) {
    try {
      if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
        await chrome.storage.local.set({ [STORAGE_KEY_PROJECT]: String(pid || "") });
      }
    } catch (_err) {
      // Fallback ignored
    }
  }

  async function detectActiveTab() {
    state.activeTabId = null;
    state.activeTabUrl = "";
    state.activePlatform = "";
    try {
      if (typeof chrome !== "undefined" && chrome.tabs && chrome.tabs.query) {
        const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
        if (tabs && tabs.length > 0) {
          state.activeTabId = tabs[0].id;
          state.activeTabUrl = String(tabs[0].url || "");
          if (typeof window.detectPlatformFromUrl === "function") {
            state.activePlatform = window.detectPlatformFromUrl(state.activeTabUrl);
          }
        }
      }
    } catch (_err) {
      state.activePlatform = "";
    }
  }

  async function fetchJson(path, opts) {
    const controller = new AbortController();
    const timer = window.setTimeout(function () {
      controller.abort();
    }, 5000);
    try {
      const resp = await fetch(CONSOLE_BASE + path, Object.assign({ signal: controller.signal }, opts || {}));
      const data = await resp.json().catch(function () {
        return {};
      });
      if (!resp.ok) {
        throw new Error(data.error || "HTTP " + resp.status);
      }
      return data;
    } finally {
      window.clearTimeout(timer);
    }
  }

  function renderStatusHeader(online, extraText) {
    const dot = byId("status-dot");
    const txt = byId("status-text");
    if (dot) {
      dot.className = "dot " + (online ? "dot-online" : "dot-offline");
    }
    if (txt) {
      txt.textContent = extraText || (online ? "本地工作台已连接（仅人工辅助）" : "未连接本地工作台 (127.0.0.1:8787)");
    }
  }

  function renderProjectSelector() {
    const sel = byId("project-select");
    if (!sel) {
      return;
    }
    sel.innerHTML = "";
    if (!state.projects.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "暂无项目（请先在工作台创建）";
      sel.appendChild(opt);
      return;
    }
    for (let i = 0; i < state.projects.length; i += 1) {
      const p = state.projects[i];
      const opt = document.createElement("option");
      opt.value = p.project_id;
      opt.textContent = p.name ? p.name + " (" + p.project_id + ")" : p.project_id;
      if (p.project_id === state.projectId) {
        opt.selected = true;
      }
      sel.appendChild(opt);
    }
  }

  function renderTabContext() {
    const infoEl = byId("tab-platform-info");
    const btnCurr = byId("filter-current");
    const btnAll = byId("filter-all");
    const quickWrap = byId("quick-launch-wrap");
    const chipsBox = byId("quick-launch-chips");
    const metaMap = window.PLATFORM_META || {};

    if (state.activePlatform && metaMap[state.activePlatform]) {
      const pMeta = metaMap[state.activePlatform];
      const matchedCount = Number(state.platformCounts[state.activePlatform] || 0);
      if (infoEl) {
        infoEl.textContent =
          "📍 当前网页：" + pMeta.name + "（已匹配 " + matchedCount + " 条待发草稿）";
      }
      if (btnCurr) {
        btnCurr.disabled = false;
      }
      if (quickWrap) {
        quickWrap.classList.add("hidden");
      }
    } else {
      if (infoEl) {
        infoEl.textContent =
          "📍 当前非平台创作页（共 " + Number(state.totalPending || 0) + " 条待发草稿）";
      }
      if (btnCurr) {
        btnCurr.disabled = true;
      }
      if (state.filterMode === "current") {
        state.filterMode = "all";
      }
      if (quickWrap && chipsBox) {
        quickWrap.classList.remove("hidden");
        chipsBox.innerHTML = "";
        const order = window.PLATFORM_ORDER || [];
        for (let i = 0; i < order.length; i += 1) {
          const key = order[i];
          const item = metaMap[key];
          if (!item || !item.quickEntry) {
            continue;
          }
          const chip = document.createElement("button");
          chip.type = "button";
          chip.className = "quick-chip";
          chip.textContent = (item.highRisk ? "🛡️ " : "") + item.shortName;
          chip.title = "在普通浏览器新标签打开 " + item.name + " 创作页";
          chip.addEventListener("click", function () {
            if (typeof chrome !== "undefined" && chrome.tabs && chrome.tabs.create) {
              chrome.tabs.create({ url: item.publishUrl });
            }
          });
          chipsBox.appendChild(chip);
        }
      }
    }

    if (btnCurr && btnAll) {
      btnCurr.classList.toggle("active", state.filterMode === "current");
      btnAll.classList.toggle("active", state.filterMode !== "current");
    }
  }

  async function copyRichTextSafe(plainText, htmlText) {
    const plain = String(plainText || "");
    const html = String(htmlText || "").trim();
    if (
      html &&
      navigator.clipboard &&
      typeof navigator.clipboard.write === "function" &&
      typeof ClipboardItem !== "undefined"
    ) {
      try {
        const item = new ClipboardItem({
          "text/html": new Blob([html], { type: "text/html" }),
          "text/plain": new Blob([plain || html], { type: "text/plain" }),
        });
        await navigator.clipboard.write([item]);
        return true;
      } catch (_err) {
        // Fallback below
      }
    }
    return await copyTextSafe(plain);
  }

  function resolveMediaCopyPath(draft) {
    if (!draft || typeof draft !== "object") {
      return "";
    }
    if (draft.media_copy_path) {
      return String(draft.media_copy_path).trim();
    }
    if (Array.isArray(draft.media_files) && draft.media_files.length > 0) {
      return String((draft.media_files[0] && draft.media_files[0].path) || "").trim();
    }
    return String(draft.bundle_dir || "").trim();
  }

  function flashButtonCopied(btn, successText) {
    if (!btn) {
      return;
    }
    const origText = btn.dataset.origLabel || btn.textContent || "";
    btn.dataset.origLabel = origText;
    btn.textContent = successText || "✅ 复制成功";
    btn.classList.add("btn-copied-ok");
    if (btn._copiedTimer) {
      window.clearTimeout(btn._copiedTimer);
    }
    btn._copiedTimer = window.setTimeout(function () {
      btn.textContent = btn.dataset.origLabel || origText;
      btn.classList.remove("btn-copied-ok");
      btn._copiedTimer = null;
    }, 2000);
  }

  async function copyTextSafe(text) {
    if (!text) {
      return false;
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (_err) {
      // Fallback below
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return Boolean(ok);
    } catch (_err) {
      return false;
    }
  }

  function buildWechatEditorUrlFromTab(tabUrl) {
    const raw = String(tabUrl || "");
    if (!raw || raw.indexOf("mp.weixin.qq.com") === -1) {
      return "";
    }
    if (raw.indexOf("appmsg_edit") !== -1 || raw.indexOf("action=edit") !== -1) {
      return "";
    }
    const m = /[?&]token=([A-Za-z0-9_-]+)/.exec(raw);
    if (!m || !m[1]) {
      return "";
    }
    return (
      "https://mp.weixin.qq.com/cgi-bin/appmsg" +
      "?t=media/appmsg_edit_v2&action=edit&isNew=1&type=77&token=" +
      encodeURIComponent(m[1]) +
      "&lang=zh_CN"
    );
  }

  async function handleFloatOverlayOnPage(draft) {
    if (!ASSIST_FILL_ONLY || !NEVER_AUTO_PUBLISH || !draft || !draft.id) {
      return;
    }
    try {
      await fetchJson("/api/extension/start-handoff", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ draft_id: Number(draft.id), open_browser: false, open_folder: false }),
      });
    } catch (_err) {}

    if (draft.platform === "wechat" && state.activeTabId) {
      const wxEditor = buildWechatEditorUrlFromTab(state.activeTabUrl);
      if (wxEditor && typeof chrome !== "undefined" && chrome.tabs && chrome.tabs.update) {
        await chrome.tabs.update(state.activeTabId, { url: wxEditor });
        window.close();
        return;
      }
    }

    if (state.activeTabId && state.activePlatform === draft.platform) {
      try {
        await chrome.scripting.executeScript({
          target: { tabId: state.activeTabId },
          files: ["platforms.js", "fill_content.js", "handoff_overlay.js"],
        });
        await chrome.scripting.executeScript({
          target: { tabId: state.activeTabId },
          func: function () {
            if (typeof window.__PETENNA_INIT_OVERLAY__ === "function") {
              window.__PETENNA_INIT_OVERLAY__();
            }
          },
        });
        window.close();
        return;
      } catch (_err) {}
    }

    const pMeta = (window.PLATFORM_META && window.PLATFORM_META[draft.platform]) || {};
    if (pMeta.publishUrl && typeof chrome !== "undefined" && chrome.tabs && chrome.tabs.create) {
      await chrome.tabs.create({ url: pMeta.publishUrl });
      window.close();
    }
  }

  async function handleFillDraft(draft) {
    if (!ASSIST_FILL_ONLY || !NEVER_AUTO_PUBLISH) {
      return;
    }
    if (!state.activeTabId || state.activePlatform !== draft.platform) {
      showNotice("请先切到对应平台创作页后再点击填入", "warn");
      return;
    }

    // If user is on WeChat OA home page (?token=...) rather than article editor, jump straight to editor!
    if (draft.platform === "wechat") {
      const wxEditor = buildWechatEditorUrlFromTab(state.activeTabUrl);
      if (wxEditor && typeof chrome !== "undefined" && chrome.tabs && chrome.tabs.update) {
        try {
          await fetchJson("/api/extension/start-handoff", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ draft_id: Number(draft.id), open_browser: false, open_folder: false }),
          });
        } catch (_err) {}
        await chrome.tabs.update(state.activeTabId, { url: wxEditor });
        window.close();
        return;
      }
    }

    // Always copy rich formatted body + plain fallback to clipboard first as zero-loss backup
    await copyRichTextSafe(
      draft.body_with_tags || draft.full_copy_text || draft.title || "",
      draft.body_html || ""
    );

    const platformMeta = (window.PLATFORM_META && window.PLATFORM_META[draft.platform]) || {
      key: draft.platform,
    };

    try {
      await chrome.scripting.executeScript({
        target: { tabId: state.activeTabId },
        files: ["fill_content.js"],
      });
      const results = await chrome.scripting.executeScript({
        target: { tabId: state.activeTabId },
        func: function (payload, meta) {
          if (typeof window.__PETENNA_FILL_DRAFT__ === "function") {
            return window.__PETENNA_FILL_DRAFT__(payload, meta);
          }
          return { ok: false, message: "填充器未就绪，文案已复制到剪贴板" };
        },
        args: [draft, platformMeta],
      });
      const res = results && results[0] ? results[0].result : null;
      if (res && res.ok) {
        showNotice(res.message || "🛡️ 已填入草稿，请自行核对配图并手动点击发布", "ok");
      } else {
        showNotice(
          (res && res.message) || "未找到编辑器输入框，完整文案已复制到剪贴板可直接 Ctrl+V",
          "warn"
        );
      }
    } catch (err) {
      showNotice(
        "无法注入当前页面（已自动复制完整文案到剪贴板，可直接 Ctrl+V）：" + String(err && err.message ? err.message : err),
        "warn"
      );
    }
  }

  async function handleOpenMediaFolder(draft) {
    try {
      const res = await fetchJson("/api/drafts/" + encodeURIComponent(draft.id) + "/safe-handoff", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ open_folder: true, dry_run: false }),
      });
      showNotice(
        res.folder_opened
          ? "📂 已弹出本地素材目录，可直接把图片/视频拖进浏览器"
          : "📂 " + (res.message || "素材目录已定位"),
        "ok"
      );
    } catch (err) {
      showNotice("打开素材目录失败：" + err.message, "warn");
    }
  }

  async function handleMarkPublished(draft, cardEl) {
    try {
      await fetchJson("/api/drafts/" + encodeURIComponent(draft.id) + "/status", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: "published" }),
      });
      if (cardEl && cardEl.parentNode) {
        cardEl.parentNode.removeChild(cardEl);
      }
      showNotice("✅ 已标记为手动发布并移出待发列表", "ok");
      await loadDrafts();
    } catch (err) {
      showNotice("更新状态失败：" + err.message, "warn");
    }
  }

  function renderOfflineState() {
    const main = byId("main-content");
    if (!main) {
      return;
    }
    main.innerHTML = "";
    const box = document.createElement("div");
    box.className = "empty-state";
    const h3 = document.createElement("h3");
    h3.textContent = "未检测到本地 Petenna 工作台";
    const p1 = document.createElement("p");
    p1.textContent = "请先在本地启动控制台服务（127.0.0.1:8787），再点右上角 ↻ 刷新。";
    const p2 = document.createElement("p");
    const code = document.createElement("code");
    code.textContent = "py -3 scripts/web_console.py";
    p2.appendChild(code);
    box.appendChild(h3);
    box.appendChild(p1);
    box.appendChild(p2);
    main.appendChild(box);
  }

  function renderDraftCards() {
    const main = byId("main-content");
    if (!main) {
      return;
    }
    main.innerHTML = "";
    if (!state.drafts.length) {
      const box = document.createElement("div");
      box.className = "empty-state";
      const h3 = document.createElement("h3");
      h3.textContent =
        state.filterMode === "current" && state.activePlatform
          ? "当前平台暂无待发草稿"
          : "当前项目暂无待发草稿";
      const p = document.createElement("p");
      p.textContent = "可切换「全部 13 平台」或点击右上角「打开工作台」生成新内容。";
      box.appendChild(h3);
      box.appendChild(p);
      main.appendChild(box);
      return;
    }

    const metaMap = window.PLATFORM_META || {};
    for (let i = 0; i < state.drafts.length; i += 1) {
      const d = state.drafts[i];
      const pMeta = metaMap[d.platform] || { name: d.platform, shortName: d.platform };
      const isMatched = Boolean(state.activePlatform && state.activePlatform === d.platform);

      const card = document.createElement("article");
      card.className = "draft-card" + (isMatched ? " matched" : "");

      const metaRow = document.createElement("div");
      metaRow.className = "card-meta";

      const metaLeft = document.createElement("div");
      metaLeft.className = "meta-left";

      const platPill = document.createElement("span");
      platPill.className = "pill pill-plat";
      platPill.textContent = pMeta.name || d.platform;
      metaLeft.appendChild(platPill);

      const mediaPill = document.createElement("span");
      if (d.has_english_video) {
        mediaPill.className = "pill pill-video";
        mediaPill.textContent = "🎬 英文视频就绪";
      } else if (d.media_ready) {
        mediaPill.className = "pill pill-ok";
        mediaPill.textContent = "✅ 素材就绪";
      } else {
        mediaPill.className = "pill";
        mediaPill.textContent = "📝 纯文案";
      }
      metaLeft.appendChild(mediaPill);

      const quotaPill = document.createElement("span");
      quotaPill.className = "pill pill-quota";
      quotaPill.textContent =
        "今日已发 " + Number(d.today_pushed || 0) + "/" + Number(d.daily_limit || 1);

      metaRow.appendChild(metaLeft);
      metaRow.appendChild(quotaPill);
      card.appendChild(metaRow);

      const titleEl = document.createElement("h4");
      titleEl.className = "card-title";
      titleEl.textContent = d.title || "(无标题草稿 #" + d.id + ")";
      card.appendChild(titleEl);

      const excerptEl = document.createElement("p");
      excerptEl.className = "card-excerpt";
      excerptEl.textContent = (d.body_with_tags || d.body || "暂无正文摘要").slice(0, 110);
      card.appendChild(excerptEl);

      const actions = document.createElement("div");
      actions.className = "card-actions";

      const btnFill = document.createElement("button");
      btnFill.type = "button";
      btnFill.className = "btn " + (isMatched ? "btn-fill" : "");
      btnFill.textContent = "✨ 填入当前编辑页";
      btnFill.disabled = !isMatched;
      btnFill.title = isMatched
        ? "先复制备份，再仅填入标题与正文（绝不自动发布）"
        : "请先在浏览器打开「" + (pMeta.name || d.platform) + "」创作页后再点击填入";
      btnFill.addEventListener("click", function () {
        handleFillDraft(d);
      });

      const btnMediaPath = document.createElement("button");
      btnMediaPath.type = "button";
      btnMediaPath.className = "btn";
      btnMediaPath.textContent = "📋 复制素材路径";
      btnMediaPath.title = "复制本地素材路径，点平台上传后在文件选择框按 Ctrl+V 回车即可";
      btnMediaPath.addEventListener("click", async function () {
        const targetPath = resolveMediaCopyPath(d);
        if (!targetPath) {
          showNotice("当前草稿暂无本地素材路径，可先在工作台生成素材", "warn");
          return;
        }
        const ok = await copyTextSafe(targetPath);
        if (ok) {
          flashButtonCopied(btnMediaPath, "✅ 复制成功");
          showNotice("✅ 复制成功！素材路径已写入剪贴板（点上传后按 Ctrl+V 回车即可）", "ok");
        } else {
          showNotice("复制路径失败：" + targetPath, "warn");
        }
      });

      const btnCopy = document.createElement("button");
      btnCopy.type = "button";
      btnCopy.className = "btn";
      btnCopy.textContent = "📋 复制带排版文案";
      btnCopy.addEventListener("click", async function () {
        const ok = await copyRichTextSafe(
          d.body_with_tags || d.full_copy_text || d.title || "",
          d.body_html || ""
        );
        if (ok) {
          flashButtonCopied(btnCopy, "✅ 复制成功");
          showNotice("✅ 复制成功！带排版正文与话题已写入剪贴板，按 Ctrl+V 即可", "ok");
        } else {
          showNotice("复制失败，请稍后重试", "warn");
        }
      });

      const btnFloat = document.createElement("button");
      btnFloat.type = "button";
      btnFloat.className = "btn";
      btnFloat.textContent = "📌 悬浮顶部(可拖动)";
      btnFloat.title = "关闭此固定弹窗，在页面最顶部打开可自由拖动的安全接力浮窗（公众号自动直达图文编辑页）";
      btnFloat.addEventListener("click", function () {
        handleFloatOverlayOnPage(d);
      });

      const btnDone = document.createElement("button");
      btnDone.type = "button";
      btnDone.className = "btn btn-done";
      btnDone.textContent = "✅ 已手动发布";
      btnDone.addEventListener("click", function () {
        handleMarkPublished(d, card);
      });

      actions.appendChild(btnFill);
      actions.appendChild(btnMediaPath);
      actions.appendChild(btnCopy);
      actions.appendChild(btnFloat);
      actions.appendChild(btnDone);
      card.appendChild(actions);

      main.appendChild(card);
    }
  }

  async function loadDrafts() {
    const params = new URLSearchParams();
    if (state.projectId) {
      params.set("project_id", state.projectId);
    }
    if (state.filterMode === "current" && state.activePlatform) {
      params.set("platform", state.activePlatform);
    }
    params.set("limit", "30");

    const data = await fetchJson("/api/extension/drafts?" + params.toString());
    state.projects = Array.isArray(data.projects) ? data.projects : [];
    state.projectId = String(data.project_id || state.projectId || "");
    state.drafts = Array.isArray(data.drafts) ? data.drafts : [];
    state.platformCounts = data.platform_counts && typeof data.platform_counts === "object" ? data.platform_counts : {};
    state.totalPending = Number(data.total_pending || state.drafts.length || 0);

    if (state.projectId) {
      await saveStoredProjectId(state.projectId);
    }
    renderProjectSelector();
    renderTabContext();
    renderDraftCards();
  }

  async function refreshAll(initial) {
    hideNotice();
    await detectActiveTab();
    if (initial) {
      const savedPid = await readStoredProjectId();
      if (savedPid) {
        state.projectId = savedPid;
      }
      state.filterMode = state.activePlatform ? "current" : "all";
    }
    try {
      const status = await fetchJson("/api/extension/status");
      state.online = Boolean(status && status.ok);
      renderStatusHeader(state.online);
      await loadDrafts();
    } catch (_err) {
      state.online = false;
      renderStatusHeader(false);
      renderTabContext();
      renderOfflineState();
    }
  }

  function bindEvents() {
    const btnRefresh = byId("btn-refresh");
    if (btnRefresh) {
      btnRefresh.addEventListener("click", function () {
        refreshAll(false);
      });
    }

    const btnOpenConsole = byId("btn-open-console");
    if (btnOpenConsole) {
      btnOpenConsole.addEventListener("click", function () {
        if (typeof chrome !== "undefined" && chrome.tabs && chrome.tabs.create) {
          chrome.tabs.create({ url: CONSOLE_BASE + "/" });
        }
      });
    }

    const projSel = byId("project-select");
    if (projSel) {
      projSel.addEventListener("change", async function () {
        state.projectId = projSel.value;
        await saveStoredProjectId(state.projectId);
        if (state.online) {
          loadDrafts().catch(function (err) {
            showNotice("切换项目失败：" + err.message, "warn");
          });
        }
      });
    }

    const btnCurr = byId("filter-current");
    const btnAll = byId("filter-all");
    if (btnCurr) {
      btnCurr.addEventListener("click", function () {
        if (!state.activePlatform) {
          return;
        }
        state.filterMode = "current";
        if (state.online) {
          loadDrafts().catch(function (err) {
            showNotice("筛选失败：" + err.message, "warn");
          });
        }
      });
    }
    if (btnAll) {
      btnAll.addEventListener("click", function () {
        state.filterMode = "all";
        if (state.online) {
          loadDrafts().catch(function (err) {
            showNotice("筛选失败：" + err.message, "warn");
          });
        }
      });
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    bindEvents();
    refreshAll(true);
  });
})();
