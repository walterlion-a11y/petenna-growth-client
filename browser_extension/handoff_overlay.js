/* Petenna Companion Extension — On-demand Bottom-Right Safe Handoff Overlay
 * STRICT SAFETY INVARIANTS:
 *   - ASSIST_FILL_ONLY = true, NEVER_AUTO_PUBLISH = true.
 *   - ZERO DOM injection when no matching active handoff exists (100% invisible during normal browsing).
 *   - NEVER auto-fills any editor on page load; filling runs ONLY when user explicitly clicks "✨ 填入文案".
 *   - NEVER clicks any publish/submit/share/like/follow button.
 *   - ZERO background timers or periodic polling.
 */
(function (root) {
  "use strict";

  const ASSIST_FILL_ONLY = true;
  const NEVER_AUTO_PUBLISH = true;
  const OVERLAY_ROOT_ID = "__petenna_handoff_root__";

  if (typeof window === "undefined" || typeof document === "undefined") {
    return;
  }
  if (window.top !== window.self) {
    return;
  }
  if (root.__PETENNA_HANDOFF_OVERLAY_BOOTSTRAPPED__) {
    return;
  }
  root.__PETENNA_HANDOFF_OVERLAY_BOOTSTRAPPED__ = true;

  function sendBgMessage(payload) {
    return new Promise(function (resolve) {
      try {
        if (
          typeof chrome === "undefined" ||
          !chrome.runtime ||
          typeof chrome.runtime.sendMessage !== "function"
        ) {
          resolve({ ok: false, active: false, handoff: null });
          return;
        }
        chrome.runtime.sendMessage(payload, function (response) {
          if (chrome.runtime && chrome.runtime.lastError) {
            resolve({ ok: false, active: false, handoff: null });
            return;
          }
          resolve(response || { ok: false, active: false, handoff: null });
        });
      } catch (_err) {
        resolve({ ok: false, active: false, handoff: null });
      }
    });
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
        // Fallback to plain text clipboard below
      }
    }
    return await copyTextSafe(plain);
  }

  function resolveMediaCopyPath(handoff) {
    if (!handoff || typeof handoff !== "object") {
      return "";
    }
    if (handoff.media_copy_path) {
      return String(handoff.media_copy_path).trim();
    }
    if (Array.isArray(handoff.media_files) && handoff.media_files.length > 0) {
      return String((handoff.media_files[0] && handoff.media_files[0].path) || "").trim();
    }
    return String(handoff.bundle_dir || "").trim();
  }

  async function copyTextSafe(text) {
    const content = String(text || "");
    if (!content) {
      return false;
    }
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(content);
        return true;
      }
    } catch (_err) {
      // Fallback to hidden textarea below
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = content;
      ta.setAttribute("readonly", "readonly");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      ta.style.top = "0";
      ta.style.opacity = "0";
      (document.body || document.documentElement).appendChild(ta);
      ta.focus();
      ta.select();
      const copied = Boolean(document.execCommand("copy"));
      if (ta.parentNode) {
        ta.parentNode.removeChild(ta);
      }
      return copied;
    } catch (_err) {
      return false;
    }
  }

  function removeOverlay() {
    const existing = document.getElementById(OVERLAY_ROOT_ID);
    if (existing && existing.parentNode) {
      existing.parentNode.removeChild(existing);
    }
  }

  function buildStyles() {
    return [
      ":host { all: initial; position: fixed; top: 12px; left: 50%; transform: translateX(-50%); z-index: 2147483647; width: 360px; max-width: calc(100vw - 24px); font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif; }",
      ":host([data-dragged='1']) { transform: none; }",
      "* { box-sizing: border-box; }",
      ".card { width: 100%; background: rgba(255, 255, 255, 0.98); color: #0f172a; border: 1px solid #cbd5e1; border-radius: 14px; box-shadow: 0 18px 42px rgba(15, 23, 42, 0.18), 0 2px 8px rgba(15, 23, 42, 0.08); overflow: hidden; backdrop-filter: blur(8px); cursor: grab; user-select: none; touch-action: none; }",
      ".card:active { cursor: grabbing; }",
      ".safe-bar { height: 4px; width: 100%; background: linear-gradient(90deg, #059669 0%, #10b981 100%); cursor: grab; }",
      ".inner { padding: 10px 14px 10px; }",
      ".head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; cursor: grab; user-select: none; touch-action: none; }",
      ".head:active, .safe-bar:active { cursor: grabbing; }",
      ".head.collapsed { margin-bottom: 0; }",
      ".head-left { display: inline-flex; align-items: center; gap: 6px; min-width: 0; }",
      ".head-actions { display: inline-flex; align-items: center; gap: 5px; flex-shrink: 0; }",
      ".drag-hint { font-size: 11px; color: #94a3b8; font-weight: 600; letter-spacing: 0.5px; }",
      ".badge { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; font-weight: 700; color: #065f46; background: #ecfdf5; border: 1px solid #a7f3d0; border-radius: 999px; padding: 3px 9px; line-height: 1.3; }",
      ".close-btn { appearance: none; border: 1px solid #e2e8f0; background: #f8fafc; color: #64748b; width: 24px; height: 24px; border-radius: 7px; font-size: 12px; line-height: 1; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; transition: background 0.15s ease, color 0.15s ease; }",
      ".close-btn:hover { background: #f1f5f9; color: #0f172a; }",
      ".title { margin: 0 0 7px; font-size: 13.5px; font-weight: 700; color: #0f172a; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word; }",
      ".meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 10px; }",
      ".pill { display: inline-flex; align-items: center; gap: 3px; font-size: 11px; font-weight: 600; color: #334155; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 2px 7px; line-height: 1.4; }",
      ".pill-ok { color: #065f46; background: #ecfdf5; border-color: #a7f3d0; }",
      ".status { margin: 0 0 9px; padding: 6px 9px; border-radius: 8px; font-size: 11.5px; line-height: 1.45; display: none; }",
      ".status.show { display: block; }",
      ".status-ok { background: #ecfdf5; color: #065f46; border: 1px solid #a7f3d0; }",
      ".status-warn { background: #fffbeb; color: #92400e; border: 1px solid #fde68a; }",
      ".actions { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; }",
      ".actions-two { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }",
      ".actions-one { display: flex; }",
      ".btn { appearance: none; border: 1px solid #cbd5e1; background: #ffffff; color: #0f172a; border-radius: 9px; padding: 8px 6px; font-size: 12px; font-weight: 600; line-height: 1.25; cursor: pointer; text-align: center; white-space: nowrap; transition: background 0.15s ease, border-color 0.15s ease, transform 0.08s ease; }",
      ".btn:hover:not(:disabled) { background: #f8fafc; border-color: #94a3b8; }",
      ".btn:active:not(:disabled) { transform: translateY(1px); }",
      ".btn:disabled { opacity: 0.55; cursor: not-allowed; }",
      ".btn-primary { background: #059669; border-color: #059669; color: #ffffff; }",
      ".btn-primary:hover:not(:disabled) { background: #047857; border-color: #047857; }",
      ".btn-done { background: #ecfdf5; border-color: #6ee7b7; color: #065f46; }",
      ".btn-done:hover:not(:disabled) { background: #d1fae5; border-color: #34d399; }",
      ".next-preview { margin: 0 0 10px; padding: 8px 10px; border-radius: 8px; background: #f8fafc; border: 1px solid #e2e8f0; font-size: 12px; color: #334155; line-height: 1.45; }",
      ".next-label { display: block; font-size: 11px; font-weight: 700; color: #065f46; margin-bottom: 2px; }",
      ".foot { margin-top: 9px; padding-top: 7px; border-top: 1px solid #f1f5f9; font-size: 11px; color: #64748b; text-align: center; line-height: 1.35; }",
    ].join("\n");
  }

  function mountHandoffOverlay(initialHandoff, initialNextDraft, platformMeta) {
    if (!ASSIST_FILL_ONLY || !NEVER_AUTO_PUBLISH) {
      return;
    }
    removeOverlay();

    const host = document.createElement("div");
    host.id = OVERLAY_ROOT_ID;
    const shadow = host.attachShadow({ mode: "open" });

    const styleEl = document.createElement("style");
    styleEl.textContent = buildStyles();
    shadow.appendChild(styleEl);

    const card = document.createElement("div");
    card.className = "card";
    card.setAttribute("role", "dialog");
    card.setAttribute("aria-label", "Petenna 安全接力浮窗");

    const safeBar = document.createElement("div");
    safeBar.className = "safe-bar";
    card.appendChild(safeBar);

    const inner = document.createElement("div");
    inner.className = "inner";
    card.appendChild(inner);
    shadow.appendChild(card);

    let currentHandoff = initialHandoff;
    let currentNextDraft = initialNextDraft || null;
    let currentMeta = platformMeta || { key: initialHandoff.platform, name: initialHandoff.platform };
    let viewMode = "active"; // "active" | "completed"
    let completionMeta = null;
    let statusText = "";
    let statusKind = "ok";
    let isCollapsed = false;

    function attachDragBehavior(handleEl) {
      if (!handleEl || handleEl.dataset.dragBound === "1") {
        return;
      }
      handleEl.dataset.dragBound = "1";
      handleEl.addEventListener("pointerdown", function (evt) {
        if (evt.button !== 0) {
          return;
        }
        const target = evt.target;
        if (
          target &&
          target.closest &&
          target.closest("button, a, input, textarea, select")
        ) {
          return;
        }
        const rect = host.getBoundingClientRect();
        const offsetX = evt.clientX - rect.left;
        const offsetY = evt.clientY - rect.top;
        const pointerId = evt.pointerId;
        host.setAttribute("data-dragged", "1");
        host.style.position = "fixed";
        host.style.right = "auto";
        host.style.bottom = "auto";
        host.style.transform = "none";
        host.style.left = rect.left + "px";
        host.style.top = rect.top + "px";

        try {
          if (typeof handleEl.setPointerCapture === "function") {
            handleEl.setPointerCapture(pointerId);
          }
        } catch (_err) {}

        function onMove(moveEvt) {
          const curRect = host.getBoundingClientRect();
          const maxLeft = Math.max(8, window.innerWidth - curRect.width - 8);
          const maxTop = Math.max(8, window.innerHeight - Math.min(curRect.height, 80) - 8);
          const nextLeft = Math.min(maxLeft, Math.max(8, moveEvt.clientX - offsetX));
          const nextTop = Math.min(maxTop, Math.max(8, moveEvt.clientY - offsetY));
          host.style.left = nextLeft + "px";
          host.style.top = nextTop + "px";
        }

        function onUp() {
          try {
            if (typeof handleEl.releasePointerCapture === "function") {
              handleEl.releasePointerCapture(pointerId);
            }
          } catch (_err) {}
          handleEl.removeEventListener("pointermove", onMove);
          handleEl.removeEventListener("pointerup", onUp);
          handleEl.removeEventListener("pointercancel", onUp);
          window.removeEventListener("pointermove", onMove, true);
          window.removeEventListener("pointerup", onUp, true);
          window.removeEventListener("pointercancel", onUp, true);
        }

        handleEl.addEventListener("pointermove", onMove);
        handleEl.addEventListener("pointerup", onUp);
        handleEl.addEventListener("pointercancel", onUp);
        window.addEventListener("pointermove", onMove, true);
        window.addEventListener("pointerup", onUp, true);
        window.addEventListener("pointercancel", onUp, true);
        evt.preventDefault();
      });
    }

    attachDragBehavior(card);

    function setStatus(msg, kind) {
      statusText = String(msg || "");
      statusKind = kind === "warn" ? "warn" : "ok";
      const statusEl = inner.querySelector(".status");
      if (statusEl) {
        statusEl.textContent = statusText;
        statusEl.className =
          "status" +
          (statusText ? " show " + (statusKind === "warn" ? "status-warn" : "status-ok") : "");
      }
    }

    async function handleCloseOverlay() {
      await sendBgMessage({ type: "CLEAR_HANDOFF" });
      removeOverlay();
    }

    async function handleFillClick(btnFill) {
      if (!ASSIST_FILL_ONLY || !NEVER_AUTO_PUBLISH || !currentHandoff) {
        return;
      }
      if (btnFill) {
        btnFill.disabled = true;
      }
      try {
        const backupText =
          currentHandoff.body_with_tags ||
          currentHandoff.full_copy_text ||
          currentHandoff.body ||
          currentHandoff.title ||
          "";
        await copyRichTextSafe(backupText, currentHandoff.body_html || "");

        const metaMap = root.PLATFORM_META || {};
        const resolvedMeta = metaMap[currentHandoff.platform] || currentMeta;
        if (typeof root.__PETENNA_FILL_DRAFT__ === "function") {
          const res = root.__PETENNA_FILL_DRAFT__(currentHandoff, resolvedMeta);
          if (res && res.ok) {
            const detail =
              res.filled_title && res.filled_body
                ? "标题与正文"
                : res.filled_body
                  ? "正文（如页面有单独标题框可点上方「📋 复制标题」）"
                  : "标题";
            setStatus("✨ 已填入" + detail + "并同步复制剪贴板，核对后请亲手点发布", "ok");
          } else {
            const isXhs = currentHandoff && currentHandoff.platform === "xiaohongshu";
            setStatus(
              isXhs
                ? "📋 小红书需先上传图片/视频才会出现输入框：请先点「📋 复制素材路径」上传，框出现后再点一次「✨ 填入文案」（文案已复制备份）"
                : "📋 未检测到输入框，完整文案已复制到剪贴板，点开编辑框按 Ctrl+V 即可",
              "warn"
            );
          }
        } else {
          setStatus("📋 完整文案已复制到剪贴板，请直接按 Ctrl+V 粘贴", "warn");
        }
      } finally {
        if (btnFill) {
          btnFill.disabled = false;
        }
      }
    }

    async function handleCopyMediaPathClick(btnCopyPath) {
      if (!currentHandoff) {
        return;
      }
      if (btnCopyPath) {
        btnCopyPath.disabled = true;
      }
      try {
        const mediaPath = resolveMediaCopyPath(currentHandoff);
        if (!mediaPath) {
          setStatus("当前草稿暂无本地素材路径，可先在工作台生成素材", "warn");
          return;
        }
        const ok = await copyTextSafe(mediaPath);
        if (ok) {
          if (btnCopyPath) {
            const origText = btnCopyPath.dataset.origLabel || btnCopyPath.textContent || "📋 复制素材路径";
            btnCopyPath.dataset.origLabel = origText;
            btnCopyPath.textContent = "✅ 复制成功";
            btnCopyPath.style.background = "#059669";
            btnCopyPath.style.borderColor = "#059669";
            btnCopyPath.style.color = "#ffffff";
            window.setTimeout(function () {
              btnCopyPath.textContent = origText;
              btnCopyPath.style.background = "";
              btnCopyPath.style.borderColor = "";
              btnCopyPath.style.color = "";
            }, 2000);
          }
          const isSingle =
            Array.isArray(currentHandoff.media_files) && currentHandoff.media_files.length === 1;
          setStatus(
            isSingle
              ? "✅ 复制成功！素材路径已复制，点网页上传后按 Ctrl+V 回车即可秒选"
              : "✅ 复制成功！素材目录路径已复制，点网页上传后 Ctrl+V 回车即可全选图片",
            "ok"
          );
        } else {
          setStatus("复制素材路径失败，路径：" + mediaPath, "warn");
        }
      } finally {
        if (btnCopyPath) {
          btnCopyPath.disabled = false;
        }
      }
    }

    async function handleOpenFolderClick(btnFolder) {
      if (!currentHandoff || !currentHandoff.draft_id) {
        return;
      }
      if (btnFolder) {
        btnFolder.disabled = true;
      }
      try {
        const res = await sendBgMessage({
          type: "OPEN_MEDIA_FOLDER",
          draft_id: currentHandoff.draft_id,
        });
        if (res && res.ok) {
          setStatus(
            res.folder_opened
              ? "📂 已弹出本地素材目录，直接拖入页面上传即可"
              : "📂 " + (res.message || "已定位本地素材目录"),
            "ok"
          );
        } else {
          setStatus("打开素材目录失败，请确认本地 8787 工作台已启动", "warn");
        }
      } finally {
        if (btnFolder) {
          btnFolder.disabled = false;
        }
      }
    }

    async function handleCompleteClick(btnDone) {
      if (!currentHandoff || !currentHandoff.draft_id) {
        return;
      }
      if (btnDone) {
        btnDone.disabled = true;
      }
      try {
        const res = await sendBgMessage({
          type: "COMPLETE_HANDOFF",
          draft_id: currentHandoff.draft_id,
          switch_next: false,
          account_id: currentHandoff.account_id || "",
        });
        if (res && res.ok) {
          completionMeta = {
            completedDraftId: currentHandoff.draft_id,
            accountId: currentHandoff.account_id || "",
            hasNext: Boolean(res.has_next && res.next_draft),
            nextDraft: res.next_draft || null,
            todayPushed: Number(res.today_pushed ?? (Number(currentHandoff.today_pushed || 0) + 1)),
            dailyLimit: Number(res.daily_limit ?? currentHandoff.daily_limit ?? 1),
          };
          viewMode = "completed";
          statusText = "";
          render();
        } else {
          setStatus("标记已发布失败：" + String((res && res.error) || "请检查本地工作台"), "warn");
        }
      } finally {
        if (btnDone) {
          btnDone.disabled = false;
        }
      }
    }

    async function handleSwitchNextClick(btnNext) {
      if (!completionMeta || !completionMeta.completedDraftId) {
        return;
      }
      if (btnNext) {
        btnNext.disabled = true;
      }
      try {
        const res = await sendBgMessage({
          type: "COMPLETE_HANDOFF",
          draft_id: completionMeta.completedDraftId,
          switch_next: true,
          account_id: completionMeta.accountId || "",
        });
        if (res && res.ok && res.handoff) {
          currentHandoff = res.handoff;
          currentNextDraft = res.next_draft || null;
          const metaMap = root.PLATFORM_META || {};
          const nextPlat = String(currentHandoff.platform || "").toLowerCase();
          currentMeta = metaMap[nextPlat] || currentMeta;

          // Navigate straight to a fresh blank publish/editor page for the next draft
          let nextUrl = String(currentHandoff.creator_url || (currentMeta && currentMeta.publishUrl) || "").trim();
          if (nextPlat === "wechat") {
            const wxTok = extractWechatToken(window.location.href);
            if (wxTok) {
              nextUrl =
                "https://mp.weixin.qq.com/cgi-bin/appmsg" +
                "?t=media/appmsg_edit_v2&action=edit&isNew=1&type=77&token=" +
                encodeURIComponent(wxTok) +
                "&lang=zh_CN";
            } else {
              nextUrl = "https://mp.weixin.qq.com/";
            }
          }
          if (nextUrl) {
            setStatus("🚀 正在打开发布编辑页进入下一篇…", "ok");
            if (window.location.href === nextUrl) {
              window.location.reload();
            } else {
              window.location.href = nextUrl;
            }
            return;
          }

          viewMode = "active";
          statusText = "➡️ 已切换下一篇草稿，请亲手点击「✨ 填入文案」";
          statusKind = "ok";
          render();
        } else {
          setStatus("暂无可切换的下一篇草稿或已达今日安全上限", "warn");
        }
      } finally {
        if (btnNext) {
          btnNext.disabled = false;
        }
      }
    }

    function render() {
      while (inner.firstChild) {
        inner.removeChild(inner.firstChild);
      }

      const platName = (currentMeta && currentMeta.name) || (currentHandoff && currentHandoff.platform) || "平台";

      const head = document.createElement("div");
      head.className = "head" + (isCollapsed ? " collapsed" : "");
      head.title = "按住可拖动窗口位置";

      const headLeft = document.createElement("div");
      headLeft.className = "head-left";

      const badge = document.createElement("span");
      badge.className = "badge";
      const acctSuffix =
        currentHandoff && currentHandoff.account_name
          ? " · " + String(currentHandoff.account_name)
          : "";
      badge.textContent = "🛡️ 安全接力 · " + platName + acctSuffix;
      headLeft.appendChild(badge);

      const dragHint = document.createElement("span");
      dragHint.className = "drag-hint";
      dragHint.textContent = "⋮⋮ 可拖动 v1.5.4";
      headLeft.appendChild(dragHint);
      head.appendChild(headLeft);

      const headActions = document.createElement("div");
      headActions.className = "head-actions";

      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "close-btn";
      toggleBtn.textContent = isCollapsed ? "＋" : "－";
      toggleBtn.title = isCollapsed ? "展开接力卡" : "折叠收起";
      toggleBtn.addEventListener("click", function () {
        isCollapsed = !isCollapsed;
        render();
      });
      headActions.appendChild(toggleBtn);

      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "close-btn";
      closeBtn.textContent = "✕";
      closeBtn.title = "关闭安全接力浮窗";
      closeBtn.addEventListener("click", function () {
        handleCloseOverlay();
      });
      headActions.appendChild(closeBtn);
      head.appendChild(headActions);
      inner.appendChild(head);

      if (isCollapsed) {
        return;
      }

      if (viewMode === "completed" && completionMeta) {
        const doneTitle = document.createElement("div");
        doneTitle.className = "title";
        doneTitle.textContent = "✅ 已标记发布完成并同步归档";
        inner.appendChild(doneTitle);

        const metaRow = document.createElement("div");
        metaRow.className = "meta";
        const quotaPill = document.createElement("span");
        quotaPill.className = "pill pill-ok";
        quotaPill.textContent =
          "今日配额 " + completionMeta.todayPushed + "/" + completionMeta.dailyLimit;
        metaRow.appendChild(quotaPill);
        inner.appendChild(metaRow);

        const statusEl = document.createElement("div");
        statusEl.className =
          "status" +
          (statusText ? " show " + (statusKind === "warn" ? "status-warn" : "status-ok") : "");
        statusEl.textContent = statusText;
        inner.appendChild(statusEl);

        if (completionMeta.hasNext && completionMeta.nextDraft) {
          const nextBox = document.createElement("div");
          nextBox.className = "next-preview";
          const nextLabel = document.createElement("span");
          nextLabel.className = "next-label";
          nextLabel.textContent = "下一篇待发草稿已就绪";
          const nextTitle = document.createElement("div");
          nextTitle.textContent = String(
            completionMeta.nextDraft.title || "(草稿 #" + completionMeta.nextDraft.id + ")"
          );
          nextBox.appendChild(nextLabel);
          nextBox.appendChild(nextTitle);
          inner.appendChild(nextBox);

          const actions = document.createElement("div");
          actions.className = "actions-two";

          const btnNext = document.createElement("button");
          btnNext.type = "button";
          btnNext.className = "btn btn-primary";
          btnNext.textContent = "➡️ 换下一篇";
          btnNext.addEventListener("click", function () {
            handleSwitchNextClick(btnNext);
          });

          const btnFinish = document.createElement("button");
          btnFinish.type = "button";
          btnFinish.className = "btn";
          btnFinish.textContent = "完成关闭";
          btnFinish.addEventListener("click", function () {
            handleCloseOverlay();
          });

          actions.appendChild(btnNext);
          actions.appendChild(btnFinish);
          inner.appendChild(actions);
        } else {
          const actions = document.createElement("div");
          actions.className = "actions-one";
          const btnFinish = document.createElement("button");
          btnFinish.type = "button";
          btnFinish.className = "btn btn-primary";
          btnFinish.style.width = "100%";
          btnFinish.textContent = "完成关闭";
          btnFinish.addEventListener("click", function () {
            handleCloseOverlay();
          });
          actions.appendChild(btnFinish);
          inner.appendChild(actions);
        }
      } else {
        const titleEl = document.createElement("div");
        titleEl.className = "title";
        titleEl.textContent = String(
          (currentHandoff && currentHandoff.title) ||
            "(无标题草稿 #" + String((currentHandoff && currentHandoff.draft_id) || "") + ")"
        );
        inner.appendChild(titleEl);

        const mediaCount = Array.isArray(currentHandoff && currentHandoff.media_files)
          ? currentHandoff.media_files.length
          : 0;
        const todayPushed = Number((currentHandoff && currentHandoff.today_pushed) || 0);
        const dailyLimit = Number((currentHandoff && currentHandoff.daily_limit) || 1);

        const metaRow = document.createElement("div");
        metaRow.className = "meta";

        const quotaPill = document.createElement("span");
        quotaPill.className = "pill";
        quotaPill.textContent = "今日进度 " + todayPushed + "/" + dailyLimit;
        metaRow.appendChild(quotaPill);

        const mediaPill = document.createElement("span");
        mediaPill.className = "pill" + (mediaCount > 0 ? " pill-ok" : "");
        mediaPill.textContent = mediaCount > 0 ? "🖼️ " + mediaCount + " 个素材" : "📝 纯文案";
        metaRow.appendChild(mediaPill);

        if (currentNextDraft && currentNextDraft.id) {
          const queuedPill = document.createElement("span");
          queuedPill.className = "pill";
          queuedPill.textContent = "还有下一篇";
          metaRow.appendChild(queuedPill);
        }

        if (currentHandoff && currentHandoff.title) {
          const copyTitleBtn = document.createElement("button");
          copyTitleBtn.type = "button";
          copyTitleBtn.className = "pill";
          copyTitleBtn.style.cursor = "pointer";
          copyTitleBtn.style.borderColor = "#93c5fd";
          copyTitleBtn.style.color = "#1d4ed8";
          copyTitleBtn.style.background = "#eff6ff";
          copyTitleBtn.textContent = "📋 复制标题";
          copyTitleBtn.title = "单独复制标题/短标题到剪贴板";
          copyTitleBtn.addEventListener("click", async function () {
            const rawT = String(currentHandoff.title || "").trim();
            const cleanT =
              currentHandoff.platform === "channels"
                ? rawT
                    .replace(/[^0-9A-Za-z\u4e00-\u9fff 《》“”：+%？?℃]+/g, " ")
                    .replace(/\s+/g, " ")
                    .trim()
                    .replace(/([\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])/g, "$1")
                    .slice(0, 16)
                : rawT;
            const ok = await copyTextSafe(cleanT || rawT);
            if (ok) {
              copyTitleBtn.textContent = "✅ 标题已复制";
              setStatus("✅ 标题已复制：" + (cleanT || rawT), "ok");
              window.setTimeout(function () {
                copyTitleBtn.textContent = "📋 复制标题";
              }, 1800);
            }
          });
          metaRow.appendChild(copyTitleBtn);
        }
        inner.appendChild(metaRow);

        const statusEl = document.createElement("div");
        statusEl.className =
          "status" +
          (statusText ? " show " + (statusKind === "warn" ? "status-warn" : "status-ok") : "");
        statusEl.textContent = statusText;
        inner.appendChild(statusEl);

        const actions = document.createElement("div");
        actions.className = "actions";

        const btnFill = document.createElement("button");
        btnFill.type = "button";
        btnFill.className = "btn btn-primary";
        btnFill.textContent = "✨ 填入文案";
        btnFill.title = "仅在您点击时复制并填入标题与正文（绝不自动发布）";
        btnFill.addEventListener("click", function () {
          handleFillClick(btnFill);
        });

        const btnCopyPath = document.createElement("button");
        btnCopyPath.type = "button";
        btnCopyPath.className = "btn";
        btnCopyPath.textContent = "📋 复制素材路径";
        btnCopyPath.title = "一键复制本地素材文件/文件夹路径，点网页上传后 Ctrl+V 回车即选";
        btnCopyPath.addEventListener("click", function () {
          handleCopyMediaPathClick(btnCopyPath);
        });

        const btnDone = document.createElement("button");
        btnDone.type = "button";
        btnDone.className = "btn btn-done";
        btnDone.textContent = "✅ 已发完";
        btnDone.title = "您人工点完平台发布后点此归档并消重";
        btnDone.addEventListener("click", function () {
          handleCompleteClick(btnDone);
        });

        actions.appendChild(btnFill);
        actions.appendChild(btnCopyPath);
        actions.appendChild(btnDone);
        inner.appendChild(actions);

        if (currentHandoff && currentHandoff.platform === "wechat") {
          const directEditorUrl = buildWechatNewArticleUrl(window.location.href);
          if (directEditorUrl) {
            const wxJumpBtn = document.createElement("button");
            wxJumpBtn.type = "button";
            wxJumpBtn.className = "btn btn-primary";
            wxJumpBtn.style.width = "100%";
            wxJumpBtn.style.marginTop = "7px";
            wxJumpBtn.textContent = "✍️ 进入微信公众号图文编辑页";
            wxJumpBtn.addEventListener("click", function () {
              window.location.href = directEditorUrl;
            });
            inner.appendChild(wxJumpBtn);
          }
        }
      }

      const foot = document.createElement("div");
      foot.className = "foot";
      foot.textContent =
        currentHandoff && currentHandoff.platform === "xiaohongshu"
          ? "小红书安全顺序：① 复制素材路径上传图文 → ② 点「✨ 填入文案」→ ③ 亲手发布"
          : "直连宽带 · 核对配图后请亲手点发布";
      inner.appendChild(foot);
    }

    render();
    (document.body || document.documentElement).appendChild(host);
  }

  function extractWechatToken(currentUrl) {
    const raw = String(currentUrl || "");
    const mUrl = /[?&]token=([A-Za-z0-9_-]+)/.exec(raw);
    if (mUrl && mUrl[1]) {
      return mUrl[1];
    }
    try {
      const links = document.querySelectorAll('a[href*="token="]');
      for (let i = 0; i < links.length; i += 1) {
        const href = String(links[i].getAttribute("href") || "");
        const ml = /[?&]token=([A-Za-z0-9_-]+)/.exec(href);
        if (ml && ml[1]) {
          return ml[1];
        }
      }
    } catch (_err) {}
    return "";
  }

  function buildWechatNewArticleUrl(currentUrl) {
    const raw = String(currentUrl || "");
    if (!raw || raw.indexOf("mp.weixin.qq.com") === -1) {
      return "";
    }
    if (raw.indexOf("appmsg_edit") !== -1 || raw.indexOf("action=edit") !== -1) {
      return "";
    }
    const tok = extractWechatToken(raw);
    if (!tok) {
      return "";
    }
    return (
      "https://mp.weixin.qq.com/cgi-bin/appmsg" +
      "?t=media/appmsg_edit_v2&action=edit&isNew=1&type=77&token=" +
      encodeURIComponent(tok) +
      "&lang=zh_CN"
    );
  }

  async function initHandoffOverlay() {
    if (!ASSIST_FILL_ONLY || !NEVER_AUTO_PUBLISH) {
      return;
    }
    if (typeof root.detectPlatformFromUrl !== "function") {
      return;
    }
    const platform = root.detectPlatformFromUrl(window.location.href);
    if (!platform) {
      return;
    }

    // One-shot query on page load; zero DOM injection when inactive
    const res = await sendBgMessage({
      type: "GET_ACTIVE_HANDOFF",
      platform: platform,
    });
    if (!res || !res.ok || !res.active || !res.handoff) {
      return;
    }

    // WeChat Official Account home page needs dynamic ?token= to reach the new article editor.
    // Redirect straight into the blank draft editor ONLY when an active WeChat handoff is running.
    if (platform === "wechat") {
      const directEditorUrl = buildWechatNewArticleUrl(window.location.href);
      if (directEditorUrl) {
        const stamp = String(res.handoff.expires_at || res.handoff.draft_id || "");
        const guardKey = "__petenna_wx_jumped_" + String(res.handoff.draft_id || "") + "_" + stamp;
        let alreadyJumped = false;
        try {
          alreadyJumped = window.sessionStorage.getItem(guardKey) === "1";
        } catch (_err) {
          alreadyJumped = false;
        }
        if (!alreadyJumped) {
          try {
            window.sessionStorage.setItem(guardKey, "1");
          } catch (_err) {}
          window.location.replace(directEditorUrl);
          return;
        }
      }
    }

    const metaMap = root.PLATFORM_META || {};
    const platformMeta = metaMap[platform] || { key: platform, name: platform };
    mountHandoffOverlay(res.handoff, res.next_draft || null, platformMeta);
  }

  root.__PETENNA_INIT_OVERLAY__ = initHandoffOverlay;
  initHandoffOverlay();
})(typeof window !== "undefined" ? window : globalThis);
