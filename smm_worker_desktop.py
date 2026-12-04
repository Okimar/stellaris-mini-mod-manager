#!/usr/bin/env python3
r"""Изолированный второй рабочий стол + отдельный браузер-воркер (smm_worker_desktop.py v3.7).

Что делает v3.5:
1. Запускает отдельный Vivaldi-воркер на реальном Virtual Desktop #2 с флагом
   --disable-features=...,CalculateNativeWinOcclusion, чтобы Windows 11 НЕ переводила
   вкладки Стола #2 в visibilityState='hidden' (иначе Cloudflare замораживает капчу).
2. НЕ использует WS_EX_TOOLWINDOW (окно остаётся нормальным и видимым при переходе на Стол #2
   по Win+Ctrl+→), а убирает кнопку с панели задач чисто через COM ITaskbarList::DeleteTab +
   FLASHW_STOP — на Столе #1 нет ни кнопки, ни оранжевого мигания, ни слёта фокуса.
3. Переносит из основного Vivaldi ТОЛЬКО расширения загрузчиков (Gopeed, IDM, FDM и др.),
   исключая VPN и User-Agent Switcher, которые ломали проверку Cloudflare на smods.ru.
4. Убивает зависшие зомби-процессы воркера (.worker.pid + --disable-background-mode) и
   сбрасывает кэш Service Worker при обновлении версии расширения (не трогая Cookies).
5. Гарантированно закрывает воркер (Windows Job Object) и удаляет Стол #2 (сторож по GUID)
   при любом выходе из менеджера.
"""

from __future__ import annotations

import atexit
import ctypes
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

