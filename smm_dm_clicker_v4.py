#!/usr/bin/env python3
"""Мини-модуль v4 авто-подтверждения загрузчиков (Gopeed, IDM, FDM, NDM, Motrix, AB DM, XDM).

Что нового в v4:
- 3-уровневое подтверждение без внешних библиотек:
  * Tier 1 (IDM, Neat DM, EagleGet): прямой фоновый Win32 BM_CLICK (без мышки).
  * Tier 2 (Gopeed, FDM, Motrix, AB DM, XDM): UIAutomation через PowerShell -EncodedCommand (UTF-16LE Base64)
    + пробуждение Flutter Semantics (UiaRootObjectId -25 и OBJID_CLIENT -4).
  * Tier 2.5 (Резерв специально для Gopeed Flutter): быстрый GDI-анализ нижней полосы окна «Создать задачу»
    (находит пару кнопок [Отмена | Подтвердить] без UIA, с защитой от главного окна и настроек Gopeed).
- Определение ручного закрытия диалога Gopeed: если пользователь сам закрыл окно «Создать задачу»
  (нажал × или Отмена), модуль сообщает об этом менеджеру (on_cancel_cb), чтобы загрузка не висела
  и не перезапускалась по кругу.
- После клика мгновенно возвращает курсор и фокус на активное окно пользователя.
"""

from __future__ import annotations

import atexit
import base64
import ctypes
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

WIN32_DM_KEYWORDS = (
    "idman",
    "neatdm",
    "eagleget",
    "flashget",
    "orbitdm",
)

UIA_DM_KEYWORDS = (
    "gopeed",
    "fdm",
    "abdownloadmanager",
    "motrix",
    "xdm",
    "jdownloader",
)

TITLE_HINTS = (
    "gopeed",
    "создать задачу",
    "create task",
    "internet download manager",
    "free download manager",
    "neat download manager",
)

CONFIRM_PATTERNS = (
    re.compile(r"^(?:начать\s*закачку|начать\s*загрузку|начать|скачать|загрузить|подтвердить|добавить|создать|ок|ok|да|yes)$", re.I),
    re.compile(r"^(?:start\s*download|download(?:\s*now)?|confirm|create|add\s*download|begin\s*download)$", re.I),
)

EXCLUDE_PATTERNS = (
    re.compile(r"создать\s*задачу|create\s*task|новая\s*задача|new\s*task", re.I),
    re.compile(r"отмена|cancel|закрыть|close|удалить|delete|позже|later|настройк|setting|обнов|update|пауза|pause", re.I),
)

CANCEL_PATTERNS = (
    re.compile(r"^(?:отмена|отменить|cancel|закачать\s*позже|download\s*later|позже|later)$", re.I),
)

