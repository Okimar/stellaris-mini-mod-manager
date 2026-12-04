#!/usr/bin/env python3
r"""Stellaris Mini Mod Manager — Hybrid Bridge v2 + Zero-Lag UI (smm_hybrid_v2.py).

Архитектура без Win32-окон, без мигания экрана и без всплывающего Gopeed:
1. Локальный HTTP-мост (127.0.0.1:17845) с long-polling (/api/wait_job) для мгновенного
   отклика расширения Vivaldi v3.0.
2. Vivaldi открывает обычные фоновые вкладки (active: false) в твоём основном браузере
   с твоими куками Cloudflare, тихо кликает Turnstile через chrome.debugger +
   Emulation.setFocusEmulationEnabled, забирает прямую S3-ссылку и закрывает вкладку.
3. Python (smm_core_v2.RangeDownloader) качает архив в 8 потоков с точным прогрессом и
   устанавливает через безопасный CJK/GBK-распаковщик.
4. Все события Python + Vivaldi пишутся в единый лог logs/smm_debug.log и logs/smm_events.jsonl.

Установка в 1 команду (обновит vivaldi_helper + подключит к менеджеру + сделает бэкапы):
    py -3 smm_hybrid_v2.py --setup

Отключить обратно:
    py -3 smm_hybrid_v2.py --unhook
"""

from __future__ import annotations

import base64
import ctypes
import datetime
import json
import os
import re
import secrets
import shutil
import struct
import sys
import threading
import time
import tkinter as tk
import types
import urllib.parse
import webbrowser
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import ttk
from typing import Any, Callable

# Импортируем проверенное ядро smm_core_v2
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import smm_core_v2 as core  # noqa: E402

DEFAULT_BRIDGE_PORT = 17845
HOOK_MARKER = "# [SMM-THEME-HOOK]"

