// Stellaris Mod Helper — Hybrid Bridge v3.1 (Manual CAPTCHA + Direct URL Capture)
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let cfg = { port: 17845, token: "" };
let cfgLoaded = false;
let pollLoopRunning = false;

const managedTabs = new Map();
const modToTab = new Map();

async function loadConfig() {
  if (cfgLoaded && cfg.token) return cfg;
  try {
    const resp = await fetch(chrome.runtime.getURL("bridge_config.json"));
    const data = await resp.json();
    if (data && data.port) cfg.port = Number(data.port) || 17845;
    if (data && data.token) cfg.token = String(data.token);
    cfgLoaded = true;
  } catch {}
  return cfg;
}

function apiUrl(path) {
  return `http://127.0.0.1:${cfg.port}${path}`;
}

async function apiPost(path, body) {
  await loadConfig();
  if (!cfg.token) return null;
  try {
    const resp = await fetch(apiUrl(path), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-SMM-Token": cfg.token,
      },
      body: JSON.stringify(body || {}),
    });
    return await resp.json().catch(() => null);
  } catch {
    return null;
  }
}

async function sendDebugLog(action, modId = "", extra = {}) {
  await apiPost("/api/debug_log", {
    action,
    mod_id: String(modId || ""),
    extra,
  });
}

async function closeManagedTab(tabId) {
  const info = managedTabs.get(tabId);
  if (info) {
    info.done = true;
    managedTabs.delete(tabId);
    if (modToTab.get(info.modId) === tabId) {
      modToTab.delete(info.modId);
    }
  }
  try {
    await chrome.tabs.remove(tabId);
  } catch {}
}

async function handoffDownloadUrl(tabId, modId, url, referer = "", userAgent = "") {
  const info = managedTabs.get(tabId);
  if (info && info.done) return { ok: true, dup: true };
  if (info) info.done = true;

  const headers = {};
  if (referer) headers["Referer"] = referer;
  if (userAgent) headers["User-Agent"] = userAgent;
  const cMap = new Map();
  for (const u of [referer, url]) {
    if (!u || !chrome.cookies) continue;
    try {
      const list = await chrome.cookies.getAll({ url: u });
      for (const c of (list || [])) cMap.set(c.name, c.value);
    } catch {}
  }
  if (cMap.size > 0) {
    headers["Cookie"] = Array.from(cMap.entries()).map(([k, v]) => `${k}=${v}`).join("; ");
  }

  await sendDebugLog("handoff_download_url", modId, { url: String(url).slice(0, 140) });
  const res = await apiPost("/api/download_url", {
    mod_id: String(modId),
    url: String(url),
    headers,
  });
  await closeManagedTab(tabId);
  return res || { ok: false };
}

async function openJobInBackgroundTab(job) {
  const modId = String(job.mod_id || "");
  const startUrl = String(job.start_url || "");
  if (!modId || !startUrl) return;

  if (modToTab.has(modId)) {
    const oldId = modToTab.get(modId);
    if (managedTabs.has(oldId)) {
      await sendDebugLog("closing_stale_reclaimed_tab", modId, { tabId: oldId });
      await closeManagedTab(oldId);
    } else {
      modToTab.delete(modId);
    }
  }

  try {
    const tab = await chrome.tabs.create({
      url: startUrl,
      active: false,
    });
    if (tab && tab.id) {
      managedTabs.set(tab.id, {
        modId,
        startedAt: Date.now(),
        done: false,
        url: startUrl,
      });
      modToTab.set(modId, tab.id);
      await sendDebugLog("bg_tab_opened", modId, { tabId: tab.id, url: startUrl.slice(0, 140) });
    }
  } catch (err) {
    await apiPost("/api/error", {
      mod_id: modId,
      error: "tab_create_failed: " + String(err),
      not_found: false,
    });
  }
}

async function cleanupCancelledTabs(cancelledIds) {
  if (!Array.isArray(cancelledIds) || !cancelledIds.length) return;
  const cancelSet = new Set(cancelledIds.map(String));
  for (const [tabId, info] of Array.from(managedTabs.entries())) {
    if (cancelSet.has(info.modId)) {
      await sendDebugLog("closing_cancelled_tab", info.modId, { tabId });
      await closeManagedTab(tabId);
    }
  }
}

async function pruneDeadManagedTabs() {
  for (const [tabId, info] of Array.from(managedTabs.entries())) {
    try {
      await chrome.tabs.get(tabId);
    } catch {
      managedTabs.delete(tabId);
      if (modToTab.get(info.modId) === tabId) modToTab.delete(info.modId);
    }
  }
}

async function runBridgePollLoop() {
  if (pollLoopRunning) return;
  pollLoopRunning = true;
  try {
    await loadConfig();
    while (true) {
      if (!cfg.token) {
        await sleep(3000);
        await loadConfig();
        continue;
      }
      await pruneDeadManagedTabs();
      const activeCount = managedTabs.size;
      try {
        const resp = await fetch(
          apiUrl(`/api/wait_job?worker=vivaldi_v3&active_tabs=${activeCount}&timeout=18`),
          {
            method: "GET",
            headers: { "X-SMM-Token": cfg.token },
          }
        );
        if (resp.ok) {
          const data = await resp.json().catch(() => null);
          if (data) {
            if (data.cancelled_ids) {
              await cleanupCancelledTabs(data.cancelled_ids);
            }
            if (data.reclaimed_ids) {
              await cleanupCancelledTabs(data.reclaimed_ids);
            }
            if (data.job) {
              await openJobInBackgroundTab(data.job);
              await sleep(450);
              continue;
            }
          }
          await sleep(150);
        } else {
          await sleep(2500);
        }
      } catch {
        await sleep(3500);
      }
    }
  } finally {
    pollLoopRunning = false;
  }
}