_PS_UIA_WORKER = '\n$ErrorActionPreference = \'SilentlyContinue\'\n[Console]::InputEncoding  = [System.Text.Encoding]::UTF8\n[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\nAdd-Type -AssemblyName UIAutomationClient\nAdd-Type -AssemblyName UIAutomationTypes\n\ntry {\n    Add-Type -Namespace SmmDpi4 -Name Native -MemberDefinition @\'\n        [System.Runtime.InteropServices.DllImport("user32.dll")]\n        public static extern bool SetProcessDpiAwarenessContext(System.IntPtr dpiContext);\n\'@\n    [void][SmmDpi4.Native]::SetProcessDpiAwarenessContext([IntPtr](-4))\n} catch {}\n\n$confirmRe = \'^(начать\\s*закачку|начать\\s*загрузку|начать|скачать|загрузить|подтвердить|добавить|создать|ок|ok|start\\s*download|download(\\s*now)?|confirm|create|add\\s*download)$\'\n$cancelRe  = \'^(отмена|отменить|cancel|закачать\\s*позже|download\\s*later|позже|later)$\'\n$excludeRe = \'создать\\s*задачу|create\\s*task|новая\\s*задача|new\\s*task|удалить|delete|настройк|setting|обнов|update|пауза|pause|закрыть|close\'\n\n$trueCond = [System.Windows.Automation.Condition]::TrueCondition\n\nWrite-Output \'READY\'\n[Console]::Out.Flush()\n\nwhile ($null -ne ($line = [Console]::In.ReadLine())) {\n    $line = $line.Trim()\n    if ($line -eq \'EXIT\') { break }\n    $hwndInt = [Int64]0\n    if (-not [Int64]::TryParse($line, [ref]$hwndInt) -or $hwndInt -le 0) {\n        Write-Output \'NONE\'\n        [Console]::Out.Flush()\n        continue\n    }\n    try {\n        $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$hwndInt)\n        if ($null -eq $root) {\n            Write-Output \'NONE\'\n            [Console]::Out.Flush()\n            continue\n        }\n\n        $all = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $trueCond)\n        $hasCancel = $false\n        $bestBtn = $null\n        $bestName = \'\'\n        $bestScore = -1\n        $seenNames = New-Object System.Collections.Generic.List[string]\n\n        $limit = [Math]::Min($all.Count, 450)\n        for ($i = 0; $i -lt $limit; $i++) {\n            $el = $all.Item($i)\n            $cur = $el.Current\n            if (-not $cur.IsEnabled) { continue }\n            if ($cur.IsOffscreen) { continue }\n\n            $rawName = [string]$cur.Name\n            if ([string]::IsNullOrWhiteSpace($rawName)) { continue }\n            $nm = ($rawName -replace \'\\s+\', \' \').Trim()\n            $nmCompact = ($rawName -replace \'[\\r\\n\\t]+\', \'\').Trim()\n            $nmTight = ($rawName -replace \'\\s+\', \'\').Trim()\n\n            if ($seenNames.Count -lt 20 -and $nm.Length -le 40) {\n                if (-not $seenNames.Contains($nm)) { $seenNames.Add($nm) }\n            }\n\n            if ($nm -imatch $cancelRe -or $nmCompact -imatch $cancelRe -or $nmTight -imatch $cancelRe) {\n                $hasCancel = $true\n                continue\n            }\n            if ($nm -imatch $excludeRe -or $nmCompact -imatch $excludeRe) {\n                continue\n            }\n\n            if ($nm -imatch $confirmRe -or $nmCompact -imatch $confirmRe -or $nmTight -imatch $confirmRe) {\n                $ct = $cur.ControlType\n                $isBtn = ($ct -eq [System.Windows.Automation.ControlType]::Button)\n                $score = if ($isBtn) { 20 } else { 10 }\n                $rcTest = $cur.BoundingRectangle\n                if (-not $rcTest.IsEmpty -and $rcTest.Width -gt 20 -and $rcTest.Height -gt 16) {\n                    $score += 5\n                }\n                if ($score -ge $bestScore) {\n                    $bestScore = $score\n                    $bestBtn = $el\n                    $bestName = $nmCompact\n                }\n            }\n        }\n\n        if ($null -ne $bestBtn -and $hasCancel) {\n            $invoked = $false\n            $method = \'\'\n            try {\n                $pat = $null\n                if ($bestBtn.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pat)) {\n                    $pat.Invoke()\n                    $invoked = $true\n                    $method = \'INVOKED\'\n                }\n            } catch {}\n\n            if (-not $invoked) {\n                try {\n                    $leg = $null\n                    if ($bestBtn.TryGetCurrentPattern([System.Windows.Automation.LegacyIAccessiblePattern]::Pattern, [ref]$leg)) {\n                        $leg.DoDefaultAction()\n                        $invoked = $true\n                        $method = \'LEGACY\'\n                    }\n                } catch {}\n            }\n\n            $rc = $bestBtn.Current.BoundingRectangle\n            if ($invoked) {\n                if (-not $rc.IsEmpty -and $rc.Width -gt 8 -and $rc.Height -gt 8) {\n                    $cx = [int][Math]::Round($rc.Left + $rc.Width / 2.0)\n                    $cy = [int][Math]::Round($rc.Top + $rc.Height / 2.0)\n                    Write-Output ($method + ":" + $cx + "," + $cy + ":" + $bestName)\n                } else {\n                    Write-Output ($method + ":0,0:" + $bestName)\n                }\n            } elseif (-not $rc.IsEmpty -and $rc.Width -gt 8 -and $rc.Height -gt 8) {\n                $cx = [int][Math]::Round($rc.Left + $rc.Width / 2.0)\n                $cy = [int][Math]::Round($rc.Top + $rc.Height / 2.0)\n                Write-Output ("CLICK:" + $cx + "," + $cy + ":" + $bestName)\n            } else {\n                Write-Output \'NONE\'\n            }\n        } else {\n            $joined = ($seenNames -join \'|\')\n            Write-Output ("DEBUG:cnt=" + $all.Count + ";cancel=" + $hasCancel + ";names=" + $joined)\n        }\n    } catch {\n        Write-Output ("ERR:" + $_.Exception.Message)\n    }\n    [Console]::Out.Flush()\n}\n'


def _clean_btn_text(text: str) -> str:
    t = text.replace("&", "").strip()
    return re.sub(r"\s+", " ", t)