MANIFEST_V3_JSON = '{\n  "manifest_version": 3,\n  "name": "Stellaris Mod Helper (Hybrid Bridge v3)",\n  "version": "3.1",\n  "description": "Фоновые вкладки + ручное подтверждение капчи + прямая передача S3-ссылок в Stellaris Mini Mod Manager.",\n  "permissions": [\n    "tabs",\n    "alarms",\n    "downloads",\n    "cookies"\n  ],\n  "host_permissions": [\n    "http://127.0.0.1:17845/*",\n    "*://*.smods.ru/*",\n    "*://*.skymods.io/*",\n    "*://*.modsbase.com/*",\n    "*://*.sharemods.com/*",\n    "*://*.modsfile.com/*"\n  ],\n  "background": {\n    "service_worker": "background.js"\n  },\n  "content_scripts": [\n    {\n      "matches": [\n        "*://*.smods.ru/*",\n        "*://*.skymods.io/*",\n        "*://*.modsbase.com/*",\n        "*://*.sharemods.com/*",\n        "*://*.modsfile.com/*"\n      ],\n      "js": [\n        "content.js"\n      ],\n      "run_at": "document_end"\n    }\n  ]\n}\n'
BACKGROUND_JS_V3 = '// Stellaris Mod Helper — Hybrid Bridge v3.1 (Manual CAPTCHA + Direct URL Capture)\nconst sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));\n\nlet cfg = { port: 17845, token: "" };\nlet cfgLoaded = false;\nlet pollLoopRunning = false;\n\nconst managedTabs = new Map();\nconst modToTab = new Map();\n\nasync function loadConfig() {\n  if (cfgLoaded && cfg.token) return cfg;\n  try {\n    const resp = await fetch(chrome.runtime.getURL("bridge_config.json"));\n    const data = await resp.json();\n    if (data && data.port) cfg.port = Number(data.port) || 17845;\n    if (data && data.token) cfg.token = String(data.token);\n    cfgLoaded = true;\n  } catch {}\n  return cfg;\n}\n\nfunction apiUrl(path) {\n  return `http://127.0.0.1:${cfg.port}${path}`;\n}\n\nasync function apiPost(path, body) {\n  await loadConfig();\n  if (!cfg.token) return null;\n  try {\n    const resp = await fetch(apiUrl(path), {\n      method: "POST",\n      headers: {\n        "Content-Type": "application/json",\n        "X-SMM-Token": cfg.token,\n      },\n      body: JSON.stringify(body || {}),\n    });\n    return await resp.json().catch(() => null);\n  } catch {\n    return null;\n  }\n}\n\nasync function sendDebugLog(action, modId = "", extra = {}) {\n  await apiPost("/api/debug_log", {\n    action,\n    mod_id: String(modId || ""),\n    extra,\n  });\n}\n\nasync function closeManagedTab(tabId) {\n  const info = managedTabs.get(tabId);\n  if (info) {\n    info.done = true;\n    managedTabs.delete(tabId);\n    if (modToTab.get(info.modId) === tabId) {\n      modToTab.delete(info.modId);\n    }\n  }\n  try {\n    await chrome.tabs.remove(tabId);\n  } catch {}\n}\n\nasync function handoffDownloadUrl(tabId, modId, url, referer = "", userAgent = "") {\n  const info = managedTabs.get(tabId);\n  if (info && info.done) return { ok: true, dup: true };\n  if (info) info.done = true;\n\n  const headers = {};\n  if (referer) headers["Referer"] = referer;\n  if (userAgent) headers["User-Agent"] = userAgent;\n  const cMap = new Map();\n  for (const u of [referer, url]) {\n    if (!u || !chrome.cookies) continue;\n    try {\n      const list = await chrome.cookies.getAll({ url: u });\n      for (const c of (list || [])) cMap.set(c.name, c.value);\n    } catch {}\n  }\n  if (cMap.size > 0) {\n    headers["Cookie"] = Array.from(cMap.entries()).map(([k, v]) => `${k}=${v}`).join("; ");\n  }\n\n  await sendDebugLog("handoff_download_url", modId, { url: String(url).slice(0, 140) });\n  const res = await apiPost("/api/download_url", {\n    mod_id: String(modId),\n    url: String(url),\n    headers,\n  });\n  await closeManagedTab(tabId);\n  return res || { ok: false };\n}\n\nasync function openJobInBackgroundTab(job) {\n  const modId = String(job.mod_id || "");\n  const startUrl = String(job.start_url || "");\n  if (!modId || !startUrl) return;\n\n  if (modToTab.has(modId)) {\n    const oldId = modToTab.get(modId);\n    if (managedTabs.has(oldId)) {\n      await sendDebugLog("closing_stale_reclaimed_tab", modId, { tabId: oldId });\n      await closeManagedTab(oldId);\n    } else {\n      modToTab.delete(modId);\n    }\n  }\n\n  try {\n    const tab = await chrome.tabs.create({\n      url: startUrl,\n      active: false,\n    });\n    if (tab && tab.id) {\n      managedTabs.set(tab.id, {\n        modId,\n        startedAt: Date.now(),\n        done: false,\n        url: startUrl,\n      });\n      modToTab.set(modId, tab.id);\n      await sendDebugLog("bg_tab_opened", modId, { tabId: tab.id, url: startUrl.slice(0, 140) });\n    }\n  } catch (err) {\n    await apiPost("/api/error", {\n      mod_id: modId,\n      error: "tab_create_failed: " + String(err),\n      not_found: false,\n    });\n  }\n}\n\nasync function cleanupCancelledTabs(cancelledIds) {\n  if (!Array.isArray(cancelledIds) || !cancelledIds.length) return;\n  const cancelSet = new Set(cancelledIds.map(String));\n  for (const [tabId, info] of Array.from(managedTabs.entries())) {\n    if (cancelSet.has(info.modId)) {\n      await sendDebugLog("closing_cancelled_tab", info.modId, { tabId });\n      await closeManagedTab(tabId);\n    }\n  }\n}\n\nasync function pruneDeadManagedTabs() {\n  for (const [tabId, info] of Array.from(managedTabs.entries())) {\n    try {\n      await chrome.tabs.get(tabId);\n    } catch {\n      managedTabs.delete(tabId);\n      if (modToTab.get(info.modId) === tabId) modToTab.delete(info.modId);\n    }\n  }\n}\n\nasync function runBridgePollLoop() {\n  if (pollLoopRunning) return;\n  pollLoopRunning = true;\n  try {\n    await loadConfig();\n    while (true) {\n      if (!cfg.token) {\n        await sleep(3000);\n        await loadConfig();\n        continue;\n      }\n      await pruneDeadManagedTabs();\n      const activeCount = managedTabs.size;\n      try {\n        const resp = await fetch(\n          apiUrl(`/api/wait_job?worker=vivaldi_v3&active_tabs=${activeCount}&timeout=18`),\n          {\n            method: "GET",\n            headers: { "X-SMM-Token": cfg.token },\n          }\n        );\n        if (resp.ok) {\n          const data = await resp.json().catch(() => null);\n          if (data) {\n            if (data.cancelled_ids) {\n              await cleanupCancelledTabs(data.cancelled_ids);\n            }\n            if (data.reclaimed_ids) {\n              await cleanupCancelledTabs(data.reclaimed_ids);\n            }\n            if (data.job) {\n              await openJobInBackgroundTab(data.job);\n              await sleep(450);\n              continue;\n            }\n          }\n          await sleep(150);\n        } else {\n          await sleep(2500);\n        }\n      } catch {\n        await sleep(3500);\n      }\n    }\n  } finally {\n    pollLoopRunning = false;\n  }\n}\n\nfunction ensureAlarmAndLoop() {\n  if (chrome.alarms) {\n    chrome.alarms.create("smm_bridge_keepalive", { periodInMinutes: 0.5 });\n  }\n  runBridgePollLoop();\n}\n\nchrome.runtime.onInstalled.addListener(() => ensureAlarmAndLoop());\nchrome.runtime.onStartup.addListener(() => ensureAlarmAndLoop());\nif (chrome.alarms) {\n  chrome.alarms.onAlarm.addListener((alarm) => {\n    if (alarm && alarm.name === "smm_bridge_keepalive") {\n      runBridgePollLoop();\n    }\n  });\n}\n\nchrome.tabs.onRemoved.addListener((tabId) => {\n  const info = managedTabs.get(tabId);\n  if (!info) return;\n  managedTabs.delete(tabId);\n  if (modToTab.get(info.modId) === tabId) modToTab.delete(info.modId);\n  if (!info.done) {\n    apiPost("/api/tab_closed", { mod_id: info.modId });\n  }\n});\n\nif (chrome.downloads && chrome.downloads.onCreated) {\n  chrome.downloads.onCreated.addListener(async (dl) => {\n    if (!dl || managedTabs.size === 0) return;\n    const dlUrl = String(dl.finalUrl || dl.url || "");\n    const ref = String(dl.referrer || "");\n    const lowUrl = dlUrl.toLowerCase();\n    const lowRef = ref.toLowerCase();\n\n    let matchedTabId = null;\n    let matchedModId = "";\n\n    for (const [tid, info] of managedTabs.entries()) {\n      if (info.done) continue;\n      if (info.modId && (dlUrl.includes(info.modId) || ref.includes(info.modId))) {\n        matchedTabId = tid;\n        matchedModId = info.modId;\n        break;\n      }\n    }\n\n    if (!matchedTabId && (lowRef.includes("modsbase.com") || lowRef.includes("sharemods.com") || lowUrl.includes("obstorage.com") || lowUrl.includes("mbuploads"))) {\n      for (const [tid, info] of managedTabs.entries()) {\n        if (!info.done) {\n          matchedTabId = tid;\n          matchedModId = info.modId;\n          break;\n        }\n      }\n    }\n\n    if (!matchedTabId || !matchedModId) return;\n    try { await chrome.downloads.cancel(dl.id); } catch {}\n    try { await chrome.downloads.erase({ id: dl.id }); } catch {}\n\n    await handoffDownloadUrl(matchedTabId, matchedModId, dlUrl, ref);\n  });\n}\n\nchrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {\n  if (!msg || !sender || !sender.tab || !sender.tab.id) return;\n  const tabId = sender.tab.id;\n\n  if (msg.type === "smm_who_am_i") {\n    const info = managedTabs.get(tabId);\n    if (info && !info.done) {\n      sendResponse({ managed: true, modId: info.modId });\n    } else {\n      sendResponse({ managed: false, modId: "" });\n    }\n    return;\n  }\n\n  if (msg.type === "close_me") {\n    closeManagedTab(tabId);\n    return;\n  }\n\n  if (msg.type === "smm_heartbeat") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId) {\n      apiPost("/api/heartbeat", { mod_id: String(modId) });\n    }\n    return;\n  }\n\n  if (msg.type === "smm_status") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId) {\n      apiPost("/api/status", {\n        mod_id: String(modId),\n        state: String(msg.state || ""),\n        status_text: String(msg.status_text || ""),\n      });\n    }\n    return;\n  }\n\n  if (msg.type === "smm_not_found") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId) {\n      apiPost("/api/error", {\n        mod_id: String(modId),\n        error: "Не найден на Skymods",\n        not_found: true,\n      }).finally(() => closeManagedTab(tabId));\n    } else {\n      closeManagedTab(tabId);\n    }\n    return;\n  }\n\n  if (msg.type === "smm_error") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId) {\n      apiPost("/api/error", {\n        mod_id: String(modId),\n        error: String(msg.error || "Ошибка страницы"),\n        not_found: false,\n      });\n    }\n    return;\n  }\n\n  if (msg.type === "smm_log") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    sendDebugLog(String(msg.action || "content_log"), modId, msg.extra || {});\n    return;\n  }\n\n  if (msg.type === "smm_found_download_url") {\n    const info = managedTabs.get(tabId);\n    const modId = msg.modId || (info ? info.modId : "");\n    if (modId && msg.url) {\n      handoffDownloadUrl(tabId, modId, msg.url, msg.referer || "", msg.userAgent || "").then((res) => {\n        try { sendResponse(res); } catch {}\n      });\n      return true;\n    }\n    return;\n  }\n});\n\nensureAlarmAndLoop();\n'
CONTENT_JS_V33 = '(() => {\n  if (window.__smmHelperV38) return;\n  window.__smmHelperV38 = true;\n\n  const host = (location.hostname || "").toLowerCase();\n  const isSmods = host.endsWith("smods.ru");\n  const isSkymods = host.endsWith("skymods.io");\n  const isModsbase =\n    host.endsWith("modsbase.com") ||\n    host.endsWith("sharemods.com") ||\n    host.endsWith("modsfile.com");\n\n  if (!isSmods && !isSkymods && !isModsbase) return;\n\n  chrome.runtime.sendMessage({ type: "smm_who_am_i" }, (who) => {\n    if (chrome.runtime.lastError || !who || !who.managed || !who.modId) {\n      return;\n    }\n    runManagedHelper(String(who.modId), String(who.downloadMode || "gopeed"));\n  });\n\n  function runManagedHelper(modId, downloadMode = "python") {\n    const pageLoadedAt = Date.now();\n    let lastSentStatus = "";\n    let lastHeartbeatAt = 0;\n    let formSubmitted = false;\n    let formSubmittedAt = 0;\n    let handoffSent = false;\n    let manualNoticeSent = false;\n\n    function sendStatus(state, statusText) {\n      const key = `${state}|${statusText}`;\n      if (lastSentStatus === key) return;\n      lastSentStatus = key;\n      try {\n        chrome.runtime.sendMessage({\n          type: "smm_status",\n          modId,\n          state,\n          status_text: statusText,\n        });\n      } catch {}\n    }\n\n    function sendHeartbeatIfDue() {\n      const now = Date.now();\n      if (now - lastHeartbeatAt >= 8000) {\n        lastHeartbeatAt = now;\n        try {\n          chrome.runtime.sendMessage({ type: "smm_heartbeat", modId });\n        } catch {}\n      }\n    }\n\n    function sendLog(action, extra = {}) {\n      try {\n        chrome.runtime.sendMessage({ type: "smm_log", modId, action, extra });\n      } catch {}\n    }\n\n    function showBanner(text, bg = "#1d4ed8") {\n      const mount = () => {\n        if (!document.body) return;\n        let el = document.getElementById("smm-helper-banner");\n        if (!el) {\n          el = document.createElement("div");\n          el.id = "smm-helper-banner";\n          Object.assign(el.style, {\n            position: "fixed", top: "0", left: "0", right: "0", zIndex: "2147483647",\n            padding: "6px 10px", fontFamily: "Segoe UI, Arial, sans-serif",\n            fontSize: "12px", fontWeight: "600", color: "#ffffff", textAlign: "center",\n            boxShadow: "0 2px 6px rgba(0,0,0,0.25)", pointerEvents: "none"\n          });\n          document.body.appendChild(el);\n        }\n        el.style.background = bg;\n        el.textContent = text;\n      };\n      if (document.body) mount();\n      else document.addEventListener("DOMContentLoaded", mount, { once: true });\n    }\n\n    function clickOrGo(el) {\n      if (!el) return false;\n      if (el.tagName === "A") {\n        el.removeAttribute("target");\n      }\n      el.click();\n      return true;\n    }\n\n    function isChallengePage() {\n      const t = (document.title || "").toLowerCase();\n      if (/just\\s+a\\s+moment|один\\s+момент|attention\\s+required/i.test(t)) return true;\n      if (\n        document.querySelector(\n          "#challenge-running, #challenge-stage, #challenge-form, #turnstile-wrapper, .cf-browser-verification, iframe[src*=\'challenges.cloudflare.com\']"\n        )\n      ) {\n        return true;\n      }\n      const txt = document.body ? document.body.innerText : "";\n      return /подтвердите,\\s*что\\s*вы\\s*человек|проверка\\s+безопасности\\s+подключения|checking\\s+if\\s+the\\s+site\\s+connection\\s+is\\s+secure|verify\\s+you\\s+are\\s+human/i.test(txt);\n    }\n\n    function waitManualChallenge(siteLabel) {\n      if (!manualNoticeSent) {\n        manualNoticeSent = true;\n        try { chrome.runtime.sendMessage({ type: "smm_need_visible", site: siteLabel }); } catch {}\n      }\n      sendStatus("captcha", `👆 Пройди капчу вручную (${siteLabel})`);\n      showBanner(`👆 Пройди проверку ${siteLabel} вручную — после прохождения загрузка продолжится сама`, "#b45309");\n      sendHeartbeatIfDue();\n    }\n\n    // --- 1. Smods.ru ---\n    if (isSmods) {\n      let acted = false;\n      sendStatus("resolving", "🔎 Поиск на smods.ru...");\n      sendLog("visit_smods", { url: location.href });\n\n      const timer = setInterval(() => {\n        if (acted) return;\n        if (isChallengePage()) {\n          waitManualChallenge("smods.ru");\n          return;\n        }\n        if (manualNoticeSent) {\n          manualNoticeSent = false;\n          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "smods.ru" }); } catch {}\n        }\n\n        const links = Array.from(document.querySelectorAll("a[href]")).filter(\n          (a) => !a.closest("header, nav")\n        );\n        const dlBtn =\n          links.find((a) =>\n            a.href.toLowerCase().includes("modsbase.com/") ||\n            a.href.toLowerCase().includes("sharemods.com/")\n          ) ||\n          links.find((a) => (a.textContent || "").trim().toLowerCase().includes("download"));\n\n        if (dlBtn) {\n          acted = true;\n          clearInterval(timer);\n          sendStatus("resolving", "➡ Переход на ModsBase...");\n          showBanner("➡ Переход на ModsBase...", "#0f766e");\n          clickOrGo(dlBtn);\n          return;\n        }\n\n        if (location.search.includes("s=")) {\n          const postLink = links.find((a) => /\\/archives\\/\\d+/i.test(a.href));\n          if (postLink) {\n            acted = true;\n            clearInterval(timer);\n            sendStatus("resolving", "➡ Открываю страницу мода...");\n            clickOrGo(postLink);\n            return;\n          }\n        }\n\n        const txt = document.body ? document.body.innerText : "";\n        if (/0\\s+search\\s+results|nothing\\s+found/i.test(txt)) {\n          acted = true;\n          clearInterval(timer);\n          sendStatus("resolving", "🔎 Поиск на beta.skymods.io...");\n          location.href = `https://beta.skymods.io/stellaris?q=${encodeURIComponent(modId)}`;\n        }\n      }, 400);\n      return;\n    }\n\n    // --- 2. Skymods.io / beta.skymods.io ---\n    if (isSkymods) {\n      let acted = false;\n      sendStatus("resolving", "🔎 Поиск на beta.skymods.io...");\n      sendLog("visit_skymods", { url: location.href });\n\n      const timer = setInterval(() => {\n        if (acted) return;\n        if (isChallengePage()) {\n          waitManualChallenge("beta.skymods.io");\n          return;\n        }\n        if (manualNoticeSent) {\n          manualNoticeSent = false;\n          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "skymods.io" }); } catch {}\n        }\n\n        const links = Array.from(document.querySelectorAll("a[href]")).filter(\n          (a) => !a.closest("header, nav")\n        );\n        const hostLink = links.find((a) => {\n          const h = (a.href || "").toLowerCase();\n          return (\n            h.includes("modsbase.com/") ||\n            h.includes("sharemods.com/") ||\n            h.includes("modsfile.com/") ||\n            h.includes("/download")\n          );\n        });\n        if (hostLink) {\n          acted = true;\n          clearInterval(timer);\n          sendStatus("resolving", "➡ Переход на ModsBase...");\n          showBanner("➡ Переход на ModsBase...", "#0f766e");\n          clickOrGo(hostLink);\n          return;\n        }\n\n        const txt = document.body ? document.body.innerText : "";\n        if (/nothing\\s+found|0\\s+found\\s+for/i.test(txt)) {\n          acted = true;\n          clearInterval(timer);\n          chrome.runtime.sendMessage({ type: "smm_not_found", modId });\n          return;\n        }\n\n        const p = (location.pathname || "").toLowerCase();\n        if (p.startsWith("/search") || p === "/stellaris" || p === "/") {\n          const allHrefs = Array.from(document.querySelectorAll("a[href]"))\n            .filter((a) => !a.closest("header, nav"))\n            .map((a) => (a.getAttribute("href") || "").split("#")[0])\n            .filter(Boolean);\n          const cleanMod =\n            allHrefs.find((h) => /^\\/stellaris\\/\\d+$/i.test(h)) ||\n            allHrefs.find((h) => {\n              const low = h.toLowerCase();\n              return (low.includes("/mod/") || low.includes("/game/")) && !low.includes("/search");\n            });\n          if (cleanMod) {\n            acted = true;\n            clearInterval(timer);\n            sendStatus("resolving", "➡ Открываю страницу мода...");\n            location.href = cleanMod.startsWith("http") ? cleanMod : (location.origin + cleanMod);\n          }\n        }\n      }, 400);\n      return;\n    }\n\n    // --- 3. ModsBase / ShareMods ---\n    const CAPTCHA_CONTAINER_SELECTOR =\n      ".cf-turnstile, .g-recaptcha, .h-captcha, [data-sitekey], [id*=\'turnstile\'], [class*=\'turnstile\'], [id*=\'captcha\'], [class*=\'captcha\']";\n\n    sendLog("visit_modsbase", { url: location.href });\n\n    function findDirectFileAnchor() {\n      const links = Array.from(document.querySelectorAll("a[href]"));\n      return (\n        links.find((a) => {\n          const h = (a.href || "").toLowerCase();\n          if (!h.startsWith("http")) return false;\n          return (\n            h.includes("obstorage.com/") ||\n            h.includes("mbuploads") ||\n            h.includes(".s3.") ||\n            h.includes("/cgi-bin/dl.cgi/") ||\n            /\\/d\\/[a-z0-9]{10,}/i.test(h) ||\n            /\\.(zip|rar|7z)(\\?|$)/i.test(h)\n          );\n        }) || null\n      );\n    }\n\n    function findStep2Button() {\n      return (\n        Array.from(document.querySelectorAll("a, button")).find((el) =>\n          /^download\\s+file\\b/i.test((el.textContent || "").trim())\n        ) || null\n      );\n    }\n\n    function hasCaptchaOnPage() {\n      if (document.querySelector(CAPTCHA_CONTAINER_SELECTOR)) return true;\n      return !!document.querySelector(\n        "input[name=\'cf-turnstile-response\'], textarea[name=\'g-recaptcha-response\'], textarea[name=\'h-captcha-response\'], script[src*=\'turnstile\'], script[src*=\'recaptcha\'], script[src*=\'hcaptcha\']"\n      );\n    }\n\n    function getCaptchaToken() {\n      let token = "";\n      document\n        .querySelectorAll("input[name*=\'response\'], textarea[name*=\'response\'], input[name=\'cf-turnstile-response\']")\n        .forEach((f) => {\n          if ((f.value || "").trim().length > 20) token = f.value.trim();\n        });\n      return token;\n    }\n\n    const loop = setInterval(() => {\n      if (handoffSent) return;\n      const bodyText = document.body ? document.body.innerText : "";\n\n      const directA = findDirectFileAnchor();\n      if (directA && directA.href) {\n        handoffSent = true;\n        clearInterval(loop);\n        if (downloadMode === "gopeed") {\n          sendStatus("downloading", "⏳ Передаю в Gopeed...");\n          showBanner("⏳ Передаю в Gopeed...", "#15803d");\n          chrome.runtime.sendMessage({\n            type: "smm_gopeed_triggered",\n            modId,\n            url: directA.href,\n            useApiDownload: true,\n          });\n        } else {\n          sendStatus("resolving", "✅ Ссылка получена → Python...");\n          showBanner("✅ Ссылка передана в Stellaris Mod Manager!", "#15803d");\n          chrome.runtime.sendMessage({\n            type: "smm_found_download_url",\n            modId,\n            url: directA.href,\n            referer: location.href,\n            userAgent: navigator.userAgent || "",\n          });\n        }\n        return;\n      }\n\n      const step2Btn = findStep2Button();\n      if (step2Btn) {\n        handoffSent = true;\n        clearInterval(loop);\n        if (downloadMode === "gopeed") {\n          const isDirectHref = step2Btn.tagName === "A" && step2Btn.href && step2Btn.href.startsWith("http");\n          sendStatus("downloading", "⏳ Передаю в Gopeed...");\n          showBanner("⏳ Передаю в Gopeed...", "#15803d");\n          chrome.runtime.sendMessage({\n            type: "smm_gopeed_triggered",\n            modId,\n            url: isDirectHref ? step2Btn.href : location.href,\n            useApiDownload: isDirectHref,\n          });\n          if (!isDirectHref) {\n            setTimeout(() => clickOrGo(step2Btn), 120);\n          }\n        } else if (step2Btn.tagName === "A" && step2Btn.href && step2Btn.href.startsWith("http")) {\n          sendStatus("resolving", "✅ Ссылка получена → Python...");\n          chrome.runtime.sendMessage({\n            type: "smm_found_download_url",\n            modId,\n            url: step2Btn.href,\n            referer: location.href,\n            userAgent: navigator.userAgent || "",\n          });\n        } else {\n          sendStatus("resolving", "➡ Получаем ссылку файла...");\n          clickOrGo(step2Btn);\n        }\n        return;\n      }\n\n      if (/file\\s+not\\s+found|no\\s+such\\s+file|was\\s+deleted/i.test(bodyText)) {\n        clearInterval(loop);\n        chrome.runtime.sendMessage({ type: "smm_not_found", modId });\n        return;\n      }\n\n      if (/wrong\\s+captcha|link\\s+expired/i.test(bodyText)) {\n        sendStatus("captcha", "👆 Пройди капчу ещё раз вручную");\n        showBanner("👆 Ошибка капчи — пройди заново вручную", "#b45309");\n        sendHeartbeatIfDue();\n        return;\n      }\n\n      if (formSubmitted && Date.now() - formSubmittedAt > 10000) {\n        formSubmitted = false;\n      }\n\n      const createBtn =\n        document.getElementById("downloadbtn") ||\n        Array.from(document.querySelectorAll("button, input[type=\'submit\']")).find((el) =>\n          (el.textContent || el.value || "").toLowerCase().includes("create download")\n        );\n      const isBtnReady =\n        createBtn &&\n        createBtn.offsetWidth > 0 &&\n        !createBtn.disabled &&\n        !createBtn.classList.contains("disabled");\n\n      const captchaPresent = hasCaptchaOnPage();\n      const token = getCaptchaToken();\n\n      if (token && isBtnReady) {\n        if (!formSubmitted) {\n          formSubmitted = true;\n          formSubmittedAt = Date.now();\n          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "modsbase" }); } catch {}\n          sendStatus("resolving", "✅ Капча пройдена, создаю ссылку...");\n          showBanner("✅ Капча пройдена! Создаю ссылку...", "#15803d");\n          setTimeout(() => createBtn.click(), 200);\n        }\n        return;\n      }\n\n      if (captchaPresent && !token) {\n        if (!manualNoticeSent) {\n          manualNoticeSent = true;\n          try { chrome.runtime.sendMessage({ type: "smm_need_visible", site: "modsbase" }); } catch {}\n          const el = document.querySelector(CAPTCHA_CONTAINER_SELECTOR);\n          if (el) {\n            try { el.scrollIntoView({ block: "center", behavior: "instant" }); } catch {}\n          }\n        }\n        sendStatus("captcha", "👆 Пройди капчу вручную (Стол #2 / Vivaldi)");\n        showBanner("👆 Пройди капчу вручную — кнопка скачивания нажмётся автоматически", "#b45309");\n        sendHeartbeatIfDue();\n        return;\n      }\n\n      if (!captchaPresent && isBtnReady && Date.now() - pageLoadedAt > 2000) {\n        if (!formSubmitted) {\n          formSubmitted = true;\n          formSubmittedAt = Date.now();\n          sendStatus("resolving", "▶ Создаю ссылку...");\n          setTimeout(() => createBtn.click(), 180);\n        }\n        return;\n      }\n\n      sendStatus("resolving", "⏳ Загрузка ModsBase...");\n    }, 350);\n  }\n})();\n'