WORKER_BRIDGE_PORT = 17846
WORKER_EXT_VERSION = "3.8"
WORKER_MANIFEST_DICT = {'manifest_version': 3, 'name': 'Stellaris Worker Helper (Desktop #2)', 'version': '3.8', 'description': 'Изолированный воркер на втором рабочем столе (Gopeed + Python) с ручным подтверждением капчи для Stellaris Mini Mod Manager.', 'permissions': ['tabs', 'alarms', 'downloads', 'cookies'], 'host_permissions': ['http://127.0.0.1:17846/*', '*://*.smods.ru/*', '*://*.skymods.io/*', '*://*.modsbase.com/*', '*://*.sharemods.com/*', '*://*.modsfile.com/*'], 'background': {'service_worker': 'background.js'}, 'content_scripts': [{'matches': ['*://*.smods.ru/*', '*://*.skymods.io/*', '*://*.modsbase.com/*', '*://*.sharemods.com/*', '*://*.modsfile.com/*'], 'js': ['content.js'], 'run_at': 'document_end'}]}
WORKER_BG_JS = '// Stellaris Mod Helper — Isolated Worker v3.8 (Manual CAPTCHA + Gopeed & Python Download Modes)\nconst sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));\n\nlet cfg = { port: 17846, token: "", downloadMode: "gopeed" };\nlet cfgLoaded = false;\nlet pollLoopRunning = false;\n\n// tabId -> { modId, startedAt, done, url, downloadMode }\nconst managedTabs = new Map();\n// modId -> tabId\nconst modToTab = new Map();\n// Вкладки, которым сейчас нужна видимость на Столе #2 для ручного прохождения капчи\nconst cfNeedVisibleTabs = new Set();\nlet lastVisibilityRotateAt = 0;\n\n// dlId -> { modId, tabId, startedAt, reported }\nconst gopeedDlTrack = new Map();\n// modId -> { tabId, url, startedAt }\nconst gopeedPendingByMod = new Map();\n\nasync function activateWorkerTabSilently(tabId) {\n  try {\n    await chrome.tabs.update(tabId, { active: true });\n  } catch {}\n}\n\nasync function closeBlankTabsIfAny(keepTabId) {\n  try {\n    const tabs = await chrome.tabs.query({});\n    for (const t of tabs) {\n      if (t.id && t.id !== keepTabId && !managedTabs.has(t.id)) {\n        const u = String(t.url || t.pendingUrl || "");\n        if (u === "about:blank" || u.startsWith("vivaldi://") || u.startsWith("chrome://newtab")) {\n          try { await chrome.tabs.remove(t.id); } catch {}\n        }\n      }\n    }\n  } catch {}\n}\n\nasync function loadConfig() {\n  if (cfgLoaded && cfg.token) return cfg;\n  try {\n    const resp = await fetch(chrome.runtime.getURL("bridge_config.json"));\n    const data = await resp.json();\n    if (data && data.port) cfg.port = Number(data.port) || 17846;\n    if (data && data.token) cfg.token = String(data.token);\n    if (data && data.download_mode) cfg.downloadMode = String(data.download_mode);\n    cfgLoaded = true;\n  } catch {}\n  return cfg;\n}\n\nfunction apiUrl(path) {\n  return `http://127.0.0.1:${cfg.port}${path}`;\n}\n\nasync function apiPost(path, body) {\n  await loadConfig();\n  if (!cfg.token) return null;\n  try {\n    const resp = await fetch(apiUrl(path), {\n      method: "POST",\n      headers: {\n        "Content-Type": "application/json",\n        "X-SMM-Token": cfg.token,\n      },\n      body: JSON.stringify(body || {}),\n    });\n    return await resp.json().catch(() => null);\n  } catch {\n    return null;\n  }\n}\n\nasync function sendDebugLog(action, modId = "", extra = {}) {\n  await apiPost("/api/debug_log", {\n    action,\n    mod_id: String(modId || ""),\n    extra,\n  });\n}\n\nasync function closeManagedTab(tabId) {\n  cfNeedVisibleTabs.delete(tabId);\n  const info = managedTabs.get(tabId);\n  if (info) {\n    info.done = true;\n    managedTabs.delete(tabId);\n    if (modToTab.get(info.modId) === tabId) {\n      modToTab.delete(info.modId);\n    }\n  }\n  try {\n    await chrome.tabs.remove(tabId);\n  } catch {}\n}\n\nasync function closeAllManagedTabs() {\n  for (const tabId of Array.from(managedTabs.keys())) {\n    await closeManagedTab(tabId);\n  }\n}\n\nasync function handoffDownloadUrl(tabId, modId, url, referer = "", userAgent = "") {\n  const info = managedTabs.get(tabId);\n  if (info && info.done) return { ok: true, dup: true };\n  if (info) info.done = true;\n\n  const headers = {};\n  if (referer) headers["Referer"] = referer;\n  if (userAgent) headers["User-Agent"] = userAgent;\n  const cMap = new Map();\n  for (const u of [referer, url]) {\n    if (!u || !chrome.cookies) continue;\n    try {\n      const list = await chrome.cookies.getAll({ url: u });\n      for (const c of (list || [])) cMap.set(c.name, c.value);\n    } catch {}\n  }\n  if (cMap.size > 0) {\n    headers["Cookie"] = Array.from(cMap.entries()).map(([k, v]) => `${k}=${v}`).join("; ");\n  }\n\n  await sendDebugLog("handoff_download_url", modId, { url: String(url).slice(0, 140) });\n  const res = await apiPost("/api/download_url", {\n    mod_id: String(modId),\n    url: String(url),\n    headers,\n  });\n  await closeManagedTab(tabId);\n  return res || { ok: false };\n}\n\nasync function openJobInWorkerTab(job, downloadMode) {\n  const modId = String(job.mod_id || "");\n  const startUrl = String(job.start_url || "");\n  if (!modId || !startUrl) return;\n\n  if (modToTab.has(modId)) {\n    const oldId = modToTab.get(modId);\n    if (managedTabs.has(oldId)) {\n      await sendDebugLog("closing_stale_reclaimed_tab", modId, { tabId: oldId });\n      await closeManagedTab(oldId);\n    } else {\n      modToTab.delete(modId);\n    }\n  }\n\n  try {\n    const shouldActivate = managedTabs.size === 0;\n    const tab = await chrome.tabs.create({\n      url: startUrl,\n      active: shouldActivate,\n    });\n    if (tab && tab.id) {\n      if (shouldActivate) {\n        closeBlankTabsIfAny(tab.id);\n      }\n      managedTabs.set(tab.id, {\n        modId,\n        startedAt: Date.now(),\n        done: false,\n        url: startUrl,\n        downloadMode: downloadMode || cfg.downloadMode || "gopeed",\n      });\n      modToTab.set(modId, tab.id);\n      await sendDebugLog("worker_tab_opened", modId, {\n        tabId: tab.id,\n        mode: downloadMode || cfg.downloadMode,\n        url: startUrl.slice(0, 140),\n      });\n    }\n  } catch (err) {\n    await apiPost("/api/error", {\n      mod_id: modId,\n      error: "tab_create_failed: " + String(err),\n      not_found: false,\n    });\n  }\n}\n\nasync function cleanupCancelledTabs(cancelledIds) {\n  if (!Array.isArray(cancelledIds) || !cancelledIds.length) return;\n  const cancelSet = new Set(cancelledIds.map(String));\n  for (const [tabId, info] of Array.from(managedTabs.entries())) {\n    if (cancelSet.has(info.modId)) {\n      await sendDebugLog("closing_cancelled_tab", info.modId, { tabId });\n      await closeManagedTab(tabId);\n    }\n  }\n}\n\nasync function pruneDeadManagedTabs() {\n  const now = Date.now();\n  for (const [mid, p] of Array.from(gopeedPendingByMod.entries())) {\n    if (now - (p.startedAt || 0) > 65000) {\n      gopeedPendingByMod.delete(mid);\n    }\n  }\n  for (const [tabId, info] of Array.from(managedTabs.entries())) {\n    try {\n      const tab = await chrome.tabs.get(tabId);\n      const u = String((tab && (tab.url || tab.pendingUrl)) || "");\n      if (u.startsWith("chrome-error://") && (now - (info.startedAt || now)) > 4500) {\n        await sendDebugLog("worker_tab_net_error", info.modId, { tabId, url: u.slice(0, 80) });\n        await closeManagedTab(tabId);\n        await apiPost("/api/tab_closed", { mod_id: info.modId });\n      }\n    } catch {\n      cfNeedVisibleTabs.delete(tabId);\n      managedTabs.delete(tabId);\n      if (modToTab.get(info.modId) === tabId) modToTab.delete(info.modId);\n    }\n  }\n}\n\nasync function runBridgePollLoop() {\n  if (pollLoopRunning) return;\n  pollLoopRunning = true;\n  let consecutiveErrs = 0;\n  try {\n    await loadConfig();\n    while (true) {\n      if (!cfg.token) {\n        await sleep(2000);\n        await loadConfig();\n        continue;\n      }\n      await pruneDeadManagedTabs();\n      if (cfNeedVisibleTabs.size > 0 && Date.now() - lastVisibilityRotateAt >= 8000) {\n        const arr = Array.from(cfNeedVisibleTabs).filter((tid) => managedTabs.has(tid));\n        if (arr.length > 0) {\n          const nextTid = arr[0];\n          cfNeedVisibleTabs.delete(nextTid);\n          cfNeedVisibleTabs.add(nextTid);\n          lastVisibilityRotateAt = Date.now();\n          await activateWorkerTabSilently(nextTid);\n        }\n      }\n      const activeCount = managedTabs.size;\n      try {\n        const resp = await fetch(\n          apiUrl(`/api/wait_job?worker=desktop2_v38&active_tabs=${activeCount}&timeout=15`),\n          {\n            method: "GET",\n            headers: { "X-SMM-Token": cfg.token },\n          }\n        );\n        if (resp.ok) {\n          consecutiveErrs = 0;\n          const data = await resp.json().catch(() => null);\n          if (data) {\n            if (data.download_mode) {\n              cfg.downloadMode = String(data.download_mode);\n            }\n            if (data.cancelled_ids) {\n              await cleanupCancelledTabs(data.cancelled_ids);\n            }\n            if (data.reclaimed_ids) {\n              await cleanupCancelledTabs(data.reclaimed_ids);\n            }\n            if (data.job) {\n              await openJobInWorkerTab(data.job, cfg.downloadMode);\n              await sleep(400);\n              continue;\n            }\n          }\n          await sleep(150);\n        } else {\n          consecutiveErrs++;\n          await sleep(1500);\n        }\n      } catch {\n        consecutiveErrs++;\n        if (consecutiveErrs >= 3 && managedTabs.size > 0) {\n          await closeAllManagedTabs();\n        }\n        await sleep(2000);\n      }\n    }\n  } finally {\n    pollLoopRunning = false;\n  }\n}\n\nfunction ensureAlarmAndLoop() {\n  if (chrome.alarms) {\n    chrome.alarms.create("smm_worker_keepalive", { periodInMinutes: 0.5 });\n  }\n  runBridgePollLoop();\n}\n\nchrome.runtime.onInstalled.addListener(() => ensureAlarmAndLoop());\nchrome.runtime.onStartup.addListener(() => ensureAlarmAndLoop());\nif (chrome.alarms) {\n  chrome.alarms.onAlarm.addListener((alarm) => {\n    if (alarm && alarm.name === "smm_worker_keepalive") {\n      runBridgePollLoop();\n    }\n  });\n}\n\nchrome.tabs.onRemoved.addListener((tabId) => {\n  cfNeedVisibleTabs.delete(tabId);\n  const info = managedTabs.get(tabId);\n  if (!info) return;\n  managedTabs.delete(tabId);\n  if (modToTab.get(info.modId) === tabId) modToTab.delete(info.modId);\n  if (!info.done) {\n    apiPost("/api/tab_closed", { mod_id: info.modId });\n  }\n});\n\nif (chrome.downloads && chrome.downloads.onChanged) {\n  chrome.downloads.onChanged.addListener(async (delta) => {\n    if (!delta || !delta.id) return;\n    const tr = gopeedDlTrack.get(delta.id);\n    if (!tr) return;\n\n    if (delta.state && delta.state.current === "interrupted") {\n      const err = (delta.error && delta.error.current) ? String(delta.error.current) : "";\n      gopeedDlTrack.delete(delta.id);\n      if (err === "USER_CANCELED" || err === "USER_SHUTDOWN") {\n        await sendDebugLog("gopeed_intercepted_ok", tr.modId, { dlId: delta.id, err });\n        await apiPost("/api/gopeed_event", { mod_id: tr.modId, event: "gopeed_intercepted", detail: err });\n      } else {\n        await sendDebugLog("gopeed_dl_interrupted", tr.modId, { dlId: delta.id, err });\n        await apiPost("/api/gopeed_event", { mod_id: tr.modId, event: "download_failed", detail: err });\n      }\n      if (tr.tabId) setTimeout(() => closeManagedTab(tr.tabId), 1200);\n      return;\n    }\n\n    if (delta.state && delta.state.current === "complete") {\n      gopeedDlTrack.delete(delta.id);\n      await sendDebugLog("browser_dl_complete", tr.modId, { dlId: delta.id });\n      await apiPost("/api/gopeed_event", { mod_id: tr.modId, event: "browser_complete", detail: "" });\n      if (tr.tabId) setTimeout(() => closeManagedTab(tr.tabId), 800);\n      return;\n    }\n\n    if (delta.filename && delta.filename.current && !tr.reported) {\n      setTimeout(async () => {\n        if (!gopeedDlTrack.has(delta.id) || tr.reported) return;\n        try {\n          const items = await chrome.downloads.search({ id: delta.id });\n          if (items && items[0] && items[0].state === "in_progress") {\n            tr.reported = true;\n            await sendDebugLog("browser_dl_in_progress", tr.modId, { dlId: delta.id, file: String(items[0].filename || "").slice(-60) });\n            await apiPost("/api/gopeed_event", { mod_id: tr.modId, event: "browser_downloading", detail: "" });\n          }\n        } catch {}\n      }, 1400);\n    }\n  });\n}\n\nif (chrome.downloads && chrome.downloads.onCreated) {\n  chrome.downloads.onCreated.addListener(async (dl) => {\n    if (!dl) return;\n    if (cfg.downloadMode === "gopeed") {\n      const dlUrl = String(dl.finalUrl || dl.url || "");\n      let matchedMod = "";\n      let matchedTab = null;\n      if (gopeedDlTrack.has(dl.id)) return;\n      for (const [mid, p] of gopeedPendingByMod.entries()) {\n        if (dlUrl.includes(mid) || (p.url && dlUrl === p.url)) {\n          matchedMod = mid;\n          matchedTab = p.tabId;\n          break;\n        }\n      }\n      if (!matchedMod && gopeedPendingByMod.size === 1) {\n        const [mid, p] = Array.from(gopeedPendingByMod.entries())[0];\n        matchedMod = mid;\n        matchedTab = p.tabId;\n      }\n      if (matchedMod) {\n        gopeedPendingByMod.delete(matchedMod);\n        gopeedDlTrack.set(dl.id, { modId: matchedMod, tabId: matchedTab, startedAt: Date.now(), reported: false });\n        await sendDebugLog("gopeed_chrome_dl_created", matchedMod, { dlId: dl.id, url: dlUrl.slice(0, 120) });\n      }\n      return;\n    }\n    if (managedTabs.size === 0) return;\n\n    const dlUrl = String(dl.finalUrl || dl.url || "");\n    const ref = String(dl.referrer || "");\n    let matchedTabId = null;\n    let matchedModId = "";\n    for (const [tid, info] of managedTabs.entries()) {\n      if (info.done || info.downloadMode === "gopeed") continue;\n      if (info.modId && (dlUrl.includes(info.modId) || ref.includes(info.modId))) {\n        matchedTabId = tid;\n        matchedModId = info.modId;\n        break;\n      }\n    }\n    if (!matchedTabId) {\n      for (const [tid, info] of managedTabs.entries()) {\n        if (!info.done && info.downloadMode !== "gopeed") {\n          matchedTabId = tid;\n          matchedModId = info.modId;\n          break;\n        }\n      }\n    }\n    if (!matchedTabId || !matchedModId) return;\n    try { await chrome.downloads.cancel(dl.id); } catch {}\n    try { await chrome.downloads.erase({ id: dl.id }); } catch {}\n    await handoffDownloadUrl(matchedTabId, matchedModId, dlUrl, ref);\n  });\n}\n\nchrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {\n  if (!msg || !sender || !sender.tab || !sender.tab.id) return;\n  const tabId = sender.tab.id;\n\n  if (msg.type === "smm_who_am_i") {\n    const info = managedTabs.get(tabId);\n    sendResponse(\n      info && !info.done\n        ? { managed: true, modId: info.modId, downloadMode: info.downloadMode || cfg.downloadMode || "gopeed" }\n        : { managed: false, modId: "", downloadMode: cfg.downloadMode || "gopeed" }\n    );\n    return;\n  }\n  if (msg.type === "close_me") {\n    closeManagedTab(tabId);\n    return;\n  }\n  if (msg.type === "smm_need_visible") {\n    if (managedTabs.has(tabId)) {\n      const wasEmpty = cfNeedVisibleTabs.size === 0;\n      cfNeedVisibleTabs.add(tabId);\n      if (wasEmpty) {\n        lastVisibilityRotateAt = Date.now();\n        activateWorkerTabSilently(tabId);\n      }\n    }\n    return;\n  }\n  if (msg.type === "smm_cf_cleared") {\n    cfNeedVisibleTabs.delete(tabId);\n    return;\n  }\n  if (msg.type === "smm_heartbeat") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId) {\n      apiPost("/api/heartbeat", { mod_id: String(modId) });\n    }\n    return;\n  }\n  if (msg.type === "smm_status") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId) {\n      apiPost("/api/status", {\n        mod_id: String(modId),\n        state: String(msg.state || ""),\n        status_text: String(msg.status_text || ""),\n      });\n    }\n    return;\n  }\n  if (msg.type === "smm_not_found") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId) {\n      apiPost("/api/error", {\n        mod_id: String(modId),\n        error: "Не найден на Skymods",\n        not_found: true,\n      }).finally(() => closeManagedTab(tabId));\n    } else {\n      closeManagedTab(tabId);\n    }\n    return;\n  }\n  if (msg.type === "smm_error") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId) {\n      apiPost("/api/error", {\n        mod_id: String(modId),\n        error: String(msg.error || "Ошибка страницы"),\n        not_found: false,\n      });\n    }\n    return;\n  }\n  if (msg.type === "smm_log") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    sendDebugLog(String(msg.action || "content_log"), modId, msg.extra || {});\n    return;\n  }\n  if (msg.type === "smm_gopeed_triggered") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    const dlUrl = String(msg.url || "");\n    const needApiDownload = !!msg.useApiDownload;\n    if (info) info.done = true;\n    if (modId) {\n      gopeedPendingByMod.set(String(modId), { tabId, url: dlUrl, startedAt: Date.now() });\n      sendDebugLog("gopeed_download_triggered", modId, {\n        url: dlUrl.slice(0, 140),\n        via: needApiDownload ? "chrome.downloads.download" : "dom_click",\n      });\n      apiPost("/api/gopeed_started", {\n        mod_id: String(modId),\n        url: dlUrl,\n      });\n      if (needApiDownload && dlUrl.startsWith("http") && chrome.downloads && chrome.downloads.download) {\n        chrome.downloads.download(\n          { url: dlUrl, saveAs: false, conflictAction: "uniquify" },\n          (dlId) => {\n            const err = chrome.runtime.lastError ? chrome.runtime.lastError.message : "";\n            if (err || !dlId) {\n              sendDebugLog("gopeed_api_dl_error", modId, { err: err || "no_id" });\n              apiPost("/api/gopeed_event", { mod_id: String(modId), event: "download_failed", detail: err || "no_id" });\n            } else {\n              gopeedPendingByMod.delete(String(modId));\n              gopeedDlTrack.set(dlId, { modId: String(modId), tabId, startedAt: Date.now(), reported: false });\n              sendDebugLog("gopeed_api_dl_started", modId, { dlId });\n              if (chrome.downloads.search) {\n                chrome.downloads.search({ id: dlId }, (items) => {\n                  const it = items && items[0];\n                  if (!it || !gopeedDlTrack.has(dlId)) return;\n                  if (it.state === "interrupted") {\n                    const dErr = String(it.error || "");\n                    gopeedDlTrack.delete(dlId);\n                    if (dErr === "USER_CANCELED" || dErr === "USER_SHUTDOWN") {\n                      sendDebugLog("gopeed_intercepted_ok", modId, { dlId, err: dErr, via: "search_race" });\n                      apiPost("/api/gopeed_event", { mod_id: String(modId), event: "gopeed_intercepted", detail: dErr });\n                    } else {\n                      sendDebugLog("gopeed_dl_interrupted", modId, { dlId, err: dErr, via: "search_race" });\n                      apiPost("/api/gopeed_event", { mod_id: String(modId), event: "download_failed", detail: dErr });\n                    }\n                  } else if (it.state === "complete") {\n                    gopeedDlTrack.delete(dlId);\n                    sendDebugLog("browser_dl_complete", modId, { dlId, via: "search_race" });\n                    apiPost("/api/gopeed_event", { mod_id: String(modId), event: "browser_complete", detail: "" });\n                  }\n                });\n              }\n            }\n          }\n        );\n      }\n    }\n    setTimeout(() => closeManagedTab(tabId), needApiDownload ? 2500 : 5500);\n    return;\n  }\n  if (msg.type === "smm_found_download_url") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId && msg.url) {\n      handoffDownloadUrl(tabId, modId, msg.url, msg.referer || "", msg.userAgent || "").then((res) => {\n        try { sendResponse(res); } catch {}\n      });\n      return true;\n    }\n    return;\n  }\n});\n\nensureAlarmAndLoop();\n'
WORKER_CONTENT_JS = '(() => {\n  if (window.__smmHelperV38) return;\n  window.__smmHelperV38 = true;\n\n  const host = (location.hostname || "").toLowerCase();\n  const isSmods = host.endsWith("smods.ru");\n  const isSkymods = host.endsWith("skymods.io");\n  const isModsbase =\n    host.endsWith("modsbase.com") ||\n    host.endsWith("sharemods.com") ||\n    host.endsWith("modsfile.com");\n\n  if (!isSmods && !isSkymods && !isModsbase) return;\n\n  chrome.runtime.sendMessage({ type: "smm_who_am_i" }, (who) => {\n    if (chrome.runtime.lastError || !who || !who.managed || !who.modId) {\n      return;\n    }\n    runManagedHelper(String(who.modId), String(who.downloadMode || "gopeed"));\n  });\n\n  function runManagedHelper(modId, downloadMode = "gopeed") {\n    const pageLoadedAt = Date.now();\n    let lastSentStatus = "";\n    let lastHeartbeatAt = 0;\n    let formSubmitted = false;\n    let formSubmittedAt = 0;\n    let handoffSent = false;\n    let manualNoticeSent = false;\n\n    function sendStatus(state, statusText) {\n      const key = `${state}|${statusText}`;\n      if (lastSentStatus === key) return;\n      lastSentStatus = key;\n      try {\n        chrome.runtime.sendMessage({\n          type: "smm_status",\n          modId,\n          state,\n          status_text: statusText,\n        });\n      } catch {}\n    }\n\n    function sendHeartbeatIfDue() {\n      const now = Date.now();\n      if (now - lastHeartbeatAt >= 8000) {\n        lastHeartbeatAt = now;\n        try {\n          chrome.runtime.sendMessage({ type: "smm_heartbeat", modId });\n        } catch {}\n      }\n    }\n\n    function sendLog(action, extra = {}) {\n      try {\n        chrome.runtime.sendMessage({ type: "smm_log", modId, action, extra });\n      } catch {}\n    }\n\n    function showBanner(text, bg = "#1d4ed8") {\n      const mount = () => {\n        if (!document.body) return;\n        let el = document.getElementById("smm-helper-banner");\n        if (!el) {\n          el = document.createElement("div");\n          el.id = "smm-helper-banner";\n          Object.assign(el.style, {\n            position: "fixed", top: "0", left: "0", right: "0", zIndex: "2147483647",\n            padding: "6px 10px", fontFamily: "Segoe UI, Arial, sans-serif",\n            fontSize: "12px", fontWeight: "600", color: "#ffffff", textAlign: "center",\n            boxShadow: "0 2px 6px rgba(0,0,0,0.25)", pointerEvents: "none"\n          });\n          document.body.appendChild(el);\n        }\n        el.style.background = bg;\n        el.textContent = text;\n      };\n      if (document.body) mount();\n      else document.addEventListener("DOMContentLoaded", mount, { once: true });\n    }\n\n    function clickOrGo(el) {\n      if (!el) return false;\n      if (el.tagName === "A") {\n        el.removeAttribute("target");\n      }\n      el.click();\n      return true;\n    }\n\n    function isChallengePage() {\n      const t = (document.title || "").toLowerCase();\n      if (/just\\s+a\\s+moment|один\\s+момент|attention\\s+required/i.test(t)) return true;\n      if (\n        document.querySelector(\n          "#challenge-running, #challenge-stage, #challenge-form, #turnstile-wrapper, .cf-browser-verification, iframe[src*=\'challenges.cloudflare.com\']"\n        )\n      ) {\n        return true;\n      }\n      const txt = document.body ? document.body.innerText : "";\n      return /подтвердите,\\s*что\\s*вы\\s*человек|проверка\\s+безопасности\\s+подключения|checking\\s+if\\s+the\\s+site\\s+connection\\s+is\\s+secure|verify\\s+you\\s+are\\s+human/i.test(txt);\n    }\n\n    function waitManualChallenge(siteLabel) {\n      if (!manualNoticeSent) {\n        manualNoticeSent = true;\n        try { chrome.runtime.sendMessage({ type: "smm_need_visible", site: siteLabel }); } catch {}\n      }\n      sendStatus("captcha", `👆 Пройди капчу вручную (${siteLabel})`);\n      showBanner(`👆 Пройди проверку ${siteLabel} вручную — после прохождения загрузка продолжится сама`, "#b45309");\n      sendHeartbeatIfDue();\n    }\n\n    // --- 1. Smods.ru ---\n    if (isSmods) {\n      let acted = false;\n      sendStatus("resolving", "🔎 Поиск на smods.ru...");\n      sendLog("visit_smods", { url: location.href });\n\n      const timer = setInterval(() => {\n        if (acted) return;\n        if (isChallengePage()) {\n          waitManualChallenge("smods.ru");\n          return;\n        }\n        if (manualNoticeSent) {\n          manualNoticeSent = false;\n          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "smods.ru" }); } catch {}\n        }\n\n        const links = Array.from(document.querySelectorAll("a[href]")).filter(\n          (a) => !a.closest("header, nav")\n        );\n        const dlBtn =\n          links.find((a) =>\n            a.href.toLowerCase().includes("modsbase.com/") ||\n            a.href.toLowerCase().includes("sharemods.com/")\n          ) ||\n          links.find((a) => (a.textContent || "").trim().toLowerCase().includes("download"));\n\n        if (dlBtn) {\n          acted = true;\n          clearInterval(timer);\n          sendStatus("resolving", "➡ Переход на ModsBase...");\n          showBanner("➡ Переход на ModsBase...", "#0f766e");\n          clickOrGo(dlBtn);\n          return;\n        }\n\n        if (location.search.includes("s=")) {\n          const postLink = links.find((a) => /\\/archives\\/\\d+/i.test(a.href));\n          if (postLink) {\n            acted = true;\n            clearInterval(timer);\n            sendStatus("resolving", "➡ Открываю страницу мода...");\n            clickOrGo(postLink);\n            return;\n          }\n        }\n\n        const txt = document.body ? document.body.innerText : "";\n        if (/0\\s+search\\s+results|nothing\\s+found/i.test(txt)) {\n          acted = true;\n          clearInterval(timer);\n          sendStatus("resolving", "🔎 Поиск на beta.skymods.io...");\n          location.href = `https://beta.skymods.io/stellaris?q=${encodeURIComponent(modId)}`;\n        }\n      }, 400);\n      return;\n    }\n\n    // --- 2. Skymods.io / beta.skymods.io ---\n    if (isSkymods) {\n      let acted = false;\n      sendStatus("resolving", "🔎 Поиск на beta.skymods.io...");\n      sendLog("visit_skymods", { url: location.href });\n\n      const timer = setInterval(() => {\n        if (acted) return;\n        if (isChallengePage()) {\n          waitManualChallenge("beta.skymods.io");\n          return;\n        }\n        if (manualNoticeSent) {\n          manualNoticeSent = false;\n          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "skymods.io" }); } catch {}\n        }\n\n        const links = Array.from(document.querySelectorAll("a[href]")).filter(\n          (a) => !a.closest("header, nav")\n        );\n        const hostLink = links.find((a) => {\n          const h = (a.href || "").toLowerCase();\n          return (\n            h.includes("modsbase.com/") ||\n            h.includes("sharemods.com/") ||\n            h.includes("modsfile.com/") ||\n            h.includes("/download")\n          );\n        });\n        if (hostLink) {\n          acted = true;\n          clearInterval(timer);\n          sendStatus("resolving", "➡ Переход на ModsBase...");\n          showBanner("➡ Переход на ModsBase...", "#0f766e");\n          clickOrGo(hostLink);\n          return;\n        }\n\n        const txt = document.body ? document.body.innerText : "";\n        if (/nothing\\s+found|0\\s+found\\s+for/i.test(txt)) {\n          acted = true;\n          clearInterval(timer);\n          chrome.runtime.sendMessage({ type: "smm_not_found", modId });\n          return;\n        }\n\n        const p = (location.pathname || "").toLowerCase();\n        if (p.startsWith("/search") || p === "/stellaris" || p === "/") {\n          const allHrefs = Array.from(document.querySelectorAll("a[href]"))\n            .filter((a) => !a.closest("header, nav"))\n            .map((a) => (a.getAttribute("href") || "").split("#")[0])\n            .filter(Boolean);\n          const cleanMod =\n            allHrefs.find((h) => /^\\/stellaris\\/\\d+$/i.test(h)) ||\n            allHrefs.find((h) => {\n              const low = h.toLowerCase();\n              return (low.includes("/mod/") || low.includes("/game/")) && !low.includes("/search");\n            });\n          if (cleanMod) {\n            acted = true;\n            clearInterval(timer);\n            sendStatus("resolving", "➡ Открываю страницу мода...");\n            location.href = cleanMod.startsWith("http") ? cleanMod : (location.origin + cleanMod);\n          }\n        }\n      }, 400);\n      return;\n    }\n\n    // --- 3. ModsBase / ShareMods ---\n    const CAPTCHA_CONTAINER_SELECTOR =\n      ".cf-turnstile, .g-recaptcha, .h-captcha, [data-sitekey], [id*=\'turnstile\'], [class*=\'turnstile\'], [id*=\'captcha\'], [class*=\'captcha\']";\n\n    sendLog("visit_modsbase", { url: location.href });\n\n    function findDirectFileAnchor() {\n      const links = Array.from(document.querySelectorAll("a[href]"));\n      return (\n        links.find((a) => {\n          const h = (a.href || "").toLowerCase();\n          if (!h.startsWith("http")) return false;\n          return (\n            h.includes("obstorage.com/") ||\n            h.includes("mbuploads") ||\n            h.includes(".s3.") ||\n            h.includes("/cgi-bin/dl.cgi/") ||\n            /\\/d\\/[a-z0-9]{10,}/i.test(h) ||\n            /\\.(zip|rar|7z)(\\?|$)/i.test(h)\n          );\n        }) || null\n      );\n    }\n\n    function findStep2Button() {\n      return (\n        Array.from(document.querySelectorAll("a, button")).find((el) =>\n          /^download\\s+file\\b/i.test((el.textContent || "").trim())\n        ) || null\n      );\n    }\n\n    function hasCaptchaOnPage() {\n      if (document.querySelector(CAPTCHA_CONTAINER_SELECTOR)) return true;\n      return !!document.querySelector(\n        "input[name=\'cf-turnstile-response\'], textarea[name=\'g-recaptcha-response\'], textarea[name=\'h-captcha-response\'], script[src*=\'turnstile\'], script[src*=\'recaptcha\'], script[src*=\'hcaptcha\']"\n      );\n    }\n\n    function getCaptchaToken() {\n      let token = "";\n      document\n        .querySelectorAll("input[name*=\'response\'], textarea[name*=\'response\'], input[name=\'cf-turnstile-response\']")\n        .forEach((f) => {\n          if ((f.value || "").trim().length > 20) token = f.value.trim();\n        });\n      return token;\n    }\n\n    const loop = setInterval(() => {\n      if (handoffSent) return;\n      const bodyText = document.body ? document.body.innerText : "";\n\n      const directA = findDirectFileAnchor();\n      if (directA && directA.href) {\n        handoffSent = true;\n        clearInterval(loop);\n        if (downloadMode === "gopeed") {\n          sendStatus("downloading", "⏳ Передаю в Gopeed...");\n          showBanner("⏳ Передаю в Gopeed...", "#15803d");\n          chrome.runtime.sendMessage({\n            type: "smm_gopeed_triggered",\n            modId,\n            url: directA.href,\n            useApiDownload: true,\n          });\n        } else {\n          sendStatus("resolving", "✅ Ссылка получена → Python...");\n          showBanner("✅ Ссылка передана в Stellaris Mod Manager!", "#15803d");\n          chrome.runtime.sendMessage({\n            type: "smm_found_download_url",\n            modId,\n            url: directA.href,\n            referer: location.href,\n            userAgent: navigator.userAgent || "",\n          });\n        }\n        return;\n      }\n\n      const step2Btn = findStep2Button();\n      if (step2Btn) {\n        handoffSent = true;\n        clearInterval(loop);\n        if (downloadMode === "gopeed") {\n          const isDirectHref = step2Btn.tagName === "A" && step2Btn.href && step2Btn.href.startsWith("http");\n          sendStatus("downloading", "⏳ Передаю в Gopeed...");\n          showBanner("⏳ Передаю в Gopeed...", "#15803d");\n          chrome.runtime.sendMessage({\n            type: "smm_gopeed_triggered",\n            modId,\n            url: isDirectHref ? step2Btn.href : location.href,\n            useApiDownload: isDirectHref,\n          });\n          if (!isDirectHref) {\n            setTimeout(() => clickOrGo(step2Btn), 120);\n          }\n        } else if (step2Btn.tagName === "A" && step2Btn.href && step2Btn.href.startsWith("http")) {\n          sendStatus("resolving", "✅ Ссылка получена → Python...");\n          chrome.runtime.sendMessage({\n            type: "smm_found_download_url",\n            modId,\n            url: step2Btn.href,\n            referer: location.href,\n            userAgent: navigator.userAgent || "",\n          });\n        } else {\n          sendStatus("resolving", "➡ Получаем ссылку файла...");\n          clickOrGo(step2Btn);\n        }\n        return;\n      }\n\n      if (/file\\s+not\\s+found|no\\s+such\\s+file|was\\s+deleted/i.test(bodyText)) {\n        clearInterval(loop);\n        chrome.runtime.sendMessage({ type: "smm_not_found", modId });\n        return;\n      }\n\n      if (/wrong\\s+captcha|link\\s+expired/i.test(bodyText)) {\n        sendStatus("captcha", "👆 Пройди капчу ещё раз вручную");\n        showBanner("👆 Ошибка капчи — пройди заново вручную", "#b45309");\n        sendHeartbeatIfDue();\n        return;\n      }\n\n      if (formSubmitted && Date.now() - formSubmittedAt > 10000) {\n        formSubmitted = false;\n      }\n\n      const createBtn =\n        document.getElementById("downloadbtn") ||\n        Array.from(document.querySelectorAll("button, input[type=\'submit\']")).find((el) =>\n          (el.textContent || el.value || "").toLowerCase().includes("create download")\n        );\n      const isBtnReady =\n        createBtn &&\n        createBtn.offsetWidth > 0 &&\n        !createBtn.disabled &&\n        !createBtn.classList.contains("disabled");\n\n      const captchaPresent = hasCaptchaOnPage();\n      const token = getCaptchaToken();\n\n      if (token && isBtnReady) {\n        if (!formSubmitted) {\n          formSubmitted = true;\n          formSubmittedAt = Date.now();\n          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "modsbase" }); } catch {}\n          sendStatus("resolving", "✅ Капча пройдена, создаю ссылку...");\n          showBanner("✅ Капча пройдена! Создаю ссылку...", "#15803d");\n          setTimeout(() => createBtn.click(), 200);\n        }\n        return;\n      }\n\n      if (captchaPresent && !token) {\n        if (!manualNoticeSent) {\n          manualNoticeSent = true;\n          try { chrome.runtime.sendMessage({ type: "smm_need_visible", site: "modsbase" }); } catch {}\n          const el = document.querySelector(CAPTCHA_CONTAINER_SELECTOR);\n          if (el) {\n            try { el.scrollIntoView({ block: "center", behavior: "instant" }); } catch {}\n          }\n        }\n        sendStatus("captcha", "👆 Пройди капчу вручную (Стол #2 / Vivaldi)");\n        showBanner("👆 Пройди капчу вручную — кнопка скачивания нажмётся автоматически", "#b45309");\n        sendHeartbeatIfDue();\n        return;\n      }\n\n      if (!captchaPresent && isBtnReady && Date.now() - pageLoadedAt > 2000) {\n        if (!formSubmitted) {\n          formSubmitted = true;\n          formSubmittedAt = Date.now();\n          sendStatus("resolving", "▶ Создаю ссылку...");\n          setTimeout(() => createBtn.click(), 180);\n        }\n        return;\n      }\n\n      sendStatus("resolving", "⏳ Загрузка ModsBase...");\n    }, 350);\n  }\n})();\n'
_VD_GUARDIAN_SCRIPT = 'import ctypes, sys, time\n\nparent_pid = int(sys.argv[1])\ntarget_guid = sys.argv[2].strip().lower()\n\nSYNCHRONIZE = 0x00100000\nINFINITE = 0xFFFFFFFF\nk32 = ctypes.windll.kernel32\nh = k32.OpenProcess(SYNCHRONIZE, False, parent_pid)\nif h:\n    try:\n        k32.WaitForSingleObject(h, INFINITE)\n    finally:\n        k32.CloseHandle(h)\n\ntime.sleep(0.35)\ntry:\n    import comtypes\n    comtypes.CoInitialize()\nexcept Exception:\n    pass\ntry:\n    from pyvda import get_virtual_desktops\n    desktops = get_virtual_desktops()\n    if len(desktops) > 1:\n        fallback = desktops[0]\n        for d in desktops:\n            if str(d.id).strip().lower() == target_guid:\n                if str(fallback.id).strip().lower() == target_guid:\n                    fallback = desktops[1] if len(desktops) > 1 else None\n                if fallback is not None:\n                    d.remove(fallback=fallback)\n                break\nexcept Exception:\n    pass\n'

