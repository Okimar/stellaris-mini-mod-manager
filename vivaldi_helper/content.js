(() => {
  if (window.__smmHelperV38) return;
  window.__smmHelperV38 = true;

  const host = (location.hostname || "").toLowerCase();
  const isSmods = host.endsWith("smods.ru");
  const isSkymods = host.endsWith("skymods.io");
  const isModsbase =
    host.endsWith("modsbase.com") ||
    host.endsWith("sharemods.com") ||
    host.endsWith("modsfile.com");

  if (!isSmods && !isSkymods && !isModsbase) return;

  chrome.runtime.sendMessage({ type: "smm_who_am_i" }, (who) => {
    if (chrome.runtime.lastError || !who || !who.managed || !who.modId) {
      return;
    }
    runManagedHelper(String(who.modId), String(who.downloadMode || "gopeed"));
  });

  function runManagedHelper(modId, downloadMode = "python") {
    const pageLoadedAt = Date.now();
    let lastSentStatus = "";
    let lastHeartbeatAt = 0;
    let formSubmitted = false;
    let formSubmittedAt = 0;
    let handoffSent = false;
    let manualNoticeSent = false;

    function sendStatus(state, statusText) {
      const key = `${state}|${statusText}`;
      if (lastSentStatus === key) return;
      lastSentStatus = key;
      try {
        chrome.runtime.sendMessage({
          type: "smm_status",
          modId,
          state,
          status_text: statusText,
        });
      } catch {}
    }

    function sendHeartbeatIfDue() {
      const now = Date.now();
      if (now - lastHeartbeatAt >= 8000) {
        lastHeartbeatAt = now;
        try {
          chrome.runtime.sendMessage({ type: "smm_heartbeat", modId });
        } catch {}
      }
    }

    function sendLog(action, extra = {}) {
      try {
        chrome.runtime.sendMessage({ type: "smm_log", modId, action, extra });
      } catch {}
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
            padding: "6px 10px", fontFamily: "Segoe UI, Arial, sans-serif",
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

    function clickOrGo(el) {
      if (!el) return false;
      if (el.tagName === "A") {
        el.removeAttribute("target");
      }
      el.click();
      return true;
    }

    function isChallengePage() {
      const t = (document.title || "").toLowerCase();
      if (/just\s+a\s+moment|один\s+момент|attention\s+required/i.test(t)) return true;
      if (
        document.querySelector(
          "#challenge-running, #challenge-stage, #challenge-form, #turnstile-wrapper, .cf-browser-verification, iframe[src*='challenges.cloudflare.com']"
        )
      ) {
        return true;
      }
      const txt = document.body ? document.body.innerText : "";
      return /подтвердите,\s*что\s*вы\s*человек|проверка\s+безопасности\s+подключения|checking\s+if\s+the\s+site\s+connection\s+is\s+secure|verify\s+you\s+are\s+human/i.test(txt);
    }

    function waitManualChallenge(siteLabel) {
      if (!manualNoticeSent) {
        manualNoticeSent = true;
        try { chrome.runtime.sendMessage({ type: "smm_need_visible", site: siteLabel }); } catch {}
      }
      sendStatus("captcha", `👆 Пройди капчу вручную (${siteLabel})`);
      showBanner(`👆 Пройди проверку ${siteLabel} вручную — после прохождения загрузка продолжится сама`, "#b45309");
      sendHeartbeatIfDue();
    }

    // --- 1. Smods.ru ---
    if (isSmods) {
      let acted = false;
      sendStatus("resolving", "🔎 Поиск на smods.ru...");
      sendLog("visit_smods", { url: location.href });

      const timer = setInterval(() => {
        if (acted) return;
        if (isChallengePage()) {
          waitManualChallenge("smods.ru");
          return;
        }
        if (manualNoticeSent) {
          manualNoticeSent = false;
          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "smods.ru" }); } catch {}
        }

        const links = Array.from(document.querySelectorAll("a[href]")).filter(
          (a) => !a.closest("header, nav")
        );
        const dlBtn =
          links.find((a) =>
            a.href.toLowerCase().includes("modsbase.com/") ||
            a.href.toLowerCase().includes("sharemods.com/")
          ) ||
          links.find((a) => (a.textContent || "").trim().toLowerCase().includes("download"));

        if (dlBtn) {
          acted = true;
          clearInterval(timer);
          sendStatus("resolving", "➡ Переход на ModsBase...");
          showBanner("➡ Переход на ModsBase...", "#0f766e");
          clickOrGo(dlBtn);
          return;
        }

        if (location.search.includes("s=")) {
          const postLink = links.find((a) => /\/archives\/\d+/i.test(a.href));
          if (postLink) {
            acted = true;
            clearInterval(timer);
            sendStatus("resolving", "➡ Открываю страницу мода...");
            clickOrGo(postLink);
            return;
          }
        }

        const txt = document.body ? document.body.innerText : "";
        if (/0\s+search\s+results|nothing\s+found/i.test(txt)) {
          acted = true;
          clearInterval(timer);
          sendStatus("resolving", "🔎 Поиск на beta.skymods.io...");
          location.href = `https://beta.skymods.io/stellaris?q=${encodeURIComponent(modId)}`;
        }
      }, 400);
      return;
    }

    // --- 2. Skymods.io / beta.skymods.io ---
    if (isSkymods) {
      let acted = false;
      sendStatus("resolving", "🔎 Поиск на beta.skymods.io...");
      sendLog("visit_skymods", { url: location.href });

      const timer = setInterval(() => {
        if (acted) return;
        if (isChallengePage()) {
          waitManualChallenge("beta.skymods.io");
          return;
        }
        if (manualNoticeSent) {
          manualNoticeSent = false;
          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "skymods.io" }); } catch {}
        }

        const links = Array.from(document.querySelectorAll("a[href]")).filter(
          (a) => !a.closest("header, nav")
        );
        const hostLink = links.find((a) => {
          const h = (a.href || "").toLowerCase();
          return (
            h.includes("modsbase.com/") ||
            h.includes("sharemods.com/") ||
            h.includes("modsfile.com/") ||
            h.includes("/download")
          );
        });
        if (hostLink) {
          acted = true;
          clearInterval(timer);
          sendStatus("resolving", "➡ Переход на ModsBase...");
          showBanner("➡ Переход на ModsBase...", "#0f766e");
          clickOrGo(hostLink);
          return;
        }

        const txt = document.body ? document.body.innerText : "";
        if (/nothing\s+found|0\s+found\s+for/i.test(txt)) {
          acted = true;
          clearInterval(timer);
          chrome.runtime.sendMessage({ type: "smm_not_found", modId });
          return;
        }

        const p = (location.pathname || "").toLowerCase();
        if (p.startsWith("/search") || p === "/stellaris" || p === "/") {
          const allHrefs = Array.from(document.querySelectorAll("a[href]"))
            .filter((a) => !a.closest("header, nav"))
            .map((a) => (a.getAttribute("href") || "").split("#")[0])
            .filter(Boolean);
          const cleanMod =
            allHrefs.find((h) => /^\/stellaris\/\d+$/i.test(h)) ||
            allHrefs.find((h) => {
              const low = h.toLowerCase();
              return (low.includes("/mod/") || low.includes("/game/")) && !low.includes("/search");
            });
          if (cleanMod) {
            acted = true;
            clearInterval(timer);
            sendStatus("resolving", "➡ Открываю страницу мода...");
            location.href = cleanMod.startsWith("http") ? cleanMod : (location.origin + cleanMod);
          }
        }
      }, 400);
      return;
    }

    // --- 3. ModsBase / ShareMods ---
    const CAPTCHA_CONTAINER_SELECTOR =
      ".cf-turnstile, .g-recaptcha, .h-captcha, [data-sitekey], [id*='turnstile'], [class*='turnstile'], [id*='captcha'], [class*='captcha']";

    sendLog("visit_modsbase", { url: location.href });

    function findDirectFileAnchor() {
      const links = Array.from(document.querySelectorAll("a[href]"));
      return (
        links.find((a) => {
          const h = (a.href || "").toLowerCase();
          if (!h.startsWith("http")) return false;
          return (
            h.includes("obstorage.com/") ||
            h.includes("mbuploads") ||
            h.includes(".s3.") ||
            h.includes("/cgi-bin/dl.cgi/") ||
            /\/d\/[a-z0-9]{10,}/i.test(h) ||
            /\.(zip|rar|7z)(\?|$)/i.test(h)
          );
        }) || null
      );
    }

    function findStep2Button() {
      return (
        Array.from(document.querySelectorAll("a, button")).find((el) =>
          /^download\s+file\b/i.test((el.textContent || "").trim())
        ) || null
      );
    }

    function hasCaptchaOnPage() {
      if (document.querySelector(CAPTCHA_CONTAINER_SELECTOR)) return true;
      return !!document.querySelector(
        "input[name='cf-turnstile-response'], textarea[name='g-recaptcha-response'], textarea[name='h-captcha-response'], script[src*='turnstile'], script[src*='recaptcha'], script[src*='hcaptcha']"
      );
    }

    function getCaptchaToken() {
      let token = "";
      document
        .querySelectorAll("input[name*='response'], textarea[name*='response'], input[name='cf-turnstile-response']")
        .forEach((f) => {
          if ((f.value || "").trim().length > 20) token = f.value.trim();
        });
      return token;
    }

    const loop = setInterval(() => {
      if (handoffSent) return;
      const bodyText = document.body ? document.body.innerText : "";

      const directA = findDirectFileAnchor();
      if (directA && directA.href) {
        handoffSent = true;
        clearInterval(loop);
        if (downloadMode === "gopeed") {
          sendStatus("downloading", "⏳ Передаю в Gopeed...");
          showBanner("⏳ Передаю в Gopeed...", "#15803d");
          chrome.runtime.sendMessage({
            type: "smm_gopeed_triggered",
            modId,
            url: directA.href,
            useApiDownload: true,
          });
        } else {
          sendStatus("resolving", "✅ Ссылка получена → Python...");
          showBanner("✅ Ссылка передана в Stellaris Mod Manager!", "#15803d");
          chrome.runtime.sendMessage({
            type: "smm_found_download_url",
            modId,
            url: directA.href,
            referer: location.href,
            userAgent: navigator.userAgent || "",
          });
        }
        return;
      }

      const step2Btn = findStep2Button();
      if (step2Btn) {
        handoffSent = true;
        clearInterval(loop);
        if (downloadMode === "gopeed") {
          const isDirectHref = step2Btn.tagName === "A" && step2Btn.href && step2Btn.href.startsWith("http");
          sendStatus("downloading", "⏳ Передаю в Gopeed...");
          showBanner("⏳ Передаю в Gopeed...", "#15803d");
          chrome.runtime.sendMessage({
            type: "smm_gopeed_triggered",
            modId,
            url: isDirectHref ? step2Btn.href : location.href,
            useApiDownload: isDirectHref,
          });
          if (!isDirectHref) {
            setTimeout(() => clickOrGo(step2Btn), 120);
          }
        } else if (step2Btn.tagName === "A" && step2Btn.href && step2Btn.href.startsWith("http")) {
          sendStatus("resolving", "✅ Ссылка получена → Python...");
          chrome.runtime.sendMessage({
            type: "smm_found_download_url",
            modId,
            url: step2Btn.href,
            referer: location.href,
            userAgent: navigator.userAgent || "",
          });
        } else {
          sendStatus("resolving", "➡ Получаем ссылку файла...");
          clickOrGo(step2Btn);
        }
        return;
      }

      if (/file\s+not\s+found|no\s+such\s+file|was\s+deleted/i.test(bodyText)) {
        clearInterval(loop);
        chrome.runtime.sendMessage({ type: "smm_not_found", modId });
        return;
      }

      if (/wrong\s+captcha|link\s+expired/i.test(bodyText)) {
        sendStatus("captcha", "👆 Пройди капчу ещё раз вручную");
        showBanner("👆 Ошибка капчи — пройди заново вручную", "#b45309");
        sendHeartbeatIfDue();
        return;
      }

      if (formSubmitted && Date.now() - formSubmittedAt > 10000) {
        formSubmitted = false;
      }

      const createBtn =
        document.getElementById("downloadbtn") ||
        Array.from(document.querySelectorAll("button, input[type='submit']")).find((el) =>
          (el.textContent || el.value || "").toLowerCase().includes("create download")
        );
      const isBtnReady =
        createBtn &&
        createBtn.offsetWidth > 0 &&
        !createBtn.disabled &&
        !createBtn.classList.contains("disabled");

      const captchaPresent = hasCaptchaOnPage();
      const token = getCaptchaToken();

      if (token && isBtnReady) {
        if (!formSubmitted) {
          formSubmitted = true;
          formSubmittedAt = Date.now();
          try { chrome.runtime.sendMessage({ type: "smm_cf_cleared", site: "modsbase" }); } catch {}
          sendStatus("resolving", "✅ Капча пройдена, создаю ссылку...");
          showBanner("✅ Капча пройдена! Создаю ссылку...", "#15803d");
          setTimeout(() => createBtn.click(), 200);
        }
        return;
      }

      if (captchaPresent && !token) {
        if (!manualNoticeSent) {
          manualNoticeSent = true;
          try { chrome.runtime.sendMessage({ type: "smm_need_visible", site: "modsbase" }); } catch {}
          const el = document.querySelector(CAPTCHA_CONTAINER_SELECTOR);
          if (el) {
            try { el.scrollIntoView({ block: "center", behavior: "instant" }); } catch {}
          }
        }
        sendStatus("captcha", "👆 Пройди капчу вручную (Стол #2 / Vivaldi)");
        showBanner("👆 Пройди капчу вручную — кнопка скачивания нажмётся автоматически", "#b45309");
        sendHeartbeatIfDue();
        return;
      }

      if (!captchaPresent && isBtnReady && Date.now() - pageLoadedAt > 2000) {
        if (!formSubmitted) {
          formSubmitted = true;
          formSubmittedAt = Date.now();
          sendStatus("resolving", "▶ Создаю ссылку...");
          setTimeout(() => createBtn.click(), 180);
        }
        return;
      }

      sendStatus("resolving", "⏳ Загрузка ModsBase...");
    }, 350);
  }
})();