THEMES: dict[str, dict[str, str]] = {
    "everforest": {
        "title": "Лесной",
        "bg_root": "#232A2E",
        "bg_header": "#1E2326",
        "bg_panel": "#2D353B",
        "bg_elevated": "#374145",
        "bg_hover": "#414B50",
        "bg_pressed": "#2E363B",
        "bg_input": "#1E2326",
        "bg_select": "#3D5248",
        "border": "#3A454A",
        "border_light": "#4F585E",
        "accent": "#6E9E7A",
        "accent_hover": "#83B58F",
        "accent_press": "#588263",
        "accent_bright": "#7FBBB3",
        "accent_soft": "#A7C080",
        "accent_sec": "#4E6E78",
        "accent_sec_hover": "#5E848F",
        "accent_sec_press": "#3E5961",
        "danger": "#96494D",
        "danger_hover": "#B35A5F",
        "danger_press": "#78393D",
        "fg_main": "#D3C6AA",
        "fg_muted": "#859289",
        "fg_disabled": "#606B65",
        "tag_done": "#A7C080",
        "tag_wait": "#7FBBB3",
        "tag_warn": "#DBBC7F",
        "tag_skip": "#7A8478",
        "tag_err": "#E67E80",
    },
    "slate": {
        "title": "Сланец",
        "bg_root": "#1C2128",
        "bg_header": "#161B22",
        "bg_panel": "#22272E",
        "bg_elevated": "#2D333B",
        "bg_hover": "#373E47",
        "bg_pressed": "#262C34",
        "bg_input": "#161B22",
        "bg_select": "#26466D",
        "border": "#30363D",
        "border_light": "#444C56",
        "accent": "#2EA043",
        "accent_hover": "#3FB950",
        "accent_press": "#238636",
        "accent_bright": "#539BF5",
        "accent_soft": "#79C0FF",
        "accent_sec": "#316DCA",
        "accent_sec_hover": "#4184E4",
        "accent_sec_press": "#255AB2",
        "danger": "#8E2F34",
        "danger_hover": "#B53D43",
        "danger_press": "#6E2327",
        "fg_main": "#CDD9E5",
        "fg_muted": "#768390",
        "fg_disabled": "#545D68",
        "tag_done": "#57AB5A",
        "tag_wait": "#6CB6FF",
        "tag_warn": "#E3B341",
        "tag_skip": "#768390",
        "tag_err": "#F47067",
    },
    "peach": {
        "title": "Коралл",
        "bg_root": "#1D1F23",
        "bg_header": "#17191D",
        "bg_panel": "#24272D",
        "bg_elevated": "#2E323A",
        "bg_hover": "#393E48",
        "bg_pressed": "#262A31",
        "bg_input": "#17191D",
        "bg_select": "#543635",
        "border": "#323741",
        "border_light": "#454B57",
        "accent": "#D46E60",
        "accent_hover": "#E28073",
        "accent_press": "#B55A4D",
        "accent_bright": "#F09D90",
        "accent_soft": "#F3B0A5",
        "accent_sec": "#444E61",
        "accent_sec_hover": "#546077",
        "accent_sec_press": "#374050",
        "danger": "#8F363D",
        "danger_hover": "#AD444C",
        "danger_press": "#70292F",
        "fg_main": "#EAE6E1",
        "fg_muted": "#9096A2",
        "fg_disabled": "#626873",
        "tag_done": "#6FC293",
        "tag_wait": "#F09D90",
        "tag_warn": "#E8BA73",
        "tag_skip": "#7A808D",
        "tag_err": "#EB7373",
    },
}

THEME_ORDER = ("everforest", "slate", "peach")


# ---------------------------------------------------------------------------
# 1. Extended BridgeServer with Long-Polling, Unified Extension Logs & Cancel Sync
# ---------------------------------------------------------------------------

class HybridBridgeServer(core.BridgeServer):
    """Расширяет BridgeServer из smm_core_v2:
    - GET /api/wait_job — long-polling (0 мс отклик при добавлении задачи, 0% CPU в простое)
    - POST /api/debug_log — единый лог событий расширения Vivaldi в logs/smm_events.jsonl
    - POST /api/tab_closed — мгновенная реакция, если пользователь закрыл фоновую вкладку
    - Отслеживание живого подключения Vivaldi (is_extension_connected)
    """

    def __init__(
        self,
        downloads_dir: Path,
        logger: core.SMMLogger | None = None,
        downloader: core.RangeDownloader | None = None,
        on_archive_ready: Callable[[core.BridgeJob, Path], dict[str, str] | None] | None = None,
        host: str = "127.0.0.1",
        port: int = DEFAULT_BRIDGE_PORT,
        token: str | None = None,
        max_parallel_downloads: int = 3,
        max_tabs: int = 4,
        stale_job_timeout_sec: float = 55.0,
        sequential_downloads: bool = False,
        auto_retry_closed_tabs: bool = False,
    ) -> None:
        super().__init__(
            downloads_dir=downloads_dir,
            logger=logger,
            downloader=downloader,
            on_archive_ready=on_archive_ready,
            host=host,
            port=port,
            token=token,
            max_parallel_downloads=max_parallel_downloads,
            stale_job_timeout_sec=stale_job_timeout_sec,
        )
        self.max_tabs = max(1, min(10, int(max_tabs)))
        self.download_mode: str = "gopeed"
        self.worker_ready: bool = True
        self.sequential_downloads: bool = bool(sequential_downloads)
        self.auto_retry_closed_tabs: bool = bool(auto_retry_closed_tabs)
        self.auto_next_enabled: bool = True
        self._manual_batch_remaining: int = 0
        self.last_ext_seen: float = 0.0
        self.ext_active_tabs: int = 0
        self._wakeup_cond = threading.Condition()
        self._stopping = False

    def set_worker_ready(self, ready: bool) -> None:
        val = bool(ready)
        if self.worker_ready != val:
            self.worker_ready = val
            self._log("worker_ready_gate", ready=val)
            if val:
                self._notify_waiters()

    def set_download_mode(self, mode: str) -> None:
        m = "gopeed" if str(mode).lower() == "gopeed" else "python"
        self.download_mode = m
        self._log("download_mode_changed", mode=m)
        self._notify_waiters()

    def set_auto_next(self, enabled: bool) -> None:
        val = bool(enabled)
        with self._lock:
            self.auto_next_enabled = val
            if val:
                self._manual_batch_remaining = 0
        self._log("auto_next_changed", enabled=val)
        if val:
            self._notify_waiters()

    def grant_manual_batch(self, count: int) -> int:
        cnt = max(1, int(count))
        with self._lock:
            self._manual_batch_remaining = max(self._manual_batch_remaining, cnt)
            cur = self._manual_batch_remaining
        self._log("manual_batch_granted", count=cur)
        self._notify_waiters()
        return cur

    def update_queued_url(self, mod_id: str, url: str) -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state != "queued":
                return False
            job.smods_url = url
            self._log("queued_url_updated", mod_id=mod_id, url=url[:120])
            return True

    def update_status(self, mod_id: str, state: str = "", status_text: str = "") -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state in ("cancelled", "done", "skipped"):
                return False
            # Не даём старым сообщениям вкладки переписать уже начатую загрузку
            if job.state == "downloading" and state in ("resolving", "captcha"):
                return False
            job.last_heartbeat = time.monotonic()
            if state in ("resolving", "captcha", "downloading"):
                job.state = state
            if status_text:
                job.status_text = status_text
            self._log("job_status", mod_id=mod_id, state=job.state, text=job.status_text)
            return True

    def mark_gopeed_started(self, mod_id: str, url: str = "") -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state in ("done", "cancelled"):
                return False
            job.download_url = url or job.download_url
            job.state = "downloading"
            job.status_text = "⏳ Отправлено в Gopeed..."
            job.claimed_at = time.monotonic()
            job.last_heartbeat = time.monotonic()
            self._log("gopeed_started", mod_id=mod_id, url=url[:140])
        self._notify_waiters()
        return True

    def handle_gopeed_event(self, mod_id: str, event: str, detail: str = "") -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state in ("done", "cancelled", "skipped", "installing"):
                return False
            now = time.monotonic()
            job.last_heartbeat = now
            if event == "gopeed_intercepted":
                job.state = "downloading"
                # Не затираем уже отображаемый реальный прогресс (МБ) назад в «Перехвачено Gopeed»
                if not any(tok in job.status_text for tok in ("МБ)", "MB", "Устанавливаю")):
                    job.status_text = "⬇ Перехвачено Gopeed..."
            elif event == "browser_downloading":
                job.state = "downloading"
                if not any(tok in job.status_text for tok in ("МБ)", "MB", "Устанавливаю")):
                    job.status_text = "⬇ Качает Vivaldi..."
            elif event == "browser_complete":
                job.state = "installing"
                job.status_text = "📦 Скачано (установка...)"
            elif event == "download_failed":
                job.state = "error"
                job.error = detail or "download_failed"
                job.status_text = f"⚠ Не началось ({detail[:20]})" if detail else "⚠ Не началось (2x клик)"
            self._log("gopeed_event", mod_id=mod_id, event=event, detail=detail, state=job.state, text=job.status_text)
        self._notify_waiters()
        return True

    def update_external_download_progress(self, mod_id: str, status_text: str, state: str = "") -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state in ("done", "cancelled", "skipped"):
                return False
            if job.state == "installing" and state not in ("done", "error", "installing"):
                return False
            changed = False
            if state and job.state != state:
                job.state = state
                changed = True
            if status_text and job.status_text != status_text:
                job.status_text = status_text
                changed = True
            job.last_heartbeat = time.monotonic()
            if changed:
                self._log("external_dl_status", mod_id=mod_id, state=job.state, text=job.status_text)
        if changed and state in ("done", "skipped", "error"):
            self._notify_waiters()
        return changed

    def mark_done(self, mod_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job:
                return False
            job.state = "done"
            job.status_text = "Установлен ✓"
            self._log("job_marked_done_external", mod_id=mod_id)
        self._notify_waiters()
        return True

    def report_error(self, mod_id: str, error: str, not_found: bool = False) -> bool:
        ok = super().report_error(mod_id, error=error, not_found=not_found)
        if ok:
            self._notify_waiters()
        return ok

    def has_active_downloads_or_installs(self) -> bool:
        with self._lock:
            return any(j.state in ("downloading", "installing") for j in self._jobs.values())

    def _can_claim_more_slots(self) -> bool:
        with self._lock:
            return self.auto_next_enabled or self._manual_batch_remaining > 0

    def claim_next_job(self, worker_id: str = "ext") -> core.BridgeJob | None:
        if self.sequential_downloads and self.has_active_downloads_or_installs():
            return None
        with self._lock:
            if not self.auto_next_enabled and self._manual_batch_remaining <= 0:
                return None
        job = super().claim_next_job(worker_id=worker_id)
        if job is not None and not self.auto_next_enabled:
            with self._lock:
                if not self.auto_next_enabled and self._manual_batch_remaining > 0:
                    self._manual_batch_remaining -= 1
        return job

    def retry_stalled_gopeed(self, mod_id: str, max_retries: int = 2) -> bool:
        requeued = False
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state != "downloading":
                return False
            job.gopeed_retry_count += 1
            if job.gopeed_retry_count <= max_retries:
                job.state = "queued"
                job.worker_id = ""
                job.download_url = ""
                job.claimed_at = 0.0
                job.last_heartbeat = 0.0
                job.status_text = f"🔄 Повтор Gopeed ({job.gopeed_retry_count}/{max_retries})..."
                self._log("gopeed_stall_requeued", level="WARNING", mod_id=mod_id, attempt=job.gopeed_retry_count)
                requeued = True
            else:
                job.state = "error"
                job.status_text = "⚠ Не началось в Gopeed (2x клик)"
                self._log("external_dl_status", mod_id=mod_id, state=job.state, text=job.status_text)
        self._notify_waiters()
        return requeued

    def requeue_stranded_jobs(self) -> int:
        cnt = 0
        with self._lock:
            for job in self._jobs.values():
                if job.state in ("resolving", "captcha"):
                    job.state = "queued"
                    job.worker_id = ""
                    job.claimed_at = 0.0
                    job.last_heartbeat = 0.0
                    job.status_text = "🔄 Перезапуск воркера..."
                    cnt += 1
        if cnt:
            self._log("worker_crash_requeue", level="WARNING", count=cnt)
            self._notify_waiters()
        return cnt

    def mark_latest_gopeed_cancelled(self) -> str | None:
        with self._lock:
            cands = [
                j for j in self._jobs.values()
                if j.state == "downloading" and "Gopeed" in j.status_text
            ]
            if not cands:
                return None
            top = sorted(cands, key=lambda j: j.last_heartbeat, reverse=True)[0]
            top.state = "skipped"
            top.status_text = "✕ Отменено в Gopeed (2x клик)"
            self._log("gopeed_cancelled_manual", level="WARNING", mod_id=top.mod_id)
            return top.mod_id

    def set_max_tabs(self, n: int) -> None:
        self.max_tabs = max(1, min(10, int(n)))
        self._notify_waiters()

    def is_extension_connected(self, max_age_sec: float = 35.0) -> bool:
        return self.last_ext_seen > 0.0 and (time.monotonic() - self.last_ext_seen) <= max_age_sec

    def _notify_waiters(self) -> None:
        with self._wakeup_cond:
            self._wakeup_cond.notify_all()

    def enqueue(self, mod_id: str, name: str, start_url: str) -> core.BridgeJob:
        job = super().enqueue(mod_id, name, start_url)
        self._notify_waiters()
        return job

    def cancel_job(self, mod_id: str) -> bool:
        ok = super().cancel_job(mod_id)
        if ok:
            self._notify_waiters()
        return ok

    def cancel_all_active(self) -> int:
        cnt = 0
        with self._lock:
            for job in self._jobs.values():
                if job.state in ("queued", "resolving", "captcha", "downloading"):
                    job.cancel_event.set()
                    job.state = "cancelled"
                    job.status_text = "✕ Отменено"
                    cnt += 1
        if cnt:
            self._log("cancel_all_active", count=cnt)
            self._notify_waiters()
        return cnt

    def clear_jobs(self) -> None:
        self.cancel_all_active()
        with self._lock:
            self._jobs.clear()
            self._order.clear()
            self._manual_batch_remaining = 0
        self._notify_waiters()

    def touch_heartbeat(self, mod_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state in ("cancelled", "done", "skipped"):
                return False
            job.last_heartbeat = time.monotonic()
            return True

    def mark_tab_closed(self, mod_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state not in ("resolving", "captcha"):
                return False
            if self.auto_retry_closed_tabs and job.tab_retry_count < 2:
                job.tab_retry_count += 1
                job.state = "queued"
                job.worker_id = ""
                job.claimed_at = 0.0
                job.last_heartbeat = 0.0
                job.status_text = f"🔄 Повтор вкладки ({job.tab_retry_count}/2)..."
                self._log("tab_closed_requeued", level="WARNING", mod_id=mod_id, attempt=job.tab_retry_count)
            else:
                job.state = "skipped"
                job.status_text = "Вкладка закрыта (2x клик)"
                self._log("tab_closed_manually", level="WARNING", mod_id=mod_id)
        self._notify_waiters()
        return True

    def get_cancelled_ids(self) -> list[str]:
        with self._lock:
            return [
                mid for mid, job in self._jobs.items()
                if job.state in ("cancelled", "skipped")
            ]

    def wait_for_next_job(
        self,
        worker_id: str,
        active_tabs: int,
        timeout_sec: float = 18.0,
        cf_gate: bool = False,
    ) -> core.BridgeJob | None:
        self.last_ext_seen = time.monotonic()
        self.ext_active_tabs = max(0, int(active_tabs))
        timeout_sec = max(0.1, min(25.0, float(timeout_sec)))
        deadline = time.monotonic() + timeout_sec

        while not self._stopping:
            self.last_ext_seen = time.monotonic()
            reclaimed = self.reclaim_stale_jobs()
            if reclaimed > 0:
                return None
            if (
                self.worker_ready
                and not cf_gate
                and self._can_claim_more_slots()
                and self.ext_active_tabs < self.max_tabs
                and not (self.sequential_downloads and self.has_active_downloads_or_installs())
            ):
                job = self.claim_next_job(worker_id=worker_id)
                if job is not None:
                    return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            with self._wakeup_cond:
                self._wakeup_cond.wait(timeout=min(remaining, 1.5))
        return None

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        self._stopping = False
        bridge = self

        class _HybridHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, X-SMM-Token")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def _check_auth(self) -> bool:
                if self.headers.get("X-SMM-Token", "") != bridge.token:
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return False
                return True

            def _read_json_body(self) -> dict[str, Any]:
                ln = int(self.headers.get("Content-Length") or 0)
                if ln <= 0:
                    return {}
                raw = self.rfile.read(min(ln, 1024 * 1024))
                return json.loads(raw.decode("utf-8"))

            def do_OPTIONS(self) -> None:
                self._send_json(200, {"ok": True})

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if path == "/api/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "version": "2.1-hybrid",
                            "jobs": len(bridge._jobs),
                            "ext_connected": bridge.is_extension_connected(),
                            "max_tabs": bridge.max_tabs,
                        },
                    )
                    return
                if not self._check_auth():
                    return
                q = urllib.parse.parse_qs(parsed.query)
                if path == "/api/next_job":
                    bridge.last_ext_seen = time.monotonic()
                    wid = (q.get("worker") or ["ext"])[0]
                    active = int((q.get("active_tabs") or ["0"])[0] or 0)
                    cf_gate = (q.get("cf_gate") or ["0"])[0] == "1"
                    bridge.ext_active_tabs = active
                    bridge.reclaim_stale_jobs()
                    job = bridge.claim_next_job(worker_id=wid) if (bridge.worker_ready and not cf_gate and active < bridge.max_tabs) else None
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "job": job.to_public_dict() if job else None,
                            "max_tabs": bridge.max_tabs,
                            "download_mode": bridge.download_mode,
                            "cancelled_ids": bridge.get_cancelled_ids(),
                            "reclaimed_ids": bridge.pop_reclaimed_close_ids(),
                        },
                    )
                    return
                if path == "/api/wait_job":
                    wid = (q.get("worker") or ["ext"])[0]
                    active = int((q.get("active_tabs") or ["0"])[0] or 0)
                    cf_gate = (q.get("cf_gate") or ["0"])[0] == "1"
                    timeout = float((q.get("timeout") or ["18"])[0] or 18.0)
                    job = bridge.wait_for_next_job(worker_id=wid, active_tabs=active, timeout_sec=timeout, cf_gate=cf_gate)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "job": job.to_public_dict() if job else None,
                            "max_tabs": bridge.max_tabs,
                            "download_mode": bridge.download_mode,
                            "cancelled_ids": bridge.get_cancelled_ids(),
                            "reclaimed_ids": bridge.pop_reclaimed_close_ids(),
                        },
                    )
                    return
                if path == "/api/queue":
                    self._send_json(200, {"ok": True, "jobs": bridge.snapshot()})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:
                if not self._check_auth():
                    return
                path = urllib.parse.urlparse(self.path).path
                try:
                    data = self._read_json_body()
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"bad_json: {exc}"})
                    return

                bridge.last_ext_seen = time.monotonic()
                mod_id = str(data.get("mod_id") or "")

                if path == "/api/status":
                    ok = bridge.update_status(
                        mod_id,
                        state=str(data.get("state") or ""),
                        status_text=str(data.get("status_text") or ""),
                    )
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                if path == "/api/download_url":
                    ok = bridge.submit_download_url(
                        mod_id,
                        url=str(data.get("url") or ""),
                        headers=data.get("headers") if isinstance(data.get("headers"), dict) else None,
                    )
                    self._send_json(200 if ok else 409, {"ok": ok})
                    return
                if path == "/api/error":
                    ok = bridge.report_error(
                        mod_id,
                        error=str(data.get("error") or "unknown"),
                        not_found=bool(data.get("not_found", False)),
                    )
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                if path == "/api/gopeed_started":
                    ok = bridge.mark_gopeed_started(mod_id, url=str(data.get("url") or ""))
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                if path == "/api/gopeed_event":
                    ok = bridge.handle_gopeed_event(
                        mod_id,
                        event=str(data.get("event") or ""),
                        detail=str(data.get("detail") or ""),
                    )
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                if path == "/api/heartbeat":
                    ok = bridge.touch_heartbeat(mod_id)
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                if path == "/api/tab_closed":
                    ok = bridge.mark_tab_closed(mod_id)
                    self._send_json(200, {"ok": ok})
                    return
                if path == "/api/cancel":
                    ok = bridge.cancel_job(mod_id)
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                if path == "/api/debug_log":
                    if bridge.logger:
                        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
                        bridge.logger.event(
                            "vivaldi",
                            str(data.get("action") or "log"),
                            mod_id=mod_id,
                            **extra,
                        )
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

        class _ReusableHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True

        self._httpd = _ReusableHTTPServer((self.host, self._requested_port), _HybridHandler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="SMM-HybridBridge", daemon=True)
        self._thread.start()
        self._log("hybrid_server_started", host=self.host, port=self.port, max_tabs=self.max_tabs)
        return self.port

    def stop(self) -> None:
        self._stopping = True
        self._notify_waiters()
        super().stop()


