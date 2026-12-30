/* Petenna Companion Extension — On-demand human-triggered draft filler
 * STRICT SAFETY INVARIANTS:
 *   - Runs ONLY when the user explicitly clicks the fill button in popup.html.
 *   - NEVER runs in background timers, NEVER clicks any publish/submit/share/like/follow button.
 */
(function (root) {
  "use strict";

  const ASSIST_FILL_ONLY = true;
  const NEVER_AUTO_PUBLISH = true;

  function isElementVisible(el) {
    if (!el || !el.isConnected) {
      return false;
    }
    if (el.disabled || el.readOnly) {
      return false;
    }
    const view = (el.ownerDocument && el.ownerDocument.defaultView) || window;
    const style = view.getComputedStyle(el);
    if (
      !style ||
      style.display === "none" ||
      style.visibility === "hidden" ||
      parseFloat(style.opacity || "1") === 0
    ) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function collectSearchRoots(startRoot, visited, depth, out) {
    if (!startRoot || visited.has(startRoot) || depth > 6) {
      return;
    }
    visited.add(startRoot);
    out.push(startRoot);
    let allEls;
    try {
      allEls = startRoot.querySelectorAll("*");
    } catch (_err) {
      return;
    }
    for (let i = 0; i < allEls.length; i += 1) {
      const node = allEls[i];
      if (!node || node.id === "__petenna_handoff_root__") {
        continue;
      }
      if (node.shadowRoot) {
        collectSearchRoots(node.shadowRoot, visited, depth + 1, out);
      }
      const tag = (node.tagName || "").toUpperCase();
      if (tag === "IFRAME") {
        try {
          const childDoc = node.contentDocument;
          if (childDoc) {
            collectSearchRoots(childDoc, visited, depth + 1, out);
          }
        } catch (_err) {
          // Cross-origin iframe; safely ignored
        }
      }
    }
  }

  function queryAllDeep(sel) {
    const roots = [];
    collectSearchRoots(document, new Set(), 0, roots);
    const results = [];
    for (let r = 0; r < roots.length; r += 1) {
      let nodes;
      try {
        nodes = roots[r].querySelectorAll(sel);
      } catch (_err) {
        continue;
      }
      for (let j = 0; j < nodes.length; j += 1) {
        results.push(nodes[j]);
      }
    }
    return results;
  }

  function findFirstVisible(selectors, opts) {
    const excludeTitleEditor = Boolean(opts && opts.excludeWechatTitle);
    if (!Array.isArray(selectors)) {
      return null;
    }
    for (let i = 0; i < selectors.length; i += 1) {
      const sel = selectors[i];
      if (!sel || typeof sel !== "string") {
        continue;
      }
      const nodes = queryAllDeep(sel);
      for (let j = 0; j < nodes.length; j += 1) {
        const node = nodes[j];
        if (excludeTitleEditor && node.closest && node.closest(".title-editor__input")) {
          continue;
        }
        if (isElementVisible(node)) {
          return node;
        }
      }
    }
    return null;
  }

  function dispatchInputEvents(el, text) {
    const view = (el && el.ownerDocument && el.ownerDocument.defaultView) || window;
    try {
      const InputEvt = view.InputEvent || InputEvent;
      el.dispatchEvent(
        new InputEvt("input", {
          bubbles: true,
          cancelable: true,
          composed: true,
          data: text,
          inputType: "insertText",
        })
      );
    } catch (_err) {
      el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
    }
    el.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
  }

  function fillControlledInput(el, value) {
    if (!el) {
      return false;
    }
    const text = String(value || "");
    try {
      el.focus();
      const view = (el.ownerDocument && el.ownerDocument.defaultView) || window;
      const tag = (el.tagName || "").toUpperCase();
      let setter = null;
      if (tag === "TEXTAREA") {
        const desc = Object.getOwnPropertyDescriptor(
          (view.HTMLTextAreaElement || window.HTMLTextAreaElement).prototype,
          "value"
        );
        setter = desc && desc.set;
      } else if (tag === "INPUT") {
        const desc = Object.getOwnPropertyDescriptor(
          (view.HTMLInputElement || window.HTMLInputElement).prototype,
          "value"
        );
        setter = desc && desc.set;
      }
      if (typeof setter === "function") {
        setter.call(el, text);
      } else {
        el.value = text;
      }
      dispatchInputEvents(el, text);
      return String(el.value || "").trim().length > 0 || text.length === 0;
    } catch (_err) {
      return false;
    }
  }

  function selectAllInElement(el) {
    try {
      const doc = (el && el.ownerDocument) || document;
      const view = doc.defaultView || window;
      const sel = view.getSelection ? view.getSelection() : window.getSelection();
      if (!sel) {
        return;
      }
      const range = doc.createRange();
      range.selectNodeContents(el);
      sel.removeAllRanges();
      sel.addRange(range);
    } catch (_err) {
      // Ignore selection errors on restricted editors
    }
  }

  function plainTextToParagraphsHtml(plainText) {
    const raw = String(plainText || "")
      .replace(/\r\n/g, "\n")
      .replace(/\r/g, "\n");
    if (!raw.trim()) {
      return "";
    }
    const lines = raw.split("\n");
    const htmlParts = [];
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      if (line.trim().length > 0) {
        const safe = line
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;");
        htmlParts.push("<p>" + safe + "</p>");
      } else {
        htmlParts.push("<p><br></p>");
      }
    }
    return htmlParts.join("");
  }

  function hasPreservedRichStructure(el, plainText, richHtml) {
    const after = String(el.innerText || el.textContent || "").trim();
    if (!after) {
      return false;
    }
    const expectedMultiLine =
      String(plainText || "").indexOf("\n") !== -1 ||
      /<(h[1-6]|blockquote|ul|ol|li|strong|section)\b/i.test(String(richHtml || ""));
    if (!expectedMultiLine) {
      return true;
    }
    const blocks = el.querySelectorAll("p,div,br,h1,h2,h3,h4,blockquote,li,section");
    return blocks.length >= 2 || after.indexOf("\n") !== -1;
  }

  function setRichDomFallback(el, plainText, richHtml) {
    const doc = (el && el.ownerDocument) || document;
    while (el.firstChild) {
      el.removeChild(el.firstChild);
    }
    const htmlSource = String(richHtml || "").trim() || plainTextToParagraphsHtml(plainText);
    if (htmlSource && typeof DOMParser !== "undefined") {
      try {
        const parsed = new DOMParser().parseFromString(htmlSource, "text/html");
        if (parsed && parsed.body && parsed.body.childNodes.length > 0) {
          const nodes = Array.from(parsed.body.childNodes);
          for (let i = 0; i < nodes.length; i += 1) {
            el.appendChild(doc.importNode(nodes[i], true));
          }
          return;
        }
      } catch (_err) {
        // Fallback to paragraph text nodes below
      }
    }
    const lines = String(plainText || "").split(/\r?\n/);
    for (let i = 0; i < lines.length; i += 1) {
      const p = doc.createElement("p");
      if (lines[i].length > 0) {
        p.appendChild(doc.createTextNode(lines[i]));
      } else {
        p.appendChild(doc.createElement("br"));
      }
      el.appendChild(p);
    }
  }

  function fillContentEditable(el, value, htmlValue) {
    if (!el) {
      return false;
    }
    const text = String(value || "");
    const richHtml = String(htmlValue || "").trim() || plainTextToParagraphsHtml(text);
    if (!text && !richHtml) {
      return false;
    }
    try {
      el.focus();
      selectAllInElement(el);

      // Primary channel: native ClipboardEvent('paste') with both text/html and text/plain
      // Preserves full rich formatting (WeChat H2/bold/blockquote, XHS/Douyin/Zhihu paragraphs & blank lines)
      let pasteAccepted = false;
      try {
        if (typeof DataTransfer !== "undefined" && typeof ClipboardEvent !== "undefined") {
          const dt = new DataTransfer();
          if (richHtml) {
            dt.setData("text/html", richHtml);
          }
          dt.setData("text/plain", text);
          const pasteEvt = new ClipboardEvent("paste", {
            clipboardData: dt,
            bubbles: true,
            cancelable: true,
          });
          el.dispatchEvent(pasteEvt);
          pasteAccepted = hasPreservedRichStructure(el, text, richHtml);
        }
      } catch (_err) {
        pasteAccepted = false;
      }

      // Secondary channel: rich HTML DOM insertion preserving paragraphs & styles
      if (!pasteAccepted) {
        setRichDomFallback(el, text, richHtml);
        dispatchInputEvents(el, text);
      }

      const after = String(el.innerText || el.textContent || "").trim();
      return after.length > 0;
    } catch (_err) {
      return false;
    }
  }

  function fillElementSmart(el, value, htmlValue) {
    if (!el) {
      return false;
    }
    const tag = (el.tagName || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA") {
      return fillControlledInput(el, value);
    }
    return fillContentEditable(el, value, htmlValue);
  }

  function showFloatingBanner(message, isSuccess) {
    try {
      const bannerId = "__petenna_assist_fill_banner__";
      const existing = document.getElementById(bannerId);
      if (existing && existing.parentNode) {
        existing.parentNode.removeChild(existing);
      }
      const div = document.createElement("div");
      div.id = bannerId;
      div.setAttribute("role", "status");
      div.textContent = message;
      Object.assign(div.style, {
        position: "fixed",
        top: "16px",
        left: "50%",
        transform: "translateX(-50%)",
        zIndex: "2147483647",
        maxWidth: "min(560px, 92vw)",
        padding: "10px 18px",
        borderRadius: "10px",
        fontFamily:
          '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif',
        fontSize: "13px",
        fontWeight: "600",
        lineHeight: "1.45",
        boxShadow: "0 10px 28px rgba(15, 23, 42, 0.16)",
        border: isSuccess ? "1px solid #6ee7b7" : "1px solid #fcd34d",
        background: isSuccess ? "#ecfdf5" : "#fffbeb",
        color: isSuccess ? "#065f46" : "#92400e",
        pointerEvents: "none",
        transition: "opacity 0.25s ease",
        opacity: "1",
      });
      (document.body || document.documentElement).appendChild(div);
      window.setTimeout(function () {
        div.style.opacity = "0";
        window.setTimeout(function () {
          if (div.parentNode) {
            div.parentNode.removeChild(div);
          }
        }, 280);
      }, 3500);
    } catch (_err) {
      // Non-fatal UI banner error
    }
  }

  function fillWechatIframeBody(bodyText, bodyHtml) {
    try {
      const iframe = document.querySelector(".edui-editor-iframeholder iframe");
      if (!iframe || !iframe.contentDocument || !iframe.contentDocument.body) {
        return false;
      }
      const doc = iframe.contentDocument;
      const body = doc.body;
      const richHtml = String(bodyHtml || "").trim() || plainTextToParagraphsHtml(bodyText);
      if (richHtml) {
        body.innerHTML = richHtml;
      } else {
        while (body.firstChild) {
          body.removeChild(body.firstChild);
        }
        const lines = String(bodyText || "").split(/\r?\n/);
        for (let i = 0; i < lines.length; i += 1) {
          const p = doc.createElement("p");
          if (lines[i].length > 0) {
            p.appendChild(doc.createTextNode(lines[i]));
          } else {
            p.appendChild(doc.createElement("br"));
          }
          body.appendChild(p);
        }
      }
      body.dispatchEvent(new Event("input", { bubbles: true }));
      return true;
    } catch (_err) {
      return false;
    }
  }

  function formatChannelsShortTitle(title) {
    let cleaned = String(title || "")
      .replace(/[^0-9A-Za-z\u4e00-\u9fff 《》“”：+%？?℃]+/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .replace(/([\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])/g, "$1")
      .replace(/^[ ：]+|[ ：]+$/g, "");
    if (cleaned.length > 16) {
      cleaned = cleaned.slice(0, 16).replace(/[ ：]+$/, "");
    }
    return cleaned || String(title || "").trim().slice(0, 16);
  }

  function petennaFillDraft(draftPayload, platformMeta) {
    if (!ASSIST_FILL_ONLY || !NEVER_AUTO_PUBLISH) {
      return {
        ok: false,
        filled_title: false,
        filled_body: false,
        assist_fill_only: ASSIST_FILL_ONLY,
        never_auto_publish: NEVER_AUTO_PUBLISH,
        message: "安全守卫校验异常，已中止填充",
      };
    }

    const payload = draftPayload && typeof draftPayload === "object" ? draftPayload : {};
    const meta = platformMeta && typeof platformMeta === "object" ? platformMeta : {};
    const platformKey = String(meta.key || payload.platform || "").toLowerCase();

    const maxTitle = Number(meta.maxTitleLength) > 0 ? Number(meta.maxTitleLength) : 0;
    const rawTitle = String(payload.title || "").trim();
    const safeTitle =
      platformKey === "channels"
        ? formatChannelsShortTitle(rawTitle)
        : maxTitle > 0
          ? rawTitle.slice(0, maxTitle)
          : rawTitle;
    const bodyWithTags = String(payload.body_with_tags || payload.body || "").trim();
    const fullCopy =
      String(payload.full_copy_text || "").trim() ||
      (safeTitle && bodyWithTags ? safeTitle + "\n\n" + bodyWithTags : safeTitle || bodyWithTags);

    const titleSelectors = Array.isArray(meta.titleSelectors) ? meta.titleSelectors : [];
    const bodySelectors = Array.isArray(meta.bodySelectors)
      ? meta.bodySelectors
      : [
          ".ql-editor",
          ".ProseMirror",
          'div[contenteditable="true"]',
          '[role="textbox"]',
          'div[data-testid="tweetTextarea_0"]',
        ];
    const digestSelectors = Array.isArray(meta.digestSelectors) ? meta.digestSelectors : [];

    let filledTitle = false;
    let filledBody = false;
    let filledDigest = false;

    const titleEl = titleSelectors.length > 0 ? findFirstVisible(titleSelectors) : null;
    if (titleEl && safeTitle) {
      filledTitle = fillElementSmart(titleEl, safeTitle);
    }

    const bodyEl = findFirstVisible(bodySelectors, {
      excludeWechatTitle: platformKey === "wechat",
    });

    const isSingleField = Boolean(meta.singleFieldComposer) || titleSelectors.length === 0;
    const rawBodyHtml = String(payload.body_html || "").trim();
    const targetBodyText =
      isSingleField || (!filledTitle && safeTitle && platformKey !== "wechat")
        ? fullCopy
        : bodyWithTags || fullCopy;
    const targetBodyHtml =
      rawBodyHtml && (platformKey === "wechat" || filledTitle || !isSingleField)
        ? rawBodyHtml
        : plainTextToParagraphsHtml(targetBodyText);

    if (bodyEl && (targetBodyText || targetBodyHtml)) {
      filledBody = fillElementSmart(bodyEl, targetBodyText, targetBodyHtml);
    } else if (platformKey === "wechat" && (targetBodyText || targetBodyHtml)) {
      filledBody = fillWechatIframeBody(targetBodyText, targetBodyHtml);
    }

    if (platformKey === "wechat" && digestSelectors.length > 0) {
      const digestEl = findFirstVisible(digestSelectors);
      const rawDigest = String(payload.digest || "").trim();
      const plainBody = String(payload.body || "")
        .replace(/[#>*_`]/g, " ")
        .replace(/\s+/g, " ")
        .trim();
      const digestText = (rawDigest || plainBody).slice(0, 110);
      if (digestEl && digestText) {
        filledDigest = fillElementSmart(digestEl, digestText);
      }
    }

    const ok = Boolean(filledTitle || filledBody);
    const msg = ok
      ? "🛡️ Petenna 助手已填入草稿，请自行上传/核对配图并手动点击发布"
      : "未在当前页面检测到可编辑的标题/正文框，完整文案已复制到剪贴板，请先上传素材或点开发帖框后按 Ctrl+V 粘贴";

    showFloatingBanner(msg, ok);

    return {
      ok: ok,
      filled_title: filledTitle,
      filled_body: filledBody,
      filled_digest: filledDigest,
      assist_fill_only: ASSIST_FILL_ONLY,
      never_auto_publish: NEVER_AUTO_PUBLISH,
      message: msg,
    };
  }

  root.__PETENNA_FILL_DRAFT__ = petennaFillDraft;

  if (
    typeof chrome !== "undefined" &&
    chrome.runtime &&
    chrome.runtime.onMessage &&
    !root.__PETENNA_FILL_LISTENER_ATTACHED__
  ) {
    root.__PETENNA_FILL_LISTENER_ATTACHED__ = true;
    chrome.runtime.onMessage.addListener(function (msg, _sender, sendResponse) {
      if (msg && msg.type === "PETENNA_FILL_DRAFT") {
        const res = petennaFillDraft(msg.payload, msg.platformMeta);
        sendResponse(res);
      }
    });
  }
})(typeof window !== "undefined" ? window : globalThis);