function ensureAlarmAndLoop() {
  if (chrome.alarms) {
    chrome.alarms.create("smm_bridge_keepalive", { periodInMinutes: 0.5 });
  }
  runBridgePollLoop();
}

chrome.runtime.onInstalled.addListener(() => ensureAlarmAndLoop());
chrome.runtime.onStartup.addListener(() => ensureAlarmAndLoop());
if (chrome.alarms) {
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm && alarm.name === "smm_bridge_keepalive") {
      runBridgePollLoop();
    }
  });
}

chrome.tabs.onRemoved.addListener((tabId) => {
  const info = managedTabs.get(tabId);
  if (!info) return;
  managedTabs.delete(tabId);
  if (modToTab.get(info.modId) === tabId) modToTab.delete(info.modId);
  if (!info.done) {
    apiPost("/api/tab_closed", { mod_id: info.modId });
  }
});

if (chrome.downloads && chrome.downloads.onCreated) {
  chrome.downloads.onCreated.addListener(async (dl) => {
    if (!dl || managedTabs.size === 0) return;
    const dlUrl = String(dl.finalUrl || dl.url || "");
    const ref = String(dl.referrer || "");
    const lowUrl = dlUrl.toLowerCase();
    const lowRef = ref.toLowerCase();

    let matchedTabId = null;
    let matchedModId = "";

    for (const [tid, info] of managedTabs.entries()) {
      if (info.done) continue;
      if (info.modId && (dlUrl.includes(info.modId) || ref.includes(info.modId))) {
        matchedTabId = tid;
        matchedModId = info.modId;
        break;
      }
    }

    if (!matchedTabId && (lowRef.includes("modsbase.com") || lowRef.includes("sharemods.com") || lowUrl.includes("obstorage.com") || lowUrl.includes("mbuploads"))) {
      for (const [tid, info] of managedTabs.entries()) {
        if (!info.done) {
          matchedTabId = tid;
          matchedModId = info.modId;
          break;
        }
      }
    }

    if (!matchedTabId || !matchedModId) return;
    try { await chrome.downloads.cancel(dl.id); } catch {}
    try { await chrome.downloads.erase({ id: dl.id }); } catch {}

    await handoffDownloadUrl(matchedTabId, matchedModId, dlUrl, ref);
  });
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || !sender || !sender.tab || !sender.tab.id) return;
  const tabId = sender.tab.id;

  if (msg.type === "smm_who_am_i") {
    const info = managedTabs.get(tabId);
    if (info && !info.done) {
      sendResponse({ managed: true, modId: info.modId });
    } else {
      sendResponse({ managed: false, modId: "" });
    }
    return;
  }

  if (msg.type === "close_me") {
    closeManagedTab(tabId);
    return;
  }

  if (msg.type === "smm_heartbeat") {
    const info = managedTabs.get(tabId);
    const modId = msg.modId || (info ? info.modId : "");
    if (modId) {
      apiPost("/api/heartbeat", { mod_id: String(modId) });
    }
    return;
  }

  if (msg.type === "smm_status") {
    const info = managedTabs.get(tabId);
    const modId = msg.modId || (info ? info.modId : "");
    if (modId) {
      apiPost("/api/status", {
        mod_id: String(modId),
        state: String(msg.state || ""),
        status_text: String(msg.status_text || ""),
      });
    }
    return;
  }

  if (msg.type === "smm_not_found") {
    const info = managedTabs.get(tabId);
    const modId = msg.modId || (info ? info.modId : "");
    if (modId) {
      apiPost("/api/error", {
        mod_id: String(modId),
        error: "Не найден на Skymods",
        not_found: true,
      }).finally(() => closeManagedTab(tabId));
    } else {
      closeManagedTab(tabId);
    }
    return;
  }

  if (msg.type === "smm_error") {
    const info = managedTabs.get(tabId);
    const modId = msg.modId || (info ? info.modId : "");
    if (modId) {
      apiPost("/api/error", {
        mod_id: String(modId),
        error: String(msg.error || "Ошибка страницы"),
        not_found: false,
      });
    }
    return;
  }

  if (msg.type === "smm_log") {
    const info = managedTabs.get(tabId);
    const modId = msg.modId || (info ? info.modId : "");
    sendDebugLog(String(msg.action || "content_log"), modId, msg.extra || {});
    return;
  }

  if (msg.type === "smm_found_download_url") {
    const info = managedTabs.get(tabId);
    const modId = msg.modId || (info ? info.modId : "");
    if (modId && msg.url) {
      handoffDownloadUrl(tabId, modId, msg.url, msg.referer || "", msg.userAgent || "").then((res) => {
        try { sendResponse(res); } catch {}
      });
      return true;
    }
    return;
  }
});

ensureAlarmAndLoop();