# ---------------------------------------------------------------------------
# 2. Persistent Bridge Config (shared automatically with vivaldi_helper)
# ---------------------------------------------------------------------------

def ensure_bridge_config(base_dir: Path, port: int = DEFAULT_BRIDGE_PORT) -> dict[str, Any]:
    helper_dir = base_dir / "vivaldi_helper"
    helper_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = helper_dir / "bridge_config.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if data.get("token") and data.get("port"):
                return {"port": int(data["port"]), "token": str(data["token"])}
        except Exception:
            pass
    data = {"port": int(port), "token": secrets.token_hex(16)}
    cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def install_vivaldi_extension_v3(base_dir: Path, port: int = DEFAULT_BRIDGE_PORT) -> dict[str, Any]:
    """Обновляет vivaldi_helper до v3.1 (с бэкапом старых файлов) и синхронизирует bridge_config.json."""
    helper_dir = base_dir / "vivaldi_helper"
    helper_dir.mkdir(parents=True, exist_ok=True)
    bridge_cfg = ensure_bridge_config(base_dir, port=port)

    manifest_obj = json.loads(MANIFEST_V3_JSON)
    manifest_obj["host_permissions"][0] = f"http://127.0.0.1:{bridge_cfg['port']}/*"
    manifest_text = json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n"

    files = {
        "manifest.json": manifest_text,
        "background.js": BACKGROUND_JS_V3,
        "content.js": CONTENT_JS_V33,
    }
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    for fname, content in files.items():
        p = helper_dir / fname
        if p.is_file():
            old_bytes = p.read_bytes()
            if old_bytes.decode("utf-8", errors="ignore") != content:
                bak = helper_dir / f"{fname}.bak_{stamp}"
                bak.write_bytes(old_bytes)
        p.write_text(content, encoding="utf-8", newline="\n")

    return bridge_cfg


def fix_core_v2_docstring_warning(base_dir: Path) -> bool:
    """Убирает безобидный SyntaxWarning на строке 7 smm_core_v2.py (Python 3.15)."""
    p = base_dir / "smm_core_v2.py"
    if not p.is_file():
        return False
    txt = p.read_text(encoding="utf-8")
    target = '#!/usr/bin/env python3\n"""Stellaris Mini Mod Manager'
    repl = '#!/usr/bin/env python3\nr"""Stellaris Mini Mod Manager'
    if target in txt:
        p.write_text(txt.replace(target, repl, 1), encoding="utf-8")
        return True
    return False


# ---------------------------------------------------------------------------
# 3. Clean Zero-Lag Vector UI Theme (3 Palettes, Fixed 26x14 Toggle Icons)
# ---------------------------------------------------------------------------

def _hex_rgb(h: str) -> tuple[int, int, int]:
    c = h.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _encode_png_rgb(w: int, h: int, rows: list[bytes]) -> str:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + r for r in rows)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


def _make_toggle_rgb_b64(track_hex: str, border_hex: str, knob_hex: str, bg_hex: str, on: bool) -> str:
    w, h = 26, 14
    r = h / 2.0
    knob_cx = (w - r) if on else r
    knob_cy = h / 2.0
    knob_r = 4.6
    tr, tg, tb = _hex_rgb(track_hex)
    br, bg_c, bb = _hex_rgb(border_hex)
    kr, kg, kb = _hex_rgb(knob_hex)
    gr, gg, gb = _hex_rgb(bg_hex)
    subs = (-0.25, 0.25)
    rows: list[bytes] = []
    for y in range(h):
        row = bytearray(w * 3)
        for x in range(w):
            sr = sg = sb = 0.0
            for sy in subs:
                py = y + 0.5 + sy
                for sx in subs:
                    px = x + 0.5 + sx
                    dx = max(r - px, px - (w - r), 0.0)
                    dy = py - r
                    dist = (dx * dx + dy * dy) ** 0.5 - r
                    if dist <= 0.0:
                        kdist = ((px - knob_cx) ** 2 + (py - knob_cy) ** 2) ** 0.5 - knob_r
                        if kdist <= 0.0:
                            sr += kr; sg += kg; sb += kb
                        elif dist > -1.1:
                            sr += br; sg += bg_c; sb += bb
                        else:
                            sr += tr; sg += tg; sb += tb
                    else:
                        sr += gr; sg += gg; sb += gb
            off = x * 3
            row[off] = int(sr * 0.25 + 0.5)
            row[off + 1] = int(sg * 0.25 + 0.5)
            row[off + 2] = int(sb * 0.25 + 0.5)
        rows.append(bytes(row))
    return _encode_png_rgb(w, h, rows)


def _apply_win_titlebar(root: tk.Tk, p: dict[str, str]) -> None:
    if os.name != "nt":
        return
    try:
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        dwm = ctypes.windll.dwmapi
        dark_val = ctypes.c_int(1)
        for attr in (20, 19):
            if dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_uint(attr), ctypes.byref(dark_val), 4) == 0:
                break
        corner_pref = ctypes.c_int(2)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_uint(33), ctypes.byref(corner_pref), 4)
        for attr, hx in ((35, p["bg_header"]), (36, p["fg_main"]), (34, p["border_light"])):
            r, g, b = _hex_rgb(hx)
            cv = ctypes.c_uint((b << 16) | (g << 8) | r)
            dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_uint(attr), ctypes.byref(cv), 4)
    except Exception:
        pass


def _configure_styles(root: tk.Tk, p: dict[str, str], theme_key: str, img_store: list[tk.PhotoImage]) -> None:
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    font_ui = ("Segoe UI", 9)
    font_bold = ("Segoe UI", 9, "bold")

    style.configure(".", background=p["bg_root"], foreground=p["fg_main"], fieldbackground=p["bg_input"], troughcolor=p["bg_input"], bordercolor=p["border"], darkcolor=p["border"], lightcolor=p["border"], focuscolor=p["bg_root"], font=font_ui)
    style.configure("TFrame", background=p["bg_root"])
    style.configure("Panel.TFrame", background=p["bg_panel"])
    style.configure("TLabel", background=p["bg_root"], foreground=p["fg_main"], font=font_ui)
    style.configure("Panel.TLabel", background=p["bg_panel"], foreground=p["fg_main"], font=font_ui)
    style.configure("Muted.TLabel", background=p["bg_root"], foreground=p["fg_muted"], font=("Segoe UI", 8))
    style.configure("Info.TLabel", background=p["bg_root"], foreground=p["accent_bright"], font=font_bold)
    style.configure("TLabelframe", background=p["bg_panel"], bordercolor=p["border"], lightcolor=p["border"], darkcolor=p["border"], borderwidth=1, relief="solid", padding=[8, 5, 8, 6])
    style.configure("TLabelframe.Label", background=p["bg_panel"], foreground=p["accent_soft"], font=font_bold, padding=[5, 0])
    style.configure("TNotebook", background=p["bg_root"], bordercolor=p["border"], lightcolor=p["border"], darkcolor=p["border"], borderwidth=1, tabmargins=[6, 6, 6, 0])
    style.configure("TNotebook.Tab", background=p["bg_panel"], foreground=p["fg_muted"], bordercolor=p["border"], lightcolor=p["bg_panel"], darkcolor=p["bg_panel"], padding=[14, 7], font=font_bold)
    style.map("TNotebook.Tab", background=[("selected", p["bg_elevated"]), ("active", p["bg_hover"])], foreground=[("selected", p["accent_bright"]), ("active", "#FFFFFF")], lightcolor=[("selected", p["accent_bright"])], expand=[("selected", [0, 2, 0, 0])])

    for sname, bg, fg, bdr, hov, prs, bdr_hov, pad, fnt in (
        ("TButton", p["bg_elevated"], p["fg_main"], p["border_light"], p["bg_hover"], p["bg_pressed"], p["accent_bright"], [9, 5], font_ui),
        ("Compact.TButton", p["bg_elevated"], p["fg_main"], p["border_light"], p["bg_hover"], p["bg_pressed"], p["accent_bright"], [7, 4], font_ui),
        ("Header.TButton", p["bg_elevated"], p["fg_main"], p["border_light"], p["bg_hover"], p["bg_pressed"], p["accent_bright"], [8, 3], ("Segoe UI", 8, "bold")),
        ("Launch.TButton", p["accent"], "#FFFFFF", p["accent_hover"], p["accent_hover"], p["accent_press"], "#FFFFFF", [12, 5], font_bold),
        ("Accent.TButton", p["accent_sec"], "#FFFFFF", p["accent_sec_hover"], p["accent_sec_hover"], p["accent_sec_press"], "#FFFFFF", [10, 5], font_bold),
        ("Danger.TButton", p["danger"], "#FDECEC", p["danger_hover"], p["danger_hover"], p["danger_press"], "#FFFFFF", [9, 5], font_ui),
    ):
        style.configure(sname, background=bg, foreground=fg, bordercolor=bdr, lightcolor=bg, darkcolor=bg, borderwidth=1, relief="flat", padding=pad, font=fnt)
        style.map(sname, background=[("disabled", p["bg_panel"]), ("pressed", prs), ("active", hov)], foreground=[("disabled", p["fg_disabled"]), ("active", "#FFFFFF")], bordercolor=[("active", bdr_hov), ("focus", p["accent_bright"])])

    def make_img(b64: str) -> tk.PhotoImage:
        im = tk.PhotoImage(master=root, data=b64)
        img_store.append(im)
        return im

    for cname, key_suf, bg_col in (("TCheckbutton", "root", p["bg_root"]), ("Panel.TCheckbutton", "panel", p["bg_panel"]), ("Header.TCheckbutton", "hdr", p["bg_header"])):
        elem = f"SMMH2.Sw.{theme_key}.{key_suf}"
        if elem not in style.element_names():
            sw_off = make_img(_make_toggle_rgb_b64(p["bg_elevated"], p["border_light"], p["fg_muted"], bg_col, False))
            sw_off_h = make_img(_make_toggle_rgb_b64(p["bg_hover"], p["accent_bright"], p["fg_main"], bg_col, False))
            sw_on = make_img(_make_toggle_rgb_b64(p["accent"], p["accent_hover"], "#FFFFFF", bg_col, True))
            sw_on_h = make_img(_make_toggle_rgb_b64(p["accent_hover"], "#FFFFFF", "#FFFFFF", bg_col, True))
            style.element_create(elem, "image", sw_off, ("selected", "active", sw_on_h), ("selected", sw_on), ("active", sw_off_h), width=31, sticky="w")
        style.layout(cname, [("Checkbutton.padding", {"sticky": "nswe", "children": [(elem, {"side": "left", "sticky": ""}), ("Checkbutton.label", {"side": "left", "sticky": "nswe"})]})])
        style.configure(cname, background=bg_col, foreground=p["fg_main"], padding=[2, 2], font=font_ui)
        style.map(cname, background=[("active", bg_col)], foreground=[("active", "#FFFFFF"), ("disabled", p["fg_disabled"])])

    for inp in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(inp, fieldbackground=p["bg_input"], background=p["bg_elevated"], foreground=p["fg_main"], insertcolor=p["accent_bright"], arrowcolor=p["fg_muted"], bordercolor=p["border_light"], lightcolor=p["bg_input"], darkcolor=p["bg_input"], padding=[6, 4])
        style.map(inp, bordercolor=[("focus", p["accent_bright"]), ("active", p["accent_soft"])], fieldbackground=[("readonly", p["bg_input"]), ("disabled", p["bg_panel"])], foreground=[("readonly", p["fg_main"])])

    root.option_add("*TCombobox*Listbox.background", p["bg_elevated"])
    root.option_add("*TCombobox*Listbox.foreground", p["fg_main"])
    root.option_add("*TCombobox*Listbox.selectBackground", p["bg_select"])
    root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")

    style.configure("Treeview", background=p["bg_input"], fieldbackground=p["bg_input"], foreground=p["fg_main"], bordercolor=p["border"], lightcolor=p["border"], darkcolor=p["border"], rowheight=26, borderwidth=1, relief="solid", font=font_ui)
    style.map("Treeview", background=[("selected", p["bg_select"])], foreground=[("selected", "#FFFFFF")])
    style.configure("Treeview.Heading", background=p["bg_elevated"], foreground=p["fg_main"], bordercolor=p["border"], lightcolor=p["bg_elevated"], darkcolor=p["bg_elevated"], relief="flat", padding=[8, 6], font=font_bold)
    style.map("Treeview.Heading", background=[("active", p["bg_hover"]), ("pressed", p["bg_select"])], foreground=[("active", "#FFFFFF")])
    style.configure("Horizontal.TProgressbar", troughcolor=p["bg_elevated"], background=p["accent_bright"], bordercolor=p["border"], lightcolor=p["accent_bright"], darkcolor=p["accent_bright"], thickness=8)

    for sb in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(sb, background=p["bg_elevated"], troughcolor=p["bg_input"], bordercolor=p["bg_input"], arrowcolor=p["fg_muted"], lightcolor=p["bg_elevated"], darkcolor=p["bg_elevated"], relief="flat", gripcount=0)
        style.map(sb, background=[("active", p["bg_hover"]), ("pressed", p["accent_bright"])], arrowcolor=[("active", "#FFFFFF")])
    style.configure("TSeparator", background=p["border"])