# Системные/встроенные ID Vivaldi и Chromium
_SKIP_EXT_IDS = {
    "mpognobbkildjkofajifpdfhcoklimli",
    "jffbochibkahlbbmanpmndnhmeliecah",
    "nmmhkkegccagdldgiimedpiccmgmieda",
    "pkedcjkdefgpdelpbcmbmeomcjbeemfm",
    "mhjfbmdgcfjbbpaeojofohoefgiehjai",
}

# Ключевые слова расширений загрузчиков, которые безопасно и полезно переносить в воркер
_DM_EXT_KEYWORDS = (
    "gopeed",
    "internet download manager",
    "idm integration",
    "free download manager",
    "neat download manager",
    "ab download manager",
    "motrix",
)

# Расширения, которые ломают Cloudflare (VPN, прокси, подмена User-Agent) — НИКОГДА не переносить
_BLOCKED_EXT_KEYWORDS = (
    "vpn",
    "proxy",
    "user-agent",
    "user agent",
    "switcher",
    "spoof",
    "webrtc",
    "fingerprint",
    "antidetect",
)


# ---------------------------------------------------------------------------
# 1. Isolated Worker Extension Builder (_smm_worker_ext, port 17846)
# ---------------------------------------------------------------------------

def _invalidate_worker_sw_cache_if_needed(base_dir: Path, ext_version: str) -> bool:
    """Сбрасывает ТОЛЬКО кэш Service Worker в _smm_worker_profile при обновлении версии расширения.

    Файл Cookies (Default/Network/Cookies) и Local State НЕ трогаются!
    """
    prof_dir = Path(base_dir) / "_smm_worker_profile"
    if not prof_dir.is_dir():
        return False
    ver_marker = prof_dir / ".worker_ext_ver"
    old_ver = ""
    if ver_marker.is_file():
        try:
            old_ver = ver_marker.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass
    if old_ver == ext_version:
        return False
    for rel in (
        Path("Default") / "Service Worker",
        Path("Default") / "Extension State",
        Path("Default") / "Extension Rules",
    ):
        p = prof_dir / rel
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    try:
        ver_marker.write_text(ext_version + "\n", encoding="utf-8")
    except OSError:
        pass
    return True