def _matches_any(text: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(p.search(text) for p in patterns)


def _classify_dm(exe: str, title: str) -> str:
    low_exe = exe.lower()
    if any(b in low_exe for b in ("python", "vivaldi", "chrome", "msedge", "firefox", "explorer", "steam")):
        return ""
    if any(k in low_exe for k in WIN32_DM_KEYWORDS):
        return "win32"
    if any(k in low_exe for k in UIA_DM_KEYWORDS):
        return "uia"
    low_t = title.lower()
    if any(h in low_t for h in TITLE_HINTS):
        if "internet download manager" in low_t or "neat download" in low_t:
            return "win32"
        return "uia"
    return ""


def detect_gopeed_confirm_in_bgra(
    bgra: bytes,
    w: int,
    h: int,
    full_win_w: int,
    full_win_h: int,
    strip_y_offset: int,
) -> tuple[int, int] | None:
    """Чисто на байтах BGRA ищет кнопку «Подтвердить» в нижней полосе окна Gopeed «Создать задачу».

    Возвращает (rel_x, rel_y) относительно верхнего левого угла окна Gopeed, либо None.
    Специально проверяет наличие кнопки «Отмена» слева и однородного фона диалога сверху,
    чтобы никогда не срабатывать на главном окне или в настройках Gopeed.
    """
    if w < 420 or h < 60 or len(bgra) < w * h * 4:
        return None
    # Окно настроек / главное окно обычно шире или без пары кнопок [Отмена | Подтвердить] по центру.
    # Проверяем доминирующий цвет фона полосы (верхние 6 строк полосы у левого/правого края).
    bg_samples: list[tuple[int, int, int]] = []
    for sy in (2, 5, 8):
        if sy >= h:
            break
        row_off = sy * w * 4
        for sx in (int(w * 0.15), int(w * 0.25), int(w * 0.75), int(w * 0.85)):
            p = row_off + sx * 4
            bg_samples.append((bgra[p + 2], bgra[p + 1], bgra[p]))
    if not bg_samples:
        return None

    avg_lum = sum((r + g + b) / 3.0 for r, g, b in bg_samples) / len(bg_samples)
    is_light = avg_lum >= 225.0
    is_dark = avg_lum <= 58.0
    if not is_light and not is_dark:
        return None

    # Ограничиваем поиск по горизонтали зоной кнопки «Подтвердить» (36%..72% ширины окна)
    cx0 = int(w * 0.36)
    cx1 = int(w * 0.72)
    stride = w * 4

    # Ищем колонки с достаточным числом пикселей кнопки подтверждения
    min_col_h = max(18, int(full_win_h * 0.032))
    col_counts = [0] * (cx1 - cx0)

    if is_light:
        for y in range(h):
            row_off = y * stride
            for i, x in enumerate(range(cx0, cx1)):
                p = row_off + x * 4
                b, g, r = bgra[p], bgra[p + 1], bgra[p + 2]
                if r < 78 and g < 78 and b < 78 and (max(r, g, b) - min(r, g, b)) < 28:
                    col_counts[i] += 1
    else:
        for y in range(h):
            row_off = y * stride
            for i, x in enumerate(range(cx0, cx1)):
                p = row_off + x * 4
                b, g, r = bgra[p], bgra[p + 1], bgra[p + 2]
                # В тёмной теме Gopeed кнопка «Подтвердить» светлая или ярко-акцентная
                lum = (r + g + b) / 3.0
                if lum > 155.0 or (max(r, g, b) - min(r, g, b) > 55 and max(r, g, b) > 130):
                    col_counts[i] += 1

    # Находим самую длинную непрерывную полосу колонок кнопки
    best_s, best_e = 0, 0
    cur_s = -1
    for i, cnt in enumerate(col_counts):
        if cnt >= min_col_h:
            if cur_s < 0:
                cur_s = i
        else:
            if cur_s >= 0:
                if (i - cur_s) > (best_e - best_s):
                    best_s, best_e = cur_s, i
                cur_s = -1
    if cur_s >= 0 and (len(col_counts) - cur_s) > (best_e - best_s):
        best_s, best_e = cur_s, len(col_counts)

    bw = best_e - best_s
    if bw < 45 or bw > max(210, int(w * 0.28)):
        return None

    bx0 = cx0 + best_s
    bx1 = cx0 + best_e - 1

    # Определяем верхнюю и нижнюю границы кнопки
    row_hits: list[int] = []
    min_row_w = max(24, int(bw * 0.52))
    for y in range(h):
        row_off = y * stride
        cnt = 0
        if is_light:
            for x in range(bx0, bx1 + 1):
                p = row_off + x * 4
                b, g, r = bgra[p], bgra[p + 1], bgra[p + 2]
                if r < 78 and g < 78 and b < 78 and (max(r, g, b) - min(r, g, b)) < 28:
                    cnt += 1
        else:
            for x in range(bx0, bx1 + 1):
                p = row_off + x * 4
                b, g, r = bgra[p], bgra[p + 1], bgra[p + 2]
                lum = (r + g + b) / 3.0
                if lum > 155.0 or (max(r, g, b) - min(r, g, b) > 55 and max(r, g, b) > 130):
                    cnt += 1
        if cnt >= min_row_w:
            row_hits.append(y)

    if not row_hits:
        return None
    by0, by1 = row_hits[0], row_hits[-1]
    bh = by1 - by0 + 1
    if bh < 24 or bh > 90:
        return None

    # Проверка 1: слева от «Подтвердить» обязана быть кнопка «Отмена» (светло-серая в светлой теме / серая в тёмной)
    lx0 = max(0, bx0 - int(bw * 1.45))
    lx1 = max(0, bx0 - 6)
    if lx1 - lx0 < 30:
        return None

    cancel_hits = 0
    cancel_total = 0
    for y in range(by0 + 4, max(by0 + 5, by1 - 3), 2):
        row_off = y * stride
        for x in range(lx0, lx1, 2):
            p = row_off + x * 4
            b, g, r = bgra[p], bgra[p + 1], bgra[p + 2]
            cancel_total += 1
            if is_light:
                if 200 <= r <= 244 and (max(r, g, b) - min(r, g, b)) < 16:
                    cancel_hits += 1
            else:
                if 45 <= r <= 115 and (max(r, g, b) - min(r, g, b)) < 18:
                    cancel_hits += 1

    if cancel_total == 0 or (cancel_hits / cancel_total) < 0.45:
        return None

    # Проверка 2: прямо над кнопками должен быть чистый фон диалога (не таблица и не текст настроек)
    ay0 = max(0, by0 - 16)
    ay1 = max(ay0 + 1, by0 - 4)
    bg_hits = 0
    bg_total = 0
    for y in range(ay0, ay1, 2):
        row_off = y * stride
        for x in range(lx0, bx1 + 1, 3):
            p = row_off + x * 4
            b, g, r = bgra[p], bgra[p + 1], bgra[p + 2]
            bg_total += 1
            lum = (r + g + b) / 3.0
            if (is_light and lum >= 232.0) or (is_dark and lum <= 60.0):
                bg_hits += 1

    if bg_total == 0 or (bg_hits / bg_total) < 0.72:
        return None

    return (bx0 + bx1) // 2, strip_y_offset + (by0 + by1) // 2


class _UIAWorker:
    """Фоновый PowerShell UIA-воркер через -EncodedCommand (UTF-16LE Base64)."""

    def __init__(self, log_fn: Callable[[str], None]) -> None:
        self._log = log_fn
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._failed_permanently = False

    def _ensure_started(self) -> bool:
        if self._failed_permanently or os.name != "nt":
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            encoded = base64.b64encode(_PS_UIA_WORKER.encode("utf-16-le")).decode("ascii")
            self._proc = subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-EncodedCommand",
                    encoded,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="ignore",
                creationflags=creationflags,
            )
            ready = self._proc.stdout.readline().strip() if self._proc.stdout else ""
            if ready == "READY":
                self._log("DM-CLICKER v4: UIA worker READY")
                return True
            err_msg = ""
            try:
                if self._proc.stderr:
                    err_msg = self._proc.stderr.read(400).strip()
            except Exception:
                pass
            self._log(f"DM-CLICKER v4: UIA worker unexpected ready={ready!r} err={err_msg!r}")
            self.stop()
            self._failed_permanently = True
            return False
        except Exception as exc:
            self._log(f"DM-CLICKER v4: UIA worker start error: {exc}")
            self._failed_permanently = True
            return False

    def query_hwnd(self, hwnd: int) -> str:
        with self._lock:
            if not self._ensure_started():
                return "NONE"
            proc = self._proc
            if not proc or not proc.stdin or not proc.stdout:
                return "NONE"
            try:
                proc.stdin.write(f"{int(hwnd)}\n")
                proc.stdin.flush()
                resp = proc.stdout.readline()
                return resp.strip() if resp else "NONE"
            except Exception:
                self.stop()
                return "NONE"

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin:
                proc.stdin.write("EXIT\n")
                proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass


