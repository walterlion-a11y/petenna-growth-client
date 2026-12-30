/* Petenna Companion Extension — Pure Event-Driven MV3 Service Worker
 * STRICT SAFETY INVARIANTS:
 *   - ASSIST_FILL_ONLY = true, NEVER_AUTO_PUBLISH = true.
 *   - ZERO background timers and ZERO periodic polling.
 *   - Pure chrome.runtime.onMessage forwarder to local 127.0.0.1:8787 console only
 *     (bypasses HTTPS->HTTP Mixed Content & PNA blocks cleanly).
 */
"use strict";

const ASSIST_FILL_ONLY = true;
const NEVER_AUTO_PUBLISH = true;
const API_BASE = "http://127.0.0.1:8787";

async function fetchLocalJson(path, options) {
  const controller = new AbortController();
  const timeoutId = setTimeout(function () {
    controller.abort();
  }, 5000);
  try {
    const resp = await fetch(
      API_BASE + path,
      Object.assign({ signal: controller.signal }, options || {})
    );
    const data = await resp.json().catch(function () {
      return {};
    });
    if (!resp.ok) {
      return Object.assign(
        {
          ok: false,
          status: resp.status,
          error: (data && data.error) || "HTTP " + resp.status,
        },
        data && typeof data === "object" ? data : {}
      );
    }
    return data && typeof data === "object" ? data : { ok: true };
  } catch (_err) {
    return { ok: false, active: false, handoff: null, offline: true };
  } finally {
    clearTimeout(timeoutId);
  }
}

async function handleExtensionMessage(msg) {
  if (!ASSIST_FILL_ONLY || !NEVER_AUTO_PUBLISH) {
    return { ok: false, active: false, error: "safety_guard_failed" };
  }
  if (!msg || typeof msg !== "object") {
    return { ok: false, active: false, error: "invalid_message" };
  }

  const type = String(msg.type || "").trim();

  if (type === "GET_ACTIVE_HANDOFF") {
    const platform = String(msg.platform || "").trim().toLowerCase();
    const qs = platform ? "?platform=" + encodeURIComponent(platform) : "";
    const res = await fetchLocalJson("/api/extension/active-handoff" + qs, {
      method: "GET",
      headers: { Accept: "application/json" },
    });
    if (!res || !res.ok) {
      return { ok: false, active: false, handoff: null };
    }
    return res;
  }

  if (type === "OPEN_MEDIA_FOLDER") {
    const draftId = Number(msg.draft_id || 0);
    if (!Number.isFinite(draftId) || draftId <= 0) {
      return { ok: false, error: "invalid_draft_id" };
    }
    return await fetchLocalJson(
      "/api/drafts/" + encodeURIComponent(String(draftId)) + "/safe-handoff",
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
        },
        body: JSON.stringify({ open_folder: true, dry_run: false }),
      }
    );
  }

  if (type === "COMPLETE_HANDOFF") {
    const draftId = Number(msg.draft_id || 0);
    if (!Number.isFinite(draftId) || draftId <= 0) {
      return { ok: false, error: "invalid_draft_id" };
    }
    const payload = {
      draft_id: draftId,
      switch_next: Boolean(msg.switch_next),
    };
    if (msg.account_id) {
      payload.account_id = String(msg.account_id).trim();
    }
    return await fetchLocalJson("/api/extension/complete-handoff", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify(payload),
    });
  }

  if (type === "CLEAR_HANDOFF") {
    return await fetchLocalJson("/api/extension/clear-handoff", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify({}),
    });
  }

  return { ok: false, error: "unknown_message_type" };
}

if (
  typeof chrome !== "undefined" &&
  chrome.runtime &&
  chrome.runtime.onMessage
) {
  chrome.runtime.onMessage.addListener(function (msg, _sender, sendResponse) {
    handleExtensionMessage(msg)
      .then(function (result) {
        sendResponse(result || { ok: false, active: false });
      })
      .catch(function () {
        sendResponse({ ok: false, active: false, handoff: null });
      });
    return true;
  });
}