def ensure_worker_extension(
    base_dir: Path,
    port: int = WORKER_BRIDGE_PORT,
    download_mode: str = "gopeed",
) -> dict[str, Any]:
    """Создаёт изолированное расширение _smm_worker_ext (v3.5) на порту 17846."""
    ext_dir = Path(base_dir) / "_smm_worker_ext"
    ext_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = ext_dir / "bridge_config.json"

    token = ""
    if cfg_path.is_file():
        try:
            old = json.loads(cfg_path.read_text(encoding="utf-8"))
            if old.get("token") and int(old.get("port", 0)) == int(port):
                token = str(old["token"])
        except Exception:
            pass
    if not token:
        token = secrets.token_hex(16)

    cfg_path.write_text(
        json.dumps({"port": int(port), "token": token, "download_mode": str(download_mode)}, indent=2) + "\n",
        encoding="utf-8",
    )

    manifest = json.loads(json.dumps(WORKER_MANIFEST_DICT))
    manifest["host_permissions"][0] = f"http://127.0.0.1:{int(port)}/*"
    (ext_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (ext_dir / "background.js").write_text(WORKER_BG_JS, encoding="utf-8", newline="\n")
    (ext_dir / "content.js").write_text(WORKER_CONTENT_JS, encoding="utf-8", newline="\n")
    _invalidate_worker_sw_cache_if_needed(Path(base_dir), WORKER_EXT_VERSION)

    return {"port": int(port), "token": token, "ext_dir": str(ext_dir), "download_mode": str(download_mode)}


# ---------------------------------------------------------------------------
# 1.5. Safe Main Vivaldi Profile Discovery, Cookie Seeder & Download-Manager Ext Sync
# ---------------------------------------------------------------------------

def find_main_vivaldi_user_data() -> Path | None:
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(local_app) / "Vivaldi" / "User Data",
        Path(local_app) / "Google" / "Chrome" / "User Data",
        Path(local_app) / "Microsoft" / "Edge" / "User Data",
    ]
    for p in candidates:
        if (p / "Local State").is_file():
            return p
    return None


def _resolve_main_profile_dir(src_root: Path) -> tuple[Path, str]:
    last_prof = "Default"
    try:
        ls = json.loads((src_root / "Local State").read_text(encoding="utf-8", errors="ignore"))
        last_prof = str((ls.get("profile") or {}).get("last_used") or "Default")
    except Exception:
        pass
    cand = src_root / last_prof
    if cand.is_dir():
        return cand, last_prof
    return src_root / "Default", "Default"


def _resolve_ext_localized_name(ext_ver_dir: Path, manifest: dict[str, Any]) -> str:
    raw_name = str(manifest.get("name") or manifest.get("short_name") or "").strip()
    m = re.fullmatch(r"__MSG_([A-Za-z0-9_@.-]+)__", raw_name)
    if not m:
        return raw_name
    msg_key = m.group(1)
    locales_root = ext_ver_dir / "_locales"
    if not locales_root.is_dir():
        return raw_name

    def_loc = str(manifest.get("default_locale") or "en")
    order = [def_loc, "en", "en_US", "ru", "zh_CN"]
    seen: set[str] = set()
    cand_dirs: list[Path] = []
    for loc in order:
        p = locales_root / loc
        if p.is_dir() and loc not in seen:
            seen.add(loc)
            cand_dirs.append(p)
    for p in sorted(locales_root.iterdir()):
        if p.is_dir() and p.name not in seen:
            cand_dirs.append(p)

    for loc_dir in cand_dirs:
        mf = loc_dir / "messages.json"
        if not mf.is_file():
            continue
        try:
            msgs = json.loads(mf.read_text(encoding="utf-8-sig", errors="ignore"))
            if isinstance(msgs, dict):
                for k, v in msgs.items():
                    if k.lower() == msg_key.lower() and isinstance(v, dict) and v.get("message"):
                        return str(v["message"]).strip()
        except Exception:
            continue
    return raw_name