class DownloadManagerAutoClicker:
    """Фоновый сервис авто-подтверждения диалогов Gopeed, IDM, FDM, NDM и др."""

    def __init__(
        self,
        is_active_fn: Callable[[], bool] | None = None,
        log_fn: Callable[[str], None] | None = None,
        on_cancel_fn: Callable[[str], None] | None = None,
        enabled: bool = True,
        poll_interval: float = 0.25,
        cooldown_sec: float = 1.5,
    ) -> None:
        self._is_win = os.name == "nt"
        self._is_active_fn = is_active_fn or (lambda: True)
        self._log = log_fn or (lambda _m: None)
        self._on_cancel_fn = on_cancel_fn
        self._enabled = bool(enabled)
        self._poll_interval = max(0.25, float(poll_interval))
        self._cooldown_sec = max(1.0, float(cooldown_sec))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_action: dict[int, float] = {}
        self._last_debug: dict[int, str] = {}
        self._woken_hwnds: set[int] = set()
        self._seen_dialogs: dict[int, tuple[str, float, bool]] = {}  # hwnd -> (exe, first_seen, confirmed_by_us)
        self._uia = _UIAWorker(self._log)
        self._click_count = 0

        if self._is_win:
            self._init_win32()

    def _init_win32(self) -> None:
        import ctypes.wintypes as wt

        self._wt = wt
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        g32 = ctypes.windll.gdi32
        self._u32 = u32
        self._k32 = k32
        self._g32 = g32

        u32.IsWindow.argtypes = [wt.HWND]
        u32.IsWindow.restype = wt.BOOL
        u32.IsWindowVisible.argtypes = [wt.HWND]
        u32.IsWindowVisible.restype = wt.BOOL
        u32.IsWindowEnabled.argtypes = [wt.HWND]
        u32.IsWindowEnabled.restype = wt.BOOL
        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wt.HWND
        u32.SetForegroundWindow.argtypes = [wt.HWND]
        u32.SetForegroundWindow.restype = wt.BOOL
        u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u32.GetWindowThreadProcessId.restype = wt.DWORD
        u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.GetWindowTextLengthW.argtypes = [wt.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u32.GetWindowRect.restype = wt.BOOL
        u32.PostMessageW.argtypes = [wt.HWND, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        u32.PostMessageW.restype = wt.BOOL
        u32.SendMessageTimeoutW.argtypes = [
            wt.HWND, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
            ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_size_t),
        ]
        u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        u32.WindowFromPoint.argtypes = [wt.POINT]
        u32.WindowFromPoint.restype = wt.HWND
        u32.GetAncestor.argtypes = [wt.HWND, ctypes.c_uint]
        u32.GetAncestor.restype = wt.HWND
        u32.IsChild.argtypes = [wt.HWND, wt.HWND]
        u32.IsChild.restype = wt.BOOL
        u32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        u32.GetCursorPos.restype = wt.BOOL
        u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        u32.SetCursorPos.restype = wt.BOOL
        u32.SendInput.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
        u32.SendInput.restype = ctypes.c_uint
        u32.GetDC.argtypes = [wt.HWND]
        u32.GetDC.restype = wt.HDC
        u32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
        u32.PrintWindow.restype = wt.BOOL
        u32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        u32.ReleaseDC.restype = ctypes.c_int

        g32.CreateCompatibleDC.argtypes = [wt.HDC]
        g32.CreateCompatibleDC.restype = wt.HDC
        g32.DeleteDC.argtypes = [wt.HDC]
        g32.DeleteDC.restype = wt.BOOL
        g32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        g32.SelectObject.restype = wt.HGDIOBJ
        g32.DeleteObject.argtypes = [wt.HGDIOBJ]
        g32.DeleteObject.restype = wt.BOOL
        g32.BitBlt.argtypes = [
            wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD,
        ]
        g32.BitBlt.restype = wt.BOOL
        g32.CreateDIBSection.argtypes = [
            wt.HDC, ctypes.c_void_p, ctypes.c_uint,
            ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD,
        ]
        g32.CreateDIBSection.restype = wt.HBITMAP

        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wt.BOOL

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, val: bool) -> None:
        self._enabled = bool(val)
        self._log(f"DM-CLICKER v4: enabled={self._enabled}")

    def has_open_dm_dialog(self) -> bool:
        return bool(self._seen_dialogs)

    def start(self) -> None:
        if not self._is_win:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="SMM-DM-Clicker-v4", daemon=True)
        self._thread.start()
        atexit.register(self.stop)

    def stop(self) -> None:
        self._stop_event.set()
        self._uia.stop()

    def _get_pid(self, hwnd: int) -> int:
        pid = self._wt.DWORD(0)
        self._u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def _get_exe_name(self, hwnd: int) -> str:
        pid = self._get_pid(hwnd)
        if not pid:
            return ""
        hproc = self._k32.OpenProcess(0x1000, False, pid)
        if not hproc:
            return ""
        try:
            buf_len = self._wt.DWORD(512)
            buf = ctypes.create_unicode_buffer(512)
            if self._k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(buf_len)):
                return Path(buf.value).name.lower()
            return ""
        finally:
            self._k32.CloseHandle(hproc)

    def _get_class(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(64)
        self._u32.GetClassNameW(hwnd, buf, 64)
        return buf.value

    def _get_text(self, hwnd: int) -> str:
        n = self._u32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        self._u32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value

    def _capture_screen_rect_bgra(self, sx: int, sy: int, w: int, h: int) -> bytes | None:
        """Быстро снимает прямоугольник экрана с Desktop DC (работает для Flutter/Direct3D)."""
        if w <= 0 or h <= 0:
            return None

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", ctypes.c_uint32),
                ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16),
                ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32),
                ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32),
                ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32),
            ]

        u32, g32 = self._u32, self._g32
        hdc_scr = u32.GetDC(0)
        if not hdc_scr:
            return None
        hdc_mem = None
        hbmp = None
        old_obj = None
        try:
            hdc_mem = g32.CreateCompatibleDC(hdc_scr)
            if not hdc_mem:
                return None
            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = w
            bmi.biHeight = -h  # top-down DIB
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0  # BI_RGB
            bits = ctypes.c_void_p(0)
            hbmp = g32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
            if not hbmp or not bits.value:
                return None
            old_obj = g32.SelectObject(hdc_mem, hbmp)
            # SRCCOPY = 0x00CC0020
            if not g32.BitBlt(hdc_mem, 0, 0, w, h, hdc_scr, sx, sy, 0x00CC0020):
                return None
            return ctypes.string_at(bits.value, w * h * 4)
        except Exception:
            return None
        finally:
            if old_obj and hdc_mem:
                g32.SelectObject(hdc_mem, old_obj)
            if hbmp:
                g32.DeleteObject(hbmp)
            if hdc_mem:
                g32.DeleteDC(hdc_mem)
            u32.ReleaseDC(0, hdc_scr)

    def _wake_flutter_accessibility(self, parent_hwnd: int, force: bool = False) -> None:
        if not force and parent_hwnd in self._woken_hwnds:
            return
        self._woken_hwnds.add(parent_hwnd)
        u32 = self._u32
        wt = self._wt
        targets = [parent_hwnd]
        enum_child = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_void_p)

        def cb(ch: int, _lp: int) -> bool:
            cls = self._get_class(ch).upper()
            if "FLUTTER" in cls or "CHROME" in cls or "QWINDOW" in cls:
                targets.append(int(ch))
            return True

        try:
            u32.EnumChildWindows(parent_hwnd, enum_child(cb), 0)
            res = ctypes.c_size_t(0)
            for h in targets:
                u32.SendMessageTimeoutW(h, 0x003D, 0, -25, 0x0002, 200, ctypes.byref(res))
                u32.SendMessageTimeoutW(h, 0x003D, 0, -4, 0x0002, 200, ctypes.byref(res))
            time.sleep(0.14)
        except Exception:
            pass

    def _find_dm_windows(self) -> list[tuple[int, str, str, str]]:
        u32 = self._u32
        wt = self._wt
        found: list[tuple[int, str, str, str]] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_void_p)

        def cb(hwnd: int, _lp: int) -> bool:
            if not u32.IsWindowVisible(hwnd) or not u32.IsWindowEnabled(hwnd):
                return True
            exe = self._get_exe_name(hwnd)
            if not exe:
                return True
            title = self._get_text(hwnd)
            mode = _classify_dm(exe, title)
            if not mode:
                return True
            rc = wt.RECT()
            if not u32.GetWindowRect(hwnd, ctypes.byref(rc)):
                return True
            if (rc.right - rc.left) < 180 or (rc.bottom - rc.top) < 100:
                return True
            found.append((int(hwnd), exe, self._get_class(hwnd), mode))
            return True

        u32.EnumWindows(enum_proc(cb), 0)
        return found

    def _try_win32_button_click(self, parent_hwnd: int, exe: str, cls_name: str) -> bool:
        u32 = self._u32
        wt = self._wt
        buttons: list[tuple[int, str]] = []
        enum_child = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_void_p)

        def cb(ch: int, _lp: int) -> bool:
            if not u32.IsWindowVisible(ch) or not u32.IsWindowEnabled(ch):
                return True
            if self._get_class(ch).lower() == "button":
                txt = _clean_btn_text(self._get_text(ch))
                if txt:
                    buttons.append((int(ch), txt))
            return True

        u32.EnumChildWindows(parent_hwnd, enum_child(cb), 0)
        if not buttons:
            return False

        has_cancel = any(_matches_any(txt, CANCEL_PATTERNS) for _, txt in buttons)
        is_dialog = cls_name == "#32770"
        if not has_cancel and not is_dialog:
            return False

        for btn_hwnd, txt in buttons:
            if _matches_any(txt, EXCLUDE_PATTERNS):
                continue
            if _matches_any(txt, CONFIRM_PATTERNS):
                u32.PostMessageW(btn_hwnd, 0x00F5, 0, 0)
                self._click_count += 1
                self._log(f"DM-CLICKER v4 [{exe}] BM_CLICK -> '{txt}' (hwnd={parent_hwnd})")
                return True
        return False

    def _send_safe_click(self, parent_hwnd: int, sx: int, sy: int) -> bool:
        u32 = self._u32
        wt = self._wt
        try:
            if (u32.GetAsyncKeyState(0x01) & 0x8000) or (u32.GetAsyncKeyState(0x02) & 0x8000):
                return False
        except Exception:
            pass

        prev_fg = int(u32.GetForegroundWindow() or 0)

        def _hits_target() -> bool:
            hit = int(u32.WindowFromPoint(wt.POINT(sx, sy)) or 0)
            if not hit:
                return False
            if hit == int(parent_hwnd) or u32.IsChild(parent_hwnd, hit):
                return True
            root_hit = int(u32.GetAncestor(hit, 2) or 0)  # GA_ROOT = 2
            return root_hit == int(parent_hwnd)

        brought_to_front = False
        if not _hits_target():
            try:
                u32.SetForegroundWindow(parent_hwnd)
                brought_to_front = True
                time.sleep(0.045)
            except Exception:
                pass
            if not _hits_target():
                if brought_to_front and prev_fg and prev_fg != int(parent_hwnd) and u32.IsWindow(prev_fg) and u32.IsWindowVisible(prev_fg):
                    try:
                        u32.SetForegroundWindow(prev_fg)
                    except Exception:
                        pass
                return False

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", ctypes.c_int32),
                ("dy", ctypes.c_int32),
                ("mouseData", ctypes.c_uint32),
                ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", ctypes.c_uint16),
                ("wScan", ctypes.c_uint16),
                ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", ctypes.c_uint32),
                ("wParamL", ctypes.c_uint16),
                ("wParamH", ctypes.c_uint16),
            ]

        class _INPUT_U(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", ctypes.c_uint32), ("u", _INPUT_U)]

        old_pt = wt.POINT()
        has_old = bool(u32.GetCursorPos(ctypes.byref(old_pt)))
        try:
            u32.SetCursorPos(sx, sy)
            time.sleep(0.025)
            down = _INPUT(type=0, u=_INPUT_U(mi=_MOUSEINPUT(0, 0, 0, 0x0002, 0, 0)))
            up = _INPUT(type=0, u=_INPUT_U(mi=_MOUSEINPUT(0, 0, 0, 0x0004, 0, 0)))
            u32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INPUT))
            time.sleep(0.035)
            u32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INPUT))
            time.sleep(0.02)
        finally:
            if has_old:
                u32.SetCursorPos(old_pt.x, old_pt.y)
            if prev_fg and prev_fg != int(parent_hwnd) and u32.IsWindow(prev_fg) and u32.IsWindowVisible(prev_fg):
                try:
                    u32.SetForegroundWindow(prev_fg)
                except Exception:
                    pass
        return True

    def _capture_window_bgra_printwindow(self, hwnd: int, ww: int, wh: int) -> bytes | None:
        """Снимает содержимое конкретного окна через PrintWindow(PW_RENDERFULLCONTENT=2), не путая перекрытые окна."""
        if ww <= 0 or wh <= 0:
            return None

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", ctypes.c_uint32),
                ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16),
                ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32),
                ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32),
                ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32),
            ]

        u32, g32 = self._u32, self._g32
        hdc_scr = u32.GetDC(0)
        if not hdc_scr:
            return None
        hdc_mem = None
        hbmp = None
        old_obj = None
        try:
            hdc_mem = g32.CreateCompatibleDC(hdc_scr)
            if not hdc_mem:
                return None
            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = ww
            bmi.biHeight = -wh
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0
            bits = ctypes.c_void_p(0)
            hbmp = g32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
            if not hbmp or not bits.value:
                return None
            old_obj = g32.SelectObject(hdc_mem, hbmp)
            # PW_RENDERFULLCONTENT = 2
            if not u32.PrintWindow(hwnd, hdc_mem, 2):
                return None
            return ctypes.string_at(bits.value, ww * wh * 4)
        except Exception:
            return None
        finally:
            if old_obj and hdc_mem:
                g32.SelectObject(hdc_mem, old_obj)
            if hbmp:
                g32.DeleteObject(hbmp)
            if hdc_mem:
                g32.DeleteDC(hdc_mem)
            u32.ReleaseDC(0, hdc_scr)

    def _find_flutter_child(self, parent_hwnd: int) -> int:
        u32 = self._u32
        wt = self._wt
        found = [parent_hwnd]
        enum_child = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_void_p)

        def cb(ch: int, _lp: int) -> bool:
            if "FLUTTER" in self._get_class(ch).upper():
                found[0] = int(ch)
                return False
            return True

        try:
            u32.EnumChildWindows(parent_hwnd, enum_child(cb), 0)
        except Exception:
            pass
        return found[0]

    def _send_silent_bg_click(self, parent_hwnd: int, sx: int, sy: int) -> bool:
        """Пытается тихо кликнуть в FLUTTERVIEW через PostMessage (без дёргания мышки и фокуса!)."""
        u32 = self._u32
        wt = self._wt
        target = self._find_flutter_child(parent_hwnd)
        rc = wt.RECT()
        if not u32.GetWindowRect(target, ctypes.byref(rc)):
            return False
        cx = int(sx - rc.left)
        cy = int(sy - rc.top)
        if cx < 0 or cy < 0:
            return False
        lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
        u32.PostMessageW(target, 0x0200, 0, lparam)
        time.sleep(0.025)
        u32.PostMessageW(target, 0x0201, 1, lparam)
        time.sleep(0.04)
        u32.PostMessageW(target, 0x0202, 0, lparam)
        return True

    def _try_gopeed_gdi_click(self, hwnd: int, exe: str) -> tuple[bool, bool]:
        """Tier 2.5: быстрый поиск [Отмена | Подтвердить] в Gopeed через PrintWindow + тихий клик."""
        if "gopeed" not in exe:
            return False, False
        rc = self._wt.RECT()
        if not self._u32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return False, False
        ww = int(rc.right - rc.left)
        wh = int(rc.bottom - rc.top)
        if ww < 450 or ww > 1400 or wh < 350 or wh > 1050:
            return False, False

        strip_y = int(wh * 0.76)
        strip_h = wh - strip_y
        pt = None

        full_bgra = self._capture_window_bgra_printwindow(hwnd, ww, wh)
        if full_bgra and len(full_bgra) >= ww * wh * 4:
            strip_bytes = full_bgra[strip_y * ww * 4 : (strip_y + strip_h) * ww * 4]
            pt = detect_gopeed_confirm_in_bgra(strip_bytes, ww, strip_h, ww, wh, strip_y)

        if not pt:
            bgra = self._capture_screen_rect_bgra(int(rc.left), int(rc.top) + strip_y, ww, strip_h)
            if bgra:
                pt = detect_gopeed_confirm_in_bgra(bgra, ww, strip_h, ww, wh, strip_y)

        if not pt:
            return False, False

        sx = int(rc.left) + pt[0]
        sy = int(rc.top) + pt[1]
        if not self._enabled:
            return True, False

        if self._send_silent_bg_click(hwnd, sx, sy):
            time.sleep(0.32)
            if not self._u32.IsWindow(hwnd) or not self._u32.IsWindowVisible(hwnd):
                self._click_count += 1
                self._log(f"DM-CLICKER v4 [{exe}] SilentBG Click({sx},{sy}) -> Подтвердить (hwnd={hwnd})")
                return True, True

        if self._send_safe_click(hwnd, sx, sy):
            time.sleep(0.28)
            if not self._u32.IsWindow(hwnd) or not self._u32.IsWindowVisible(hwnd):
                self._click_count += 1
                self._log(f"DM-CLICKER v4 [{exe}] GDI Click({sx},{sy}) -> Подтвердить (hwnd={hwnd})")
                return True, True
            self._last_action[hwnd] = time.monotonic()
            return True, False
        return True, False

    def _try_uia_click(self, hwnd: int, exe: str) -> tuple[bool, bool]:
        """Tier 2: UIAutomation. Возвращает (is_dialog_detected, clicked)."""
        self._wake_flutter_accessibility(hwnd, force=False)
        resp = self._uia.query_hwnd(hwnd)
        if resp.startswith(("DEBUG:cnt=0;", "DEBUG:cnt=1;")):
            self._wake_flutter_accessibility(hwnd, force=True)
            resp = self._uia.query_hwnd(hwnd)

        if not resp or resp == "NONE":
            return False, False

        if resp.startswith(("DEBUG:", "ERR:")):
            if self._last_debug.get(hwnd) != resp:
                self._last_debug[hwnd] = resp
                self._log(f"DM-CLICKER v4 [{exe}] hwnd={hwnd} {resp}")
            return False, False

        parts = resp.split(":", 2)
        if len(parts) < 2:
            return False, False
        kind = parts[0]
        coords = parts[1]
        btn_name = parts[2] if len(parts) >= 3 else ""
        cx = cy = 0
        if "," in coords:
            try:
                xs, ys = coords.split(",", 1)
                cx, cy = int(xs), int(ys)
            except Exception:
                cx = cy = 0

        if not self._enabled:
            return True, False

        if kind in ("INVOKED", "LEGACY"):
            self._click_count += 1
            self._log(f"DM-CLICKER v4 [{exe}] UIA {kind} -> '{btn_name}' pt=({cx},{cy}) hwnd={hwnd}")
            if cx > 0 and cy > 0:
                time.sleep(0.55)
                if self._u32.IsWindow(hwnd) and self._u32.IsWindowVisible(hwnd):
                    check = self._uia.query_hwnd(hwnd)
                    if check.startswith(("INVOKED:", "LEGACY:", "CLICK:")):
                        if self._send_safe_click(hwnd, cx, cy):
                            self._log(f"DM-CLICKER v4 [{exe}] FollowUp Click({cx},{cy}) -> '{btn_name}'")
            return True, True

        if kind == "CLICK" and cx > 0 and cy > 0:
            if self._send_safe_click(hwnd, cx, cy):
                self._click_count += 1
                self._log(f"DM-CLICKER v4 [{exe}] UIA Click({cx},{cy}) -> '{btn_name}' hwnd={hwnd}")
                return True, True
        return True, False

    def _run_loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval):
            try:
                active = bool(self._is_active_fn())
            except Exception:
                active = False
            if not active:
                self._seen_dialogs.clear()
                continue

            now = time.monotonic()
            if len(self._last_action) > 64:
                self._last_action = {k: v for k, v in self._last_action.items() if now - v < 60.0}

            live_hwnds: set[int] = set()
            for hwnd, exe, cls_name, mode in self._find_dm_windows():
                if self._stop_event.is_set():
                    break
                live_hwnds.add(hwnd)
                if now - self._last_action.get(hwnd, 0.0) < self._cooldown_sec:
                    continue

                is_dialog = False
                acted = False

                if mode == "win32":
                    if self._enabled:
                        acted = self._try_win32_button_click(hwnd, exe, cls_name)
                        is_dialog = acted
                elif "gopeed" in exe:
                    is_dialog, acted = self._try_gopeed_gdi_click(hwnd, exe)
                else:
                    is_dialog, acted = self._try_uia_click(hwnd, exe)

                if is_dialog or acted:
                    prev = self._seen_dialogs.get(hwnd)
                    self._seen_dialogs[hwnd] = (exe, prev[1] if prev else now, (prev[2] if prev else False) or acted)
                if acted:
                    self._last_action[hwnd] = time.monotonic()

            # Отслеживаем диалоги, которые пользователь закрыл вручную без подтверждения
            for old_hwnd in list(self._seen_dialogs.keys()):
                if old_hwnd not in live_hwnds or not self._u32.IsWindow(old_hwnd) or not self._u32.IsWindowVisible(old_hwnd):
                    exe, _t0, confirmed = self._seen_dialogs.pop(old_hwnd)
                    if not confirmed:
                        self._log(f"DM-CLICKER v4 [{exe}] dialog hwnd={old_hwnd} closed manually without confirm")
                        if callable(self._on_cancel_fn):
                            try:
                                self._on_cancel_fn(exe)
                            except Exception:
                                pass