_SHORT_LABELS = {
    "+ Только добавить в очередь": "+ В очередь",
    "Открыть след. пачку окон": "След. пачка",
    "Подхватить Downloads (за 10 мин)": "Подхватить (10 мин)",
    "Пропустить выбранный": "Пропустить",
    "Очистить очередь": "Очистить",
    "Перемещать скачанный архив из Downloads в _installed": "Перемещать в _installed",
    "Авто-подхват новых архивов из Downloads (только свежие + проверка .mod)": "Авто-подхват Downloads (.mod)",
    "Скрытый режим (только мини-капча)": "Второй рабочий стол (v2.2)",
}


def _walk_and_restyle(widget: tk.Misc, p: dict[str, str], inside_panel: bool = False) -> None:
    is_lf = isinstance(widget, ttk.LabelFrame)
    next_panel = True if is_lf else inside_panel
    if isinstance(widget, ttk.Frame) and inside_panel:
        try: widget.configure(style="Panel.TFrame")
        except Exception: pass
    elif isinstance(widget, ttk.Checkbutton):
        try:
            cur_txt = str(widget.cget("text") or "")
            if cur_txt in _SHORT_LABELS:
                widget.configure(text=_SHORT_LABELS[cur_txt])
            if str(widget.cget("style") or "") != "Header.TCheckbutton":
                widget.configure(style="Panel.TCheckbutton" if inside_panel else "TCheckbutton", cursor="hand2")
        except Exception: pass
    elif isinstance(widget, ttk.Label):
        try:
            cs = str(widget.cget("style") or "")
            cf = str(widget.cget("foreground") or "").lower()
            ct = str(widget.cget("text") or "")
            if cs == "Info.TLabel" or cf in ("#1e3a8a", "#1d4ed8"):
                widget.configure(style="Info.TLabel", foreground=p["accent_bright"])
            elif cs == "Muted.TLabel" or cf in ("#374151", "#4b5563"):
                widget.configure(style="Muted.TLabel", foreground=p["fg_muted"])
                if ct.startswith("Совет:"):
                    widget.configure(
                        text="Изолированный 2-й рабочий стол: все капчи и вкладки живут в отдельном воркере на Столе #2 (основной Vivaldi и фокус не трогаются). При закрытии менеджера Стол #2 закрывается сам.",
                        wraplength=1160,
                    )
            elif inside_panel:
                widget.configure(style="Panel.TLabel")
        except Exception: pass
    elif isinstance(widget, ttk.Button):
        try:
            if str(widget.cget("style") or "") == "Header.TButton":
                return
            txt = str(widget.cget("text") or "")
            if txt in _SHORT_LABELS:
                txt = _SHORT_LABELS[txt]
                widget.configure(text=txt)
            if "Запустить Stellaris" in txt or "Разобрать ссылки" in txt:
                widget.configure(style="Launch.TButton")
            elif "Применить" in txt or "+ Установить архивы" in txt:
                widget.configure(style="Accent.TButton")
            elif any(k in txt for k in ("Удалить", "Очистить", "Закрыть все")):
                widget.configure(style="Danger.TButton")
            elif any(k in txt for k in ("Лог", "Сетка", "След. пачка", "Перестроить")):
                widget.configure(style="Compact.TButton")
            widget.configure(cursor="hand2")
        except Exception: pass
    elif isinstance(widget, tk.Text):
        try:
            widget.configure(background=p["bg_input"], foreground=p["fg_main"], insertbackground=p["accent_bright"], selectbackground=p["bg_select"], selectforeground="#FFFFFF", relief="flat", borderwidth=0, highlightthickness=1, highlightbackground=p["border_light"], highlightcolor=p["accent_bright"], font=("Consolas", 9), padx=8, pady=6)
        except Exception: pass
    for child in widget.winfo_children():
        _walk_and_restyle(child, p, inside_panel=next_panel)


def _open_path_os(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))
        else:
            webbrowser.open(path.as_uri())
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 4. Hybrid Engine Attachment to StellarisModManagerApp
# ---------------------------------------------------------------------------

