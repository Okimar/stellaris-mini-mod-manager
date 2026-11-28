(() => {
  if (window.__smmHelperV30) return;
  window.__smmHelperV30 = true;

  const host = (location.hostname || "").toLowerCase();
  const isSmods = host.endsWith("smods.ru");
  const isSkymods = host.endsWith("skymods.io");
  const isModsbase =
    host.endsWith("modsbase.com") ||
    host.endsWith("sharemods.com") ||
    host.endsWith("modsfile.com");

  const MAX_AUTO_RELOADS = 4;
  const FIRST_CLICK_DELAY_MS = 4500;
  const SECOND_CLICK_GAP_MS = 6000;
  const WAIT_BEFORE_RELOAD_MS = 19000;

  const pageLoadedAt = Date.now();
  let capFirstSeenAt = 0;
  let scrolledOnce = false;
  let lastUserActionAt = 0;
  let clickAttempt = 0;
  let clickInFlight = false;
  let lastClickAt = 0;
  let lastTag = "";
  let miniApplied = false;
  let formSubmitted = false;
  let formSubmittedAt = 0;
  let reloadScheduled = false;

  const CLICK_FLAG_KEY = "smm_click_flag_" + location.pathname;
  if (/smm_click=1/i.test(location.hash || "")) {
    try { sessionStorage.setItem(CLICK_FLAG_KEY, "1"); } catch {}
  } else if (/smm_click=0/i.test(location.hash || "")) {
    try { sessionStorage.setItem(CLICK_FLAG_KEY, "0"); } catch {}
  }
  const allowOsMouseFallback = (() => {
    try { return sessionStorage.getItem(CLICK_FLAG_KEY) === "1"; } catch { return false; }
  })();

  const RETRY_KEY = "smm_retry_" + location.pathname;
  function getRetryCount() {
    try { return parseInt(sessionStorage.getItem(RETRY_KEY) || "0", 10) || 0; } catch { return 0; }
  }
  function incRetryCount() {
    const next = getRetryCount() + 1;
    try { sessionStorage.setItem(RETRY_KEY, String(next)); } catch {}
    return next;
  }
  function resetRetryCount() {
    try { sessionStorage.removeItem(RETRY_KEY); } catch {}
  }

  ["pointerdown", "mousedown", "keydown"].forEach(ev => {
    window.addEventListener(ev, (e) => {
      if (e && e.isTrusted && !clickInFlight && Date.now() - lastClickAt > 800) {
        lastUserActionAt = Date.now();
      }
    }, { passive: true, capture: true });
  });

  function setTitleTag(tag, info = "") {
    const cleanInfo = String(info || "").replace(/[\[\]\r\n]/g, "").trim().slice(0, 48);
    const prefix = `[SMM:${tag}:${cleanInfo}]`;
    if (lastTag === prefix && document.title.startsWith(prefix)) return;
    lastTag = prefix;
    document.title = `${prefix} ${document.title.replace(/^\[SMM:[A-Z]+:[^\]]*\]\s*/i, "")}`;
  }

  function showBanner(text, bg = "#1d4ed8") {
    const mount = () => {
      if (!document.body) return;
      let el = document.getElementById("smm-helper-banner");
      if (!el) {
        el = document.createElement("div");
        el.id = "smm-helper-banner";
        Object.assign(el.style, {
          position: "fixed", top: "0", left: "0", right: "0", zIndex: "2147483647",
          padding: "5px 8px", fontFamily: "Segoe UI, Arial, sans-serif",
          fontSize: "12px", fontWeight: "600", color: "#ffffff", textAlign: "center",
          boxShadow: "0 2px 6px rgba(0,0,0,0.25)", pointerEvents: "none"
        });
        document.body.appendChild(el);
      }
      el.style.background = bg;
      el.textContent = text;
    };
    if (document.body) mount();
    else document.addEventListener("DOMContentLoaded", mount, { once: true });
  }

  function getWorkshopId() {
    const hashM = (location.hash || "").match(/smm_id=(\d+)/i);
    if (hashM) return hashM[1];
    const q = new URLSearchParams(location.search);
    for (const k of ["s", "q", "id"]) {
      const v = (q.get(k) || "").trim();
      if (/^\d{6,12}$/.test(v)) return v;
    }
    return "";
  }

  function clickOrGo(el) {
    if (!el) return false;
    if (el.tagName === "A") {
      el.removeAttribute("target");
    }
    el.click();
    return true;
  }

  function showNavOverlay(siteName) {
    if (document.getElementById("smm-nav-overlay")) return;
    const overlay = document.createElement("div");
    overlay.id = "smm-nav-overlay";
    overlay.style.cssText =
      "position:fixed; top:0; left:0; width:100vw; height:100vh; background:#f8fafc; z-index:2147483646; display:flex; flex-direction:column; align-items:center; justify-content:center; font-family:'Segoe UI', Arial, sans-serif; text-align:center; padding:20px; box-sizing:border-box;";
    overlay.innerHTML = `<div style="width:42px; height:42px; border:4px solid #cbd5e1; border-top-color:#0284c7; border-radius:50%; margin-bottom:16px;"></div>
    <h3 style="color:#0f172a; margin:0 0 8px 0; font-size:15px; font-weight:600;">⏳ Переход: ${siteName}</h3>`;
    const mount = () => { if (document.body) document.body.appendChild(overlay); };
    if (document.body) mount();
    else document.addEventListener("DOMContentLoaded", mount, { once: true });
  }

  if (isSmods) {
    const wid = getWorkshopId();
    if (!wid) return;
    setTitleTag("NAV", "Smods.ru");
    showNavOverlay("stellaris.smods.ru");
    let acted = false;
    const timer = setInterval(() => {
      if (acted) return;
      const links = Array.from(document.querySelectorAll("a[href]")).filter(
        a => !a.closest("header, nav")
      );
      const dlBtn =
        links.find(a =>
          a.href.toLowerCase().includes("modsbase.com/") ||
          a.href.toLowerCase().includes("sharemods.com/")
        ) ||
        links.find(a => (a.textContent || "").trim().toLowerCase().includes("download"));
      if (dlBtn) {
        acted = true;
        clearInterval(timer);
        showBanner("➡ Переход на скачивание...", "#0f766e");
        clickOrGo(dlBtn);
        return;
      }
      if (location.search.includes("s=")) {
        const postLink = links.find(a => /\/archives\/\d+/i.test(a.href));
        if (postLink) {
          acted = true;
          clearInterval(timer);
          showBanner("➡ Открываю пост...", "#0369a1");
          clickOrGo(postLink);
          return;
        }
      }
      if (/0\s+search\s+results|nothing\s+found/i.test(document.body ? document.body.innerText : "")) {
        acted = true;
        clearInterval(timer);
        location.href = `https://beta.skymods.io/search?q=${encodeURIComponent(wid)}#smm_id=${wid}`;
      }
    }, 350);
    return;
  }

  if (isSkymods) {
    const wid = getWorkshopId();
    if (location.pathname === "/" && wid) {
      location.href = `https://beta.skymods.io/search?q=${encodeURIComponent(wid)}#smm_id=${wid}`;
      return;
    }
    setTitleTag("NAV", "Skymods");
    showNavOverlay("beta.skymods.io");
    let acted = false;
    const timer = setInterval(() => {
      if (acted) return;
      const links = Array.from(document.querySelectorAll("a[href]"));
      const hostLink = links.find(a =>
        a.href.toLowerCase().includes("modsbase.com/") ||
        a.href.toLowerCase().includes("sharemods.com/") ||
        a.href.toLowerCase().includes("/download")
      );
      if (hostLink) {
        acted = true;
        clearInterval(timer);
        clickOrGo(hostLink);
        return;
      }
      if (/nothing\s+found|0\s+found\s+for/i.test(document.body ? document.body.innerText : "")) {
        acted = true;
        clearInterval(timer);
        setTitleTag("NOTFOUND", wid || "mod");
        setTimeout(() => chrome.runtime.sendMessage({ type: "close_me" }), 1400);
        return;
      }
      if (location.pathname.startsWith("/search")) {
        const cardLink = links.find(a => {
          const h = (a.getAttribute("href") || "").toLowerCase();
          return (h.includes("/mod/") || h.includes("/game/")) && !h.includes("/search");
        });
        if (cardLink) {
          acted = true;
          clearInterval(timer);
          clickOrGo(cardLink);
        }
      }
    }, 400);
    return;
  }

  if (!isModsbase) return;

  const CAPTCHA_CONTAINER_SELECTOR =
    ".cf-turnstile, .g-recaptcha, .h-captcha, [data-sitekey], [id*='turnstile'], [class*='turnstile'], [id*='captcha'], [class*='captcha']";

  function findStep2Link() {
    const links = Array.from(document.querySelectorAll("a[href]"));
    const direct = links.find(a => {
      const h = a.href.toLowerCase();
      return (
        h.includes("obstorage.com/") ||
        h.includes("/cgi-bin/dl.cgi/") ||
        /\/d\/[a-z0-9]{10,}/i.test(h) ||
        /\.(zip|rar|7z)(\?|$)/i.test(h)
      );
    });
    if (direct) return direct;
    return (
      Array.from(document.querySelectorAll("a, button")).find(el =>
        /^download\s+file\b/i.test((el.textContent || "").trim())
      ) || null
    );
  }

  function findCaptchaTarget() {
    const dlBtn = document.getElementById("downloadbtn");
    const frames = document.querySelectorAll("iframe");
    for (let i = 0; i < frames.length; i++) {
      const f = frames[i];
      const src = (f.src || "").toLowerCase();
      const title = (f.title || "").toLowerCase();
      if (
        src.includes("cloudflare") ||
        src.includes("turnstile") ||
        src.includes("recaptcha") ||
        src.includes("hcaptcha") ||
        title.includes("cloudflare") ||
        title.includes("challenge") ||
        title.includes("captcha")
      ) {
        const r = f.getBoundingClientRect();
        if (r.width > 50 && r.height > 30) return f;
      }
    }

    const containers = Array.from(document.querySelectorAll(CAPTCHA_CONTAINER_SELECTOR));
    const respInput = document.querySelector(
      "input[name='cf-turnstile-response'], textarea[name='g-recaptcha-response'], textarea[name='h-captcha-response']"
    );
    if (respInput && respInput.parentElement && !containers.includes(respInput.parentElement)) {
      containers.push(respInput.parentElement);
    }

    for (const el of containers) {
      if (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SCRIPT") continue;
      if (dlBtn && el.contains(dlBtn)) continue;
      const innerDivs = Array.from(el.querySelectorAll("div"));
      for (const d of innerDivs) {
        if (dlBtn && d.contains(dlBtn)) continue;
        const dr = d.getBoundingClientRect();
        if (dr.width >= 200 && dr.width <= 340 && dr.height >= 45 && dr.height <= 95) {
          return d;
        }
      }
      const r = el.getBoundingClientRect();
      if (r.width >= 150 && r.height >= 40 && r.height <= 160) {
        return el;
      }
    }
    return null;
  }

  function hasCaptchaOnPage() {
    if (findCaptchaTarget()) return true;
    if (document.querySelector(CAPTCHA_CONTAINER_SELECTOR)) return true;
    if (
      document.querySelector(
        "input[name='cf-turnstile-response'], textarea[name='g-recaptcha-response'], textarea[name='h-captcha-response'], script[src*='turnstile'], script[src*='recaptcha'], script[src*='hcaptcha']"
      )
    ) {
      return true;
    }
    return false;
  }

  function getCaptchaToken() {
    let token = "";
    document
      .querySelectorAll(
        "input[name*='response'], textarea[name*='response'], input[name='cf-turnstile-response']"
      )
      .forEach(f => {
        if ((f.value || "").trim().length > 20) token = f.value.trim();
      });
    return token;
  }

  function scheduleReload(reason) {
    if (reloadScheduled) return;
    const attempt = incRetryCount();
    if (attempt > MAX_AUTO_RELOADS) {
      setTitleTag("CAPTCHA", "manual");
      showBanner(`👆 Не прошло за ${MAX_AUTO_RELOADS} попытки — нажми сам`, "#b91c1c");
      return;
    }
    reloadScheduled = true;
    setTitleTag("RETRY", `${attempt}/${MAX_AUTO_RELOADS}`);
    showBanner(`🔄 ${reason} — обновляю (${attempt}/${MAX_AUTO_RELOADS})...`, "#d97706");
    setTimeout(() => location.reload(), 1200);
  }

  function applySafeMiniMode() {
    if (!document.body || miniApplied) return;
    const btn =
      document.getElementById("downloadbtn") ||
      document.querySelector("button[type='submit'], input[type='submit']");
    const cap = findCaptchaTarget();
    if (hasCaptchaOnPage() && !cap) return;
    if (!cap && !btn) return;

    const keepLeaves = [];
    if (cap) keepLeaves.push(cap);
    if (btn) keepLeaves.push(btn);
    document.querySelectorAll(CAPTCHA_CONTAINER_SELECTOR).forEach(el => keepLeaves.push(el));

    const timerEl = document.querySelector("#countdown, .countdown, [id*='countdown']");
    if (timerEl && (timerEl.textContent || "").trim()) keepLeaves.push(timerEl);

    const keepAncestors = new Set();
    const markAncestors = node => {
      let cur = node;
      while (cur && cur !== document.documentElement) {
        keepAncestors.add(cur);
        cur = cur.parentElement;
      }
    };
    keepLeaves.forEach(markAncestors);
    const banner = document.getElementById("smm-helper-banner");
    if (banner) markAncestors(banner);

    document.querySelectorAll("body *").forEach(el => {
      if (el.tagName === "SCRIPT" || el.tagName === "STYLE" || el.tagName === "LINK") return;
      if (el.id === "smm-helper-banner") return;
      if (
        !keepAncestors.has(el) &&
        !keepLeaves.some(r => el === r || el.contains(r) || r.contains(el))
      ) {
        el.style.setProperty("display", "none", "important");
      }
    });

    const style = document.createElement("style");
    style.textContent = `
      html, body { background: #f8fafc !important; overflow: hidden !important; margin: 0 !important; padding: 30px 4px 4px 4px !important; text-align: center !important; }
      .cf-turnstile, [data-sitekey] { display: inline-block !important; width: auto !important; margin: 4px auto !important; }
      iframe[src*='cloudflare'], iframe[src*='turnstile'], iframe[title*='challenge'] { display:inline-block !important; visibility: visible !important; opacity: 1 !important; margin: 0 auto !important; min-width:300px; min-height:65px; }
      #downloadbtn { padding: 6px 16px !important; font-size: 13px !important; margin-top: 6px !important; display:inline-block !important; }
    `;
    document.head.appendChild(style);
    miniApplied = true;
    if (cap) {
      try { cap.scrollIntoView({ block: "center", behavior: "instant" }); } catch {}
    }
  }

  function triggerSilentClick(capTarget, attemptNum) {
    try { capTarget.scrollIntoView({ block: "center", behavior: "instant" }); } catch {}
    const r = capTarget.getBoundingClientRect();
    const vw = Math.max(1, Math.round(window.innerWidth));
    const vh = Math.max(1, Math.round(window.innerHeight));
    if (r.width < 150 || r.height < 40) return false;

    const boxLeft = r.width > 315 ? r.left + (r.width - 300) / 2 : r.left;
    const offsetX = attemptNum === 1 ? 28 : 32;
    const cx = Math.max(5, Math.min(vw - 5, Math.round(boxLeft + offsetX)));
    const cy = Math.max(5, Math.min(vh - 5, Math.round(r.top + r.height / 2)));

    clickAttempt = attemptNum;
    clickInFlight = true;
    lastClickAt = Date.now();
    showBanner(`🤖 Тихий клик #${attemptNum} (${cx}, ${cy})...`, "#7c3aed");

    try {
      chrome.runtime.sendMessage({ type: "cdp_click", x: cx, y: cy }, (resp) => {
        clickInFlight = false;
        const runtimeErr = chrome.runtime.lastError ? chrome.runtime.lastError.message : "";
        if (!runtimeErr && resp && resp.ok) {
          setTitleTag("CDP", `${attemptNum}@${resp.x},${resp.y}`);
          showBanner(`🤖 Клик #${attemptNum} выполнен, ждём ответ...`, "#7c3aed");
        } else {
          const errText = (resp && resp.error) || runtimeErr || "unknown";
          setTitleTag("CDPERR", errText.slice(0, 36));
          if (allowOsMouseFallback) {
            setTitleTag("CLICK", `${cx},${cy},${vw},${vh},${attemptNum}`);
            showBanner(`🤖 Резервный клик #${attemptNum} (${cx}, ${cy})...`, "#7c3aed");
          } else {
            showBanner("⚠ Обнови расширение (↻) в vivaldi://extensions", "#b91c1c");
          }
        }
      });
      return true;
    } catch (e) {
      clickInFlight = false;
      setTitleTag("CDPERR", String(e).slice(0, 36));
      return false;
    }
  }

  const loop = setInterval(() => {
    if (reloadScheduled) return;
    const bodyText = document.body ? document.body.innerText : "";

    const s2 = findStep2Link();
    if (s2) {
      clearInterval(loop);
      resetRetryCount();
      setTitleTag("DL", "mod");
      showBanner("⬇ Запуск загрузки...", "#15803d");
      clickOrGo(s2);
      setTimeout(() => chrome.runtime.sendMessage({ type: "close_me" }), 20000);
      return;
    }

    if (/wrong\s+captcha/i.test(bodyText)) {
      scheduleReload("Ошибка капчи");
      return;
    }

    if (formSubmitted && Date.now() - formSubmittedAt > 9000) {
      formSubmitted = false;
      scheduleReload("Ссылка не создалась");
      return;
    }

    applySafeMiniMode();

    const createBtn =
      document.getElementById("downloadbtn") ||
      Array.from(document.querySelectorAll("button, input[type='submit']")).find(el =>
        (el.textContent || el.value || "").toLowerCase().includes("create download")
      );
    const isBtnReady =
      createBtn &&
      createBtn.offsetWidth > 0 &&
      !createBtn.disabled &&
      !createBtn.classList.contains("disabled");

    const capTarget = findCaptchaTarget();
    const captchaPresent = hasCaptchaOnPage();
    const token = getCaptchaToken();

    if (token && isBtnReady) {
      if (!formSubmitted) {
        formSubmitted = true;
        formSubmittedAt = Date.now();
        resetRetryCount();
        setTitleTag("PASSED", "mod");
        showBanner("✅ Капча пройдена! Создаю ссылку...", "#15803d");
        setTimeout(() => createBtn.click(), 220);
      }
      return;
    }

    if (capTarget) {
      if (!capFirstSeenAt) capFirstSeenAt = Date.now();
      if (!scrolledOnce) {
        scrolledOnce = true;
        try { capTarget.scrollIntoView({ block: "center", behavior: "instant" }); } catch {}
      }

      const elapsed = Date.now() - capFirstSeenAt;
      const retries = getRetryCount();

      if (lastUserActionAt && Date.now() - lastUserActionAt < 8000) {
        setTitleTag("WAIT", "manual");
        showBanner("⏳ Ждём завершение проверки...", "#1d4ed8");
        return;
      }

      if (clickInFlight) return;

      // Попытка #1 через 4.5 сек (к этому времени либо прошло само, либо появилась галочка)
      if (clickAttempt === 0 && elapsed >= FIRST_CLICK_DELAY_MS) {
        triggerSilentClick(capTarget, 1);
        return;
      }

      // Попытка #2 через 6 сек после первой, если токен не пришёл
      if (clickAttempt === 1 && Date.now() - lastClickAt >= SECOND_CLICK_GAP_MS) {
        triggerSilentClick(capTarget, 2);
        return;
      }

      if (clickAttempt > 0 && Date.now() - lastClickAt < 5000) {
        return;
      }

      // Если за 19 сек (после 2 тихих кликов) проверка не прошла — обновляем страницу
      if (elapsed >= WAIT_BEFORE_RELOAD_MS) {
        if (retries < MAX_AUTO_RELOADS) {
          scheduleReload("Сбой / не прошла");
          return;
        }
        setTitleTag("CAPTCHA", "manual");
        showBanner(`👆 Не прошло за ${MAX_AUTO_RELOADS} попытки — нажми сам`, "#b91c1c");
        return;
      }

      const leftSec = Math.max(1, Math.ceil((WAIT_BEFORE_RELOAD_MS - elapsed) / 1000));
      const tryLabel = retries > 0 ? ` [${retries + 1}/${MAX_AUTO_RELOADS + 1}]` : "";
      setTitleTag("WAIT", `${leftSec}s`);
      showBanner(`⏳ Проверка Cloudflare (${leftSec}с)${tryLabel}...`, "#1d4ed8");
      return;
    }

    if (!captchaPresent && isBtnReady && Date.now() - pageLoadedAt > 2500) {
      if (!formSubmitted) {
        formSubmitted = true;
        formSubmittedAt = Date.now();
        setTitleTag("PASSED", "mod");
        showBanner("▶ Нажимаю Create download link...", "#0f766e");
        setTimeout(() => createBtn.click(), 200);
      }
      return;
    }

    if (captchaPresent && !capTarget && Date.now() - pageLoadedAt > 20000) {
      scheduleReload("Капча не прогрузилась");
      return;
    }

    setTitleTag("SHOW", "mod");
    showBanner("⏳ Загрузка капчи / таймера...", "#1d4ed8");
  }, 300);
})();