def attach_to_app(
    app: object,
    on_cancel_fn: Callable[[str], None] | None = None,
) -> DownloadManagerAutoClicker:
    existing = getattr(app, "_smm_dm_clicker", None)
    if existing is not None:
        if on_cancel_fn is not None:
            existing._on_cancel_fn = on_cancel_fn
        return existing

    last_active = {"ts": 0.0}

    def _is_queue_active() -> bool:
        if getattr(app, "_app_closing", False):
            return False
        q = getattr(app, "dl_queue", None) or []
        if any(it.get("state") in ("resolving", "bg_work", "captcha", "downloading") for it in q):
            last_active["ts"] = time.monotonic()
            return True
        return (time.monotonic() - last_active["ts"]) < 60.0

    mod = sys.modules.get(app.__class__.__module__)
    log_fn = getattr(mod, "log_event", None) if mod else None

    cfg = getattr(app, "config", {}) or {}
    enabled = bool(cfg.get("auto_confirm_dm", True))

    clicker = DownloadManagerAutoClicker(
        is_active_fn=_is_queue_active,
        log_fn=log_fn,
        on_cancel_fn=on_cancel_fn,
        enabled=enabled,
    )
    clicker.start()
    setattr(app, "_smm_dm_clicker", clicker)
    return clicker


if __name__ == "__main__":
    print("Stellaris DM Auto-Clicker v4 запущен (Gopeed / IDM / FDM / NDM / Motrix / AB DM / XDM).")
    print("Нажми Ctrl+C для выхода.\n")
    clicker = DownloadManagerAutoClicker(
        is_active_fn=lambda: True,
        log_fn=lambda m: print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True),
        enabled=True,
    )
    clicker.start()
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nОстановка...")
        clicker.stop()