def _attach_hybrid_engine(app: object) -> tuple[HybridBridgeServer, core.SMMLogger]:
    base_dir = _THIS_DIR
    logger = core.SMMLogger(base_dir / "logs")
    cache_dl_dir = base_dir / "_smm_downloads"
    cache_dl_dir.mkdir(parents=True, exist_ok=True)

    cfg_dict = getattr(app, "config", None)
    init_dl_mode = "gopeed"
    if isinstance(cfg_dict, dict) and cfg_dict.get("hybrid_dl_mode") in ("gopeed", "python"):
        init_dl_mode = str(cfg_dict["hybrid_dl_mode"])

    install_lock = threading.Lock()
    runtime_cfg_lock = threading.Lock()
    runtime_cfg: dict[str, Any] = {
        "user_dir": app.get_user_dir(),
        "storage_dir": app.get_storage_dir(),
        "move_downloads": bool(app.var_move_downloads.get()),
        "downloads_dir": app.var_downloads_dir.get().strip(),
        "browser_exe": app.var_browser_exe.get().strip(),
    }
    installing_paths: set[str] = set()
    setattr(app, "_smm_installing_paths", installing_paths)

    def _get_cached_runtime_str(key: str) -> str:
        with runtime_cfg_lock:
            return str(runtime_cfg.get(key) or "")

    worker_desktop = None
    try:
        import smm_worker_desktop as _wd  # type: ignore

        wcfg = _wd.ensure_worker_extension(base_dir, port=_wd.WORKER_BRIDGE_PORT, download_mode=init_dl_mode)
        bridge_cfg = {"port": wcfg["port"], "token": wcfg["token"]}
        allow_iso = bool(getattr(app, "var_stealth_mode", None) and app.var_stealth_mode.get())
        worker_desktop = _wd.IsolatedWorkerDesktop(
            base_dir=base_dir,
            browser_exe_fn=lambda: _get_cached_runtime_str("browser_exe"),
            downloads_dir_fn=lambda: _get_cached_runtime_str("downloads_dir"),
            ext_dir=Path(wcfg["ext_dir"]),
            logger=logger,
            prefer_virtual_desktop=True,
            transfer_extensions=True,
            allow_isolation=allow_iso,
        )
        setattr(app, "_smm_worker_desktop", worker_desktop)
        logger.event("hybrid", "isolated_desktop2_enabled", port=bridge_cfg["port"], dl_mode=init_dl_mode)
    except Exception as exc:
        logger.event("hybrid", "isolated_desktop2_unavailable", level="WARNING", error=str(exc))
        bridge_cfg = ensure_bridge_config(base_dir, port=DEFAULT_BRIDGE_PORT)

    # Авто-подключение кликера Gopeed/IDM (smm_dm_clicker_v4) с единым логом
    dm_clicker = None
    for _dm_mod in ("smm_dm_clicker_v4", "smm_dm_clicker_v3", "smm_dm_clicker_v2", "smm_dm_clicker"):
        try:
            _mod = __import__(_dm_mod)
            dm_clicker = _mod.attach_to_app(app)
            dm_clicker._log = lambda msg: logger.event("dm_clicker", str(msg))
            logger.event("hybrid", "dm_clicker_attached", module=_dm_mod, enabled=dm_clicker.enabled)
            break
        except Exception:
            continue

    def _refresh_runtime_cfg() -> None:
        try:
            ud = app.get_user_dir()
            sd = app.get_storage_dir()
            mv = bool(app.var_move_downloads.get())
            dl = app.var_downloads_dir.get().strip()
            br = app.var_browser_exe.get().strip()
            with runtime_cfg_lock:
                runtime_cfg["user_dir"] = ud
                runtime_cfg["storage_dir"] = sd
                runtime_cfg["move_downloads"] = mv
                runtime_cfg["downloads_dir"] = dl
                runtime_cfg["browser_exe"] = br
        except Exception:
            pass

    def _on_archive_ready(job: core.BridgeJob, archive_path: Path) -> dict[str, str]:
        processed_name = archive_path.name
        processed_sig = ""
        try:
            st_pre = archive_path.stat()
            processed_sig = f"{st_pre.st_size}:{int(st_pre.st_mtime)}"
        except OSError:
            pass

        with install_lock:
            with runtime_cfg_lock:
                user_dir = Path(runtime_cfg["user_dir"])
                storage_dir = Path(runtime_cfg["storage_dir"])
                move_dl = bool(runtime_cfg["move_downloads"])
                dl_dir_cfg = str(runtime_cfg["downloads_dir"] or "")

            info = core.install_mod_archive_safe(
                archive_path,
                user_dir=user_dir,
                storage_dir=storage_dir,
                known_remote_id=job.mod_id,
            )
            logger.event("installer", "mod_installed", mod_id=job.mod_id, slug=info["id"], name=info["name"])

            try:
                if move_dl:
                    dl_root = Path(dl_dir_cfg) if dl_dir_cfg else (base_dir / "_smm_downloads")
                    done_dir = dl_root / "_installed"
                    done_dir.mkdir(parents=True, exist_ok=True)
                    dst = done_dir / archive_path.name
                    if dst.exists():
                        dst.unlink()
                    shutil.move(str(archive_path), str(dst))
                elif archive_path.parent.resolve() == cache_dl_dir.resolve():
                    archive_path.unlink(missing_ok=True)
            except Exception as exc:
                logger.event("installer", "archive_cleanup_warn", level="WARNING", mod_id=job.mod_id, error=str(exc))

        def _ui_apply() -> None:
            if getattr(app, "_app_closing", False):
                return
            try:
                if processed_sig:
                    app.config.setdefault("processed_downloads", {})[processed_name] = processed_sig
                saved_order: list[str] = list(app.config.get("mod_order") or [])
                saved_states: dict[str, bool] = dict(app.config.get("mod_states") or {})
                new_key = info["mod_file"]
                if new_key not in saved_order:
                    saved_order.append(new_key)
                if new_key not in saved_states:
                    saved_states[new_key] = True
                app.config["mod_order"] = saved_order
                app.config["mod_states"] = saved_states
                app.save_config()
                app.refresh_mods(sync_files=True)
                app.var_status.set(f"Установлен мод: {info['name']}")
            except Exception as exc:
                logger.exception("ui", "post_install_refresh_error", exc, mod_id=job.mod_id)

        try:
            app.root.after(0, _ui_apply)
        except Exception:
            pass
        return info

    init_max_tabs = max(1, min(10, int(app.var_max_popups.get() or 4)))
    bridge = HybridBridgeServer(
        downloads_dir=cache_dl_dir,
        logger=logger,
        on_archive_ready=_on_archive_ready,
        port=bridge_cfg["port"],
        token=bridge_cfg["token"],
        max_parallel_downloads=3,
        max_tabs=init_max_tabs,
        sequential_downloads=True,
        auto_retry_closed_tabs=True,
    )
    try:
        bridge.start()
    except OSError as exc:
        logger.exception("bridge", "port_bind_failed", exc, port=bridge_cfg["port"])
        bridge._requested_port = 0
        bridge.start()

    bridge.set_download_mode(init_dl_mode)
    if hasattr(app, "var_auto_next_popup"):
        try:
            bridge.set_auto_next(bool(app.var_auto_next_popup.get()))
        except Exception:
            pass
    if worker_desktop is not None:
        bridge.set_worker_ready(bool(worker_desktop.is_running))
    setattr(app, "_smm_hybrid_bridge", bridge)
    setattr(app, "_smm_hybrid_logger", logger)

    if dm_clicker is not None:
        def _on_dm_cancel(_exe: str) -> None:
            mid = bridge.mark_latest_gopeed_cancelled()
            if mid:
                logger.event("dm_clicker", "marked_cancelled_in_bridge", mod_id=mid)
        try:
            dm_clicker._on_cancel_fn = _on_dm_cancel
        except Exception:
            pass

    # Синхронизируем автоустановку из папки Downloads (Gopeed) обратно в bridge,
    # чтобы _sync_bridge_to_ui не перезаписывал «Установлен ✓» назад в «Качается»
    orig_mark_installed = getattr(app, "_mark_queue_installed", None)
    if callable(orig_mark_installed):
        def _hybrid_mark_installed(self, installed_infos: list[dict]) -> None:
            orig_mark_installed(installed_infos)
            for it in self.dl_queue:
                if it.get("state") == "done":
                    bridge.mark_done(str(it["id"]))
            self._redraw_dl_tree()
        app._mark_queue_installed = types.MethodType(_hybrid_mark_installed, app)

    # Переопределяем постановку в очередь: пингуем доступность зеркал и кладём в HybridBridgeServer
    def _hybrid_fill_slots(self) -> None:
        _refresh_runtime_cfg()
        try:
            max_t = max(1, min(10, int(self.var_max_popups.get() or 4)))
        except Exception:
            max_t = 4
        bridge.set_max_tabs(max_t)

        smm_mod = sys.modules.get(type(self).__module__)
        get_cached_fn = getattr(smm_mod, "get_cached_skymods_probe", None)
        probe_fn = getattr(smm_mod, "probe_skymods_services", None)
        choose_fn = getattr(smm_mod, "choose_skymods_source", None)
        summary_fn = getattr(smm_mod, "format_skymods_ping_summary", None)

        def _apply_probe_and_enqueue(probe_res: dict | None) -> bool:
            source_pref = self.var_skymods_source.get()
            chosen = choose_fn(probe_res, source_pref) if callable(choose_fn) else (
                "beta" if source_pref == "beta" else "smods"
            )
            if probe_res is not None and callable(summary_fn):
                ping_msg = summary_fn(probe_res, chosen)
                logger.event("bridge", "service_ping", chosen=str(chosen), summary=ping_msg)
                if hasattr(self, "var_dl_busy"):
                    self.var_dl_busy.set(ping_msg)

            if probe_res is not None and chosen is None:
                for it in self.dl_queue:
                    if it.get("state") in ("queued", "resolving") and it.get("status") in ("В очереди", "В очереди (повтор)", "Пинг сервиса..."):
                        it["state"] = "queued"
                        it["status"] = "⚠ Сервисы недоступны"
                self._redraw_dl_tree()
                self.var_status.set("⚠ Ни stellaris.smods.ru, ни beta.skymods.io не отвечают.")
                return False

            queued_now = [it for it in self.dl_queue if it.get("state") == "queued"]
            for it in queued_now:
                wid = str(it["id"])
                name = str(it["name"])
                url = it.get("url") or ""
                src = it.get("source") or ""
                if not url:
                    if chosen == "beta":
                        url = f"https://beta.skymods.io/stellaris?q={wid}"
                        src = "beta.skymods.io"
                    else:
                        url = f"https://stellaris.smods.ru/?s={wid}&app=281990"
                        src = "stellaris.smods.ru"
                it["url"] = url
                it["source"] = src
                it["status"] = "В очереди"
                _dl_probe_state["seen_file_mods"].discard(wid)
                bridge.enqueue(wid, name, url)
                bridge.update_queued_url(wid, url)
            if queued_now:
                self._redraw_dl_tree()
            return True

        def _release_worker_if_pending() -> None:
            has_pending = any(j["state"] in ("queued", "resolving", "captcha") for j in bridge.snapshot())
            if has_pending and worker_desktop is not None:
                if worker_desktop.is_running:
                    bridge.set_worker_ready(True)
                else:
                    bridge.set_worker_ready(False)

                    def _start_desktop_then_release() -> None:
                        ok = worker_desktop.ensure_started()
                        if not getattr(app, "_app_closing", False):
                            bridge.set_worker_ready(bool(ok))

                    threading.Thread(target=_start_desktop_then_release, name="SMM-StartDesktop2", daemon=True).start()

        to_enqueue = [it for it in self.dl_queue if it.get("state") == "queued"]
        if to_enqueue:
            need_fresh_url = any(not (it.get("url") or "") for it in to_enqueue)
            cached_probe = get_cached_fn(max_age_sec=45.0) if callable(get_cached_fn) else None
            if need_fresh_url and cached_probe is None and callable(probe_fn):
                if getattr(self, "_smm_ping_in_flight", False):
                    return
                self._smm_ping_in_flight = True
                if worker_desktop is not None:
                    bridge.set_worker_ready(False)
                for it in to_enqueue:
                    if not (it.get("url") or ""):
                        it["status"] = "Пинг сервиса..."
                self._redraw_dl_tree()
                self.var_status.set("⏳ Проверка доступности smods.ru и beta.skymods.io...")

                def _ping_then_enqueue() -> None:
                    probe_res = None
                    try:
                        probe_res = probe_fn(timeout=4.0, use_cache=False)
                    except Exception:
                        probe_res = None

                    def _finish_ui() -> None:
                        self._smm_ping_in_flight = False
                        if getattr(self, "_app_closing", False):
                            return
                        if _apply_probe_and_enqueue(probe_res):
                            _release_worker_if_pending()

                    try:
                        self.root.after(0, _finish_ui)
                    except Exception:
                        self._smm_ping_in_flight = False

                threading.Thread(target=_ping_then_enqueue, name="SMM-ServicePing", daemon=True).start()
                return

            if not _apply_probe_and_enqueue(cached_probe):
                return

        _release_worker_if_pending()

    def _hybrid_reopen_selected(self) -> None:
        sel = self.dl_tree.selection()
        if not sel:
            return
        reopened = False
        for iid in sel:
            idx = int(iid)
            if not (0 <= idx < len(self.dl_queue)):
                continue
            it = self.dl_queue[idx]
            wid = str(it["id"])
            bridge.cancel_job(wid)
            _dl_probe_state["seen_file_mods"].discard(wid)
            for k in [pk for pk in _dl_probe_state["stability"] if wid in pk]:
                _dl_probe_state["stability"].pop(k, None)
            it["state"] = "queued"
            it["status"] = "В очереди (повтор)"
            reopened = True
        if reopened:
            self._redraw_dl_tree()
            self._fill_captcha_slots()

    def _hybrid_skip_selected(self) -> None:
        sel = self.dl_tree.selection()
        if not sel:
            return
        for iid in sel:
            idx = int(iid)
            if 0 <= idx < len(self.dl_queue):
                it = self.dl_queue[idx]
                bridge.cancel_job(str(it["id"]))
                it["state"] = "skipped"
                it["status"] = "Пропущен"
        self._redraw_dl_tree()

    def _hybrid_clear_queue(self) -> None:
        self._active_dl_run = False
        if worker_desktop is not None:
            bridge.set_worker_ready(False)
        bridge.clear_jobs()
        if worker_desktop is not None and worker_desktop.is_running:
            threading.Thread(target=worker_desktop.stop, daemon=True).start()
        self.dl_queue.clear()
        self._redraw_dl_tree()
        self.var_status.set("Очередь очищена, второй рабочий стол закрыт.")

    def _hybrid_close_all(self) -> None:
        self._active_dl_run = False
        if worker_desktop is not None:
            bridge.set_worker_ready(False)
        cnt = bridge.cancel_all_active()
        if worker_desktop is not None and worker_desktop.is_running:
            threading.Thread(target=worker_desktop.stop, daemon=True).start()
        for it in self.dl_queue:
            if it.get("state") in ("resolving", "bg_work", "captcha", "downloading", "installing"):
                it["state"] = "skipped"
                it["status"] = "✕ Отменено"
        self._redraw_dl_tree()
        self.var_status.set(f"Отменено задач: {cnt}, второй рабочий стол закрыт.")

    def _hybrid_open_log(self) -> None:
        _open_path_os(logger.text_log_path)

    def _hybrid_on_close(self) -> None:
        if self._app_closing:
            return
        self._app_closing = True
        self._active_dl_run = False
        self._cancel_event.set()
        try:
            self.root.withdraw()
        except Exception:
            pass
        try:
            self.save_config()
        except Exception:
            pass
        if dm_clicker is not None:
            try:
                dm_clicker.stop()
            except Exception:
                pass
        if worker_desktop is not None:
            try:
                worker_desktop.stop()
            except Exception:
                pass
        try:
            bridge.stop()
        except Exception:
            pass
        try:
            logger.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _smooth_redraw_dl_tree(self) -> None:
        dl_tree = self.dl_tree
        dl_queue = self.dl_queue
        existing = dl_tree.get_children()
        same_len = len(existing) == len(dl_queue) and all(existing[i] == str(i) for i in range(len(dl_queue)))
        if not same_len:
            dl_tree.delete(*existing)
        for idx, item in enumerate(dl_queue):
            st = item["status"]
            tag = ()
            if "Установлен" in st:
                tag = ("done",)
            elif any(k in st for k in ("⬇", "📦", "🤖", "🔎", "➡", "⏳", "🔄", "Cloudflare", "Поиск", "очереди", "Ссылка")):
                tag = ("wait",)
            elif any(k in st for k in ("Уже стоит", "Пропущен", "Не найден", "Отменено", "закрыта")):
                tag = ("skip",)
            elif "Ошибка" in st or "⚠" in st or "✕" in st:
                tag = ("err",)
            vals = (item["id"], item["name"], st, item.get("url") or item.get("source", ""))
            iid = str(idx)
            if same_len:
                cur_vals = dl_tree.item(iid, "values")
                cur_tags = tuple(dl_tree.item(iid, "tags"))
                if tuple(str(v) for v in cur_vals) != tuple(str(v) for v in vals) or cur_tags != tag:
                    dl_tree.item(iid, values=vals, tags=tag)
            else:
                dl_tree.insert("", "end", iid=iid, values=vals, tags=tag)

    app._fill_captcha_slots = types.MethodType(_hybrid_fill_slots, app)
    app._reopen_selected_queue_item = types.MethodType(_hybrid_reopen_selected, app)
    app.skip_selected_queue_items = types.MethodType(_hybrid_skip_selected, app)
    app.clear_download_queue = types.MethodType(_hybrid_clear_queue, app)
    app._close_all_captcha_windows = types.MethodType(_hybrid_close_all, app)
    app._open_log_file = types.MethodType(_hybrid_open_log, app)
    app._redraw_dl_tree = types.MethodType(_smooth_redraw_dl_tree, app)
    app._on_app_close = types.MethodType(_hybrid_on_close, app)
    # Отключаем старый Win32-опросник (в гибриде всё идёт через HTTP-мост)
    app._poll_stealth_windows = types.MethodType(lambda _self: None, app)

    # Скрываем устаревшие v1-переключатели, которые в Hybrid v2 не нужны (иначе путают)
    for _dead_w in getattr(app, "_smm_v1_only_widgets", ()):
        try:
            _dead_w.pack_forget()
        except Exception:
            pass

    try:
        app.root.protocol("WM_DELETE_WINDOW", app._on_app_close)
    except Exception:
        pass

    # Обновляем подсказку на вкладке «Капчи»
    lbl_empty = getattr(app, "lbl_captcha_empty", None)
    if lbl_empty is not None:
        try:
            iso_on = bool(getattr(app, "var_stealth_mode", None) and app.var_stealth_mode.get())
            lbl_empty.configure(
                text=(
                    "Режим изолированного 2-го рабочего стола активен!\n\n"
                    "Твой основной Vivaldi и фокус на рабочем столе №1 полностью изолированы.\n"
                    "Воркер запускается на Столе #2 при старте скачивания и автоматически\n"
                    "удаляет и браузер, и сам Стол #2 при закрытии программы (включая крестик / cmd)."
                    if iso_on
                    else "Обычный режим (без 2-го рабочего стола): воркер запускается в свёрнутом окне на этом экране."
                )
            )
        except Exception:
            pass

    # Отслеживание реальных файлов Gopeed/Vivaldi в Downloads + МГНОВЕННАЯ автоустановка готовых архивов
    _dl_probe_state: dict[str, Any] = {
        "last_scan": 0.0,
        "seen_file_mods": set(),
        "stability": {},       # path_str -> (size, mtime_ns, stable_since_mono)
        "installing": set(),   # mod_ids currently being installed by our worker
        "validating": set(),   # mod_ids currently undergoing background integrity check
        "invalid_sig": {},     # path_str -> (size, mtime_ns) already checked incomplete
        "gopeed_alive_ts": 0.0,
        "gopeed_alive_val": True,
        "worker_restart_at": 0.0,
        "worker_restarting": False,
    }
    _gopeed_temp_exts = (".gpd", ".gopeed")
    _browser_temp_exts = (".crdownload", ".part", ".tmp", ".download")
    _arc_exts = (".zip", ".rar", ".7z")

    def _is_gopeed_process_alive(now: float) -> bool:
        if os.name != "nt":
            return True
        if (now - _dl_probe_state["gopeed_alive_ts"]) < 4.5:
            return bool(_dl_probe_state["gopeed_alive_val"])
        alive = True
        try:
            import subprocess
            res = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq gopeed.exe", "/NH"],
                capture_output=True,
                text=True,
                timeout=2,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            alive = "gopeed.exe" in (res.stdout or "").lower()
        except Exception:
            alive = True
        _dl_probe_state["gopeed_alive_ts"] = now
        _dl_probe_state["gopeed_alive_val"] = alive
        return alive

    def _expected_filename_stem(url: str) -> str:
        if not url:
            return ""
        try:
            parsed = urllib.parse.urlparse(url)
            qs = urllib.parse.parse_qs(parsed.query)
            rcd = (qs.get("response-content-disposition") or [""])[0]
            if rcd:
                m = re.search(r'filename\s*=\s*"?([^";]+)"?', rcd)
                if m:
                    return Path(urllib.parse.unquote(m.group(1).strip())).stem.lower()
            p_name = Path(urllib.parse.unquote(parsed.path)).name
            if p_name and len(p_name) >= 6:
                return Path(p_name).stem.lower()
        except Exception:
            pass
        return ""

    def _is_archive_complete_and_valid(fp: Path) -> tuple[bool, str]:
        """Проверяет, что Gopeed реально ДОКАЧАЛ файл (а не просто зарезервировал 900 МБ на диске).
        Возвращает (is_ready, kind: 'ok'|'no_file'|'downloading')."""
        try:
            st = fp.stat()
        except OSError:
            return False, "downloading"
        sz = st.st_size
        if sz == 0:
            return False, "downloading"
        if sz <= 2048:
            try:
                sample = fp.read_bytes()
            except OSError:
                return False, "downloading"
            low_txt = sample.decode("utf-8", errors="ignore").strip().lower()
            if "no file" in low_txt or "<html" in low_txt or "<!doctype" in low_txt or not sample.startswith((b"PK", b"Rar!", b"7z\xbc\xaf")):
                return False, "no_file"

        suf = fp.suffix.lower()
        if suf == ".zip":
            return (True, "ok") if core.test_archive_integrity(fp) else (False, "downloading")

        # Для .rar / .7z проверяем полную целостность (а не только первые 8 байт предвыделенного файла!)
        try:
            with fp.open("rb") as fh:
                head = fh.read(8)
            if suf == ".rar" and not head.startswith(b"Rar!"):
                return False, "downloading"
            if suf == ".7z" and not head.startswith(b"7z\xbc\xaf\x27\x1c"):
                return False, "downloading"
            if core.test_archive_integrity(fp):
                return True, "ok"
            return False, "downloading"
        except OSError:
            return False, "downloading"

    def _install_external_archive_immediately(job_obj: core.BridgeJob, arc_path: Path, mb: float) -> None:
        mid = job_obj.mod_id
        pkey_resolved = str(arc_path.resolve())
        _dl_probe_state["installing"].add(mid)
        installing_paths.add(pkey_resolved)
        _refresh_runtime_cfg()
        bridge.update_external_download_progress(mid, f"⚙ Устанавливаю ({mb:.1f} МБ)...", state="installing")

        def _worker() -> None:
            try:
                info = _on_archive_ready(job_obj, arc_path)
                bridge.mark_done(mid)
                logger.event("installer", "gopeed_instant_install_ok", mod_id=mid, file=arc_path.name, name=info.get("name", ""))
            except Exception as exc:
                logger.exception("installer", "gopeed_instant_install_err", exc, mod_id=mid, file=arc_path.name)
                bridge.report_error(mid, error=f"Ошибка установки: {str(exc)[:80]}", not_found=False)
            finally:
                _dl_probe_state["installing"].discard(mid)
                installing_paths.discard(pkey_resolved)

        threading.Thread(target=_worker, name=f"SMM-Install-{mid}", daemon=True).start()

    def _fast_archive_headers_ok(fp: Path) -> bool:
        """Быстрая (<3 мс) проверка заголовков перед фоновой полной проверкой целостности."""
        try:
            suf = fp.suffix.lower()
            if suf == ".zip":
                if not zipfile.is_zipfile(fp):
                    return False
                with zipfile.ZipFile(fp, "r") as zf:
                    infos = zf.infolist()
                    if not infos:
                        return False
                    with fp.open("rb") as raw:
                        for info in infos:
                            raw.seek(info.header_offset)
                            if raw.read(4) != b"PK\x03\x04":
                                return False
                return True
            with fp.open("rb") as fh:
                head = fh.read(8)
            if suf == ".rar":
                return head.startswith(b"Rar!")
            if suf == ".7z":
                return head.startswith(b"7z\xbc\xaf\x27\x1c")
            return True
        except Exception:
            return False

    def _validate_then_install_async(job_obj: core.BridgeJob, arc_path: Path, sz: int, mtime_ns: int, mb: float) -> None:
        mid = job_obj.mod_id
        pkey = str(arc_path)
        _dl_probe_state["validating"].add(mid)

        def _bg() -> None:
            try:
                ready, kind = _is_archive_complete_and_valid(arc_path)
                if ready:
                    _dl_probe_state["stability"].pop(pkey, None)
                    _dl_probe_state["invalid_sig"].pop(pkey, None)
                    _install_external_archive_immediately(job_obj, arc_path, mb)
                elif kind == "downloading":
                    _dl_probe_state["invalid_sig"][pkey] = (sz, mtime_ns)
            finally:
                _dl_probe_state["validating"].discard(mid)

        threading.Thread(target=_bg, name=f"SMM-Val-{mid}", daemon=True).start()

    def _probe_external_downloads() -> None:
        snap = bridge.snapshot()

        def _is_watchable_gopeed_job(j: dict[str, Any]) -> bool:
            st = j["state"]
            if st == "downloading":
                return not (j.get("download_url") or "").startswith("http_python")
            if st == "error":
                txt = j.get("status_text") or ""
                mid_j = str(j.get("mod_id") or "")
                return (
                    ("Gopeed" in txt)
                    or (mid_j in _dl_probe_state["seen_file_mods"])
                    or (bool(j.get("download_url")) and not str(j.get("download_url")).startswith("http_python"))
                )
            return False

        watched_jobs = [j for j in snap if _is_watchable_gopeed_job(j)]
        if bridge.download_mode != "gopeed" and not watched_jobs:
            return
        now = time.monotonic()
        if (now - _dl_probe_state["last_scan"]) < 1.2:
            return
        _dl_probe_state["last_scan"] = now

        raw_dir = app.var_downloads_dir.get().strip()
        dl_folder = Path(raw_dir) if raw_dir else None
        files_info: list[tuple[Path, str, int, int]] = []
        if dl_folder and dl_folder.is_dir():
            try:
                for fp in dl_folder.iterdir():
                    if fp.is_file():
                        try:
                            st = fp.stat()
                            files_info.append((fp, fp.name, st.st_size, st.st_mtime_ns))
                        except OSError:
                            continue
            except OSError:
                pass

        dm_open = bool(dm_clicker and getattr(dm_clicker, "has_open_dm_dialog", lambda: False)())
        stab_map: dict[str, tuple[int, int, float]] = _dl_probe_state["stability"]

        for j_pub in watched_jobs:
            mid = j_pub["mod_id"]
            if mid in _dl_probe_state["installing"] or mid in _dl_probe_state["validating"]:
                continue
            job_obj = bridge.get_job(mid)
            if not job_obj:
                continue

            was_errored = (j_pub["state"] == "error")
            exp_stem = _expected_filename_stem(job_obj.download_url)
            matched = [
                row for row in files_info
                if mid in row[1] or (exp_stem and exp_stem in row[1].lower())
            ]
            if matched:
                _dl_probe_state["seen_file_mods"].add(mid)
                matched.sort(key=lambda r: r[3], reverse=True)
                matched_names_low = {r[1].lower() for r in matched}
                gpd_hits = [r for r in matched if r[1].lower().endswith(_gopeed_temp_exts)]
                br_hits = [r for r in matched if r[1].lower().endswith(_browser_temp_exts)]
                arc_hits = [r for r in matched if Path(r[1]).suffix.lower() in _arc_exts]

                handled = False
                for fp, fn, sz, mtime_ns in arc_hits:
                    fn_low = fn.lower()
                    stem_low = fp.stem.lower()
                    has_gpd_for_arc = any(
                        (fn_low + ext) in matched_names_low or (stem_low + ext) in matched_names_low
                        for ext in _gopeed_temp_exts
                    )
                    has_br_for_arc = any(
                        (fn_low + ext) in matched_names_low or (stem_low + ext) in matched_names_low
                        for ext in _browser_temp_exts
                    )
                    if has_gpd_for_arc:
                        mb = sz / (1024 * 1024)
                        bridge.update_external_download_progress(mid, f"⬇ Качает Gopeed ({mb:.1f} МБ)...", state="downloading")
                        handled = True
                        break
                    if has_br_for_arc:
                        mb = sz / (1024 * 1024)
                        bridge.update_external_download_progress(mid, f"⬇ Качает Vivaldi ({mb:.1f} МБ)...", state="downloading")
                        handled = True
                        break

                    mb = sz / (1024 * 1024)
                    pkey = str(fp)
                    prev = stab_map.get(pkey)
                    if prev is None or prev[0] != sz or prev[1] != mtime_ns:
                        stab_map[pkey] = (sz, mtime_ns, now)
                        _dl_probe_state["invalid_sig"].pop(pkey, None)
                        bridge.update_external_download_progress(mid, f"⬇ Качает Gopeed ({mb:.1f} МБ)...", state="downloading")
                        handled = True
                        break

                    stable_sec = now - prev[2]
                    if stable_sec < 1.8:
                        if not was_errored:
                            bridge.update_external_download_progress(mid, f"⬇ Качает Gopeed ({mb:.1f} МБ)...")
                        handled = True
                        break

                    if sz <= 2048:
                        ready, kind = _is_archive_complete_and_valid(fp)
                        if kind == "no_file" and stable_sec >= 2.5:
                            logger.event("installer", "gopeed_no_file_deleted", level="WARNING", mod_id=mid, file=fp.name, size=sz)
                            try:
                                fp.unlink(missing_ok=True)
                            except OSError:
                                pass
                            stab_map.pop(pkey, None)
                            bridge.update_external_download_progress(mid, "✕ Удалён на ModsBase", state="skipped")
                            handled = True
                            break

                    if _dl_probe_state["invalid_sig"].get(pkey) != (sz, mtime_ns) and _fast_archive_headers_ok(fp):
                        _validate_then_install_async(job_obj, fp, sz, mtime_ns, mb)
                        handled = True
                        break

                    # Файл предвыделен/неполон — помечаем как остановленный, НО продолжаем следить, если нажмут Продолжить!
                    stall_sec = 180.0 if _is_gopeed_process_alive(now) else 45.0
                    if not was_errored and stable_sec >= stall_sec:
                        logger.event(
                            "ui_status",
                            "gopeed_file_stalled",
                            level="WARNING",
                            mod_id=mid,
                            file=fp.name,
                            size=sz,
                            frozen_sec=round(stable_sec, 1),
                        )
                        bridge.update_external_download_progress(
                            mid,
                            f"⚠ Остановлено Gopeed ({mb:.1f} МБ, 2x)",
                            state="error",
                        )
                        handled = True
                        break

                if handled:
                    continue

                if gpd_hits:
                    sz_disp = gpd_hits[0][2]
                    mb = sz_disp / (1024 * 1024)
                    bridge.update_external_download_progress(mid, f"⬇ Качает Gopeed ({mb:.1f} МБ)...", state="downloading")
                    continue
                if br_hits:
                    mb = br_hits[0][2] / (1024 * 1024)
                    bridge.update_external_download_progress(mid, f"⬇ Качает Vivaldi ({mb:.1f} МБ)...", state="downloading")
                    continue
                if arc_hits and not was_errored:
                    mb = arc_hits[0][2] / (1024 * 1024)
                    bridge.update_external_download_progress(mid, f"⬇ Качает Gopeed ({mb:.1f} МБ)...")
                continue

            # Если прошло >30с с момента отправки в Gopeed, файла в Downloads нет и диалог Gopeed не открыт — пробуем заново!
            age = now - (job_obj.claimed_at or job_obj.last_heartbeat or now)
            if (
                not was_errored
                and mid not in _dl_probe_state["seen_file_mods"]
                and not dm_open
                and age >= 30.0
                and "Не началось" not in job_obj.status_text
            ):
                logger.event(
                    "ui_status",
                    "gopeed_stall_detected",
                    level="WARNING",
                    mod_id=mid,
                    wait_sec=round(age, 1),
                    prev_text=job_obj.status_text,
                )
                bridge.retry_stalled_gopeed(mid, max_retries=2)

    # Периодическая синхронизация статусов из BridgeServer в таблицу dl_tree (каждые 400мс)
    def _sync_bridge_to_ui() -> None:
        if getattr(app, "_app_closing", False):
            return
        try:
            if not app.root.winfo_exists():
                return
        except Exception:
            return

        _refresh_runtime_cfg()
        _probe_external_downloads()
        snap = bridge.snapshot()
        if snap and app.dl_queue:
            by_id = {j["mod_id"]: j for j in snap}
            changed = False
            for it in app.dl_queue:
                mid = str(it["id"])
                j = by_id.get(mid)
                if not j:
                    continue
                old_st = it.get("state")
                old_txt = it.get("status")
                if old_st != j["state"] or old_txt != j["status_text"]:
                    it["state"] = j["state"]
                    it["status"] = j["status_text"]
                    changed = True
                    logger.event(
                        "ui_status",
                        "row_changed",
                        mod_id=mid,
                        old_state=old_st,
                        new_state=j["state"],
                        old_text=old_txt,
                        new_text=j["status_text"],
                    )
            if changed:
                app._redraw_dl_tree()

        # Обновляем счётчик на вкладке и шапке
        active_n = sum(1 for j in snap if j["state"] in ("resolving", "captcha", "downloading", "installing"))
        cap_n = sum(1 for j in snap if j["state"] == "captcha")
        dl_n = sum(1 for j in snap if j["state"] in ("downloading", "installing"))
        q_n = sum(1 for j in snap if j["state"] == "queued")
        mode_lbl = "Gopeed" if bridge.download_mode == "gopeed" else "Python"
        try:
            tab_title = f"  🛡 Мост ({active_n})  "
            if app.notebook.tab(app.tab_captchas, "text") != tab_title:
                app.notebook.tab(app.tab_captchas, text=tab_title)
            info_txt = f"Вкладок Vivaldi: {bridge.ext_active_tabs}  |  Капч: {cap_n}  |  Качается ({mode_lbl}): {dl_n}  |  В очереди: {q_n}"
            if app.var_captcha_board_info.get() != info_txt:
                app.var_captcha_board_info.set(info_txt)
        except Exception:
            pass

        # Сторож очереди: если воркер упал/закрылся, а в очереди остались задачи и нет активных загрузок — перезапускаем воркер
        if (
            worker_desktop is not None
            and (q_n > 0 or active_n > dl_n)
            and dl_n == 0
            and not worker_desktop.is_running
            and not getattr(app, "_smm_ping_in_flight", False)
            and not _dl_probe_state["worker_restarting"]
            and (time.monotonic() - float(_dl_probe_state["worker_restart_at"])) >= 5.0
        ):
            _dl_probe_state["worker_restarting"] = True
            _dl_probe_state["worker_restart_at"] = time.monotonic()
            bridge.set_worker_ready(False)
            bridge.requeue_stranded_jobs()

            def _restart_worker_bg() -> None:
                try:
                    ok = worker_desktop.ensure_started()
                    if not getattr(app, "_app_closing", False):
                        bridge.set_worker_ready(bool(ok))
                finally:
                    _dl_probe_state["worker_restarting"] = False

            threading.Thread(target=_restart_worker_bg, name="SMM-AutoRestartWorker2", daemon=True).start()

        app.root.after(400, _sync_bridge_to_ui)

    app.root.after(400, _sync_bridge_to_ui)
    return bridge, logger