def _version_sort_key(ver_name: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", ver_name)]
    return tuple(nums) if nums else (0,)


def _is_own_smm_extension(ext_dir: Path, display_name: str, manifest: dict[str, Any]) -> bool:
    low_name = display_name.lower()
    low_desc = str(manifest.get("description") or "").lower()
    low_path = str(ext_dir).lower()
    if any(k in low_name for k in ("stellaris mod helper", "stellaris worker helper")):
        return True
    if "stellaris mini mod manager" in low_desc:
        return True
    if "vivaldi_helper" in low_path or "_smm_worker_ext" in low_path:
        return True
    return False


def _stage_unpacked_extension(src_dir: Path, dst_dir: Path) -> bool:
    if dst_dir.exists():
        shutil.rmtree(dst_dir, ignore_errors=True)
    shutil.copytree(
        src_dir,
        dst_dir,
        ignore=shutil.ignore_patterns("_metadata", "*.bak_*"),
        dirs_exist_ok=True,
    )
    mf_path = dst_dir / "manifest.json"
    if not mf_path.is_file():
        return False
    try:
        mdata = json.loads(mf_path.read_text(encoding="utf-8-sig", errors="ignore"))
        mdata.pop("update_url", None)
        mf_path.write_text(json.dumps(mdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass
    return True


def sync_worker_extensions_from_main(
    base_dir: Path,
    main_user_data: Path | None = None,
    logger: Any = None,
    only_download_managers: bool = True,
) -> dict[str, Any]:
    """Переносит из основного Vivaldi ТОЛЬКО расширения загрузчиков (Gopeed и др.).

    VPN и User-Agent Switcher намеренно НЕ переносятся, так как они ломают прохождение
    Cloudflare Turnstile на smods.ru и ModsBase.
    """
    src_root = main_user_data or find_main_vivaldi_user_data()
    if not src_root or not src_root.is_dir():
        return {"dirs": [], "names": [], "has_gopeed": False}

    prof_dir, prof_name = _resolve_main_profile_dir(src_root)
    stage_root = Path(base_dir) / "_smm_worker_extra_exts"
    stage_root.mkdir(parents=True, exist_ok=True)
    worker_prof = Path(base_dir) / "_smm_worker_profile" / "Default"

    candidates: dict[str, Path] = {}
    ext_store = prof_dir / "Extensions"
    if ext_store.is_dir():
        for ext_id_dir in sorted(ext_store.iterdir()):
            if not ext_id_dir.is_dir():
                continue
            eid = ext_id_dir.name.lower()
            if eid in _SKIP_EXT_IDS or eid == "temp":
                continue
            vers = [v for v in ext_id_dir.iterdir() if v.is_dir() and (v / "manifest.json").is_file()]
            if not vers:
                continue
            latest = sorted(vers, key=lambda p: _version_sort_key(p.name))[-1]
            candidates[eid] = latest

    disabled_ids: set[str] = set()
    prefs_path = prof_dir / "Preferences"
    if prefs_path.is_file():
        try:
            prefs = json.loads(prefs_path.read_text(encoding="utf-8", errors="ignore"))
            settings = ((prefs.get("extensions") or {}).get("settings") or {})
            if isinstance(settings, dict):
                for eid_raw, meta in settings.items():
                    if not isinstance(meta, dict):
                        continue
                    eid = str(eid_raw).lower()
                    if eid in _SKIP_EXT_IDS:
                        continue
                    if meta.get("state") == 0:
                        disabled_ids.add(eid)
                        continue
                    raw_path = str(meta.get("path") or "").strip()
                    if raw_path:
                        p = Path(raw_path)
                        if not p.is_absolute():
                            p = ext_store / p
                        if p.is_dir() and (p / "manifest.json").is_file() and eid not in candidates:
                            candidates[eid] = p
        except Exception:
            pass

    staged_dirs: list[Path] = []
    staged_names: list[str] = []
    skipped_names: list[str] = []
    has_gopeed = False
    kept_eids: set[str] = set()

    for eid, src_dir in candidates.items():
        if eid in disabled_ids:
            continue
        try:
            manifest = json.loads((src_dir / "manifest.json").read_text(encoding="utf-8-sig", errors="ignore"))
        except Exception:
            continue
        if not isinstance(manifest, dict):
            continue

        disp_name = _resolve_ext_localized_name(src_dir, manifest) or eid
        if _is_own_smm_extension(src_dir, disp_name, manifest):
            continue

        blob = (
            disp_name
            + " "
            + str(manifest.get("description") or "")
            + " "
            + str(manifest.get("homepage_url") or "")
        ).lower()

        if any(bad in blob for bad in _BLOCKED_EXT_KEYWORDS):
            skipped_names.append(disp_name)
            continue

        is_dm = any(dm in blob for dm in _DM_EXT_KEYWORDS)
        if only_download_managers and not is_dm:
            skipped_names.append(disp_name)
            continue

        is_gopeed = "gopeed" in blob
        dst_dir = stage_root / eid
        try:
            if _stage_unpacked_extension(src_dir, dst_dir):
                staged_dirs.append(dst_dir)
                staged_names.append(disp_name)
                kept_eids.add(eid)
                if is_gopeed:
                    has_gopeed = True

                src_settings = prof_dir / "Local Extension Settings" / eid
                dst_settings = worker_prof / "Local Extension Settings" / eid
                if src_settings.is_dir() and not dst_settings.exists():
                    try:
                        shutil.copytree(
                            src_settings,
                            dst_settings,
                            ignore=shutil.ignore_patterns("LOCK"),
                            dirs_exist_ok=True,
                        )
                    except Exception:
                        pass
        except Exception as exc:
            if logger:
                logger.event("desktop2", "ext_stage_warn", level="WARNING", ext_id=eid, error=str(exc))

    # Удаляем старые лишние расширения (VPN, UA-Switcher и т.д.) из _smm_worker_extra_exts
    for old_sub in stage_root.iterdir():
        if old_sub.is_dir() and old_sub.name.lower() not in kept_eids:
            shutil.rmtree(old_sub, ignore_errors=True)

    if logger:
        logger.event(
            "desktop2",
            "extensions_synced_from_main",
            src_profile=prof_name,
            count=len(staged_dirs),
            has_gopeed=has_gopeed,
            names=staged_names,
            skipped=skipped_names,
        )
    return {"dirs": staged_dirs, "names": staged_names, "skipped": skipped_names, "has_gopeed": has_gopeed}


def seed_worker_cookies_from_main(
    worker_profile_dir: Path,
    main_user_data: Path | None = None,
    logger: Any = None,
    force: bool = False,
) -> dict[str, Any]:
    """Копирует ТОЛЬКО os_crypt-ключ и файл Cookies из основного Vivaldi в _smm_worker_profile."""
    marker = worker_profile_dir / ".cookies_seeded"
    if marker.exists() and not force:
        return {"ok": True, "skipped": "already_seeded"}

    src_root = main_user_data or find_main_vivaldi_user_data()
    if not src_root or not (src_root / "Local State").is_file():
        return {"ok": False, "reason": "main_profile_not_found"}

    try:
        ls_data = json.loads((src_root / "Local State").read_text(encoding="utf-8", errors="ignore"))
    except Exception as exc:
        return {"ok": False, "reason": f"local_state_read_err: {exc}"}

    os_crypt = ls_data.get("os_crypt")
    if not isinstance(os_crypt, dict):
        return {"ok": False, "reason": "no_os_crypt"}

    last_prof = str((ls_data.get("profile") or {}).get("last_used") or "Default")
    cookie_candidates = [
        src_root / last_prof / "Network" / "Cookies",
        src_root / "Default" / "Network" / "Cookies",
        src_root / last_prof / "Cookies",
        src_root / "Default" / "Cookies",
    ]
    src_cookie = next((p for p in cookie_candidates if p.is_file()), None)
    if src_cookie is None:
        return {"ok": False, "reason": "cookies_file_not_found"}

    try:
        cookie_bytes = src_cookie.read_bytes()
    except PermissionError:
        if logger:
            logger.event("desktop2", "cookie_seed_locked_by_main_browser", level="INFO", path=str(src_cookie))
        return {"ok": False, "reason": "locked_by_running_browser"}
    except OSError as exc:
        if logger:
            logger.event("desktop2", "cookie_seed_os_error", level="WARNING", error=str(exc))
        return {"ok": False, "reason": f"os_error: {exc}"}

    if not cookie_bytes:
        return {"ok": False, "reason": "empty_cookies"}

    try:
        dst_net = worker_profile_dir / "Default" / "Network"
        dst_net.mkdir(parents=True, exist_ok=True)
        minimal_ls = {"os_crypt": os_crypt}
        (worker_profile_dir / "Local State").write_text(
            json.dumps(minimal_ls, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (dst_net / "Cookies").write_bytes(cookie_bytes)
        marker.write_text(f"seeded_from={src_cookie}\nbytes={len(cookie_bytes)}\n", encoding="utf-8")
        if logger:
            logger.event("desktop2", "cookies_seeded_from_main", bytes=len(cookie_bytes), src_profile=last_prof)
        return {"ok": True, "bytes": len(cookie_bytes), "src_profile": last_prof}
    except Exception as exc:
        if logger:
            logger.event("desktop2", "cookie_seed_write_err", level="WARNING", error=str(exc))
        return {"ok": False, "reason": f"write_err: {exc}"}



def configure_worker_preferences(
    worker_profile_dir: Path,
    downloads_dir: Path | None = None,
    main_user_data: Path | None = None,
    logger: Any = None,
) -> dict[str, Any]:
    """Настраивает _smm_worker_profile/Default/Preferences:
    1. Отключает диалог Vivaldi «Загрузить файл? [Сохранить]» (копирует блок vivaldi.downloads из
       основного профиля + форсирует prompt_for_download=False и start/save_automatically=True).
    2. Отключает восстановление старых вкладок (restore_on_startup=5) и чистит папку Sessions,
       чтобы при перезапуске воркера не копились десятки старых вкладок (Cookies не трогаются!).
    """
    default_dir = Path(worker_profile_dir) / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)

    # 1. Удаляем старые сессии вкладок (чтобы не восстанавливались 20 прошлых вкладок)
    for sess_rel in ("Sessions", "Session Storage"):
        sp = default_dir / sess_rel
        if sp.exists():
            shutil.rmtree(sp, ignore_errors=True)

    prefs_path = default_dir / "Preferences"
    prefs: dict[str, Any] = {}
    if prefs_path.is_file():
        try:
            raw = json.loads(prefs_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(raw, dict):
                prefs = raw
        except Exception:
            prefs = {}

    # 2. Подтягиваем настройки загрузок из основного Vivaldi (если доступны)
    src_root = main_user_data or find_main_vivaldi_user_data()
    if src_root and src_root.is_dir():
        main_prof_dir, _ = _resolve_main_profile_dir(src_root)
        main_prefs_path = main_prof_dir / "Preferences"
        if main_prefs_path.is_file():
            try:
                mp = json.loads(main_prefs_path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(mp, dict):
                    mv_dl = (mp.get("vivaldi") or {}).get("downloads")
                    if isinstance(mv_dl, dict):
                        prefs.setdefault("vivaldi", {})["downloads"] = dict(mv_dl)
                    m_dl = mp.get("download")
                    if isinstance(m_dl, dict):
                        prefs.setdefault("download", {}).update(m_dl)
            except Exception:
                pass

    dl_dir_str = str(downloads_dir or (Path.home() / "Downloads"))
    dl_cfg = prefs.setdefault("download", {})
    dl_cfg["prompt_for_download"] = False
    dl_cfg["default_directory"] = dl_dir_str
    dl_cfg["directory_upgrade"] = True

    viv_cfg = prefs.setdefault("vivaldi", {})
    viv_dl = viv_cfg.setdefault("downloads", {})
    viv_dl["start_automatically"] = True
    viv_dl["save_automatically"] = True
    viv_dl["open_panel_on_new"] = False
    viv_dl["notify_on_complete"] = False

    # Отключаем восстановление прошлых вкладок при старте
    prefs.setdefault("session", {})["restore_on_startup"] = 5
    prefs.setdefault("profile", {})["exit_type"] = "Normal"
    prefs.setdefault("profile", {})["exited_cleanly"] = True
    # Разрешаем множественные автоматические загрузки без блокировки браузером
    prefs.setdefault("profile", {}).setdefault("default_content_setting_values", {})["automatic_downloads"] = 1
    # Гарантируем старт окна ВНЕ экрана (-3200, 0), чтобы Vivaldi НИКОГДА не мелькнул на Столе #1
    prefs.setdefault("browser", {})["window_placement"] = {
        "bottom": 760,
        "left": -3200,
        "maximized": False,
        "right": -2040,
        "top": 0,
        "work_area_bottom": 1040,
        "work_area_left": 0,
        "work_area_right": 1920,
        "work_area_top": 0,
    }

    try:
        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
        if logger:
            logger.event("desktop2", "worker_prefs_configured", downloads_dir=dl_dir_str)
        return {"ok": True, "downloads_dir": dl_dir_str}
    except Exception as exc:
        if logger:
            logger.event("desktop2", "worker_prefs_warn", level="WARNING", error=str(exc))
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# 2. Windows Kernel Job Object + COM ITaskbarList Helper
# ---------------------------------------------------------------------------

class WinJobObject:
    """Обёртка над Windows Job Object с флагом JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self._handle: int = 0
        if os.name == "nt":
            self._create()

    def _create(self) -> None:
        import ctypes.wintypes as wt

        k32 = ctypes.windll.kernel32
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
        k32.CreateJobObjectW.restype = wt.HANDLE
        k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        k32.SetInformationJobObject.restype = wt.BOOL
        k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        k32.AssignProcessToJobObject.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wt.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wt.DWORD),
                ("SchedulingClass", wt.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        h = k32.CreateJobObjectW(None, None)
        if not h:
            return
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self._handle = int(h)
        else:
            k32.CloseHandle(h)

    def assign_popen(self, proc: subprocess.Popen) -> bool:
        if os.name != "nt" or not self._handle:
            return False
        try:
            proc_handle = int(getattr(proc, "_handle", 0) or 0)
            if not proc_handle:
                return False
            return bool(ctypes.windll.kernel32.AssignProcessToJobObject(self._handle, proc_handle))
        except Exception:
            return False

    def close(self) -> None:
        if os.name == "nt" and self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = 0


def _get_virtual_screen_offscreen_xy() -> tuple[int, int]:
    """Возвращает координаты заведомо за пределами всех мониторов (даже слева/сверху)."""
    if os.name != "nt":
        return -32000, -32000
    try:
        u32 = ctypes.windll.user32
        vx = int(u32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(u32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        return vx - 4000, vy - 4000
    except Exception:
        return -32000, -32000


def _is_window_on_current_vd_com(hwnd: int) -> bool | None:
    """Проверяет через официальный COM IVirtualDesktopManager, виден ли hwnd на ТЕКУЩЕМ рабочем столе."""
    if os.name != "nt" or not hwnd:
        return None
    try:
        import ctypes.wintypes as wt

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # CLSID_VirtualDesktopManager = {AA509086-5CA9-4C25-8F95-589D3C07B48A}
        clsid = _GUID(0xAA509086, 0x5CA9, 0x4C25, (ctypes.c_ubyte * 8)(0x8F, 0x95, 0x58, 0x9D, 0x3C, 0x07, 0xB4, 0x8A))
        # IID_IVirtualDesktopManager  = {A5CD92FF-29BE-454C-8D04-D82879FB3F1B}
        iid = _GUID(0xA5CD92FF, 0x29BE, 0x454C, (ctypes.c_ubyte * 8)(0x8D, 0x04, 0xD8, 0x28, 0x79, 0xFB, 0x3F, 0x1B))

        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        ppv = ctypes.c_void_p(0)
        hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(ppv))
        if hr != 0 or not ppv.value:
            return None

        try:
            vtable = ctypes.cast(ppv, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            is_on_cur = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wt.HWND, ctypes.POINTER(wt.BOOL))(vtable[3])
            on_cur = wt.BOOL(False)
            if is_on_cur(ppv, int(hwnd), ctypes.byref(on_cur)) == 0:
                return bool(on_cur.value)
            return None
        finally:
            try:
                vtable = ctypes.cast(ppv, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
                release(ppv)
            except Exception:
                pass
    except Exception:
        return None


def _move_window_to_vd_com(hwnd: int, vd_guid: str) -> bool:
    """Переносит окно на рабочий стол vd_guid через официальный COM IVirtualDesktopManager::MoveWindowToDesktop."""
    if os.name != "nt" or not hwnd or not vd_guid:
        return False
    try:
        import uuid
        import ctypes.wintypes as wt

        u = uuid.UUID(vd_guid.strip().strip("{}"))
        fields = u.fields

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        d4 = (ctypes.c_ubyte * 8)(*u.bytes[8:])
        target_g = _GUID(fields[0], fields[1], fields[2], d4)
        clsid = _GUID(0xAA509086, 0x5CA9, 0x4C25, (ctypes.c_ubyte * 8)(0x8F, 0x95, 0x58, 0x9D, 0x3C, 0x07, 0xB4, 0x8A))
        iid = _GUID(0xA5CD92FF, 0x29BE, 0x454C, (ctypes.c_ubyte * 8)(0x8D, 0x04, 0xD8, 0x28, 0x79, 0xFB, 0x3F, 0x1B))

        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        ppv = ctypes.c_void_p(0)
        if ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(ppv)) != 0 or not ppv.value:
            return False
        try:
            vtable = ctypes.cast(ppv, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            move_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wt.HWND, ctypes.POINTER(_GUID))(vtable[5])
            return move_fn(ppv, int(hwnd), ctypes.byref(target_g)) == 0
        finally:
            try:
                vtable = ctypes.cast(ppv, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
                release(ppv)
            except Exception:
                pass
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 3. Isolated Second Desktop + Worker Browser Controller
# ---------------------------------------------------------------------------

class _Win32ProcessHandle:
    """Обёртка над kernel32.CreateProcessW с реальным STARTUPINFOW.lpDesktop (которого нет в subprocess.Popen)."""

    def __init__(self, cmd: list[str], lp_desktop: str, cwd: str | None = None) -> None:
        import ctypes.wintypes as wt

        k32 = ctypes.windll.kernel32
        self._k32 = k32

        class _STARTUPINFOW(ctypes.Structure):
            _fields_ = [
                ("cb", wt.DWORD),
                ("lpReserved", wt.LPWSTR),
                ("lpDesktop", wt.LPWSTR),
                ("lpTitle", wt.LPWSTR),
                ("dwX", wt.DWORD),
                ("dwY", wt.DWORD),
                ("dwXSize", wt.DWORD),
                ("dwYSize", wt.DWORD),
                ("dwXCountChars", wt.DWORD),
                ("dwYCountChars", wt.DWORD),
                ("dwFillAttribute", wt.DWORD),
                ("dwFlags", wt.DWORD),
                ("wShowWindow", wt.WORD),
                ("cbReserved2", wt.WORD),
                ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
                ("hStdInput", wt.HANDLE),
                ("hStdOutput", wt.HANDLE),
                ("hStdError", wt.HANDLE),
            ]

        class _PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("hProcess", wt.HANDLE),
                ("hThread", wt.HANDLE),
                ("dwProcessId", wt.DWORD),
                ("dwThreadId", wt.DWORD),
            ]

        cmdline = subprocess.list2cmdline(cmd)
        buf = ctypes.create_unicode_buffer(cmdline)
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = lp_desktop
        pi = _PROCESS_INFORMATION()

        ok = k32.CreateProcessW(
            None,
            buf,
            None,
            None,
            False,
            0,
            None,
            cwd,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok or not pi.hProcess:
            err = ctypes.GetLastError()
            raise OSError(f"CreateProcessW failed (err={err})")
        if pi.hThread:
            k32.CloseHandle(pi.hThread)

        self._handle: int = int(pi.hProcess)
        self.pid: int = int(pi.dwProcessId)
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        if not self._handle:
            self.returncode = 0
            return 0
        import ctypes.wintypes as wt

        rc = self._k32.WaitForSingleObject(self._handle, 0)
        if rc == 0:  # WAIT_OBJECT_0
            code = wt.DWORD(0)
            self._k32.GetExitCodeProcess(self._handle, ctypes.byref(code))
            self.returncode = int(code.value)
            return self.returncode
        return None

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        if not self._handle:
            self.returncode = 0
            return 0
        ms = 0xFFFFFFFF if timeout is None else max(0, int(float(timeout) * 1000))
        rc = self._k32.WaitForSingleObject(self._handle, ms)
        if rc == 0x00000102:  # WAIT_TIMEOUT
            raise subprocess.TimeoutExpired(cmd="vivaldi", timeout=timeout or 0)
        import ctypes.wintypes as wt

        code = wt.DWORD(0)
        self._k32.GetExitCodeProcess(self._handle, ctypes.byref(code))
        self.returncode = int(code.value)
        return self.returncode

    def terminate(self) -> None:
        if self._handle and self.poll() is None:
            self._k32.TerminateProcess(self._handle, 1)

    def kill(self) -> None:
        self.terminate()

    def close(self) -> None:
        if self._handle:
            try:
                self._k32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = 0


def build_worker_browser_cmd(
    browser_exe: str,
    profile_dir: Path,
    ext_dir: Path,
    disable_gpu: bool = False,
    extra_ext_dirs: list[Path] | None = None,
    window_pos: tuple[int, int] = (-3200, 0),
) -> list[str]:
    all_exts = [str(ext_dir)]
    for ed in (extra_ext_dirs or []):
        s = str(ed)
        if s not in all_exts:
            all_exts.append(s)
    ext_arg = ",".join(all_exts)

    cmd = [
        str(browser_exe),
        f"--user-data-dir={profile_dir}",
        f"--load-extension={ext_arg}",
        "--disable-features=DisableLoadExtensionCommandLineSwitch,CalculateNativeWinOcclusion",
        "--silent-debugger-extension-api",
        "--disable-background-mode",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        f"--window-position={int(window_pos[0])},{int(window_pos[1])}",
        "--window-size=1160,760",
    ]
    if disable_gpu:
        cmd.append("--disable-gpu")
    cmd.append("about:blank")
    return cmd


class IsolatedWorkerDesktop:
    """Управляет вторым рабочим столом Windows (Virtual Desktop via pyvda или Win32 CreateDesktopW)
    и отдельным процессом Vivaldi на нём."""

    def __init__(
        self,
        base_dir: Path,
        browser_exe_fn: Any,
        ext_dir: Path,
        logger: Any = None,
        prefer_virtual_desktop: bool = True,
        transfer_extensions: bool = True,
        downloads_dir_fn: Any = None,
        allow_isolation: bool = True,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.browser_exe_fn = browser_exe_fn
        self.downloads_dir_fn = downloads_dir_fn
        self.ext_dir = Path(ext_dir)
        self.profile_dir = self.base_dir / "_smm_worker_profile"
        self.logger = logger
        self.prefer_virtual_desktop = bool(prefer_virtual_desktop)
        self.transfer_extensions = bool(transfer_extensions)
        self.allow_isolation = bool(allow_isolation)

        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._job: WinJobObject | None = None
        self._guardian_proc: subprocess.Popen | None = None
        self._guard_stop = threading.Event()
        self._mode: str = ""
        self._vd_guid: str = ""
        self._vd_number: int = 0
        self._win32_hdesk: int = 0
        self._win32_name: str = ""
        self._console_handler_ref: Any = None
        self._hooks_installed = False
        self.synced_ext_names: list[str] = []
        self.has_gopeed_ext: bool = False

    def _log(self, action: str, level: str = "INFO", **kw: Any) -> None:
        if self.logger:
            self.logger.event("desktop2", action, level=level, **kw)

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def status_label(self) -> str:
        if not self.is_running:
            return "🖥 Стол #2: выкл"
        if self._mode == "virtual_desktop":
            return f"🖥 Стол #{self._vd_number or 2}: активен"
        if self._mode == "minimized_manual":
            return "🖥 Воркер (свёрнут)"
        if self._mode == "win32_desktop":
            return "🖥 Скрытый стол: активен"
        return "🖥 Воркер: активен"

    def _kill_zombie_worker_if_any(self) -> None:
        """Закрывает возможный зависший процесс воркера от прошлого запуска (НЕ трогая основной Vivaldi!)."""
        if os.name != "nt":
            return
        pid_file = self.profile_dir / ".worker.pid"
        pids_to_kill: set[int] = set()
        if pid_file.is_file():
            try:
                old_pid = int(pid_file.read_text(encoding="utf-8").strip())
                if old_pid > 0:
                    pids_to_kill.add(old_pid)
            except Exception:
                pass
            try:
                pid_file.unlink(missing_ok=True)
            except OSError:
                pass

        for pid in pids_to_kill:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=3,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass

        # Дополнительно проверяем через PowerShell процессы с --user-data-dir=*_smm_worker_profile*
        try:
            ps_cmd = (
                "Get-CimInstance Win32_Process | Where-Object { "
                "$_.ProcessId -ne $PID -and $_.Name -notlike '*powershell*' -and "
                "$_.CommandLine -like '*_smm_worker_profile*' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass

    def _save_worker_pid(self, pid: int) -> None:
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            (self.profile_dir / ".worker.pid").write_text(f"{int(pid)}\n", encoding="utf-8")
        except OSError:
            pass

    def _install_exit_hooks(self) -> None:
        if self._hooks_installed:
            return
        self._hooks_installed = True
        atexit.register(self.stop)

        if os.name == "nt":
            try:
                import ctypes.wintypes as wt

                HANDLER = ctypes.WINFUNCTYPE(wt.BOOL, wt.DWORD)

                def _on_ctrl(_ctrl_type: int) -> bool:
                    try:
                        self.stop()
                    except Exception:
                        pass
                    return False

                ref = HANDLER(_on_ctrl)
                self._console_handler_ref = ref
                ctypes.windll.kernel32.SetConsoleCtrlHandler(ref, True)
            except Exception:
                pass

    def _resolve_browser_exe(self) -> str:
        exe = self.browser_exe_fn() if callable(self.browser_exe_fn) else str(self.browser_exe_fn or "")
        if exe and os.path.isfile(exe):
            return exe
        for cand in (
            Path(os.environ.get("LOCALAPPDATA", "")) / "Vivaldi" / "Application" / "vivaldi.exe",
            Path(r"C:\Program Files\Vivaldi\Application\vivaldi.exe"),
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ):
            if cand.is_file():
                return str(cand)
        return ""

    def _stop_window_flash(self, hwnd: int) -> None:
        if os.name != "nt" or not hwnd:
            return
        try:
            import ctypes.wintypes as wt

            class _FLASHWINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wt.UINT),
                    ("hwnd", wt.HWND),
                    ("dwFlags", wt.DWORD),
                    ("uCount", wt.UINT),
                    ("dwTimeout", wt.DWORD),
                ]

            fi = _FLASHWINFO(ctypes.sizeof(_FLASHWINFO), int(hwnd), 0, 0, 0)
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(fi))
        except Exception:
            pass

    def _is_hwnd_on_vd(self, hwnd: int, vd_guid: str) -> bool:
        if not vd_guid or os.name != "nt":
            return False
        try:
            from pyvda import AppView, VirtualDesktop  # type: ignore
            av = AppView(int(hwnd))
            cur_vd = av.desktop
            if str(cur_vd.id).strip().lower() != vd_guid.strip().lower():
                return False
            # Дополнительно проверяем через официальный IVirtualDesktopManager:
            # если пользователь сейчас на другом столе (Стол #1), окно НЕ должно быть видно на текущем столе!
            try:
                active_guid = str(VirtualDesktop.current().id).strip().lower()
            except Exception:
                active_guid = ""
            if active_guid and active_guid != vd_guid.strip().lower():
                on_cur = _is_window_on_current_vd_com(int(hwnd))
                if on_cur is True:
                    return False
            return True
        except Exception:
            return False

    def _move_hwnd_to_vd_verified(self, hwnd: int, vd_obj: Any, vd_guid: str, attempts: int = 16) -> bool:
        if os.name != "nt" or not hwnd:
            return False
        u32 = ctypes.windll.user32
        h = int(hwnd)
        off_x, off_y = _get_virtual_screen_offscreen_xy()
        # Пока окно НЕ подтверждено на Столе #2 — жёстко держим его за экраном!
        try:
            u32.SetWindowPos(h, 0, off_x, off_y, 1160, 760, 0x0014)
        except Exception:
            pass
        for _ in range(attempts):
            try:
                from pyvda import AppView  # type: ignore
                AppView(h).move(vd_obj)
            except Exception:
                pass
            _move_window_to_vd_com(h, vd_guid)
            if self._is_hwnd_on_vd(h, vd_guid):
                return True
            time.sleep(0.08)
        return self._is_hwnd_on_vd(h, vd_guid)

    def _keep_visible_on_desktop2_no_taskbar(self, hwnd: int, vd_guid: str = "") -> None:
        """Держит окно нормальным 1160x760 ТОЛЬКО после подтверждения, что оно на Столе #2 и скрыто от Стола #1."""
        if os.name != "nt" or not hwnd:
            return
        try:
            import ctypes.wintypes as wt

            u32 = ctypes.windll.user32
            h = int(hwnd)
            self._stop_window_flash(h)
            if vd_guid and not self._is_hwnd_on_vd(h, vd_guid):
                # НИКОГДА не показываем окно на Столе #1 — убираем за экран и переносим на Стол #2
                off_x, off_y = _get_virtual_screen_offscreen_xy()
                u32.SetWindowPos(h, 0, off_x, off_y, 1160, 760, 0x0014)
                try:
                    from pyvda import AppView, get_virtual_desktops  # type: ignore
                    for d in get_virtual_desktops():
                        if str(d.id).strip().lower() == vd_guid.strip().lower():
                            AppView(h).move(d)
                            break
                except Exception:
                    pass
                _move_window_to_vd_com(h, vd_guid)
                if not self._is_hwnd_on_vd(h, vd_guid):
                    return

            if u32.IsIconic(h):
                u32.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE
            rc = wt.RECT()
            if u32.GetWindowRect(h, ctypes.byref(rc)):
                if rc.left < -100 or (rc.right - rc.left) < 400:
                    # SWP_NOACTIVATE (0x0010) | SWP_NOZORDER (0x0004)
                    u32.SetWindowPos(h, 0, 80, 60, 1160, 760, 0x0014)
            self._stop_window_flash(h)
        except Exception:
            pass

    def _start_taskbar_guard(self, target_pid: int, vd_guid: str) -> None:
        self._guard_stop.clear()

        def _guard_loop() -> None:
            try:
                import comtypes  # type: ignore
                comtypes.CoInitialize()
            except Exception:
                pass
            started_at = time.monotonic()
            while True:
                wait_s = 0.45 if (time.monotonic() - started_at) < 12.0 else 1.8
                if self._guard_stop.wait(wait_s):
                    return
                proc = self._proc
                if proc is None or proc.poll() is not None:
                    return
                try:
                    hwnds = self._find_pid_top_windows(target_pid)
                    for h in hwnds:
                        self._keep_visible_on_desktop2_no_taskbar(h, vd_guid=vd_guid)
                except Exception:
                    pass

        threading.Thread(target=_guard_loop, name="SMM-TaskbarGuard", daemon=True).start()

    def _spawn_vd_guardian(self, target_guid: str) -> None:
        if os.name != "nt" or not target_guid:
            return
        try:
            py_exe = sys.executable
            pyw = Path(py_exe).with_name("pythonw.exe")
            runner = str(pyw) if pyw.is_file() else py_exe
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            self._guardian_proc = subprocess.Popen(
                [runner, "-c", _VD_GUARDIAN_SCRIPT, str(os.getpid()), target_guid],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=flags,
            )
            self._log("guardian_started", guardian_pid=self._guardian_proc.pid, vd_guid=target_guid)
        except Exception as exc:
            self._log("guardian_start_failed", level="WARNING", error=str(exc))

    def _find_pid_top_windows(self, target_pid: int) -> list[int]:
        import ctypes.wintypes as wt

        u32 = ctypes.windll.user32
        found: list[int] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_void_p)

        def cb(hwnd: int, _lp: int) -> bool:
            if not u32.IsWindowVisible(hwnd):
                return True
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) != target_pid:
                return True
            buf = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(hwnd, buf, 64)
            if buf.value in ("Chrome_WidgetWin_1", "MozillaWindowClass"):
                rc = wt.RECT()
                if u32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    if (rc.right - rc.left) >= 150 and (rc.bottom - rc.top) >= 100:
                        found.append(int(hwnd))
            return True

        u32.EnumWindows(enum_proc(cb), 0)
        return found

    def _prepare_profile_and_exts(self) -> list[Path]:
        self._kill_zombie_worker_if_any()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        _invalidate_worker_sw_cache_if_needed(self.base_dir, WORKER_EXT_VERSION)
        dl_dir = None
        if callable(self.downloads_dir_fn):
            try:
                raw_dl = str(self.downloads_dir_fn() or "").strip()
                if raw_dl:
                    dl_dir = Path(raw_dl)
            except Exception:
                pass
        configure_worker_preferences(self.profile_dir, downloads_dir=dl_dir, logger=self.logger)
        seed_worker_cookies_from_main(self.profile_dir, logger=self.logger)
        if not self.transfer_extensions:
            return []
        res = sync_worker_extensions_from_main(self.base_dir, logger=self.logger, only_download_managers=True)
        self.synced_ext_names = list(res.get("names") or [])
        self.has_gopeed_ext = bool(res.get("has_gopeed"))
        return list(res.get("dirs") or [])

    def _start_on_virtual_desktop(self, browser_exe: str, extra_exts: list[Path]) -> bool:
        try:
            try:
                import comtypes  # type: ignore
                comtypes.CoInitialize()
            except Exception:
                pass
            from pyvda import VirtualDesktop, get_virtual_desktops  # type: ignore
        except Exception as exc:
            self._log("pyvda_unavailable", level="WARNING", error=str(exc))
            return False

        # Шаг 1: создаём 2-й рабочий стол и проверяем, что он реально запущен, а пользователь остался на Столе #1
        try:
            orig_vd = VirtualDesktop.current()
            orig_guid = str(orig_vd.id).strip().lower()
            vd = VirtualDesktop.create()
            vd_guid = str(vd.id).strip()
            vd_num = int(vd.number)
            all_vds = [str(d.id).strip().lower() for d in get_virtual_desktops()]
            if vd_guid.lower() not in all_vds:
                self._log("virtual_desktop_verify_failed", level="WARNING", guid=vd_guid)
                return False
            try:
                if str(VirtualDesktop.current().id).strip().lower() != orig_guid:
                    orig_vd.go()
            except Exception:
                pass
            self._log("virtual_desktop_created", number=vd_num, guid=vd_guid)
        except Exception as exc:
            self._log("virtual_desktop_create_failed", level="WARNING", error=str(exc))
            return False

        u32 = ctypes.windll.user32
        prev_fg = int(u32.GetForegroundWindow() or 0)
        cmd = build_worker_browser_cmd(
            browser_exe,
            self.profile_dir,
            self.ext_dir,
            disable_gpu=False,
            extra_ext_dirs=extra_exts,
        )

        # Шаг 2: запускаем браузер строго за пределами всех экранов без фокуса
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 4  # SW_SHOWNOACTIVATE

        job = WinJobObject()
        try:
            proc = subprocess.Popen(cmd, startupinfo=si)
            job.assign_popen(proc)
            self._save_worker_pid(proc.pid)
        except Exception as exc:
            job.close()
            try:
                vd.remove(fallback=orig_vd)
            except Exception:
                pass
            self._log("worker_spawn_failed", level="ERROR", error=str(exc))
            return False

        # Шаг 3: переносим окно на Стол #2 и убеждаемся через IVirtualDesktopManager,
        # что на основном рабочем столе (#1) окно НЕ отображается
        moved_hwnd = 0
        deadline = time.monotonic() + 8.5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            hwnds = self._find_pid_top_windows(proc.pid)
            if hwnds:
                for h in hwnds:
                    try:
                        if self._move_hwnd_to_vd_verified(h, vd, vd_guid, attempts=16):
                            time.sleep(0.15)
                            if self._is_hwnd_on_vd(h, vd_guid):
                                u32.SetWindowPos(h, 0, 80, 60, 1160, 760, 0x0014)
                                u32.ShowWindow(h, 4)
                                self._stop_window_flash(h)
                                # Финальная проверка после позиционирования: окно не должно светиться на Столе #1
                                if self._is_hwnd_on_vd(h, vd_guid):
                                    moved_hwnd = h
                                else:
                                    off_x, off_y = _get_virtual_screen_offscreen_xy()
                                    u32.SetWindowPos(h, 0, off_x, off_y, 1160, 760, 0x0014)
                    except Exception as exc:
                        self._log("move_to_vd_retry", level="WARNING", hwnd=h, error=str(exc))
                if moved_hwnd:
                    break
            time.sleep(0.05)

        if prev_fg and u32.IsWindow(prev_fg) and u32.IsWindowVisible(prev_fg):
            try:
                if int(u32.GetForegroundWindow() or 0) != prev_fg:
                    u32.SetForegroundWindow(prev_fg)
            except Exception:
                pass

        if not moved_hwnd:
            self._log("virtual_desktop_move_failed_fallback", level="WARNING")
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            job.close()
            self._kill_zombie_worker_if_any()
            try:
                vd.remove(fallback=orig_vd)
            except Exception:
                pass
            return False

        self._proc = proc
        self._job = job
        self._mode = "virtual_desktop"
        self._vd_guid = vd_guid
        self._vd_number = vd_num
        self._spawn_vd_guardian(vd_guid)
        self._start_taskbar_guard(proc.pid, vd_guid)
        self._log(
            "worker_ready_on_vd",
            pid=proc.pid,
            hwnd=moved_hwnd,
            vd_number=vd_num,
            extra_exts=len(extra_exts),
            has_gopeed=self.has_gopeed_ext,
        )
        return True

    def _start_on_win32_hidden_desktop(self, browser_exe: str, extra_exts: list[Path]) -> bool:
        if os.name != "nt":
            return False
        import ctypes.wintypes as wt

        u32 = ctypes.windll.user32
        u32.CreateDesktopW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
        u32.CreateDesktopW.restype = wt.HANDLE
        u32.CloseDesktop.argtypes = [wt.HANDLE]
        u32.CloseDesktop.restype = wt.BOOL

        desk_name = f"SMM_Hidden_{os.getpid()}_{int(time.time())}"
        hdesk = u32.CreateDesktopW(desk_name, None, None, 0, 0x10000000, None)
        if not hdesk:
            self._log("win32_create_desktop_failed", level="ERROR")
            return False

        # Шаг 2: убеждаемся, что скрытый рабочий стол реально открывается на уровне ядра
        u32.OpenDesktopW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.BOOL, wt.DWORD]
        u32.OpenDesktopW.restype = wt.HANDLE
        hcheck = u32.OpenDesktopW(desk_name, 0, False, 0x0001)
        if not hcheck:
            u32.CloseDesktop(hdesk)
            self._log("win32_verify_desktop_failed", level="ERROR")
            return False
        u32.CloseDesktop(hcheck)
        self._log("win32_desktop_created_verified", desktop=desk_name)

        cmd = build_worker_browser_cmd(
            browser_exe,
            self.profile_dir,
            self.ext_dir,
            disable_gpu=True,
            extra_ext_dirs=extra_exts,
            window_pos=(80, 60),
        )

        # Шаг 3: запускаем Vivaldi напрямую на WinSta0\{desk_name} через kernel32.CreateProcessW!
        # (subprocess.Popen игнорирует si.lpDesktop в стандартном Python!)
        job = WinJobObject()
        try:
            proc = _Win32ProcessHandle(cmd, lp_desktop=f"WinSta0\\{desk_name}", cwd=str(self.base_dir))
            job.assign_popen(proc)  # type: ignore[arg-type]
            self._save_worker_pid(proc.pid)
        except Exception as exc:
            job.close()
            u32.CloseDesktop(hdesk)
            self._log("win32_worker_spawn_failed", level="ERROR", error=str(exc))
            return False

        # Шаг 4: ждём появления окна Vivaldi непосредственно на hdesk (и убеждаемся, что на Default его нет)
        enum_desk_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_void_p)
        u32.EnumDesktopWindows.argtypes = [wt.HANDLE, enum_desk_proc, ctypes.c_void_p]
        u32.EnumDesktopWindows.restype = wt.BOOL
        desk_hwnd = 0
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and proc.poll() is None:
            found_h: list[int] = []

            def _desk_cb(hwnd: int, _lp: int) -> bool:
                p = wt.DWORD(0)
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
                if int(p.value) == proc.pid:
                    buf = ctypes.create_unicode_buffer(64)
                    u32.GetClassNameW(hwnd, buf, 64)
                    if buf.value in ("Chrome_WidgetWin_1", "MozillaWindowClass"):
                        found_h.append(int(hwnd))
                return True

            try:
                u32.EnumDesktopWindows(hdesk, enum_desk_proc(_desk_cb), 0)
            except Exception:
                pass
            if found_h:
                desk_hwnd = found_h[0]
                try:
                    u32.SetWindowPos(desk_hwnd, 0, 80, 60, 1160, 760, 0x0014)
                except Exception:
                    pass
                break
            time.sleep(0.08)

        if not desk_hwnd or proc.poll() is not None:
            self._log("win32_worker_window_missing", level="ERROR", pid=proc.pid)
            try:
                proc.terminate()
                proc.close()
            except Exception:
                pass
            job.close()
            self._kill_zombie_worker_if_any()
            u32.CloseDesktop(hdesk)
            return False

        self._proc = proc  # type: ignore[assignment]
        self._job = job
        self._mode = "win32_desktop"
        self._win32_hdesk = int(hdesk)
        self._win32_name = desk_name
        self._log("worker_ready_on_win32_desktop", pid=proc.pid, hwnd=desk_hwnd, desktop=desk_name, extra_exts=len(extra_exts))
        return True

    def focus_worker_desktop(self) -> bool:
        """Переключает пользователя на Стол #2 (или разворачивает окно воркера)."""
        if os.name != "nt":
            return False
        if self._mode == "virtual_desktop" and self._vd_guid:
            try:
                import comtypes  # type: ignore
                comtypes.CoInitialize()
            except Exception:
                pass
            try:
                from pyvda import get_virtual_desktops  # type: ignore
                for d in get_virtual_desktops():
                    if str(d.id).strip().lower() == self._vd_guid.strip().lower():
                        d.go()
                        return True
            except Exception:
                pass
        if self._proc is not None and self._proc.poll() is None:
            hwnds = self._find_pid_top_windows(self._proc.pid)
            if not hwnds:
                hwnds = self._find_pid_any_windows(self._proc.pid)
            if hwnds:
                u32 = ctypes.windll.user32
                h = hwnds[0]
                u32.ShowWindow(h, 9)  # SW_RESTORE
                u32.SetWindowPos(h, 0, 80, 60, 1160, 760, 0x0004)
                u32.SetForegroundWindow(h)
                return True
        return False

    def _find_pid_any_windows(self, target_pid: int) -> list[int]:
        import ctypes.wintypes as wt
        u32 = ctypes.windll.user32
        found: list[int] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_void_p)
        def cb(hwnd: int, _lp: int) -> bool:
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == target_pid:
                buf = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(hwnd, buf, 64)
                if buf.value in ("Chrome_WidgetWin_1", "MozillaWindowClass"):
                    found.append(int(hwnd))
            return True
        u32.EnumWindows(enum_proc(cb), 0)
        return found

    def _start_minimized_manual_fallback(self, browser_exe: str, extra_exts: list[Path]) -> bool:
        """Запускает свёрнутое окно воркера (SW_SHOWMINNOACTIVE) без изоляции рабочего стола."""
        if os.name != "nt":
            return False
        cmd = build_worker_browser_cmd(
            browser_exe,
            self.profile_dir,
            self.ext_dir,
            disable_gpu=False,
            extra_ext_dirs=extra_exts,
            window_pos=(80, 60),
        )
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
        job = WinJobObject()
        try:
            proc = subprocess.Popen(cmd, startupinfo=si)
            job.assign_popen(proc)
            self._save_worker_pid(proc.pid)
        except Exception as exc:
            job.close()
            self._log("minimized_worker_spawn_failed", level="ERROR", error=str(exc))
            return False
        self._proc = proc
        self._job = job
        self._mode = "minimized_manual"
        self._log("worker_ready_minimized_manual", pid=proc.pid, extra_exts=len(extra_exts))
        return True

    def ensure_started(self) -> bool:
        with self._lock:
            if self.is_running:
                return True
            self._install_exit_hooks()
            if os.name != "nt":
                self._log("non_windows_skip", level="WARNING")
                return False

            browser_exe = self._resolve_browser_exe()
            if not browser_exe:
                self._log("browser_exe_not_found", level="ERROR")
                return False

            extra_exts = self._prepare_profile_and_exts()
            if not self.allow_isolation:
                return self._start_minimized_manual_fallback(browser_exe, extra_exts)
            if self.prefer_virtual_desktop:
                if self._start_on_virtual_desktop(browser_exe, extra_exts):
                    return True
            return self._start_minimized_manual_fallback(browser_exe, extra_exts)

    def stop(self) -> None:
        self._guard_stop.set()
        with self._lock:
            proc = self._proc
            job = self._job
            mode = self._mode
            vd_guid = self._vd_guid
            hdesk = self._win32_hdesk
            gproc = self._guardian_proc

            self._proc = None
            self._job = None
            self._mode = ""
            self._vd_guid = ""
            self._vd_number = 0
            self._win32_hdesk = 0
            self._win32_name = ""
            self._guardian_proc = None

        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception:
                pass
            close_fn = getattr(proc, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

        if job is not None:
            job.close()

        self._kill_zombie_worker_if_any()

        if mode == "virtual_desktop" and vd_guid and os.name == "nt":
            try:
                try:
                    import comtypes  # type: ignore
                    comtypes.CoInitialize()
                except Exception:
                    pass
                from pyvda import get_virtual_desktops  # type: ignore

                desktops = get_virtual_desktops()
                if len(desktops) > 1:
                    fb = desktops[0]
                    for d in desktops:
                        if str(d.id).strip().lower() == vd_guid.lower():
                            if str(fb.id).strip().lower() == vd_guid.lower():
                                fb = desktops[1]
                            d.remove(fallback=fb)
                            self._log("virtual_desktop_removed", guid=vd_guid)
                            break
            except Exception as exc:
                self._log("virtual_desktop_remove_warn", level="WARNING", error=str(exc))

        if mode == "win32_desktop" and hdesk and os.name == "nt":
            try:
                ctypes.windll.user32.CloseDesktop(hdesk)
                self._log("win32_desktop_closed")
            except Exception:
                pass

        if gproc is not None:
            try:
                if gproc.poll() is None:
                    gproc.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    args = sys.argv[1:]
    if "--seed-cookies" in args:
        res = seed_worker_cookies_from_main(base / "_smm_worker_profile", force=True)
        if res.get("ok"):
            print(f"[OK] Куки основного Vivaldi скопированы ({res.get('bytes', 0)} Б, профиль {res.get('src_profile')}).")
        else:
            reason = res.get("reason", "unknown")
            if reason == "locked_by_running_browser":
                print("[INFO] Cookies заблокированы открытым Vivaldi. Закрой Vivaldi на 5 сек и повтори.")
            else:
                print(f"[WARN] Не удалось скопировать куки: {reason}")
    if "--sync-exts" in args:
        eres = sync_worker_extensions_from_main(base, only_download_managers=True)
        print(f"[OK] Перенесены загрузчики: {eres['names']} (Gopeed={eres['has_gopeed']}); пропущены VPN/прочие: {eres['skipped']}")