def _build_or_update_header(
    app: object,
    p: dict[str, str],
    bridge: HybridBridgeServer | None,
    logger: core.SMMLogger | None,
) -> None:
    root: tk.Tk = getattr(app, "root")
    notebook = getattr(app, "notebook", None)
    if notebook is None:
        return

    refs = getattr(app, "_smm_hdr_refs", None)
    if refs is not None:
        try:
            refs["hdr"].configure(background=p["bg_header"])
            refs["inner"].configure(background=p["bg_header"])
            refs["brand"].configure(background=p["bg_header"], foreground=p["accent_bright"])
            refs["sub"].configure(background=p["bg_header"], foreground=p["fg_main"])
            refs["line"].configure(background=p["accent_bright"])
            refs["btn_theme"].configure(text=f"🎨 {p['title']}")
            if not refs["busy"]:
                refs["pill"].configure(background=p["bg_elevated"], foreground=p["accent_bright"])
            else:
                refs["pill"].configure(background=p["accent"], foreground="#FFFFFF")
        except Exception:
            pass
        return

    hdr = tk.Frame(root, background=p["bg_header"], height=42)
    hdr.pack(fill="x", side="top", before=notebook)
    hdr.pack_propagate(False)

    inner = tk.Frame(hdr, background=p["bg_header"])
    inner.pack(fill="both", expand=True, padx=14)

    brand = tk.Label(inner, text="✦ STELLARIS", background=p["bg_header"], foreground=p["accent_bright"], font=("Segoe UI", 11, "bold"))
    brand.pack(side="left", pady=6)

    sub = tk.Label(inner, text="  HYBRID MOD MANAGER v2", background=p["bg_header"], foreground=p["fg_main"], font=("Segoe UI", 10))
    sub.pack(side="left", pady=6)

    pill_lbl = tk.Label(inner, text="● ГОТОВ", background=p["bg_elevated"], foreground=p["accent_bright"], font=("Segoe UI", 8, "bold"), padx=10, pady=3)
    pill_lbl.pack(side="right", pady=8)

    def _cycle_palette() -> None:
        cur = getattr(app, "_smm_theme_name", "everforest")
        idx = THEME_ORDER.index(cur) if cur in THEME_ORDER else 0
        nxt = THEME_ORDER[(idx + 1) % len(THEME_ORDER)]
        _apply_palette_now(app, nxt, save=True)

    def _tip(widget: object, text: str) -> None:
        fn = getattr(app, "_smm_attach_tooltip", None)
        if callable(fn):
            try:
                fn(widget, text)
            except Exception:
                pass

    btn_theme = ttk.Button(inner, text=f"🎨 {p['title']}", style="Header.TButton", command=_cycle_palette, cursor="hand2")
    btn_theme.pack(side="right", padx=(0, 8), pady=8)
    _tip(btn_theme, "Переключить цветовую тему интерфейса по кругу (Лесной / Океан / Янтарь / Графит).")

    btn_log_v2 = None
    if logger is not None:
        btn_log_v2 = ttk.Button(
            inner,
            text="📄 Лог v2",
            style="Header.TButton",
            command=lambda: _open_path_os(logger.log_dir),
            cursor="hand2",
        )
        btn_log_v2.pack(side="right", padx=(0, 8), pady=8)
        _tip(btn_log_v2, "Открыть папку со структурированными логами Hybrid v2 (smm.log / события JSONL).")

    btn_dl_mode = None
    if bridge is not None:
        def _dl_mode_label() -> str:
            return "⬇ Gopeed" if bridge.download_mode == "gopeed" else "⬇ Python"

        btn_dl_mode = ttk.Button(inner, text=_dl_mode_label(), style="Header.TButton", cursor="hand2")

        def _toggle_dl_mode() -> None:
            nxt = "python" if bridge.download_mode == "gopeed" else "gopeed"
            bridge.set_download_mode(nxt)
            btn_dl_mode.configure(text=_dl_mode_label())
            cfg = getattr(app, "config", None)
            if isinstance(cfg, dict):
                cfg["hybrid_dl_mode"] = nxt
                save_fn = getattr(app, "save_config", None)
                if callable(save_fn):
                    try:
                        save_fn()
                    except Exception:
                        pass

        btn_dl_mode.configure(command=_toggle_dl_mode)
        btn_dl_mode.pack(side="right", padx=(0, 8), pady=8)
        _tip(
            btn_dl_mode,
            "Способ скачивания после капчи:\n"
            "• ⬇ Gopeed — перехват в менеджер загрузок Gopeed\n"
            "• ⬇ Python — прямое скачивание встроенным загрузчиком (16 потоков)",
        )

    dm_c = getattr(app, "_smm_dm_clicker", None)
    chk_dm = None
    if dm_c is not None:
        cfg = getattr(app, "config", None)
        init_dm = bool(cfg.get("auto_confirm_dm", True)) if isinstance(cfg, dict) else True
        var_dm = tk.BooleanVar(value=init_dm)
        setattr(app, "var_auto_confirm_dm", var_dm)

        def _on_toggle_dm() -> None:
            val = bool(var_dm.get())
            try:
                dm_c.set_enabled(val)
            except Exception:
                pass
            if isinstance(cfg, dict):
                cfg["auto_confirm_dm"] = val
                save_fn = getattr(app, "save_config", None)
                if callable(save_fn):
                    try:
                        save_fn()
                    except Exception:
                        pass

        chk_dm = ttk.Checkbutton(
            inner,
            text="Авто-клик Gopeed",
            variable=var_dm,
            command=_on_toggle_dm,
            style="Header.TCheckbutton",
            cursor="hand2",
        )
        chk_dm.pack(side="right", padx=(0, 10), pady=8)
        _tip(chk_dm, "Автоматически нажимать подтверждение «Скачать / Download» во всплывающем окне Gopeed.")

    wd_btn_ref = getattr(app, "_smm_worker_desktop", None)
    if wd_btn_ref is not None:
        btn_focus_wd = ttk.Button(
            inner,
            text="🖥 Капчи",
            style="Header.TButton",
            command=lambda: wd_btn_ref.focus_worker_desktop(),
            cursor="hand2",
        )
        btn_focus_wd.pack(side="right", padx=(0, 8), pady=8)
        _tip(btn_focus_wd, "Открыть окно браузера с капчами (переключиться на Стол #2 или развернуть воркер).")

    ext_lbl = tk.Label(
        inner,
        text="○ Vivaldi: ожидание...",
        background=p["bg_elevated"],
        foreground=p["tag_warn"],
        font=("Segoe UI", 8, "bold"),
        padx=9,
        pady=3,
    )
    ext_lbl.pack(side="right", padx=(0, 10), pady=8)
    _tip(ext_lbl, "Статус фонового воркера Vivaldi и соединения с расширением моста.")
    _tip(pill_lbl, "Текущее состояние очереди скачивания (● ГОТОВ или ● В РАБОТЕ).")

    line = tk.Frame(root, background=p["accent_bright"], height=2)
    line.pack(fill="x", side="top", before=notebook)

    refs = {
        "hdr": hdr, "inner": inner, "brand": brand, "sub": sub,
        "pill": pill_lbl, "btn_theme": btn_theme, "btn_log_v2": btn_log_v2,
        "btn_dl_mode": btn_dl_mode, "chk_dm": chk_dm, "ext_lbl": ext_lbl,
        "line": line, "busy": False, "txt": "● ГОТОВ", "ext_txt": "",
    }
    setattr(app, "_smm_hdr_refs", refs)

    def _poll_header() -> None:
        if getattr(app, "_app_closing", False):
            return
        try:
            if not root.winfo_exists():
                return
        except Exception:
            return

        cur_p = THEMES.get(getattr(app, "_smm_theme_name", "everforest"), THEMES["everforest"])
        wd = getattr(app, "_smm_worker_desktop", None)
        if bridge is not None:
            conn = bridge.is_extension_connected()
            if wd is not None:
                if not wd.is_running:
                    ext_txt = "🖥 Стол #2: готов"
                    ext_col = cur_p["fg_muted"]
                elif conn:
                    ext_txt = f"● {wd.status_label} (вкл: {bridge.ext_active_tabs})"
                    ext_col = cur_p["tag_done"]
                else:
                    ext_txt = f"⏳ {wd.status_label}..."
                    ext_col = cur_p["tag_warn"]
            else:
                ext_txt = f"● Vivaldi OK (вкладок: {bridge.ext_active_tabs})" if conn else "○ Vivaldi: обнови ↻"
                ext_col = cur_p["tag_done"] if conn else cur_p["tag_warn"]
            if ext_txt != refs["ext_txt"]:
                refs["ext_txt"] = ext_txt
                if logger is not None:
                    logger.event("ui_status", "header_worker_badge", text=ext_txt)
                try:
                    ext_lbl.configure(text=ext_txt, foreground=ext_col, background=cur_p["bg_elevated"])
                except Exception:
                    pass

            snap = bridge.snapshot()
            active_cnt = sum(1 for j in snap if j["state"] in ("queued", "resolving", "captcha", "downloading", "installing"))
        else:
            active_cnt = 0

        is_busy = bool(getattr(app, "is_busy", False)) or active_cnt > 0
        new_txt = (f"◉ В РАБОТЕ ({active_cnt})" if active_cnt else "◉ УСТАНОВКА...") if is_busy else "● ГОТОВ"
        if new_txt != refs["txt"]:
            refs["txt"] = new_txt
            refs["busy"] = is_busy
            try:
                if is_busy:
                    pill_lbl.configure(text=new_txt, foreground="#FFFFFF", background=cur_p["accent"])
                else:
                    pill_lbl.configure(text=new_txt, foreground=cur_p["accent_bright"], background=cur_p["bg_elevated"])
            except Exception:
                pass

        root.after(1000, _poll_header)

    root.after(500, _poll_header)


def _apply_palette_now(app: object, theme_key: str, save: bool = False) -> None:
    if theme_key not in THEMES:
        theme_key = "everforest"
    p = THEMES[theme_key]
    setattr(app, "_smm_theme_name", theme_key)

    root: tk.Tk = getattr(app, "root")
    img_store: list[tk.PhotoImage] = getattr(app, "_smm_theme_images", None) or []
    setattr(app, "_smm_theme_images", img_store)

    root.configure(background=p["bg_root"])
    _configure_styles(root, p, theme_key, img_store)
    _build_or_update_header(
        app,
        p,
        getattr(app, "_smm_hybrid_bridge", None),
        getattr(app, "_smm_hybrid_logger", None),
    )
    _walk_and_restyle(root, p, inside_panel=False)

    tree = getattr(app, "tree", None)
    if tree is not None:
        try:
            tree.tag_configure("warn", foreground=p["tag_warn"])
            tree.tag_configure("disabled", foreground=p["tag_skip"])
        except Exception:
            pass

    dl_tree = getattr(app, "dl_tree", None)
    if dl_tree is not None:
        try:
            dl_tree.tag_configure("done", foreground=p["tag_done"])
            dl_tree.tag_configure("wait", foreground=p["tag_wait"])
            dl_tree.tag_configure("skip", foreground=p["tag_skip"])
            dl_tree.tag_configure("err", foreground=p["tag_err"])
        except Exception:
            pass

    for attr_name, fg_key in (("captcha_canvas", None), ("captcha_inner", None), ("lbl_captcha_empty", "fg_muted")):
        wgt = getattr(app, attr_name, None)
        if wgt is not None:
            try:
                if attr_name == "captcha_canvas":
                    wgt.configure(background=p["bg_input"], highlightthickness=1, highlightbackground=p["border"])
                elif fg_key:
                    wgt.configure(background=p["bg_input"], foreground=p[fg_key], font=("Segoe UI", 10))
                else:
                    wgt.configure(background=p["bg_input"])
            except Exception:
                pass

    _apply_win_titlebar(root, p)
    if save:
        cfg = getattr(app, "config", None)
        if isinstance(cfg, dict):
            cfg["ui_theme"] = theme_key
            save_fn = getattr(app, "save_config", None)
            if callable(save_fn):
                try:
                    save_fn()
                except Exception:
                    pass


def apply_theme(app: object) -> None:
    """Точка входа из stellaris_mod_manager.py: включает Hybrid Bridge v2 + быструю тему."""
    if getattr(app, "_smm_theme_applied", False):
        return
    root: tk.Tk = getattr(app, "root")
    try:
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        w = min(1240, max(1060, sw - 80))
        h = min(790, max(680, sh - 90))
        root.geometry(f"{w}x{h}")
        root.minsize(min(1060, w), min(660, h))
    except Exception:
        pass

    _attach_hybrid_engine(app)

    cfg = getattr(app, "config", None)
    saved_theme = cfg.get("ui_theme", "everforest") if isinstance(cfg, dict) else "everforest"
    if saved_theme not in THEMES:
        saved_theme = "everforest"
    _apply_palette_now(app, saved_theme, save=False)
    setattr(app, "_smm_theme_applied", True)


# ---------------------------------------------------------------------------
# 5. CLI: --setup, --hook, --unhook, standalone
# ---------------------------------------------------------------------------

def _build_hook_snippet() -> str:
    mod_name = Path(__file__).stem
    return (
        "        # [SMM-THEME-HOOK]\n"
        "        try:\n"
        f"            import {mod_name} as _smm_ui\n"
        "            _smm_ui.apply_theme(self)\n"
        "        except Exception:\n"
        "            pass\n"
    )


def _find_manager_path() -> Path | None:
    for p in (_THIS_DIR / "stellaris_mod_manager.py", Path.cwd() / "stellaris_mod_manager.py"):
        if p.is_file():
            return p
    return None


def _strip_existing_hook(text: str) -> str:
    return re.sub(
        r"        # \[SMM-THEME-HOOK\]\n(?:        .*\n){1,8}?        except Exception:\n            pass\n",
        "",
        text,
        count=1,
    )


def install_hook(base_dir: Path | None = None) -> int:
    target = (base_dir / "stellaris_mod_manager.py") if base_dir else _find_manager_path()
    if not target or not target.is_file():
        print("[ОШИБКА] Рядом не найден stellaris_mod_manager.py")
        return 1

    raw = target.read_bytes()
    eol = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8").replace("\r\n", "\n")
    snippet = _build_hook_snippet()

    if snippet in text:
        print(f"[SKIP] Hybrid v2 ({Path(__file__).name}) уже подключён к stellaris_mod_manager.py")
        return 0

    cleaned = _strip_existing_hook(text) if HOOK_MARKER in text else text
    anchor = "        self._build_ui()\n"
    if anchor not in cleaned:
        print("[ОШИБКА] Не найдена строка self._build_ui() в stellaris_mod_manager.py")
        return 2

    updated = cleaned.replace(anchor, anchor + snippet, 1)
    compile(updated, str(target), "exec")
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = target.with_name(f"{target.name}.bak_hybrid_{stamp}")
    bak.write_bytes(raw)
    target.write_bytes(updated.replace("\n", eol).encode("utf-8"))
    print(f"[OK] Hybrid v2 подключён к {target.name}. Бэкап: {bak.name}")
    return 0


def remove_hook(base_dir: Path | None = None) -> int:
    target = (base_dir / "stellaris_mod_manager.py") if base_dir else _find_manager_path()
    if not target or not target.is_file():
        print("[ОШИБКА] Рядом не найден stellaris_mod_manager.py")
        return 1
    raw = target.read_bytes()
    eol = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8").replace("\r\n", "\n")
    if HOOK_MARKER not in text:
        print("[SKIP] Подключение не найдено.")
        return 0
    updated = _strip_existing_hook(text)
    compile(updated, str(target), "exec")
    target.write_bytes(updated.replace("\n", eol).encode("utf-8"))
    print("[OK] Подключение удалено.")
    return 0


def run_full_setup(base_dir: Path | None = None) -> int:
    root_dir = (base_dir or _THIS_DIR).resolve()
    print(f"=== Установка Hybrid Bridge v2.2 (Второй рабочий стол) в {root_dir} ===")
    if fix_core_v2_docstring_warning(root_dir):
        print("[OK] Исправлен SyntaxWarning в smm_core_v2.py")
    bcfg = install_vivaldi_extension_v3(root_dir)
    print(f"[OK] Обновлён vivaldi_helper (резерв, порт 127.0.0.1:{bcfg['port']})")
    try:
        import smm_worker_desktop as _wd  # type: ignore

        wcfg = _wd.ensure_worker_extension(root_dir, port=_wd.WORKER_BRIDGE_PORT, download_mode="gopeed")
        print(f"[OK] Обновлён изолированный воркер _smm_worker_ext v{_wd.WORKER_EXT_VERSION} (порт 127.0.0.1:{wcfg['port']})")
        eres = _wd.sync_worker_extensions_from_main(root_dir)
        if eres["dirs"]:
            print(f"[OK] Перенесены расширения из основного Vivaldi ({len(eres['dirs'])} шт., Gopeed={eres['has_gopeed']}): {', '.join(eres['names'])}")
        else:
            print("[INFO] Дополнительные расширения в основном профиле Vivaldi не найдены (будет работать встроенная скачка).")
        try:
            import pyvda  # noqa: F401
            print("[OK] pyvda найден — будет использоваться Windows Virtual Desktop #2.")
        except (ImportError, OSError) as exc:
            print(f"[INFO] pyvda недоступен ({exc}) — будет использоваться скрытый Win32 рабочий стол.")
    except Exception as exc:
        print(f"[WARN] smm_worker_desktop.py не найден ({exc}) — используется режим основного браузера.")
    rc = install_hook(root_dir)
    if rc == 0:
        print("\nГотово! Запускай менеджер через Запуск.bat — основной Vivaldi больше вообще не трогается.")
    return rc


def launch_standalone() -> int:
    target = _find_manager_path()
    if not target:
        print("[ОШИБКА] Положи smm_hybrid_v2.py рядом со stellaris_mod_manager.py")
        return 1
    folder = str(target.parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import stellaris_mod_manager as smm

    root = tk.Tk()
    app = smm.StellarisModManagerApp(root)
    apply_theme(app)
    root.mainloop()
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--setup" in args:
        sys.exit(run_full_setup())
    elif "--hook" in args:
        sys.exit(install_hook())
    elif "--unhook" in args:
        sys.exit(remove_hook())
    else:
        sys.exit(launch_standalone())
