from __future__ import annotations

import atexit
import ctypes
import html as html_lib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "smm_debug.log"
_LOG_LOCK = threading.Lock()


def init_session_log() -> None:
    try:
        with _LOG_LOCK:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 2 * 1024 * 1024:
                LOG_PATH.write_text("", encoding="utf-8")
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(f"\n=== SESSION START {ts} ===\n")
    except Exception:
        pass


def log_event(msg: str) -> None:
    try:
        t = time.time()
        ms = int((t - int(t)) * 1000)
        ts = time.strftime("%H:%M:%S", time.localtime(t)) + f".{ms:03d}"
        with _LOG_LOCK:
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {msg}\n")
    except Exception:
        pass
SUPPORTED_ARCHIVES = {".zip", ".rar", ".7z"}
TEMP_DOWNLOAD_EXTS = (".gpd", ".gopeed", ".crdownload", ".part", ".tmp", ".download", ".!ut")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

_CYRILLIC_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def default_user_dir() -> str:
    return str(Path.home() / "Documents" / "Paradox Interactive" / "Stellaris")


def default_downloads_dir() -> str:
    return str(Path.home() / "Downloads")


def default_game_exe() -> str:
    candidates = [
        Path(r"C:\Game\Stellaris\stellaris.exe"),
        Path(r"C:\Games\Stellaris\stellaris.exe"),
        Path(r"C:\Program Files (x86)\GOG Galaxy\Games\Stellaris\stellaris.exe"),
        Path(r"C:\Program Files (x86)\Steam\steamapps\common\Stellaris\stellaris.exe"),
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return ""


def detect_chromium_browser() -> str:
    """Находит установленный Chromium-браузер (с приоритетом дефолтного, Vivaldi, Chrome, Edge)."""
    local = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")

    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
            ) as k:
                prog_id, _ = winreg.QueryValueEx(k, "ProgId")
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command") as k:
                cmd_val, _ = winreg.QueryValueEx(k, None)
            m = re.search(r'"([^"]+\.exe)"', cmd_val, re.IGNORECASE)
            exe = m.group(1) if m else cmd_val.split()[0]
            if exe and os.path.isfile(exe):
                low = Path(exe).name.lower()
                if any(b in low for b in ("vivaldi", "chrome", "msedge", "brave", "opera", "browser", "chromium")):
                    return exe
        except Exception:
            pass

    candidates = [
        Path(local) / "Vivaldi" / "Application" / "vivaldi.exe",
        Path(pf) / "Vivaldi" / "Application" / "vivaldi.exe",
        Path(pf86) / "Vivaldi" / "Application" / "vivaldi.exe",
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(local) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(pf) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return ""


def find_external_extractor() -> tuple[str, str] | None:
    """Ищет 7-Zip, WinRAR или UnRAR для распаковки .rar/.7z."""
    candidates = [
        ("7z", r"C:\Program Files\7-Zip\7z.exe"),
        ("7z", r"C:\Program Files (x86)\7-Zip\7z.exe"),
        ("winrar", r"C:\Program Files\WinRAR\WinRAR.exe"),
        ("winrar", r"C:\Program Files (x86)\WinRAR\WinRAR.exe"),
        ("unrar", r"C:\Program Files\WinRAR\UnRAR.exe"),
        ("unrar", r"C:\Program Files (x86)\WinRAR\UnRAR.exe"),
    ]
    for kind, path in candidates:
        if os.path.isfile(path):
            return kind, path
    for cmd, kind in [("7z", "7z"), ("WinRAR", "winrar"), ("UnRAR", "unrar")]:
        found = shutil.which(cmd)
        if found:
            return kind, found
    return None


def _zip_has_zero_blocks(archive_path: Path) -> bool:
    """Проверяет, есть ли в файле обнулённый хвост или нулевые дыры от прерванного скачивания."""
    try:
        sz = archive_path.stat().st_size
        if sz <= 0:
            return True
        with archive_path.open("rb") as fh:
            if sz >= 32:
                fh.seek(max(0, sz - 32))
                if fh.read(32) == b"\x00" * 32:
                    return True
            if zipfile.is_zipfile(archive_path):
                with zipfile.ZipFile(archive_path, "r") as zf:
                    for info in zf.infolist():
                        fh.seek(info.header_offset)
                        if fh.read(4) == b"\x00\x00\x00\x00":
                            return True
    except Exception:
        pass
    return False


def _run_external_extractor(archive_path: Path, dest_dir: Path, extractor: tuple[str, str]) -> None:
    kind, exe = extractor
    cmd = (
        [exe, "x", "-y", f"-o{dest_dir}", str(archive_path)]
        if kind == "7z"
        else [exe, "x", "-o+", "-ibck", "-y", str(archive_path), str(dest_dir) + os.sep]
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(cmd, capture_output=True, creationflags=creationflags)
    if res.returncode != 0:
        err_b = res.stderr or res.stdout or b""
        err_txt = err_b.decode("utf-8", errors="ignore").strip() or err_b.decode("cp1251", errors="ignore").strip()
        raise RuntimeError(f"Ошибка распаковки ({kind}): {err_txt or f'код {res.returncode}'}")


def extract_archive(archive_path: Path, dest_dir: Path) -> None:
    ext = archive_path.suffix.lower()
    if ext == ".zip":
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(dest_dir)
            return
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError) as exc:
            if _zip_has_zero_blocks(archive_path):
                raise RuntimeError(
                    "Архив не докачан (пустые нулевые блоки от прерванной загрузки). Удалите файл и скачайте заново."
                ) from exc
            extractor = find_external_extractor()
            if extractor and (
                isinstance(exc, NotImplementedError)
                or ("supported" in str(exc).lower() or "bad magic" in str(exc).lower())
            ):
                _run_external_extractor(archive_path, dest_dir, extractor)
                return
            raise

    extractor = find_external_extractor()
    if not extractor:
        raise RuntimeError(
            f"Для распаковки {ext} нужен WinRAR или 7-Zip (не найдены)."
        )
    _run_external_extractor(archive_path, dest_dir, extractor)


def parse_mod_fields(text: str) -> dict[str, str]:
    """Читает основные поля из .mod / descriptor.mod."""
    fields: dict[str, str] = {}
    for key in ("name", "version", "supported_version", "remote_file_id", "path", "picture"):
        m = re.search(rf'(?m)^\s*{key}\s*=\s*"([^"]*)"', text)
        if m:
            fields[key] = m.group(1).strip()
    return fields


def transliterate_cyrillic(text: str) -> str:
    out: list[str] = []
    for ch in text:
        low = ch.lower()
        if low in _CYRILLIC_MAP:
            mapped = _CYRILLIC_MAP[low]
            out.append(mapped.capitalize() if ch.isupper() and mapped else mapped)
        else:
            out.append(ch)
    return "".join(out)


def make_mod_slug(name: str, fallback: str = "") -> str:
    """Формирует чистое имя для папки и .mod-файла по названию мода (без пробелов, через _)."""
    raw = (name or "").strip() or (fallback or "").strip()
    s = transliterate_cyrillic(raw)
    s = re.sub(r"['’`]", "", s)
    s = re.sub(r"[^a-zA-Z0-9.]+", "_", s)
    s = re.sub(r"(?<!\d)\.(?!\d)", "_", s)
    s = re.sub(r"_+", "_", s).strip("_.")

    if not s and fallback:
        s = re.sub(r"[^a-zA-Z0-9_]+", "_", transliterate_cyrillic(fallback)).strip("_")
    if not s:
        s = f"mod_{zlib.crc32((raw or fallback).encode('utf-8')) & 0xFFFFFFFF}"

    if len(s) > 80:
        s = s[:80].rstrip("_.")
    if s.upper() in _WINDOWS_RESERVED:
        s = f"mod_{s}"
    return s


def build_mod_content(base_text: str, new_path_value: str, fallback_name: str) -> str:
    """Берёт метаданные мода, убирает старые path/archive и прописывает точный path."""
    lines = base_text.splitlines()
    filtered = []
    has_name = False
    for line in lines:
        stripped = line.strip()
        if re.match(r"^(path|archive)\s*=", stripped):
            continue
        if re.match(r"^name\s*=", stripped):
            has_name = True
        filtered.append(line)

    if not has_name:
        filtered.insert(0, f'name="{fallback_name}"')

    while filtered and not filtered[-1].strip():
        filtered.pop()

    filtered.append(f'path="{new_path_value}"')
    return "\n".join(filtered) + "\n"


def compute_paradox_path(user_dir: Path, storage_dir: Path, folder_name: str) -> str:
    """Возвращает 'mod/<папка>' для стандартной папки или полный путь со слэшами '/'."""
    default_mod_dir = (user_dir / "mod").resolve()
    target_dir = (storage_dir / folder_name).resolve()
    try:
        rel = target_dir.relative_to(default_mod_dir)
        return "mod/" + rel.as_posix()
    except ValueError:
        return target_dir.as_posix()


def resolve_mod_folder_path(path_str: str, user_dir: Path) -> Path | None:
    if not path_str:
        return None
    p = Path(path_str)
    if not p.is_absolute():
        p = user_dir / p
    return p


def is_protected_path(target: Path, user_dir: Path, storage_dir: Path) -> bool:
    try:
        res = target.resolve()
        protected = {
            user_dir.resolve(),
            (user_dir / "mod").resolve(),
            storage_dir.resolve(),
        }
        return res in protected
    except Exception:
        return True


def detect_game_version(game_exe: str) -> str:
    if not game_exe:
        return ""
    ls = Path(game_exe).parent / "launcher-settings.json"
    if ls.is_file():
        try:
            data = json.loads(ls.read_text(encoding="utf-8", errors="ignore"))
            raw = data.get("rawVersion") or data.get("version") or ""
            m = re.search(r"v?\d+\.\d+(?:\.\d+)?", str(raw))
            if m:
                return m.group(0)
        except Exception:
            pass
    return ""


def versions_compatible(mod_supported: str, game_ver: str) -> str:
    if not mod_supported or not game_ver:
        return "unknown"
    m_game = re.search(r"(\d+)\.(\d+)", game_ver)
    if not m_game:
        return "unknown"
    m_mod = re.search(r"(\d+)\.(\d+|\*)", mod_supported)
    if not m_mod:
        return "unknown"
    if m_mod.group(1) != m_game.group(1):
        return "warn"
    if m_mod.group(2) == "*" or m_mod.group(2) == m_game.group(2):
        return "ok"
    return "warn"


# --- Steam Workshop & Skymods helpers ---

def extract_steam_ids_from_text(text: str) -> list[str]:
    """Достаёт все Workshop ID из вставленных ссылок или списка чисел."""
    seen: set[str] = set()
    result: list[str] = []

    for m in re.finditer(r"[?&]id=(\d{6,12})", text):
        wid = m.group(1)
        if wid not in seen:
            seen.add(wid)
            result.append(wid)

    for line in text.splitlines():
        clean = line.strip()
        if re.fullmatch(r"\d{6,12}", clean) and clean not in seen:
            seen.add(clean)
            result.append(clean)

    return result


def _http_fetch(url: str, data: dict | None = None, timeout: int = 12) -> str:
    encoded = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=encoded, headers=HTTP_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="ignore")


def resolve_steam_items(raw_ids: list[str]) -> list[dict[str, str]]:
    """Раскрывает коллекции Steam Workshop и получает названия модов."""
    expanded_ids: list[str] = []
    seen: set[str] = set()
    titles: dict[str, str] = {}

    def add_id(wid: str) -> None:
        if wid not in seen:
            seen.add(wid)
            expanded_ids.append(wid)

    collection_children: dict[str, list[str]] = {}
    if raw_ids:
        try:
            payload: dict[str, str] = {"collectioncount": str(len(raw_ids))}
            for i, wid in enumerate(raw_ids):
                payload[f"publishedfileids[{i}]"] = wid
            resp_txt = _http_fetch(
                "https://api.steampowered.com/ISteamRemoteStorage/GetCollectionDetails/v1/",
                data=payload,
                timeout=12,
            )
            data = json.loads(resp_txt)
            for item in data.get("response", {}).get("collectiondetails", []):
                cid = str(item.get("publishedfileid", ""))
                children = item.get("children") or []
                if children:
                    mods_only = [
                        str(ch["publishedfileid"])
                        for ch in children
                        if ch.get("publishedfileid") and int(ch.get("filetype", 0)) == 0
                    ]
                    collection_children[cid] = mods_only or [
                        str(ch["publishedfileid"])
                        for ch in children
                        if ch.get("publishedfileid")
                    ]
        except Exception:
            pass

    for wid in raw_ids:
        if wid in collection_children:
            for child_id in collection_children[wid]:
                add_id(child_id)
        else:
            if not collection_children:
                try:
                    page = _http_fetch(
                        f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}",
                        timeout=10,
                    )
                    child_matches = re.findall(r'id="sharedfile_(\d{6,12})"', page)
                    if child_matches:
                        for ch_id in child_matches:
                            add_id(ch_id)
                        continue
                    tm = re.search(r'<div class="workshopItemTitle">([^<]+)</div>', page)
                    if tm:
                        titles[wid] = html_lib.unescape(tm.group(1)).strip()
                except Exception:
                    pass
            add_id(wid)

    for start in range(0, len(expanded_ids), 50):
        chunk = expanded_ids[start : start + 50]
        try:
            payload = {"itemcount": str(len(chunk))}
            for i, wid in enumerate(chunk):
                payload[f"publishedfileids[{i}]"] = wid
            resp_txt = _http_fetch(
                "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/",
                data=payload,
                timeout=12,
            )
            data = json.loads(resp_txt)
            for det in data.get("response", {}).get("publishedfiledetails", []):
                pid = str(det.get("publishedfileid", ""))
                title = str(det.get("title", "")).strip()
                if pid and title:
                    titles[pid] = title
        except Exception:
            break

    return [
        {
            "id": wid,
            "name": titles.get(wid, f"Workshop Mod {wid}"),
        }
        for wid in expanded_ids
    ]


def _http_fetch_get(url: str, timeout: int = 12) -> str:
    """Пробует Windows curl.exe (обходит базовую блокировку Python urllib), затем urllib."""
    if os.name == "nt":
        try:
            res = subprocess.run(
                [
                    "curl.exe", "-L", "-s", "--compressed",
                    "--max-time", str(timeout),
                    "-A", HTTP_HEADERS["User-Agent"],
                    "-H", "Accept-Language: ru-RU,ru;q=0.9,en-US;q=0.8",
                    url,
                ],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0 and res.stdout:
                txt = res.stdout.decode("utf-8", errors="ignore")
                if "Just a moment..." not in txt and "<title>Attention Required!" not in txt:
                    return txt
        except Exception:
            pass
    return _http_fetch(url, timeout=timeout)


def _extract_host_link(html_text: str, mod_id: str) -> str | None:
    """Ищет прямую ссылку на modsbase.com / sharemods.com в HTML или JSON."""
    unescaped = html_text.replace("\\/", "/")
    links = re.findall(
        r'https?://(?:www\.)?(?:modsbase|sharemods)\.com/[a-zA-Z0-9]+(?:/[^"\'<>\s\\]*)?',
        unescaped,
    )
    if not links:
        return None
    cleaned = [html_lib.unescape(u).rstrip(".,;)") for u in links]
    for u in cleaned:
        if mod_id in u:
            return u
    if mod_id in unescaped or len(cleaned) == 1:
        return cleaned[0]
    return None


_SKYMODS_PING_LOCK = threading.Lock()
_SKYMODS_PING_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_SKYMODS_ENDPOINTS: dict[str, tuple[str, str]] = {
    "smods": ("stellaris.smods.ru", "https://stellaris.smods.ru/"),
    "beta": ("beta.skymods.io", "https://beta.skymods.io/stellaris"),
}


def _check_single_skymods_service(key: str, label: str, url: str, timeout: float = 4.0) -> dict[str, Any]:
    t0 = time.monotonic()
    hdrs = {"User-Agent": HTTP_HEADERS["User-Agent"]}
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                code = int(getattr(resp, "status", 200) or 200)
                if method == "GET":
                    resp.read(512)
                ms = round((time.monotonic() - t0) * 1000)
                return {
                    "key": key,
                    "label": label,
                    "url": url,
                    "reachable": 200 <= code < 400,
                    "direct_ok": 200 <= code < 400,
                    "status": code,
                    "latency_ms": ms,
                    "error": "",
                }
        except urllib.error.HTTPError as he:
            if he.code == 405 and method == "HEAD":
                continue
            ms = round((time.monotonic() - t0) * 1000)
            srv = str(he.headers.get("Server") or "").lower()
            is_cf = ("cloudflare" in srv) or bool(he.headers.get("CF-Ray")) or bool(he.headers.get("cf-mitigated"))
            # 403/429/503 от Cloudflare доступны из браузера; 520-526/451/500/502/504 — недоступны
            cf_browser_ok = is_cf and he.code in (403, 429, 503)
            return {
                "key": key,
                "label": label,
                "url": url,
                "reachable": cf_browser_ok,
                "direct_ok": False,
                "status": int(he.code),
                "latency_ms": ms,
                "error": f"HTTP {he.code}",
            }
        except Exception as exc:
            ms = round((time.monotonic() - t0) * 1000)
            return {
                "key": key,
                "label": label,
                "url": url,
                "reachable": False,
                "direct_ok": False,
                "status": 0,
                "latency_ms": ms,
                "error": str(exc)[:80],
            }
    return {
        "key": key,
        "label": label,
        "url": url,
        "reachable": False,
        "direct_ok": False,
        "status": 0,
        "latency_ms": round((time.monotonic() - t0) * 1000),
        "error": "no response",
    }


def get_cached_skymods_probe(max_age_sec: float = 45.0) -> dict[str, dict[str, Any]] | None:
    with _SKYMODS_PING_LOCK:
        ts = float(_SKYMODS_PING_CACHE.get("ts") or 0.0)
        data = _SKYMODS_PING_CACHE.get("data")
        if data and (time.monotonic() - ts) < max_age_sec:
            return dict(data)
    return None


def probe_skymods_services(timeout: float = 4.0, use_cache: bool = True, max_age_sec: float = 45.0) -> dict[str, dict[str, Any]]:
    """Пингует зеркала Skymods (stellaris.smods.ru и beta.skymods.io) перед подключением."""
    if use_cache:
        cached = get_cached_skymods_probe(max_age_sec=max_age_sec)
        if cached is not None:
            return cached

    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(_SKYMODS_ENDPOINTS)) as pool:
        futs = {
            pool.submit(_check_single_skymods_service, k, lbl, u, timeout): k
            for k, (lbl, u) in _SKYMODS_ENDPOINTS.items()
        }
        for fut, k in futs.items():
            try:
                results[k] = fut.result()
            except Exception as exc:
                lbl, u = _SKYMODS_ENDPOINTS[k]
                results[k] = {
                    "key": k,
                    "label": lbl,
                    "url": u,
                    "reachable": False,
                    "direct_ok": False,
                    "status": 0,
                    "latency_ms": 0,
                    "error": str(exc)[:80],
                }

    with _SKYMODS_PING_LOCK:
        _SKYMODS_PING_CACHE["ts"] = time.monotonic()
        _SKYMODS_PING_CACHE["data"] = dict(results)
    log_event(
        "PING_SERVICES "
        + " ".join(
            f"{k}=ok({v.get('status')},{v.get('latency_ms')}ms)" if v.get("reachable") else f"{k}=fail({v.get('error') or v.get('status')})"
            for k, v in results.items()
        )
    )
    return results


def choose_skymods_source(probe: dict[str, dict[str, Any]] | None, source_pref: str = "auto") -> str | None:
    """Выбирает доступный сервис поиска модов ('smods' | 'beta' | None)."""
    if not probe:
        return "beta" if source_pref == "beta" else "smods"
    s_ok = bool(probe.get("smods", {}).get("reachable"))
    b_ok = bool(probe.get("beta", {}).get("reachable"))
    s_direct = bool(probe.get("smods", {}).get("direct_ok"))
    b_direct = bool(probe.get("beta", {}).get("direct_ok"))

    if source_pref == "beta":
        if b_ok:
            return "beta"
        return "smods" if s_ok else None
    if source_pref == "smods":
        if s_ok:
            return "smods"
        return "beta" if b_ok else None

    if b_ok and not s_ok:
        return "beta"
    if b_direct and not s_direct:
        return "beta"
    if s_ok:
        return "smods"
    if b_ok:
        return "beta"
    return None


def format_skymods_ping_summary(probe: dict[str, dict[str, Any]], chosen: str | None) -> str:
    parts = []
    for k in ("beta", "smods"):
        info = probe.get(k, {})
        lbl = info.get("label", k)
        if info.get("reachable"):
            tag = "✓" if info.get("direct_ok") else "CF✓"
            parts.append(f"{lbl} {tag} ({info.get('latency_ms', 0)}мс)")
        else:
            parts.append(f"{lbl} ✕")
    if chosen == "beta":
        return f"Сервис: beta.skymods.io ({', '.join(parts)})"
    if chosen == "smods":
        return f"Сервис: stellaris.smods.ru ({', '.join(parts)})"
    return f"⚠ Сервисы недоступны ({', '.join(parts)})"


def resolve_skymods_url(mod_id: str, mod_name: str, source_pref: str = "auto") -> tuple[str, str]:
    """Ищет прямую ссылку modsbase.com в фоне с учётом доступности зеркал (smods.ru и beta.skymods.io)."""
    q_id = urllib.parse.quote(mod_id)
    smods_search = f"https://stellaris.smods.ru/?s={q_id}&app=281990"
    smods_api = f"https://stellaris.smods.ru/wp-json/wp/v2/posts?search={q_id}"
    beta_search = f"https://beta.skymods.io/stellaris?q={q_id}"
    smods_fallback = f"https://stellaris.smods.ru/?s={q_id}&app=281990#smm_id={q_id}"

    probe = probe_skymods_services(timeout=3.5, use_cache=True)
    chosen = choose_skymods_source(probe, source_pref)

    if chosen == "beta" or (source_pref == "beta" and chosen is None):
        order = [("beta.skymods.io", beta_search)]
        if probe.get("smods", {}).get("reachable"):
            order.extend([("smods API", smods_api), ("stellaris.smods.ru", smods_search)])
        fallback = (beta_search, "beta.skymods.io")
    elif source_pref == "smods":
        order = [("smods API", smods_api), ("stellaris.smods.ru", smods_search), ("beta.skymods.io", beta_search)]
        fallback = (smods_fallback, "stellaris.smods.ru (автоклик)")
    else:
        order = [
            ("beta.skymods.io", beta_search),
            ("smods API", smods_api),
            ("stellaris.smods.ru", smods_search),
        ]
        fallback = (
            (beta_search, "beta.skymods.io")
            if chosen == "beta"
            else (smods_fallback, "stellaris.smods.ru (автоклик)")
        )

    for src_name, url in order:
        try:
            page = _http_fetch_get(url, timeout=10)
            if not page:
                continue
            direct = _extract_host_link(page, mod_id)
            if direct:
                return direct, f"{src_name} → modsbase"

            if "beta.skymods.io" in url:
                rel_hits = re.findall(r'href=["\'](/stellaris/\d+)(?:#[^"\']*)?["\']', page)
                for rel in rel_hits[:2]:
                    try:
                        post_html = _http_fetch_get(f"https://beta.skymods.io{rel}", timeout=10)
                        direct = _extract_host_link(post_html, mod_id)
                        if direct:
                            return direct, f"{src_name} → modsbase"
                    except Exception:
                        continue

            if "stellaris.smods.ru" in url and "wp-json" not in url:
                post_links = re.findall(r'https?://stellaris\.smods\.ru/archives/\d+/?', page)
                for post_url in post_links[:2]:
                    try:
                        post_html = _http_fetch_get(post_url, timeout=10)
                        direct = _extract_host_link(post_html, mod_id)
                        if direct:
                            return direct, f"{src_name} → modsbase"
                    except Exception:
                        continue
        except Exception:
            continue

    return fallback


# --- Smart Downloads (Gopeed) inspection helpers ---

def has_active_download_temp(file_path: Path) -> bool:
    """Проверяет, не качает ли сейчас Gopeed или браузер этот файл."""
    parent = file_path.parent
    for ext in TEMP_DOWNLOAD_EXTS:
        if (parent / (file_path.name + ext)).exists():
            return True
        if (parent / (file_path.stem + ext)).exists():
            return True
    return False


def inspect_zip_as_stellaris_mod(zip_path: Path) -> tuple[bool, list[str]]:
    """Быстро проверяет заголовок ZIP (без распаковки): есть ли внутри рабочий .mod / descriptor.mod."""
    try:
        if not zipfile.is_zipfile(zip_path):
            return False, []
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            mod_entries = [n for n in names if n.lower().endswith(".mod") and "__MACOSX" not in n]
            if not mod_entries:
                return False, []

            mod_entries.sort(key=lambda n: (0 if n.lower().endswith("descriptor.mod") else 1, len(n)))
            sample_text = zf.read(mod_entries[0]).decode("utf-8-sig", errors="ignore")
            fields = parse_mod_fields(sample_text)
            if not fields and "name=" not in sample_text and "supported_version" not in sample_text:
                return False, []

            found_ids: list[str] = []
            if fields.get("remote_file_id"):
                found_ids.append(fields["remote_file_id"])
            for fid in re.findall(r"\d{7,12}", zip_path.name):
                if fid not in found_ids:
                    found_ids.append(fid)
            return True, found_ids
    except Exception:
        return False, []


def inspect_external_archive_as_mod(arc_path: Path) -> bool:
    """Проверяет список файлов внутри .rar / .7z без распаковки на наличие .mod."""
    ext = find_external_extractor()
    if not ext:
        return False
    kind, exe = ext
    try:
        cmd = [exe, "l", str(arc_path)] if kind == "7z" else [exe, "lb", str(arc_path)]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return res.returncode == 0 and ".mod" in (res.stdout or "").lower()
    except Exception:
        return False


def is_candidate_download_mod(
    file_path: Path,
    expected_ids: set[str],
    expected_keywords: set[str],
) -> tuple[bool, list[str]]:
    """Определяет, относится ли свежескачанный архив из Downloads к модам Stellaris (Gopeed, браузер и др.)."""
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_ARCHIVES:
        return False, []
    if has_active_download_temp(file_path):
        return False, []

    fname_ids = re.findall(r"\d{7,12}", file_path.name)
    matched_expected = [fid for fid in fname_ids if fid in expected_ids]

    if ext == ".zip":
        is_mod, zip_ids = inspect_zip_as_stellaris_mod(file_path)
        if not is_mod:
            return False, []
        all_ids = list(dict.fromkeys(matched_expected + zip_ids))
        return True, all_ids

    if matched_expected or re.match(r"^\d{8,12}[_-]", file_path.name):
        return True, matched_expected or fname_ids
    low_name = file_path.stem.lower()
    if expected_keywords and any(kw in low_name for kw in expected_keywords):
        return True, fname_ids
    if inspect_external_archive_as_mod(file_path):
        return True, fname_ids
    return False, []


# --- Win32 compact popup window manager (for Chromium --app= captcha windows) ---

class PopupWindowHelper:
    """Управляет окнами Vivaldi: DPI-сетка без наложений, Win32-докинг внутрь GUI и автозакрытие."""

    GWL_STYLE = -16
    GWL_EXSTYLE = -20
    WS_CHILD = 0x40000000
    WS_VISIBLE = 0x10000000
    WS_CLIPSIBLINGS = 0x04000000
    WS_CLIPCHILDREN = 0x02000000
    WS_STRIP_TOP = 0x80CF0000  # POPUP|CAPTION|THICKFRAME|MIN|MAX|SYSMENU|BORDER|DLGFRAME
    WS_EX_STRIP_TOP = 0x00060301  # APPWINDOW|STATICEDGE|CLIENTEDGE|WINDOWEDGE|DLGMODALFRAME

    def __init__(self) -> None:
        self._launch_lock = threading.Lock()
        self._track_lock = threading.Lock()
        self._is_win = os.name == "nt"
        self._closing = threading.Event()
        self._tracked_hwnds: set[int] = set()
        self._docked_styles: dict[int, tuple[int, int]] = {}
        self._docked_parents: dict[int, int] = {}
        self._init_win32()

    def _init_win32(self) -> None:
        if not self._is_win:
            return
        import ctypes.wintypes as wt

        u32 = ctypes.windll.user32
        self._u32 = u32
        self._is64 = ctypes.sizeof(ctypes.c_void_p) == 8
        self._get_wl = u32.GetWindowLongPtrW if self._is64 else u32.GetWindowLongW
        self._set_wl = u32.SetWindowLongPtrW if self._is64 else u32.SetWindowLongW
        self._get_wl.argtypes = [wt.HWND, ctypes.c_int]
        self._get_wl.restype = ctypes.c_ssize_t
        self._set_wl.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
        self._set_wl.restype = ctypes.c_ssize_t

        u32.SetParent.argtypes = [wt.HWND, wt.HWND]
        u32.SetParent.restype = wt.HWND
        u32.GetAncestor.argtypes = [wt.HWND, ctypes.c_uint]
        u32.GetAncestor.restype = wt.HWND
        u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u32.GetClientRect.restype = wt.BOOL
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u32.GetWindowRect.restype = wt.BOOL
        u32.GetWindowTextLengthW.argtypes = [wt.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.SetWindowPos.argtypes = [
            wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint
        ]
        u32.SetWindowPos.restype = wt.BOOL
        u32.PostMessageW.argtypes = [wt.HWND, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        u32.PostMessageW.restype = wt.BOOL
        u32.IsWindow.argtypes = [wt.HWND]
        u32.IsWindow.restype = wt.BOOL
        u32.IsWindowVisible.argtypes = [wt.HWND]
        u32.IsWindowVisible.restype = wt.BOOL
        u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wt.BOOL

    def send_background_click(
        self,
        parent_hwnd: int,
        x: int,
        y: int,
        vw: int = 0,
        vh: int = 0,
    ) -> bool:
        if not self._is_win or not parent_hwnd:
            return False
        import ctypes.wintypes as wt

        u32 = self._u32
        if not u32.IsWindow(parent_hwnd):
            return False

        # Не перебиваем мышь, если пользователь сейчас зажал ЛКМ или ПКМ
        try:
            if (u32.GetAsyncKeyState(0x01) & 0x8000) or (u32.GetAsyncKeyState(0x02) & 0x8000):
                return False
        except Exception:
            pass

        # Ищем Chrome_RenderWidgetHostHWND с наибольшей площадью — это точный viewport страницы
        best_hw = 0
        best_area = 0

        def cb(hwnd, _lp):
            nonlocal best_hw, best_area
            buf = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(hwnd, buf, 64)
            if buf.value == "Chrome_RenderWidgetHostHWND":
                rc = wt.RECT()
                if u32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    w = int(rc.right - rc.left)
                    h = int(rc.bottom - rc.top)
                    if w >= 80 and h >= 80 and (w * h) > best_area:
                        best_area = w * h
                        best_hw = int(hwnd)
            return True

        cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_void_p)
        u32.EnumChildWindows.argtypes = [wt.HWND, cb_type, ctypes.c_void_p]
        u32.EnumChildWindows.restype = wt.BOOL
        u32.EnumChildWindows(parent_hwnd, cb_type(cb), 0)

        rect = wt.RECT()
        if best_hw and u32.GetWindowRect(best_hw, ctypes.byref(rect)):
            left, top = int(rect.left), int(rect.top)
            rw, rh = int(rect.right - rect.left), int(rect.bottom - rect.top)
        else:
            cr = wt.RECT()
            if not u32.GetClientRect(parent_hwnd, ctypes.byref(cr)):
                return False
            pt0 = wt.POINT(0, 0)
            u32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
            u32.ClientToScreen.restype = wt.BOOL
            if not u32.ClientToScreen(parent_hwnd, ctypes.byref(pt0)):
                return False
            left, top = int(pt0.x), int(pt0.y)
            rw, rh = int(cr.right - cr.left), int(cr.bottom - cr.top)

        if rw < 80 or rh < 80:
            return False

        if vw > 0 and vh > 0:
            sx = left + int(round((x / vw) * rw))
            sy = top + int(round((y / vh) * rh))
        else:
            sx = left + int(x)
            sy = top + int(y)

        # Проверяем, что точка реально видна на экране и принадлежит именно карточке капчи
        u32.WindowFromPoint.argtypes = [wt.POINT]
        u32.WindowFromPoint.restype = wt.HWND
        u32.IsChild.argtypes = [wt.HWND, wt.HWND]
        u32.IsChild.restype = wt.BOOL
        hit = int(u32.WindowFromPoint(wt.POINT(sx, sy)) or 0)
        if not hit:
            return False
        if hit != int(parent_hwnd) and not u32.IsChild(parent_hwnd, hit):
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
            _fields_ = [
                ("mi", _MOUSEINPUT),
                ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT),
            ]

        class _INPUT(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_uint32),
                ("u", _INPUT_U),
            ]

        u32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        u32.GetCursorPos.restype = wt.BOOL
        u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        u32.SetCursorPos.restype = wt.BOOL
        u32.SendInput.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
        u32.SendInput.restype = ctypes.c_uint

        old_pt = wt.POINT()
        has_old = bool(u32.GetCursorPos(ctypes.byref(old_pt)))

        # Короткий плавный подвод + аппаратный клик SendInput (Turnstile игнорирует PostMessage)
        try:
            u32.SetCursorPos(sx - 18, sy - 6)
            time.sleep(0.02)
            u32.SetCursorPos(sx - 5, sy - 2)
            time.sleep(0.02)
            u32.SetCursorPos(sx, sy)
            time.sleep(0.025)

            inp_down = _INPUT(type=0, u=_INPUT_U(mi=_MOUSEINPUT(0, 0, 0, 0x0002, 0, 0)))
            inp_up = _INPUT(type=0, u=_INPUT_U(mi=_MOUSEINPUT(0, 0, 0, 0x0004, 0, 0)))
            u32.SendInput(1, ctypes.byref(inp_down), ctypes.sizeof(_INPUT))
            time.sleep(0.04)
            u32.SendInput(1, ctypes.byref(inp_up), ctypes.sizeof(_INPUT))
            time.sleep(0.015)
        finally:
            if has_old:
                u32.SetCursorPos(old_pt.x, old_pt.y)
        return True

    def get_dpi_scale(self) -> float:
        if not self._is_win:
            return 1.0
        try:
            dpi = int(self._u32.GetDpiForSystem())
            if dpi >= 96:
                return dpi / 96.0
        except Exception:
            pass
        try:
            hdc = self._u32.GetDC(0)
            dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)
            self._u32.ReleaseDC(0, hdc)
            if dpi >= 96:
                return dpi / 96.0
        except Exception:
            pass
        return 1.0

    def get_work_area(self) -> tuple[int, int, int, int]:
        if not self._is_win:
            return (0, 0, 1920, 1040)
        import ctypes.wintypes as wt

        rect = wt.RECT()
        try:
            if self._u32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                w = max(640, int(rect.right - rect.left))
                h = max(480, int(rect.bottom - rect.top))
                return (int(rect.left), int(rect.top), w, h)
        except Exception:
            pass
        sw = int(self._u32.GetSystemMetrics(0) or 1920)
        sh = int(self._u32.GetSystemMetrics(1) or 1080)
        return (0, 0, sw, max(480, sh - 48))

    def get_offscreen_pos(self) -> tuple[int, int]:
        if not self._is_win:
            return (-2600, 60)
        try:
            vx = int(self._u32.GetSystemMetrics(76))
            return (vx - 2600, 60)
        except Exception:
            return (-2600, 60)

    def ensure_clip_children(self, hwnd: int | None) -> None:
        if not self._is_win or not hwnd:
            return
        try:
            st = int(self._get_wl(hwnd, self.GWL_STYLE))
            if not (st & self.WS_CLIPCHILDREN):
                self._set_wl(hwnd, self.GWL_STYLE, st | self.WS_CLIPCHILDREN)
        except Exception:
            pass

    def _visible_browser_hwnds(self) -> set[int]:
        if not self._is_win:
            return set()
        import ctypes.wintypes as wt

        u32 = self._u32
        found: set[int] = set()
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def cb(hwnd: int, _lp: int) -> bool:
            if not u32.IsWindowVisible(hwnd) or u32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            buf = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(hwnd, buf, 64)
            if not buf.value.startswith(("Chrome_WidgetWin", "MozillaWindowClass")):
                return True
            rect = wt.RECT()
            if u32.GetWindowRect(hwnd, ctypes.byref(rect)):
                if (rect.right - rect.left) >= 160 and (rect.bottom - rect.top) >= 100:
                    root_hwnd = u32.GetAncestor(hwnd, 2) or hwnd
                    found.add(int(root_hwnd))
            return True

        u32.EnumWindows(enum_proc(cb), 0)
        with self._track_lock:
            found -= set(self._docked_parents.keys())
        return found

    def is_docked(self, hwnd: int | None) -> bool:
        if not hwnd:
            return False
        with self._track_lock:
            return int(hwnd) in self._docked_parents

    def is_window_alive(self, hwnd: int | None) -> bool:
        if not self._is_win or not hwnd:
            return False
        try:
            if not self._u32.IsWindow(hwnd):
                return False
            return True if self.is_docked(hwnd) else bool(self._u32.IsWindowVisible(hwnd))
        except Exception:
            return False

    def get_window_title(self, hwnd: int | None) -> str:
        if not self._is_win or not hwnd:
            return ""
        try:
            length = self._u32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return ""
            buf = ctypes.create_unicode_buffer(length + 1)
            self._u32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value
        except Exception:
            return ""

    def dock_window(self, hwnd: int | None, parent_hwnd: int, width: int, height: int) -> bool:
        if not self._is_win or not hwnd or not parent_hwnd:
            return False
        try:
            if not self._u32.IsWindow(hwnd) or not self._u32.IsWindow(parent_hwnd):
                return False
            self.ensure_clip_children(parent_hwnd)
            with self._track_lock:
                if int(hwnd) not in self._docked_styles:
                    orig_st = int(self._get_wl(hwnd, self.GWL_STYLE))
                    orig_ex = int(self._get_wl(hwnd, self.GWL_EXSTYLE))
                    self._docked_styles[int(hwnd)] = (orig_st, orig_ex)
                else:
                    orig_st, orig_ex = self._docked_styles[int(hwnd)]
                self._docked_parents[int(hwnd)] = int(parent_hwnd)
                self._tracked_hwnds.add(int(hwnd))

            new_st = (orig_st & ~self.WS_STRIP_TOP) | self.WS_CHILD | self.WS_VISIBLE | self.WS_CLIPSIBLINGS
            new_ex = orig_ex & ~self.WS_EX_STRIP_TOP
            self._set_wl(hwnd, self.GWL_STYLE, new_st)
            self._set_wl(hwnd, self.GWL_EXSTYLE, new_ex)
            self._u32.SetParent(hwnd, parent_hwnd)
            # 0x0074 = SWP_NOZORDER|SWP_NOACTIVATE|SWP_FRAMECHANGED|SWP_SHOWWINDOW (без перехвата фокуса и мигания)
            self._u32.SetWindowPos(hwnd, 0, 0, 0, max(120, int(width)), max(100, int(height)), 0x0074)
            return True
        except Exception:
            return False

    def resize_docked_window(self, hwnd: int | None, parent_hwnd: int | None = None) -> None:
        if not self._is_win or not hwnd:
            return
        import ctypes.wintypes as wt

        try:
            if not self._u32.IsWindow(hwnd):
                return
            with self._track_lock:
                ph = parent_hwnd or self._docked_parents.get(int(hwnd))
            if not ph or not self._u32.IsWindow(ph):
                return
            rc = wt.RECT()
            if self._u32.GetClientRect(ph, ctypes.byref(rc)):
                w, h = int(rc.right - rc.left), int(rc.bottom - rc.top)
                if w >= 80 and h >= 80:
                    self._u32.SetWindowPos(hwnd, 0, 0, 0, w, h, 0x0054)
        except Exception:
            pass

    def undock_window(
        self,
        hwnd: int | None,
        park: bool = False,
        rect: tuple[int, int, int, int] | None = None,
        hide: bool = False,
    ) -> None:
        if not self._is_win or not hwnd:
            return
        with self._track_lock:
            styles = self._docked_styles.pop(int(hwnd), None)
            was_docked = self._docked_parents.pop(int(hwnd), None) is not None
        try:
            if not self._u32.IsWindow(hwnd):
                return
            if hide:
                self._u32.ShowWindow(hwnd, 0)
            if was_docked:
                self._u32.SetParent(hwnd, 0)
                if styles:
                    st0 = (styles[0] & ~self.WS_VISIBLE) if hide else styles[0]
                    self._set_wl(hwnd, self.GWL_STYLE, st0)
                    self._set_wl(hwnd, self.GWL_EXSTYLE, styles[1])
            if hide:
                return
            if park:
                self.park_offscreen(hwnd)
            elif rect is not None:
                x, y, w, h = rect
                self._u32.ShowWindow(hwnd, 4)
                self._u32.SetWindowPos(hwnd, 0, int(x), int(y), int(w), int(h), 0x0070)
        except Exception:
            pass

    def park_offscreen(self, hwnd: int | None) -> None:
        if not self._is_win or not hwnd:
            return
        if self.is_docked(hwnd):
            self.undock_window(hwnd, park=False)
        try:
            scale = self.get_dpi_scale()
            ox, oy = self.get_offscreen_pos()
            self._u32.SetWindowPos(hwnd, 0, ox, oy, int(380 * scale), int(230 * scale), 0x0034)
        except Exception:
            pass

    def show_on_screen(self, hwnd: int | None, rect: tuple[int, int, int, int]) -> None:
        if not self._is_win or not hwnd:
            return
        if self.is_docked(hwnd):
            self.undock_window(hwnd, park=False, rect=rect)
            return
        x, y, w, h = rect
        try:
            self._u32.ShowWindow(hwnd, 4)
            self._u32.SetWindowPos(hwnd, 0, int(x), int(y), int(w), int(h), 0x0070)
        except Exception:
            pass

    def get_max_floating_slots(self, mini: bool = True) -> int:
        _, _, wa_w, wa_h = self.get_work_area()
        scale = self.get_dpi_scale()
        gap = max(6, int(6 * scale))
        margin = max(8, int(8 * scale))
        usable_w = max(360, wa_w - margin * 2)
        usable_h = max(240, wa_h - margin * 2)
        min_w = int((355 if mini else 420) * scale)
        min_h = int((225 if mini else 340) * scale)
        cols = max(1, (usable_w + gap) // (min_w + gap))
        rows = max(1, (usable_h + gap) // (min_h + gap))
        return max(1, min(20, cols * rows))

    def compute_slot_rect(
        self,
        slot_idx: int,
        max_slots: int,
        screen_w: int = 0,
        screen_h: int = 0,
        mini: bool = False,
    ) -> tuple[int, int, int, int]:
        wa_x, wa_y, wa_w, wa_h = self.get_work_area()
        scale = self.get_dpi_scale()
        gap = max(6, int(6 * scale))
        margin = max(8, int(8 * scale))
        usable_w = max(360, wa_w - margin * 2)
        usable_h = max(240, wa_h - margin * 2)

        min_w = int((355 if mini else 420) * scale)
        min_h = int((225 if mini else 340) * scale)
        max_cols = max(1, (usable_w + gap) // (min_w + gap))
        max_rows = max(1, (usable_h + gap) // (min_h + gap))
        capacity = max(1, min(20, max_cols * max_rows))
        n = max(1, min(max_slots, capacity))

        if n == 1 and not mini:
            w = min(int(580 * scale), usable_w)
            h = min(int(680 * scale), usable_h)
            return int(wa_x + (wa_w - w) // 2), int(wa_y + (wa_h - h) // 2), int(w), int(h)

        cols = min(n, max_cols)
        rows = max(1, min(max_rows, (n + cols - 1) // cols))
        cell_w = max(200, (usable_w - gap * (cols - 1)) // cols)
        cell_h = max(160, (usable_h - gap * (rows - 1)) // rows)
        w = min(int((395 if mini else 560) * scale), cell_w)
        h = min(int((245 if mini else 660) * scale), cell_h)

        idx = slot_idx % (cols * rows)
        col, row = idx % cols, idx // cols
        cell_x = wa_x + margin + col * (cell_w + gap)
        cell_y = wa_y + margin + row * (cell_h + gap)
        return int(cell_x + max(0, (cell_w - w) // 2)), int(cell_y + max(0, (cell_h - h) // 2)), int(w), int(h)

    def open_compact_window(
        self,
        url: str,
        browser_exe: str,
        rect: tuple[int, int, int, int],
        start_hidden: bool = False,
    ) -> int | None:
        if self._closing.is_set():
            return None
        x, y, w, h = rect
        if not browser_exe or not os.path.isfile(browser_exe):
            webbrowser.open_new(url)
            return None

        scale = self.get_dpi_scale()
        init_x, init_y = self.get_offscreen_pos() if start_hidden else (x, y)
        init_w, init_h = (int(380 * scale), int(230 * scale)) if start_hidden else (w, h)

        with self._launch_lock:
            if self._closing.is_set():
                return None
            before = self._visible_browser_hwnds()
            subprocess.Popen([
                browser_exe,
                f"--app={url}",
                f"--window-size={init_w},{init_h}",
                f"--window-position={init_x},{init_y}",
            ])
            if not self._is_win:
                return None

            deadline = time.monotonic() + 4.5
            new_hwnd: int | None = None
            while time.monotonic() < deadline:
                if self._closing.is_set():
                    for hnd in self._visible_browser_hwnds() - before:
                        self.close_window(hnd)
                    return None
                time.sleep(0.05)
                diff = self._visible_browser_hwnds() - before
                if diff:
                    new_hwnd = sorted(diff)[-1]
                    break

            if new_hwnd:
                with self._track_lock:
                    self._tracked_hwnds.add(int(new_hwnd))
                if self._closing.is_set():
                    self.close_window(new_hwnd)
                    return None
                if start_hidden:
                    self.park_offscreen(new_hwnd)
                else:
                    time.sleep(0.08)
                    self.show_on_screen(new_hwnd, rect)
            return new_hwnd

    def close_window(self, hwnd: int | None) -> None:
        if not self._is_win or not hwnd:
            return
        if self.is_docked(hwnd):
            self.undock_window(hwnd, park=False, hide=True)
        with self._track_lock:
            self._tracked_hwnds.discard(int(hwnd))
        try:
            if self._u32.IsWindow(hwnd):
                self._u32.ShowWindow(hwnd, 0)
                self._u32.PostMessageW(hwnd, 0x0010, 0, 0)
        except Exception:
            pass

    def close_all(self, shutdown: bool = True) -> None:
        if shutdown:
            self._closing.set()
        if not self._is_win:
            return
        with self._track_lock:
            hwnds = list(self._tracked_hwnds | set(self._docked_parents.keys()))
            self._tracked_hwnds.clear()
        for hnd in hwnds:
            try:
                if self.is_docked(hnd):
                    self.undock_window(hnd, park=False)
                if self._u32.IsWindow(hnd):
                    self._u32.PostMessageW(hnd, 0x0010, 0, 0)
            except Exception:
                pass
        if shutdown and hwnds:
            deadline = time.monotonic() + 0.45
            while time.monotonic() < deadline:
                if not any(self._u32.IsWindow(h) for h in hwnds):
                    break
                time.sleep(0.04)
            for h in hwnds:
                try:
                    if self._u32.IsWindow(h):
                        self._u32.PostMessageW(h, 0x0112, 0xF060, 0)
                except Exception:
                    pass



# --- Core mod installation & renaming ---

def _find_matching_existing_mod(
    mod_dir: Path,
    remote_id: str,
    mod_name: str,
) -> tuple[Path | None, dict[str, str]]:
    """Ищет уже установленный .mod того же мода (по remote_file_id или точному имени)."""
    name_low = mod_name.strip().lower()
    fallback_match: tuple[Path | None, dict[str, str]] = (None, {})

    for f in mod_dir.glob("*.mod"):
        if f.name.lower() == "descriptor.mod":
            continue
        try:
            fields = parse_mod_fields(f.read_text(encoding="utf-8-sig", errors="ignore"))
        except Exception:
            continue
        existing_rid = fields.get("remote_file_id", "").strip()
        if remote_id and existing_rid == remote_id:
            return f, fields
        if (
            name_low
            and fields.get("name", "").strip().lower() == name_low
            and (not remote_id or not existing_rid or existing_rid == remote_id)
        ):
            fallback_match = (f, fields)

    return fallback_match


def _pick_unique_slug(
    base_slug: str,
    mod_dir: Path,
    storage_dir: Path,
    ignore_mod_file: Path | None = None,
    ignore_folder: Path | None = None,
) -> str:
    """Подбирает уникальное имя, чтобы случайно не перезаписать другой мод."""
    ign_file = ignore_mod_file.resolve() if ignore_mod_file and ignore_mod_file.exists() else None
    ign_dir = ignore_folder.resolve() if ignore_folder and ignore_folder.exists() else None

    candidate = base_slug
    idx = 2
    while True:
        cand_file = mod_dir / f"{candidate}.mod"
        cand_dir = storage_dir / candidate
        file_conflict = cand_file.exists() and (not ign_file or cand_file.resolve() != ign_file)
        dir_conflict = cand_dir.exists() and (not ign_dir or cand_dir.resolve() != ign_dir)
        if not file_conflict and not dir_conflict:
            return candidate
        candidate = f"{base_slug}_{idx}"
        idx += 1


def _move_or_copy_tree(src: Path, dst: Path) -> None:
    """Быстро переносит папку на том же диске (O(1)) или копирует при переносе между дисками."""
    if dst.exists():
        if src.resolve() == dst.resolve():
            return
        shutil.rmtree(dst)
    try:
        os.replace(str(src), str(dst))
    except OSError:
        shutil.move(str(src), str(dst))


def install_archive(
    archive_path: Path,
    user_dir: Path,
    storage_dir: Path,
    commit_lock: threading.Lock | None = None,
) -> dict[str, str]:
    """Распаковывает архив, называет мод по его имени (через _) и раскладывает файлы."""
    mod_dir = user_dir / "mod"
    mod_dir.mkdir(parents=True, exist_ok=True)
    storage_dir.mkdir(parents=True, exist_ok=True)

    tmp_root = storage_dir / ".tmp_extract"
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="mod_", dir=str(tmp_root)))

    try:
        extract_archive(archive_path, tmp_dir)

        all_mods = list(tmp_dir.rglob("*.mod"))
        descriptors = sorted(
            [p for p in all_mods if p.name.lower() == "descriptor.mod"],
            key=lambda p: len(p.parts),
        )
        outer_mods = sorted(
            [p for p in all_mods if p.name.lower() != "descriptor.mod"],
            key=lambda p: len(p.parts),
        )

        outer_mod_file = outer_mods[0] if outer_mods else None
        descriptor_file = descriptors[0] if descriptors else None

        if not outer_mod_file and not descriptor_file:
            raise ValueError(
                f"В архиве «{archive_path.name}» не найдены ни .mod, ни descriptor.mod."
            )

        content_dir: Path | None = None
        if descriptor_file is not None:
            content_dir = descriptor_file.parent
        else:
            search_root = outer_mod_file.parent if outer_mod_file else tmp_dir
            subdirs = [p for p in search_root.iterdir() if p.is_dir() and p.name != "__MACOSX"]
            if len(subdirs) == 1:
                content_dir = subdirs[0]
            elif len(subdirs) > 1 and outer_mod_file:
                om_fields = parse_mod_fields(
                    outer_mod_file.read_text(encoding="utf-8-sig", errors="ignore")
                )
                hint = Path(om_fields.get("path", "")).name.lower()
                for sd in subdirs:
                    if sd.name.lower() == hint:
                        content_dir = sd
                        break
            if content_dir is None:
                content_dir = search_root

        outer_text = (
            outer_mod_file.read_text(encoding="utf-8-sig", errors="ignore")
            if outer_mod_file
            else ""
        )
        desc_text = (
            descriptor_file.read_text(encoding="utf-8-sig", errors="ignore")
            if descriptor_file
            else ""
        )

        base_text = outer_text if outer_text.strip() else desc_text
        fields = parse_mod_fields(desc_text)
        fields.update(parse_mod_fields(outer_text))

        macosx_dir = content_dir / "__MACOSX"
        if macosx_dir.exists():
            shutil.rmtree(macosx_dir, ignore_errors=True)
        if (
            outer_mod_file
            and outer_mod_file.exists()
            and content_dir.resolve() == outer_mod_file.parent.resolve()
        ):
            outer_mod_file.unlink(missing_ok=True)

        dest_desc = content_dir / "descriptor.mod"
        if not dest_desc.exists():
            desc_clean = re.sub(r'(?m)^\s*(path|archive)\s*=.*\r?\n?', "", base_text)
            dest_desc.write_text(desc_clean.strip() + "\n", encoding="utf-8")

        fallback_raw = (
            (outer_mod_file.stem if outer_mod_file else "")
            or (content_dir.name if content_dir != tmp_dir else "")
            or archive_path.stem
        )
        mod_name = fields.get("name") or fallback_raw
        remote_id = fields.get("remote_file_id", "")
        if not remote_id:
            m_fn = re.match(r"^(\d{7,12})[_-]", archive_path.name)
            if m_fn:
                remote_id = m_fn.group(1)

        base_slug = make_mod_slug(mod_name, fallback=fallback_raw)

        lock = commit_lock or threading.Lock()
        with lock:
            existing_file, existing_fields = _find_matching_existing_mod(
                mod_dir, remote_id, mod_name
            )
            old_mod_key = f"mod/{existing_file.name}" if existing_file else ""
            existing_folder = (
                resolve_mod_folder_path(existing_fields.get("path", ""), user_dir)
                if existing_file
                else None
            )

            mod_slug = _pick_unique_slug(
                base_slug,
                mod_dir,
                storage_dir,
                ignore_mod_file=existing_file,
                ignore_folder=existing_folder,
            )

            if existing_folder and existing_folder.exists():
                if not is_protected_path(existing_folder, user_dir, storage_dir):
                    shutil.rmtree(existing_folder, ignore_errors=True)
            if existing_file and existing_file.exists() and existing_file.stem != mod_slug:
                existing_file.unlink(missing_ok=True)

            dest_folder = storage_dir / mod_slug
            _move_or_copy_tree(content_dir, dest_folder)

            paradox_path = compute_paradox_path(user_dir, storage_dir, mod_slug)
            final_mod_text = build_mod_content(
                base_text,
                paradox_path,
                fallback_name=mod_name,
            )
            dest_mod_file = mod_dir / f"{mod_slug}.mod"
            dest_mod_file.write_text(final_mod_text, encoding="utf-8")

        return {
            "id": mod_slug,
            "remote_file_id": remote_id,
            "archive_name": archive_path.name,
            "mod_file": f"mod/{mod_slug}.mod",
            "old_mod_file": old_mod_key,
            "name": mod_name,
            "version": fields.get("version", "—"),
            "supported_version": fields.get("supported_version", "—"),
            "path": paradox_path,
            "source_type": ".mod" if outer_mod_file else "descriptor.mod",
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        try:
            if tmp_root.exists() and not any(tmp_root.iterdir()):
                tmp_root.rmdir()
        except OSError:
            pass


def rename_installed_mod(
    mod_file: Path,
    user_dir: Path,
    storage_dir: Path,
) -> tuple[str, str, bool]:
    """Переименовывает установленный .mod и его папку по названию мода + синхронизирует path."""
    mod_dir = user_dir / "mod"
    old_key = f"mod/{mod_file.name}"
    if not mod_file.is_file():
        return old_key, old_key, False

    text = mod_file.read_text(encoding="utf-8-sig", errors="ignore")
    fields = parse_mod_fields(text)
    mod_name = fields.get("name", "").strip()
    if not mod_name:
        return old_key, old_key, False

    base_slug = make_mod_slug(mod_name, fallback=mod_file.stem)
    old_folder = resolve_mod_folder_path(fields.get("path", ""), user_dir)
    if (not old_folder or not old_folder.exists()) and (storage_dir / mod_file.stem).is_dir():
        old_folder = storage_dir / mod_file.stem

    target_slug = _pick_unique_slug(
        base_slug,
        mod_dir,
        storage_dir,
        ignore_mod_file=mod_file,
        ignore_folder=old_folder,
    )
    new_mod_file = mod_dir / f"{target_slug}.mod"
    new_folder = storage_dir / target_slug
    new_paradox_path = compute_paradox_path(user_dir, storage_dir, target_slug)

    same_file = mod_file.resolve() == new_mod_file.resolve()
    same_folder = (
        old_folder is not None
        and old_folder.exists()
        and old_folder.resolve() == new_folder.resolve()
    )
    same_path_str = fields.get("path", "") == new_paradox_path

    if same_file and same_folder and same_path_str:
        return old_key, f"mod/{new_mod_file.name}", False

    storage_dir.mkdir(parents=True, exist_ok=True)
    if old_folder and old_folder.exists() and not same_folder:
        if not is_protected_path(old_folder, user_dir, storage_dir):
            _move_or_copy_tree(old_folder, new_folder)

    updated_text = build_mod_content(text, new_paradox_path, fallback_name=mod_name)
    new_mod_file.write_text(updated_text, encoding="utf-8")
    if not same_file and mod_file.exists():
        mod_file.unlink(missing_ok=True)

    return old_key, f"mod/{new_mod_file.name}", True


def resolve_mods_order_and_states(
    found_mods: list[dict],
    saved_order: list[str] | None,
    saved_states: dict[str, bool] | None,
    dlc_enabled_order: list[str],
) -> list[dict]:
    """Восстанавливает порядок загрузки и состояния Вкл/Выкл (включая выключенные моды)."""
    dlc_enabled_set = set(dlc_enabled_order)
    dlc_index = {k: i for i, k in enumerate(dlc_enabled_order)}

    has_saved = bool(saved_order) or bool(saved_states)
    order_index = {k: i for i, k in enumerate(saved_order or [])}
    states_map = saved_states or {}

    for m in found_mods:
        key = m["mod_key"]
        if has_saved and key in states_map:
            m["enabled"] = bool(states_map[key])
        else:
            m["enabled"] = key in dlc_enabled_set

    if has_saved:
        found_mods.sort(
            key=lambda m: (
                0 if m["mod_key"] in order_index else 1,
                order_index.get(m["mod_key"], 999999),
                m["name"].lower(),
            )
        )
    else:
        found_mods.sort(
            key=lambda m: (
                0 if m["enabled"] else 1,
                dlc_index.get(m["mod_key"], 999999),
                m["name"].lower(),
            )
        )
    return found_mods


class HoverToolTip:
    """Всплывающая подсказка при наведении мыши на любой элемент интерфейса."""

    def __init__(self, widget: tk.Widget, text: str, delay_ms: int = 320) -> None:
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._after_id: str | None = None
        self._tip_win: tk.Toplevel | None = None
        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")
        widget.bind("<ButtonPress>", self._on_leave, add="+")
        widget.bind("<Destroy>", self._on_destroy, add="+")

    def _on_enter(self, _event=None) -> None:
        self._cancel()
        if not self.text:
            return
        try:
            self._after_id = self.widget.after(self.delay_ms, self.show)
        except Exception:
            self._after_id = None

    def _on_leave(self, _event=None) -> None:
        self._cancel()
        self.hide()

    def _on_destroy(self, _event=None) -> None:
        self._cancel()
        self.hide()

    def _cancel(self) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def show(self) -> None:
        self._after_id = None
        if self._tip_win is not None or not self.text:
            return
        try:
            if not self.widget.winfo_exists() or not self.widget.winfo_ismapped():
                return
            x = self.widget.winfo_rootx() + min(24, max(8, self.widget.winfo_width() // 3))
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            sw = self.widget.winfo_screenwidth()
            sh = self.widget.winfo_screenheight()
            tw = tk.Toplevel(self.widget)
            tw.wm_overrideredirect(True)
            try:
                tw.wm_attributes("-topmost", True)
            except Exception:
                pass
            lbl = tk.Label(
                tw,
                text=self.text,
                justify="left",
                wraplength=360,
                background="#182223",
                foreground="#eef5f0",
                relief="solid",
                borderwidth=1,
                padx=10,
                pady=6,
                font=("Segoe UI", 9),
            )
            lbl.pack()
            tw.update_idletasks()
            w_req = tw.winfo_reqwidth()
            h_req = tw.winfo_reqheight()
            if x + w_req > sw - 12:
                x = max(8, sw - w_req - 12)
            if y + h_req > sh - 12:
                y = max(8, self.widget.winfo_rooty() - h_req - 6)
            tw.wm_geometry(f"+{x}+{y}")
            self._tip_win = tw
        except Exception:
            self.hide()

    def hide(self) -> None:
        tw = self._tip_win
        self._tip_win = None
        if tw is not None:
            try:
                tw.destroy()
            except Exception:
                pass


def attach_tooltip(widget: tk.Widget, text: str, registry: dict | None = None) -> HoverToolTip:
    tip = HoverToolTip(widget, text)
    if isinstance(registry, dict):
        registry[widget] = tip
    return tip


class StellarisModManagerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Stellaris Mini Mod Manager")
        try:
            sw = max(960, int(self.root.winfo_screenwidth()))
            sh = max(640, int(self.root.winfo_screenheight()))
        except Exception:
            sw, sh = 1280, 800
        init_w = min(1140, max(920, sw - 60))
        init_h = min(740, max(580, sh - 90))
        self.root.geometry(f"{init_w}x{init_h}")
        self.root.minsize(900, 560)

        self.config = self.load_config()
        self.mods: list[dict] = []
        self.dl_queue: list[dict] = []
        self.failed_sigs: dict[str, str] = {}
        self.is_busy = False
        self._cancel_event = threading.Event()
        self._ui_queue: queue.Queue[tuple] = queue.Queue()
        self._last_live_refresh: float = 0.0
        self._pending_live_refresh: bool = False
        self._cached_game_exe: str = ""
        self._cached_game_ver: str = ""

        self.downloads_watch_since: float = time.time() - 180.0
        self._dl_stability: dict[str, tuple[int, int, float]] = {}
        self._dl_retry_counts: dict[str, int] = {}
        self._popup_helper = PopupWindowHelper()
        self._active_dl_run: bool = False
        self._app_closing: bool = False
        self._docked_cards: dict[str, dict] = {}
        self._auto_switched_this_run: bool = False
        self._smm_tooltips: dict[object, HoverToolTip] = {}
        self._smm_v1_only_widgets: list[object] = []
        self._ui_widgets: dict[str, object] = {}
        self._smm_attach_tooltip = lambda w, txt: attach_tooltip(w, txt, self._smm_tooltips)

        self._drag_iid: str | None = None
        self._drag_y: int = 0
        self._dragging: bool = False

        self.var_game_exe = tk.StringVar(value=self.config.get("game_exe", ""))
        self.var_launch_args = tk.StringVar(value=self.config.get("launch_args", ""))
        self.var_user_dir = tk.StringVar(value=self.config.get("user_dir", default_user_dir()))
        self.var_storage_dir = tk.StringVar(value=self.config.get("storage_dir", ""))
        self.var_archives_dir = tk.StringVar(value=self.config.get("archives_dir", ""))
        self.var_auto_watch = tk.BooleanVar(value=self.config.get("auto_watch", True))
        self.var_move_processed = tk.BooleanVar(value=self.config.get("move_processed", False))

        self.var_downloads_dir = tk.StringVar(
            value=self.config.get("downloads_dir", default_downloads_dir())
        )
        self.var_browser_exe = tk.StringVar(
            value=self.config.get("browser_exe") or detect_chromium_browser()
        )
        self.var_watch_downloads = tk.BooleanVar(value=self.config.get("watch_downloads", True))
        self.var_move_downloads = tk.BooleanVar(value=self.config.get("move_downloads", False))
        self.var_skip_installed = tk.BooleanVar(value=self.config.get("skip_installed", True))
        self.var_auto_next_popup = tk.BooleanVar(value=self.config.get("auto_next_popup", True))
        self.var_auto_close_popup = tk.BooleanVar(value=self.config.get("auto_close_popup", True))
        self.var_stealth_mode = tk.BooleanVar(value=self.config.get("stealth_mode", True))
        self.var_skymods_source = tk.StringVar(value=self.config.get("skymods_source", "auto"))
        self.var_max_popups = tk.IntVar(value=int(self.config.get("max_popups", 3)))
        self.var_dock_captchas = tk.BooleanVar(value=self.config.get("dock_captchas", True))
        self.var_auto_switch_captchas = tk.BooleanVar(value=self.config.get("auto_switch_captchas", True))
        self.var_auto_click = tk.BooleanVar(value=False)  # Disabled in public build (manual CAPTCHA only)
        self.var_captcha_board_info = tk.StringVar(value="Встроено капч: 0")

        self.var_status = tk.StringVar(value="Готов к работе")
        self.var_selected_path = tk.StringVar(value="")
        self.var_dl_busy = tk.StringVar(value="")

        self._build_ui()
        # [SMM-THEME-HOOK]
        try:
            import smm_hybrid_v2 as _smm_ui
            _smm_ui.apply_theme(self)
        except Exception:
            pass
        self._setup_clipboard_fixes()
        self.refresh_mods(sync_files=True)
        self._schedule_watch()
        self._poll_ui_queue()
        self._poll_stealth_windows()
        self.root.protocol("WM_DELETE_WINDOW", self._on_app_close)
        init_session_log()
        log_event(f"APP START max_popups={self.var_max_popups.get()} stealth={self.var_stealth_mode.get()} dock={self.var_dock_captchas.get()} auto_click={self.var_auto_click.get()} dl_dir={self.var_downloads_dir.get()}")
        atexit.register(self._popup_helper.close_all, True)

    def load_config(self) -> dict:
        if CONFIG_PATH.is_file():
            try:
                return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {
            "game_exe": default_game_exe(),
            "launch_args": "",
            "user_dir": default_user_dir(),
            "storage_dir": "",
            "archives_dir": "",
            "auto_watch": True,
            "move_processed": False,
            "downloads_dir": default_downloads_dir(),
            "browser_exe": detect_chromium_browser(),
            "watch_downloads": True,
            "move_downloads": False,
            "skip_installed": True,
            "auto_next_popup": True,
            "auto_close_popup": True,
            "stealth_mode": True,
            "skymods_source": "auto",
            "max_popups": 3,
            "dock_captchas": True,
            "auto_switch_captchas": True,
            "auto_click_captcha": False,
            "processed_archives": {},
            "processed_downloads": {},
            "mod_order": [],
            "mod_states": {},
        }

    def save_config(self) -> None:
        self.config["game_exe"] = self.var_game_exe.get().strip()
        self.config["launch_args"] = self.var_launch_args.get().strip()
        self.config["user_dir"] = self.var_user_dir.get().strip()
        self.config["storage_dir"] = self.var_storage_dir.get().strip()
        self.config["archives_dir"] = self.var_archives_dir.get().strip()
        self.config["auto_watch"] = self.var_auto_watch.get()
        self.config["move_processed"] = self.var_move_processed.get()
        self.config["downloads_dir"] = self.var_downloads_dir.get().strip()
        self.config["browser_exe"] = self.var_browser_exe.get().strip()
        self.config["watch_downloads"] = self.var_watch_downloads.get()
        self.config["move_downloads"] = self.var_move_downloads.get()
        self.config["skip_installed"] = self.var_skip_installed.get()
        self.config["auto_next_popup"] = self.var_auto_next_popup.get()
        self.config["auto_close_popup"] = self.var_auto_close_popup.get()
        self.config["stealth_mode"] = self.var_stealth_mode.get()
        self.config["skymods_source"] = self.var_skymods_source.get()
        self.config["dock_captchas"] = self.var_dock_captchas.get()
        self.config["auto_switch_captchas"] = self.var_auto_switch_captchas.get()
        self.config["auto_click_captcha"] = False
        try:
            self.config["max_popups"] = max(1, min(20, int(self.var_max_popups.get())))
        except Exception:
            self.config["max_popups"] = 3
        CONFIG_PATH.write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_game_version(self) -> str:
        exe = self.var_game_exe.get().strip()
        if exe != self._cached_game_exe:
            self._cached_game_exe = exe
            self._cached_game_ver = detect_game_version(exe)
        return self._cached_game_ver

    def persist_mod_state(self, write_dlc: bool = True, silent: bool = True) -> None:
        self.config["mod_order"] = [m["mod_key"] for m in self.mods]
        self.config["mod_states"] = {m["mod_key"]: bool(m["enabled"]) for m in self.mods}
        self.save_config()
        if write_dlc:
            self.apply_dlc_load(silent=silent)

    def get_user_dir(self) -> Path:
        return Path(self.var_user_dir.get().strip() or default_user_dir())

    def get_storage_dir(self) -> Path:
        raw = self.var_storage_dir.get().strip()
        return Path(raw) if raw else (self.get_user_dir() / "mod")

    def _installed_remote_ids(self) -> set[str]:
        ids: set[str] = set()
        for m in self.mods:
            rid = m.get("remote_file_id", "")
            if rid:
                ids.add(rid)
        return ids

    # --- UI Construction ---

    def _build_ui(self) -> None:
        bottom = ttk.Frame(self.root)
        bottom.pack(side="bottom", fill="x", padx=8, pady=(2, 8))

        ttk.Label(bottom, textvariable=self.var_status).pack(side="left", fill="x", expand=True)
        btn_apply = ttk.Button(
            bottom,
            text="Применить (dlc_load.json)",
            command=lambda: self.persist_mod_state(write_dlc=True, silent=False),
        )
        btn_apply.pack(side="right", padx=(6, 0))
        btn_launch = ttk.Button(bottom, text="▶ Запустить Stellaris", command=self.launch_game)
        btn_launch.pack(side="right", padx=6)

        prog_frame = ttk.Frame(self.root)
        prog_frame.pack(side="bottom", fill="x", padx=8, pady=(2, 2))
        self.progress = ttk.Progressbar(prog_frame, mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True)
        self.btn_cancel = ttk.Button(
            prog_frame, text="Отмена", width=9, command=self._cancel_batch, state="disabled"
        )
        self.btn_cancel.pack(side="right", padx=(6, 0))

        self._ui_widgets.update({"btn_apply": btn_apply, "btn_launch": btn_launch, "btn_cancel": self.btn_cancel})
        self._smm_attach_tooltip(
            btn_apply,
            "Записать текущий порядок загрузки и включённые моды в dlc_load.json (чтобы лаунчер/игра видели изменения).",
        )
        self._smm_attach_tooltip(
            btn_launch,
            "Сохранить порядок модов в dlc_load.json и сразу запустить stellaris.exe с указанными параметрами.",
        )
        self._smm_attach_tooltip(
            self.btn_cancel,
            "Остановить текущую пакетную распаковку или переименование после завершения текущего архива.",
        )

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(side="top", fill="both", expand=True, padx=6, pady=(6, 2))

        self.tab_mods = ttk.Frame(self.notebook)
        self.tab_download = ttk.Frame(self.notebook)
        self.tab_captchas = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_mods, text="  Моды и запуск  ")
        self.notebook.add(self.tab_download, text="  ⬇ Скачать по ссылкам Steam (Gopeed / Skymods)  ")
        self.notebook.add(self.tab_captchas, text="  🛡 Капчи (0)  ")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self._build_mods_tab()
        self._build_download_tab()
        self._build_captchas_tab()

    def _build_mods_tab(self) -> None:
        pad = {"padx": 6, "pady": 3}

        paths_frame = ttk.LabelFrame(self.tab_mods, text="Пути и запуск (сохраняются автоматически)")
        paths_frame.pack(fill="x", padx=6, pady=(6, 4))
        paths_frame.columnconfigure(1, weight=1)

        rows = [
            ("stellaris.exe:", self.var_game_exe, "Обзор...", self._browse_game_exe,
             "Выбрать исполняемый файл stellaris.exe для кнопки запуска и определения версии игры."),
            ("Параметры запуска:", self.var_launch_args, "Очистить", self._clear_launch_args,
             "Очистить поле аргументов запуска Stellaris (например, -dx11, -opengl и т.п.)."),
            ("Папка Stellaris (Documents):", self.var_user_dir, "Обзор...", self._browse_user_dir,
             "Выбрать папку Stellaris в Документах (где лежат .mod файлы и dlc_load.json)."),
            ("Папка файлов модов (пусто = mod):", self.var_storage_dir, "Обзор...", self._browse_storage_dir,
             "Выбрать папку для распакованных файлов модов (по умолчанию Documents/Paradox Interactive/Stellaris/mod)."),
            ("Папка с архивами (авто-импорт):", self.var_archives_dir, "Обзор...", self._browse_archives_dir,
             "Выбрать папку, из которой менеджер будет подхватывать скачанные .zip/.rar/.7z архивы модов."),
        ]
        for idx, (label, var, btn_text, cmd, tip_txt) in enumerate(rows):
            ttk.Label(paths_frame, text=label).grid(row=idx, column=0, sticky="w", **pad)
            entry = ttk.Entry(paths_frame, textvariable=var)
            entry.grid(row=idx, column=1, sticky="ew", **pad)
            entry.bind("<FocusOut>", lambda _e: self._on_paths_changed())
            entry.bind("<Return>", lambda _e: self._on_paths_changed())
            rb = ttk.Button(paths_frame, text=btn_text, width=10, command=cmd)
            rb.grid(row=idx, column=2, **pad)
            self._smm_attach_tooltip(rb, tip_txt)

        opts_row = ttk.Frame(paths_frame)
        opts_row.grid(row=len(rows), column=0, columnspan=3, sticky="ew", padx=6, pady=(2, 6))
        chk_auto_watch = ttk.Checkbutton(
            opts_row,
            text="Авто-импорт из папки архивов",
            variable=self.var_auto_watch,
            command=self._on_toggle_auto_watch,
        )
        chk_auto_watch.pack(side="left", padx=(0, 14))
        self._smm_attach_tooltip(
            chk_auto_watch,
            "Каждые 2 секунды автоматически проверять «Папку с архивами» и устанавливать новые .zip/.rar/.7z моды.",
        )
        chk_move_proc = ttk.Checkbutton(
            opts_row,
            text="Перемещать архивы в _installed",
            variable=self.var_move_processed,
            command=self.save_config,
        )
        chk_move_proc.pack(side="left", padx=(0, 14))
        self._smm_attach_tooltip(
            chk_move_proc,
            "После успешного авто-импорта из папки архивов переносить обработанный архив в подпапку _installed, чтобы он не ставился повторно.",
        )
        chk_watch_dl_1 = ttk.Checkbutton(
            opts_row,
            text="Ловить новые моды из Downloads (Gopeed)",
            variable=self.var_watch_downloads,
            command=self._on_toggle_watch_downloads,
        )
        chk_watch_dl_1.pack(side="left")
        self._smm_attach_tooltip(
            chk_watch_dl_1,
            "Следить за папкой загрузок Gopeed (Downloads) и автоматически распаковывать скачавшиеся архивы модов, у которых внутри есть descriptor.mod.",
        )

        bar = ttk.Frame(self.tab_mods)
        bar.pack(fill="x", padx=6, pady=4)

        btn_inst_arc = ttk.Button(bar, text="+ Установить архивы...", command=lambda: self.install_selected_archives())
        btn_inst_arc.pack(side="left", padx=(0, 3))
        btn_inst_dir = ttk.Button(bar, text="+ Папка архивов...", command=lambda: self.install_folder_archives())
        btn_inst_dir.pack(side="left", padx=2)
        btn_scan_arc = ttk.Button(bar, text="Сканировать", command=lambda: self.scan_archives_dir(force_notify=True))
        btn_scan_arc.pack(side="left", padx=2)
        btn_rename_all = ttk.Button(bar, text="Имена и пути ↻", command=lambda: self.rename_all_installed_mods())
        btn_rename_all.pack(side="left", padx=2)
        btn_refresh = ttk.Button(bar, text="Обновить", command=lambda: self.refresh_mods())
        btn_refresh.pack(side="left", padx=2)

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6)

        btn_toggle = ttk.Button(bar, text="Вкл/Выкл", command=lambda: self.toggle_selected())
        btn_toggle.pack(side="left", padx=2)
        btn_all_on = ttk.Button(bar, text="Вкл все", command=lambda: self.set_all_enabled(True))
        btn_all_on.pack(side="left", padx=2)
        btn_all_off = ttk.Button(bar, text="Выкл все", command=lambda: self.set_all_enabled(False))
        btn_all_off.pack(side="left", padx=2)
        btn_up = ttk.Button(bar, text="▲", width=3, command=lambda: self.move_selected(-1))
        btn_up.pack(side="left", padx=2)
        btn_down = ttk.Button(bar, text="▼", width=3, command=lambda: self.move_selected(1))
        btn_down.pack(side="left", padx=2)
        btn_del = ttk.Button(bar, text="Удалить", command=lambda: self.delete_selected())
        btn_del.pack(side="left", padx=(6, 2))

        self._ui_widgets.update({
            "chk_auto_watch": chk_auto_watch,
            "chk_move_processed": chk_move_proc,
            "chk_watch_downloads_1": chk_watch_dl_1,
            "btn_install_archives": btn_inst_arc,
            "btn_install_folder": btn_inst_dir,
            "btn_scan_archives": btn_scan_arc,
            "btn_rename_all": btn_rename_all,
            "btn_refresh": btn_refresh,
            "btn_toggle": btn_toggle,
            "btn_all_on": btn_all_on,
            "btn_all_off": btn_all_off,
            "btn_up": btn_up,
            "btn_down": btn_down,
            "btn_delete": btn_del,
        })
        self._smm_attach_tooltip(btn_inst_arc, "Выбрать один или несколько .zip/.rar/.7z архивов вручную и сразу установить их в Stellaris.")
        self._smm_attach_tooltip(btn_inst_dir, "Выбрать любую папку на диске и разом установить все архивы модов (.zip/.rar/.7z) из неё.")
        self._smm_attach_tooltip(btn_scan_arc, "Немедленно просканировать «Папку с архивами» и установить все новые архивы, даже если авто-импорт выключен.")
        self._smm_attach_tooltip(btn_rename_all, "Привести имена .mod-файлов, папок и поля path= внутри .mod к единому латинскому формату без спецсимволов.")
        self._smm_attach_tooltip(btn_refresh, "Заново прочитать .mod файлы из папки Stellaris/mod и dlc_load.json, обновив таблицу.")
        self._smm_attach_tooltip(btn_toggle, "Включить или выключить выделенные в таблице моды (также работает по двойному клику / Пробелу).")
        self._smm_attach_tooltip(btn_all_on, "Включить все моды в списке и сохранить состояние в dlc_load.json.")
        self._smm_attach_tooltip(btn_all_off, "Выключить все моды в списке и сохранить состояние в dlc_load.json.")
        self._smm_attach_tooltip(btn_up, "Поднять выделенные моды выше в порядке загрузки (моды ниже перезаписывают конфликтующие файлы верхних).")
        self._smm_attach_tooltip(btn_down, "Опустить выделенные моды ниже в порядке загрузки.")
        self._smm_attach_tooltip(btn_del, "Полностью удалить выделенные моды (.mod файл и их папку с данными) с диска.")

        sel_info = ttk.Frame(self.tab_mods)
        sel_info.pack(side="bottom", fill="x", padx=8, pady=(0, 4))
        ttk.Label(sel_info, textvariable=self.var_selected_path, foreground="#374151").pack(
            side="left", fill="x", expand=True
        )

        table_frame = ttk.Frame(self.tab_mods)
        table_frame.pack(side="top", fill="both", expand=True, padx=6, pady=4)
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)

        cols = ("order", "enabled", "name", "version", "supported", "mod_file", "path")
        self.tree = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="extended", height=10)
        self.tree.heading("order", text="#")
        self.tree.heading("enabled", text="Вкл")
        self.tree.heading("name", text="Название мода")
        self.tree.heading("version", text="Версия")
        self.tree.heading("supported", text="Версия игры")
        self.tree.heading("mod_file", text="Файл .mod")
        self.tree.heading("path", text="Путь (path)")

        self.tree.column("order", width=40, anchor="center", stretch=False)
        self.tree.column("enabled", width=42, anchor="center", stretch=False)
        self.tree.column("name", width=250, anchor="w", stretch=True)
        self.tree.column("version", width=72, anchor="center", stretch=False)
        self.tree.column("supported", width=96, anchor="center", stretch=False)
        self.tree.column("mod_file", width=220, anchor="w", stretch=True)
        self.tree.column("path", width=340, anchor="w", stretch=True)

        self.tree.tag_configure("warn", foreground="#b45309")
        self.tree.tag_configure("disabled", foreground="#6b7280")

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")

        self.tree.bind("<Double-1>", lambda _e: self.toggle_selected())
        self.tree.bind("<space>", lambda _e: self.toggle_selected())
        self.tree.bind("<<TreeviewSelect>>", self._on_select_row)
        self.tree.bind("<ButtonPress-1>", self._on_drag_start)
        self.tree.bind("<B1-Motion>", self._on_drag_motion)
        self.tree.bind("<ButtonRelease-1>", self._on_drag_end)


    def _setup_clipboard_fixes(self) -> None:
        def on_ctrl(e):
            w = e.widget
            if not isinstance(w, (tk.Entry, ttk.Entry, tk.Text)):
                return
            if e.keysym.lower() in ("a", "c", "v", "x"):
                return
            if e.keycode == 86:
                w.event_generate("<<Paste>>")
                return "break"
            if e.keycode == 67:
                w.event_generate("<<Copy>>")
                return "break"
            if e.keycode == 88:
                w.event_generate("<<Cut>>")
                return "break"
            if e.keycode == 65:
                if isinstance(w, tk.Text):
                    w.tag_add("sel", "1.0", "end-1c")
                else:
                    w.selection_range(0, "end")
                return "break"

        def on_rmb(e):
            w = e.widget
            if not isinstance(w, (tk.Entry, ttk.Entry, tk.Text)):
                return
            w.focus_set()
            m = tk.Menu(self.root, tearoff=0)
            m.add_command(label="Вставить", command=lambda: w.event_generate("<<Paste>>"))
            m.add_command(label="Копировать", command=lambda: w.event_generate("<<Copy>>"))
            m.add_command(label="Вырезать", command=lambda: w.event_generate("<<Cut>>"))
            m.add_separator()
            cmd_all = (lambda: w.tag_add("sel", "1.0", "end-1c")) if isinstance(w, tk.Text) else (lambda: w.selection_range(0, "end"))
            m.add_command(label="Выделить всё", command=cmd_all)
            m.tk_popup(e.x_root, e.y_root)

        self.root.bind_all("<Control-KeyPress>", on_ctrl, add="+")
        self.root.bind_all("<Button-3>", on_rmb, add="+")

    def _paste_to_links(self) -> None:
        try:
            clip = self.root.clipboard_get().strip()
        except tk.TclError:
            return
        if clip:
            if self.txt_links.get("1.0", "end-1c").strip():
                self.txt_links.insert("end", "\n")
            self.txt_links.insert("end", clip)

    def _build_captchas_tab(self) -> None:
        top = ttk.Frame(self.tab_captchas)
        top.pack(fill="x", padx=6, pady=(6, 4))

        ttk.Label(top, textvariable=self.var_captcha_board_info, foreground="#1e3a8a").pack(
            side="left", padx=(0, 12)
        )
        chk_dock = ttk.Checkbutton(
            top,
            text="Встраивать",
            variable=self.var_dock_captchas,
            command=self._on_toggle_dock_captchas,
        )
        chk_dock.pack(side="left", padx=(0, 10))
        chk_auto_sw = ttk.Checkbutton(
            top,
            text="Автопереход",
            variable=self.var_auto_switch_captchas,
            command=self.save_config,
        )
        chk_auto_sw.pack(side="left", padx=(0, 10))
        chk_auto_clk = ttk.Checkbutton(
            top,
            text="Резерв: мышка",
            variable=self.var_auto_click,
            command=self.save_config,
        )
        chk_auto_clk.pack(side="left", padx=(0, 10))
        btn_log_v1 = ttk.Button(top, text="📄 Лог", width=7, command=lambda: self._open_log_file())
        btn_log_v1.pack(side="left", padx=(0, 6))

        btn_close_all = ttk.Button(top, text="✕ Закрыть все", command=lambda: self._close_all_captcha_windows())
        btn_close_all.pack(side="right", padx=(4, 0))
        btn_next_tab3 = ttk.Button(top, text="След. пачка", command=lambda: self.open_next_captcha_batch())
        btn_next_tab3.pack(side="right", padx=4)
        btn_grid = ttk.Button(top, text="↻ Сетка", command=lambda: self._relayout_captcha_board())
        btn_grid.pack(side="right", padx=4)

        self._smm_v1_only_widgets.extend([chk_dock, chk_auto_sw, chk_auto_clk, btn_grid])
        self._ui_widgets.update({
            "btn_open_log": btn_log_v1,
            "btn_close_all": btn_close_all,
            "btn_next_tab3": btn_next_tab3,
            "chk_dock_captchas": chk_dock,
            "chk_auto_switch_captchas": chk_auto_sw,
            "chk_auto_click": chk_auto_clk,
            "btn_relayout_grid": btn_grid,
        })
        self._smm_attach_tooltip(btn_log_v1, "Открыть текущий текстовый журнал работы моста и загрузок (smm.log).")
        self._smm_attach_tooltip(btn_next_tab3, "Принудительно открыть следующую пачку вкладок модов (по настройке «Окошек капчи сразу»).")
        self._smm_attach_tooltip(btn_close_all, "Отменить все активные и ожидающие задачи в мосте и закрыть фоновый браузер/2-й рабочий стол.")
        self._smm_attach_tooltip(chk_dock, "Встраивать всплывающие окна браузера внутрь вкладки (только классический режим).")
        self._smm_attach_tooltip(chk_auto_sw, "Автоматически переключаться на вкладку капчи при старте.")
        self._smm_attach_tooltip(chk_auto_clk, "Резервный автоклик мышкой (только классический режим).")
        self._smm_attach_tooltip(btn_grid, "Перестроить сетку встроенных окон браузера.")

        board_wrap = ttk.Frame(self.tab_captchas)
        board_wrap.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        board_wrap.columnconfigure(0, weight=1)
        board_wrap.rowconfigure(0, weight=1)

        self.captcha_canvas = tk.Canvas(board_wrap, highlightthickness=0, background="#e2e8f0")
        self.captcha_vsb = ttk.Scrollbar(
            board_wrap, orient="vertical", command=self.captcha_canvas.yview
        )
        self.captcha_canvas.configure(yscrollcommand=self.captcha_vsb.set)
        self.captcha_canvas.grid(row=0, column=0, sticky="nsew")
        self.captcha_vsb.grid(row=0, column=1, sticky="ns")

        self.captcha_inner = tk.Frame(self.captcha_canvas, background="#e2e8f0")
        self._captcha_canvas_win = self.captcha_canvas.create_window(
            (0, 0), window=self.captcha_inner, anchor="nw"
        )
        self.lbl_captcha_empty = tk.Label(
            self.captcha_inner,
            text=(
                "Здесь появятся встроенные карточки капчи (без рамок и скролла).\n"
                "Добавьте ссылки Steam на вкладке «⬇ Скачать» и нажмите «▶ Разобрать ссылки и открыть капчи»."
            ),
            background="#e2e8f0",
            foreground="#475569",
            font=("Segoe UI", 10),
            justify="center",
        )

        def on_wheel(ev: tk.Event) -> None:
            delta = int(-1 * (ev.delta / 120)) if getattr(ev, "delta", 0) else 0
            if delta:
                self.captcha_canvas.yview_scroll(delta, "units")

        self._captcha_wheel_cb = on_wheel
        self.captcha_canvas.bind("<MouseWheel>", on_wheel)
        self.captcha_inner.bind("<MouseWheel>", on_wheel)
        self.captcha_canvas.bind("<Configure>", lambda _e: self._relayout_captcha_board())
        self.root.after(120, self._ensure_board_clip_styles)

    def _open_log_file(self) -> None:
        if not LOG_PATH.exists():
            init_session_log()
        try:
            if os.name == "nt":
                os.startfile(str(LOG_PATH))
            else:
                webbrowser.open(LOG_PATH.as_uri())
        except Exception as exc:
            messagebox.showinfo("Лог-файл", f"Путь к логу:\n{LOG_PATH}\n\n({exc})")

    def _ensure_board_clip_styles(self) -> None:
        try:
            self._popup_helper.ensure_clip_children(self.captcha_canvas.winfo_id())
            self._popup_helper.ensure_clip_children(self.captcha_inner.winfo_id())
        except Exception:
            pass
        self._relayout_captcha_board()

    def _on_tab_changed(self, _event: tk.Event | None = None) -> None:
        try:
            if self.notebook.select() == str(self.tab_captchas):
                self.root.after(40, self._relayout_captcha_board)
        except Exception:
            pass

    def _on_toggle_dock_captchas(self) -> None:
        self.save_config()
        if not self.var_dock_captchas.get():
            max_slots = max(1, min(20, int(self.var_max_popups.get() or 3)))
            for wid in list(self._docked_cards.keys()):
                item = next((it for it in self.dl_queue if it["id"] == wid), None)
                slot = item.get("vis_slot") if item and item.get("vis_slot") is not None else 0
                rect = self._popup_helper.compute_slot_rect(slot, max_slots, mini=True)
                self._undock_captcha_card(wid, float_rect=rect)
        else:
            for item in self.dl_queue:
                if item["state"] == "captcha" and item.get("hwnd") and not item.get("undocked_manual"):
                    self._dock_captcha_item(item)
        self._update_captcha_board_stats()

    def _close_all_captcha_windows(self) -> None:
        self._active_dl_run = False
        for wid in list(self._docked_cards.keys()):
            self._undock_captcha_card(wid)
        self._popup_helper.close_all(shutdown=False)
        for item in self.dl_queue:
            if item["state"] in ("resolving", "bg_work", "captcha", "downloading"):
                item["hwnd"] = None
                item["slot"] = None
                item["vis_slot"] = None
                if item["state"] != "downloading":
                    item["state"] = "queued"
                    item["status"] = "Приостановлен"
        self._redraw_dl_tree()
        self._update_captcha_board_stats()
        self.var_status.set("Все окна капчи закрыты.")

    def _skip_single_mod_by_id(self, wid: str) -> None:
        self._undock_captcha_card(wid)
        for item in self.dl_queue:
            if item["id"] == wid:
                self._undock_captcha_card(item["id"])
                if item.get("hwnd"):
                    self._popup_helper.close_window(item["hwnd"])
                item["hwnd"] = None
                item["slot"] = None
                item["vis_slot"] = None
                item["state"] = "skipped"
                item["status"] = "Пропущен"
                break
        self._redraw_dl_tree()
        self._update_captcha_board_stats()
        if self._active_dl_run and self.var_auto_next_popup.get():
            self._fill_captcha_slots()

    def _undock_and_float_card(self, wid: str) -> None:
        item = next((it for it in self.dl_queue if it["id"] == wid), None)
        if item:
            item["undocked_manual"] = True
        rect = self._popup_helper.compute_slot_rect(0, 1, mini=False)
        self._undock_captcha_card(wid, float_rect=rect)
        self._update_captcha_board_stats()

    def _dock_captcha_item(self, item: dict) -> None:
        wid = item["id"]
        hwnd = item.get("hwnd")
        if not hwnd or not self._popup_helper.is_window_alive(hwnd):
            return

        existing = self._docked_cards.get(wid)
        if existing and existing.get("hwnd") == hwnd:
            self._popup_helper.resize_docked_window(hwnd, existing["host"].winfo_id())
            return
        if existing:
            self._undock_captcha_card(wid)

        scale = self._popup_helper.get_dpi_scale()
        card_w = int(360 * scale)
        card_h = int(218 * scale)
        hdr_h = max(24, int(24 * scale))

        card = tk.Frame(self.captcha_inner, bd=1, relief="solid", background="#94a3b8")
        hdr = tk.Frame(card, background="#1e293b", height=hdr_h)
        hdr.pack(fill="x", side="top")
        hdr.pack_propagate(False)

        short_name = item["name"] if len(item["name"]) <= 34 else item["name"][:31] + "..."
        lbl = tk.Label(
            hdr,
            text=f" {short_name}",
            background="#1e293b",
            foreground="#f8fafc",
            anchor="w",
            font=("Segoe UI", 9, "bold"),
        )
        lbl.pack(side="left", fill="x", expand=True)

        tk.Button(
            hdr,
            text="✕",
            command=lambda w=wid: self._skip_single_mod_by_id(w),
            background="#991b1b",
            foreground="#ffffff",
            activebackground="#dc2626",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=6,
            cursor="hand2",
            font=("Segoe UI", 8, "bold"),
        ).pack(side="right", fill="y")

        tk.Button(
            hdr,
            text="↗",
            command=lambda w=wid: self._undock_and_float_card(w),
            background="#334155",
            foreground="#f8fafc",
            activebackground="#475569",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=6,
            cursor="hand2",
            font=("Segoe UI", 8, "bold"),
        ).pack(side="right", fill="y", padx=(0, 1))

        host = tk.Frame(card, background="#f8fafc", width=card_w, height=card_h)
        host.pack(fill="both", expand=True)
        for wgt in (card, hdr, lbl):
            wgt.bind("<MouseWheel>", self._captcha_wheel_cb)

        self._docked_cards[wid] = {"card": card, "host": host, "hwnd": hwnd}
        self._relayout_captcha_board()
        self.root.update_idletasks()
        host_hwnd = host.winfo_id()
        self._popup_helper.dock_window(
            hwnd, host_hwnd, host.winfo_width() or card_w, host.winfo_height() or card_h
        )
        host.bind(
            "<Configure>",
            lambda _e, h=hwnd, ph=host_hwnd: self._popup_helper.resize_docked_window(h, ph)
            if self._popup_helper.is_docked(h)
            else None,
        )
        self.root.after(120, lambda h=hwnd, ph=host_hwnd: self._popup_helper.resize_docked_window(h, ph))

        if self.var_auto_switch_captchas.get() and not self._auto_switched_this_run:
            self._auto_switched_this_run = True
            try:
                self.notebook.select(self.tab_captchas)
            except Exception:
                pass
        self._update_captcha_board_stats()

    def _undock_captcha_card(
        self,
        wid: str,
        park_offscreen: bool = False,
        float_rect: tuple[int, int, int, int] | None = None,
    ) -> None:
        info = self._docked_cards.pop(wid, None)
        if not info:
            return
        hwnd = info.get("hwnd")
        if hwnd and self._popup_helper.is_docked(hwnd):
            self._popup_helper.undock_window(hwnd, park=park_offscreen, rect=float_rect)
        try:
            info["card"].destroy()
        except Exception:
            pass
        self._relayout_captcha_board()
        self._update_captcha_board_stats()

    def _relayout_captcha_board(self) -> None:
        if not hasattr(self, "captcha_canvas"):
            return
        scale = self._popup_helper.get_dpi_scale()
        gap = max(8, int(8 * scale))
        card_w = int(360 * scale)
        hdr_h = max(24, int(24 * scale))
        card_h = int(218 * scale) + hdr_h + 2
        card_outer_w = card_w + 2

        avail_w = max(self.captcha_canvas.winfo_width(), card_outer_w + gap * 2)
        avail_h = max(self.captcha_canvas.winfo_height(), 260)

        cards = list(self._docked_cards.values())
        if not cards:
            self.captcha_inner.configure(width=avail_w, height=avail_h)
            self.captcha_canvas.itemconfigure(self._captcha_canvas_win, width=avail_w, height=avail_h)
            self.lbl_captcha_empty.place(relx=0.5, rely=0.45, anchor="center")
            self.captcha_canvas.configure(scrollregion=(0, 0, avail_w, avail_h))
            return

        self.lbl_captcha_empty.place_forget()
        cols = max(1, (avail_w - gap) // (card_outer_w + gap))
        grid_w = cols * card_outer_w + (cols - 1) * gap
        start_x = max(gap, (avail_w - grid_w) // 2)

        for idx, info in enumerate(cards):
            col, row = idx % cols, idx // cols
            x = start_x + col * (card_outer_w + gap)
            y = gap + row * (card_h + gap)
            info["card"].place(x=x, y=y, width=card_outer_w, height=card_h)

        rows = (len(cards) + cols - 1) // cols
        total_h = max(avail_h, gap + rows * (card_h + gap))
        self.captcha_inner.configure(width=avail_w, height=total_h)
        self.captcha_canvas.itemconfigure(self._captcha_canvas_win, width=avail_w, height=total_h)
        self.captcha_canvas.configure(scrollregion=(0, 0, avail_w, total_h))

        for info in cards:
            hwnd = info.get("hwnd")
            if hwnd and self._popup_helper.is_docked(hwnd):
                self._popup_helper.resize_docked_window(hwnd, info["host"].winfo_id())

    def _update_captcha_board_stats(self) -> None:
        if not hasattr(self, "tab_captchas"):
            return
        docked_n = len(self._docked_cards)
        bg_n = sum(1 for it in self.dl_queue if it["state"] in ("resolving", "bg_work"))
        dl_n = sum(1 for it in self.dl_queue if it["state"] == "downloading")
        q_n = sum(1 for it in self.dl_queue if it["state"] == "queued")
        tab_title = f"  🛡 Капчи ({docked_n})  "
        if self.notebook.tab(self.tab_captchas, "text") != tab_title:
            self.notebook.tab(self.tab_captchas, text=tab_title)
        info_txt = f"Встроено капч: {docked_n}  |  Поиск в фоне: {bg_n}  |  Качается: {dl_n}  |  В очереди: {q_n}"
        if self.var_captcha_board_info.get() != info_txt:
            self.var_captcha_board_info.set(info_txt)

    def _on_app_close(self) -> None:
        if self._app_closing:
            return
        self._app_closing = True
        self._active_dl_run = False
        self._cancel_event.set()
        try:
            self.save_config()
        except Exception:
            pass
        try:
            for wid in list(self._docked_cards.keys()):
                self._undock_captcha_card(wid)
        except Exception:
            pass
        self._popup_helper.close_all(shutdown=True)
        try:
            self.root.destroy()
        except Exception:
            pass

    def _build_download_tab(self) -> None:
        pad = {"padx": 6, "pady": 3}

        cfg_frame = ttk.LabelFrame(self.tab_download, text="Настройки скачивания (Gopeed + окошки капчи)")
        cfg_frame.pack(fill="x", padx=6, pady=(6, 4))
        cfg_frame.columnconfigure(1, weight=1)

        ttk.Label(cfg_frame, text="Папка загрузок Gopeed:").grid(row=0, column=0, sticky="w", **pad)
        ent_dl = ttk.Entry(cfg_frame, textvariable=self.var_downloads_dir)
        ent_dl.grid(row=0, column=1, sticky="ew", **pad)
        ent_dl.bind("<FocusOut>", lambda _e: self.save_config())
        ttk.Button(cfg_frame, text="Обзор...", width=10, command=self._browse_downloads_dir).grid(
            row=0, column=2, **pad
        )

        ttk.Label(cfg_frame, text="Браузер для окошек капчи:").grid(row=1, column=0, sticky="w", **pad)
        ent_br = ttk.Entry(cfg_frame, textvariable=self.var_browser_exe)
        ent_br.grid(row=1, column=1, sticky="ew", **pad)
        ent_br.bind("<FocusOut>", lambda _e: self.save_config())
        ttk.Button(cfg_frame, text="Обзор...", width=10, command=self._browse_browser_exe).grid(
            row=1, column=2, **pad
        )

        opts1 = ttk.Frame(cfg_frame)
        opts1.grid(row=2, column=0, columnspan=3, sticky="ew", padx=6, pady=2)

        ttk.Label(opts1, text="Источник:").pack(side="left", padx=(0, 4))
        src_combo = ttk.Combobox(
            opts1,
            textvariable=self.var_skymods_source,
            values=("auto", "smods", "beta"),
            state="readonly",
            width=10,
        )
        src_combo.pack(side="left", padx=(0, 12))
        src_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_source_pref_changed())
        self._smm_attach_tooltip(
            src_combo,
            "Откуда качать моды:\n"
            "• auto — сначала пингует оба зеркала и сам выбирает доступное\n"
            "• smods — принудительно stellaris.smods.ru\n"
            "• beta — принудительно beta.skymods.io (зеркало без блокировок у части провайдеров)",
        )

        ttk.Label(opts1, text="Окошек капчи сразу:").pack(side="left", padx=(0, 4))
        sp = ttk.Spinbox(
            opts1,
            from_=1,
            to=20,
            width=4,
            textvariable=self.var_max_popups,
            command=self._on_max_popups_changed,
        )
        sp.pack(side="left", padx=(0, 14))
        sp.bind("<FocusOut>", lambda _e: self._on_max_popups_changed())
        sp.bind("<Return>", lambda _e: self._on_max_popups_changed())
        self._smm_attach_tooltip(
            sp,
            "Сколько максимум вкладок со страницами модов/капчами воркер держит открытыми одновременно (1–20). Меняется на лету!",
        )

        chk_skip_inst = ttk.Checkbutton(
            opts1,
            text="Пропускать уже установленные",
            variable=self.var_skip_installed,
            command=self.save_config,
        )
        chk_skip_inst.pack(side="left", padx=(0, 12))
        self._smm_attach_tooltip(
            chk_skip_inst,
            "При добавлении коллекции из Steam автоматически пропускать моды, чей Steam Workshop ID уже есть в папке mod.",
        )

        chk_move_dl = ttk.Checkbutton(
            opts1,
            text="Перемещать скачанный архив из Downloads в _installed",
            variable=self.var_move_downloads,
            command=self.save_config,
        )
        chk_move_dl.pack(side="left")
        self._smm_attach_tooltip(
            chk_move_dl,
            "После успешной распаковки и установки мода перенести его .zip/.rar/.7z из папки Downloads в подпапку _installed.",
        )

        opts2 = ttk.Frame(cfg_frame)
        opts2.grid(row=3, column=0, columnspan=3, sticky="ew", padx=6, pady=(0, 4))

        chk_watch_dl_2 = ttk.Checkbutton(
            opts2,
            text="Авто-подхват новых архивов из Downloads (только свежие + проверка .mod)",
            variable=self.var_watch_downloads,
            command=self._on_toggle_watch_downloads,
        )
        chk_watch_dl_2.pack(side="left", padx=(0, 12))
        self._smm_attach_tooltip(
            chk_watch_dl_2,
            "Автоматически находить новые архивы в папке загрузок Gopeed (Downloads), проверять что внутри есть .mod и сразу устанавливать в игру.",
        )

        chk_auto_next = ttk.Checkbutton(
            opts2,
            text="Авто-открывать следующие окошки",
            variable=self.var_auto_next_popup,
            command=self._on_toggle_auto_next,
        )
        chk_auto_next.pack(side="left", padx=(0, 12))
        self._smm_attach_tooltip(
            chk_auto_next,
            "ВКЛ: воркер сам открывает следующий мод из очереди сразу по мере скачивания/установки.\n"
            "ВЫКЛ: открывает только одну пачку при нажатии «След. пачка», а дальше ждёт твоего клика.",
        )

        chk_auto_close = ttk.Checkbutton(
            opts2,
            text="Закрывать после установки",
            variable=self.var_auto_close_popup,
            command=self.save_config,
        )
        chk_auto_close.pack(side="left", padx=(0, 12))
        self._smm_v1_only_widgets.append(chk_auto_close)

        chk_stealth = ttk.Checkbutton(
            opts2,
            text="Скрытый режим (только мини-капча)",
            variable=self.var_stealth_mode,
            command=self._on_toggle_stealth_mode,
        )
        chk_stealth.pack(side="left")
        self._smm_attach_tooltip(
            chk_stealth,
            "ВКЛ: отдельный браузер-воркер живёт на изолированном 2-м рабочем столе (не перехватывает твой фокус; капчу открывай кнопкой «🖥 Капчи» если нужно).\n"
            "ВЫКЛ: воркер запускается в отдельном свёрнутом окне на твоём обычном рабочем столе.",
        )

        input_frame = ttk.LabelFrame(
            self.tab_download,
            text="Ссылки Steam Workshop (одиночные моды ИЛИ коллекции — можно несколько, по одной на строку)",
        )
        input_frame.pack(fill="x", padx=6, pady=4)

        self.txt_links = tk.Text(input_frame, height=4, wrap="word")
        self.txt_links.pack(fill="x", padx=6, pady=(4, 4))

        btn_row = ttk.Frame(input_frame)
        btn_row.pack(fill="x", padx=6, pady=(0, 6))

        btn_paste = ttk.Button(btn_row, text="Вставить", command=lambda: self._paste_to_links())
        btn_paste.pack(side="left", padx=(0, 6))
        self.btn_parse_links = ttk.Button(
            btn_row,
            text="▶ Разобрать ссылки и открыть капчи",
            command=lambda: self.add_steam_links(auto_start=True),
        )
        self.btn_parse_links.pack(side="left", padx=(0, 6))
        btn_enqueue_only = ttk.Button(
            btn_row,
            text="+ Только добавить в очередь",
            command=lambda: self.add_steam_links(auto_start=False),
        )
        btn_enqueue_only.pack(side="left", padx=(0, 6))
        btn_next_dl = ttk.Button(
            btn_row,
            text="Открыть след. пачку окон",
            command=lambda: self.open_next_captcha_batch(),
        )
        btn_next_dl.pack(side="left", padx=(0, 6))
        btn_scan_recent = ttk.Button(
            btn_row,
            text="Подхватить Downloads (за 10 мин)",
            command=lambda: self.scan_recent_downloads_manual(),
        )
        btn_scan_recent.pack(side="left", padx=(0, 6))
        btn_skip_q = ttk.Button(
            btn_row,
            text="Пропустить выбранный",
            command=lambda: self.skip_selected_queue_items(),
        )
        btn_skip_q.pack(side="left", padx=(0, 6))
        btn_clear_q = ttk.Button(
            btn_row,
            text="Очистить очередь",
            command=lambda: self.clear_download_queue(),
        )
        btn_clear_q.pack(side="right")

        self._ui_widgets.update({
            "src_combo": src_combo,
            "spin_max_popups": sp,
            "chk_skip_installed": chk_skip_inst,
            "chk_move_downloads": chk_move_dl,
            "chk_watch_downloads_2": chk_watch_dl_2,
            "chk_auto_next_popup": chk_auto_next,
            "chk_auto_close_popup": chk_auto_close,
            "chk_stealth_mode": chk_stealth,
            "btn_paste": btn_paste,
            "btn_parse_links": self.btn_parse_links,
            "btn_enqueue_only": btn_enqueue_only,
            "btn_next_dl": btn_next_dl,
            "btn_scan_recent": btn_scan_recent,
            "btn_skip_q": btn_skip_q,
            "btn_clear_q": btn_clear_q,
        })
        self._smm_attach_tooltip(btn_paste, "Вставить ссылки Steam Workshop из буфера обмена в поле выше.")
        self._smm_attach_tooltip(self.btn_parse_links, "Прочитать ссылки/коллекции Steam, пропинговать зеркала и сразу запустить скачивание очереди.")
        self._smm_attach_tooltip(btn_enqueue_only, "Разобрать ссылки Steam и положить моды в таблицу очереди без автоматического запуска браузера.")
        self._smm_attach_tooltip(btn_next_dl, "Разрешить открытие и запустить следующую пачку модов из очереди (особенно полезно при выключенном авто-открытии).")
        self._smm_attach_tooltip(btn_scan_recent, "Вручную проверить папку Downloads за последние 10 минут и доустановить моды, если авто-подхват пропустил архив.")
        self._smm_attach_tooltip(btn_skip_q, "Отменить выделенные в таблице моды, закрыть их вкладки в воркере и пометить как «Пропущен».")
        self._smm_attach_tooltip(btn_clear_q, "Полностью остановить текущую очередь скачивания, закрыть воркер и очистить список.")

        hint = ttk.Label(
            self.tab_download,
            text="Совет: двойной клик по строке откроет окошко капчи повторно. В Gopeed удобно включить «Прямая загрузка» / пропуск диалога подтверждения — тогда мод ставится в 2 клика.",
            foreground="#4b5563",
        )
        hint.pack(side="bottom", fill="x", padx=8, pady=(0, 4))

        ttk.Label(self.tab_download, textvariable=self.var_dl_busy, foreground="#1d4ed8").pack(fill="x", padx=10, pady=(0, 2))
        q_frame = ttk.Frame(self.tab_download)
        q_frame.pack(side="top", fill="both", expand=True, padx=6, pady=4)
        q_frame.columnconfigure(0, weight=1)
        q_frame.rowconfigure(0, weight=1)

        q_cols = ("id", "name", "status", "source")
        self.dl_tree = ttk.Treeview(q_frame, columns=q_cols, show="headings", selectmode="extended", height=8)
        self.dl_tree.heading("id", text="Workshop ID")
        self.dl_tree.heading("name", text="Название мода")
        self.dl_tree.heading("status", text="Статус")
        self.dl_tree.heading("source", text="Источник / URL")

        self.dl_tree.column("id", width=110, anchor="center", stretch=False)
        self.dl_tree.column("name", width=330, anchor="w", stretch=True)
        self.dl_tree.column("status", width=190, anchor="center", stretch=False)
        self.dl_tree.column("source", width=360, anchor="w", stretch=True)

        self.dl_tree.tag_configure("done", foreground="#15803d")
        self.dl_tree.tag_configure("wait", foreground="#1d4ed8")
        self.dl_tree.tag_configure("skip", foreground="#6b7280")
        self.dl_tree.tag_configure("err", foreground="#b91c1c")

        q_vsb = ttk.Scrollbar(q_frame, orient="vertical", command=self.dl_tree.yview)
        self.dl_tree.configure(yscrollcommand=q_vsb.set)
        self.dl_tree.grid(row=0, column=0, sticky="nsew")
        q_vsb.grid(row=0, column=1, sticky="ns")

        self.dl_tree.bind("<Double-1>", lambda _e: self._reopen_selected_queue_item())

    # --- Download Queue & Captcha Windows Logic ---

    def _redraw_dl_tree(self) -> None:
        self.dl_tree.delete(*self.dl_tree.get_children())
        for idx, item in enumerate(self.dl_queue):
            st = item["status"]
            tag = ()
            if "Установлен" in st:
                tag = ("done",)
            elif "капч" in st or "Поиск" in st or "фоне" in st:
                tag = ("wait",)
            elif "Уже стоит" in st or "Пропущен" in st:
                tag = ("skip",)
            elif "Ошибка" in st:
                tag = ("err",)
            self.dl_tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(item["id"], item["name"], st, item.get("url") or item.get("source", "")),
                tags=tag,
            )

    def skip_selected_queue_items(self) -> None:
        sel = self.dl_tree.selection()
        if not sel:
            return
        for iid in sel:
            idx = int(iid)
            if 0 <= idx < len(self.dl_queue):
                item = self.dl_queue[idx]
                self._undock_captcha_card(item["id"])
                if item.get("hwnd"):
                    self._popup_helper.close_window(item["hwnd"])
                item["hwnd"] = None
                item["slot"] = None
                item["vis_slot"] = None
                item["state"] = "skipped"
                item["status"] = "Пропущен"
        self._redraw_dl_tree()
        self._update_captcha_board_stats()
        if self._active_dl_run and self.var_auto_next_popup.get():
            self._fill_captcha_slots()

    def clear_download_queue(self) -> None:
        self._active_dl_run = False
        for wid in list(self._docked_cards.keys()):
            self._undock_captcha_card(wid)
        for item in self.dl_queue:
            if item.get("hwnd"):
                self._popup_helper.close_window(item["hwnd"])
        self.dl_queue.clear()
        self._redraw_dl_tree()
        self._update_captcha_board_stats()
        self.var_status.set("Очередь скачивания очищена.")

    def add_steam_links(self, auto_start: bool = True) -> None:
        raw_text = self.txt_links.get("1.0", "end").strip()
        ids = extract_steam_ids_from_text(raw_text)
        if not ids:
            messagebox.showinfo(
                "Ссылки не найдены",
                "Вставьте ссылку Steam Workshop (с ?id=...) или ID мода.",
            )
            return

        self.save_config()
        self.downloads_watch_since = min(self.downloads_watch_since, time.time() - 30.0)
        msg = f"⏳ Загружаю список модов из Steam (ссылок: {len(ids)}), подождите..."
        self.var_status.set(msg)
        self.var_dl_busy.set(msg)
        if hasattr(self, "btn_parse_links"):
            self.btn_parse_links.configure(state="disabled", text="⏳ Думаю (Steam)...")
        if not self.is_busy:
            self.progress.configure(mode="indeterminate")
            self.progress.start(12)
        self.root.update_idletasks()

        def worker() -> None:
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_steam = pool.submit(resolve_steam_items, ids)
                fut_ping = pool.submit(probe_skymods_services, 4.0, False)
                resolved = fut_steam.result()
                probe = fut_ping.result()
            self._ui_queue.put(("steam_resolved", resolved, auto_start, probe))

        threading.Thread(target=worker, daemon=True).start()

    def _on_toggle_auto_watch(self) -> None:
        self.save_config()
        if self.var_auto_watch.get():
            if not self.var_archives_dir.get().strip():
                self.var_status.set("Авто-импорт включён — выберите «Папка с архивами» выше.")
            elif not self.is_busy:
                self.scan_archives_dir(force_notify=False)
        else:
            self._update_status_summary()

    def _on_toggle_watch_downloads(self) -> None:
        self.save_config()
        self._update_status_summary()
        if self.var_watch_downloads.get() and not self.is_busy:
            self.downloads_watch_since = min(self.downloads_watch_since, time.time() - 60.0)
            self.scan_downloads_dir(force_notify=False)

    def _on_source_pref_changed(self) -> None:
        self.save_config()
        pref = (self.var_skymods_source.get() or "auto").strip().lower()
        bridge = getattr(self, "_smm_hybrid_bridge", None)
        changed = False
        for it in self.dl_queue:
            if it.get("state") == "queued":
                wid = str(it["id"])
                if pref == "beta":
                    new_url = f"https://beta.skymods.io/stellaris?q={wid}"
                    new_src = "beta.skymods.io"
                elif pref == "smods":
                    new_url = f"https://stellaris.smods.ru/?s={wid}&app=281990"
                    new_src = "stellaris.smods.ru"
                else:
                    new_url = ""
                    new_src = ""
                if it.get("url") != new_url or it.get("source") != new_src:
                    it["url"] = new_url
                    it["source"] = new_src
                    changed = True
                if bridge is not None and new_url and hasattr(bridge, "update_queued_url"):
                    bridge.update_queued_url(wid, new_url)
        if changed:
            self._redraw_dl_tree()
        if hasattr(self, "var_dl_busy"):
            self.var_dl_busy.set(f"Источник для новых/очереди: {pref}")

    def _on_max_popups_changed(self) -> None:
        try:
            val = max(1, min(20, int(self.var_max_popups.get() or 3)))
        except Exception:
            val = 3
            self.var_max_popups.set(val)
        self.save_config()
        bridge = getattr(self, "_smm_hybrid_bridge", None)
        if bridge is not None and hasattr(bridge, "set_max_tabs"):
            bridge.set_max_tabs(min(10, val))

    def _on_toggle_auto_next(self) -> None:
        val = bool(self.var_auto_next_popup.get())
        self.save_config()
        bridge = getattr(self, "_smm_hybrid_bridge", None)
        if bridge is not None and hasattr(bridge, "set_auto_next"):
            bridge.set_auto_next(val)
        self.var_status.set(
            "Авто-открытие следующих окошек: ВКЛ" if val else "Авто-открытие следующих окошек: ВЫКЛ (жмёшь «След. пачка» вручную)"
        )

    def _on_toggle_stealth_mode(self) -> None:
        val = bool(self.var_stealth_mode.get())
        self.save_config()
        wd = getattr(self, "_smm_worker_desktop", None)
        bridge = getattr(self, "_smm_hybrid_bridge", None)
        if wd is not None:
            wd.allow_isolation = val
            has_active = any(
                it.get("state") in ("resolving", "bg_work", "captcha", "downloading", "installing")
                for it in self.dl_queue
            )
            if wd.is_running and not has_active:
                if bridge is not None and hasattr(bridge, "set_worker_ready"):
                    bridge.set_worker_ready(False)
                threading.Thread(target=wd.stop, daemon=True).start()
        lbl_empty = getattr(self, "lbl_captcha_empty", None)
        if lbl_empty is not None and wd is not None:
            try:
                lbl_empty.configure(
                    text=(
                        "Режим изолированного 2-го рабочего стола активен!\n\n"
                        "Твой основной Vivaldi и фокус на рабочем столе №1 полностью изолированы.\n"
                        "Воркер запускается на Столе #2 при старте скачивания и автоматически\n"
                        "удаляет и браузер, и сам Стол #2 при закрытии программы."
                        if val
                        else "Обычный режим (без 2-го рабочего стола): воркер запускается в свёрнутом окне на этом экране."
                    )
                )
            except Exception:
                pass
        self.var_status.set(
            "Второй рабочий стол (v2.2): ВКЛ" if val else "Второй рабочий стол (v2.2): ВЫКЛ (свёрнутое окно)"
        )

    def open_next_captcha_batch(self) -> None:
        self.save_config()
        self._active_dl_run = True
        self._auto_switched_this_run = False
        bridge = getattr(self, "_smm_hybrid_bridge", None)
        if bridge is not None and hasattr(bridge, "grant_manual_batch"):
            try:
                max_t = max(1, min(10, int(self.var_max_popups.get() or 4)))
            except Exception:
                max_t = 4
            bridge.grant_manual_batch(max_t)
        self._fill_captcha_slots()

    def _alloc_visual_slot(self, max_slots: int) -> int:
        used = {
            int(it["vis_slot"])
            for it in self.dl_queue
            if it.get("vis_slot") is not None
        }
        for s in range(max_slots):
            if s not in used:
                return s
        return 0

    def _fill_captcha_slots(self) -> None:
        max_slots = max(1, min(20, int(self.var_max_popups.get() or 3)))
        stealth = self.var_stealth_mode.get()
        dock = self.var_dock_captchas.get()
        launch_hidden = stealth or dock
        auto_click = False

        # Ограничиваем число фоновых вкладок, чтобы Vivaldi не тормозил на сборках 100+ модов
        active_loading_or_captcha = sum(
            1 for it in self.dl_queue if it["state"] in ("resolving", "bg_work", "captcha")
        )
        total_live = sum(
            1 for it in self.dl_queue if it["state"] in ("resolving", "bg_work", "captcha", "downloading")
        )
        max_total_live = max_slots + 6

        to_launch: list[tuple[dict, int]] = []
        for item in self.dl_queue:
            if active_loading_or_captcha >= max_slots or total_live >= max_total_live:
                break
            if item["state"] == "queued":
                slot = self._alloc_visual_slot(max_slots) if not stealth else 0
                item["slot"] = slot
                item["vis_slot"] = None if stealth else slot
                item["state"] = "resolving"
                item["status"] = "Поиск в фоне..." if stealth else "Поиск на Skymods..."
                active_loading_or_captcha += 1
                total_live += 1
                to_launch.append((item, slot))

        if not to_launch:
            return

        log_event(
            f"LAUNCH batch={len(to_launch)} max_slots={max_slots} stealth={stealth} "
            f"dock={dock} auto_click={auto_click}"
        )
        self._redraw_dl_tree()
        source_pref = self.var_skymods_source.get()
        browser_exe = self.var_browser_exe.get().strip()
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()

        def worker() -> None:
            for idx, (item, slot) in enumerate(to_launch):
                if self._app_closing:
                    break
                url, src_label = resolve_skymods_url(item["id"], item["name"], source_pref)
                click_param = "&smm_click=0"
                if "#smm_id=" not in url:
                    url = url + "#smm_id=" + item["id"] + click_param
                elif "smm_click=" not in url:
                    url = url + click_param
                rect = self._popup_helper.compute_slot_rect(
                    slot, max_slots, screen_w, screen_h, mini=stealth
                )
                hwnd = self._popup_helper.open_compact_window(
                    url, browser_exe, rect, start_hidden=launch_hidden
                )
                log_event(f"[mod {item['id']}] OPENED hwnd={hwnd} src={src_label} url={url}")
                self._ui_queue.put(("captcha_opened", item["id"], url, src_label, hwnd, stealth))
                if idx + 1 < len(to_launch):
                    time.sleep(0.55)

        threading.Thread(target=worker, daemon=True).start()

    def _reopen_selected_queue_item(self) -> None:
        sel = self.dl_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if not (0 <= idx < len(self.dl_queue)):
            return
        item = self.dl_queue[idx]
        stealth = self.var_stealth_mode.get()
        dock = self.var_dock_captchas.get()
        launch_hidden = stealth or dock
        auto_click = False
        max_slots = max(1, min(20, int(self.var_max_popups.get() or 3)))
        slot = self._alloc_visual_slot(max_slots)
        item["slot"] = slot
        item["vis_slot"] = None if stealth else slot
        item["state"] = "resolving"
        item["status"] = "Открытие..."
        self._redraw_dl_tree()

        source_pref = self.var_skymods_source.get()
        browser_exe = self.var_browser_exe.get().strip()
        rect = self._popup_helper.compute_slot_rect(
            slot, max_slots, self.root.winfo_screenwidth(), self.root.winfo_screenheight(), mini=stealth
        )

        def worker() -> None:
            url = item.get("url")
            src_label = item.get("source", "")
            if not url:
                url, src_label = resolve_skymods_url(item["id"], item["name"], source_pref)
            url = re.sub(r"&smm_click=[01]", "", url)
            click_param = "&smm_click=0"
            if "#smm_id=" not in url:
                url = url + "#smm_id=" + item["id"] + click_param
            else:
                url = url + click_param
            hwnd = self._popup_helper.open_compact_window(
                url, browser_exe, rect, start_hidden=launch_hidden
            )
            log_event(f"[mod {item['id']}] REOPENED hwnd={hwnd} url={url}")
            self._ui_queue.put(("captcha_opened", item["id"], url, src_label, hwnd, stealth))

        threading.Thread(target=worker, daemon=True).start()

    def _mark_queue_installed(self, installed_infos: list[dict]) -> None:
        if not self.dl_queue:
            return

        installed_ids: set[str] = set()
        installed_names: set[str] = set()
        installed_slugs: set[str] = set()
        for info in installed_infos:
            rid = str(info.get("remote_file_id") or "").strip()
            if rid:
                installed_ids.add(rid)
            for fid in re.findall(r"\d{7,12}", info.get("archive_name", "")):
                installed_ids.add(fid)
            nm = str(info.get("name") or "").strip().lower()
            if nm:
                installed_names.add(nm)
                if not rid:
                    nm_slug = re.sub(r"[^a-z0-9]+", "", nm)
                    if len(nm_slug) >= 8:
                        installed_slugs.add(nm_slug)

        changed = False
        close_popups = self.var_auto_close_popup.get()
        for item in self.dl_queue:
            if item["state"] in ("done", "skipped"):
                continue
            item_id = str(item.get("id") or "").strip()
            item_name_low = str(item.get("name") or "").strip().lower()
            item_slug = re.sub(r"[^a-z0-9]+", "", item_name_low)
            id_hit = bool(item_id) and item_id in installed_ids
            name_hit = (bool(item_name_low) and item_name_low in installed_names) or (
                len(item_slug) >= 8 and item_slug in installed_slugs
            )
            if id_hit or name_hit:
                item["state"] = "done"
                item["status"] = "Установлен ✓"
                self._undock_captcha_card(item["id"])
                if close_popups and item.get("hwnd"):
                    self._popup_helper.close_window(item["hwnd"])
                item["hwnd"] = None
                item["slot"] = None
                item["vis_slot"] = None
                changed = True

        if changed:
            self._redraw_dl_tree()
            if self._active_dl_run and self.var_auto_next_popup.get():
                self._fill_captcha_slots()

    # --- Smart Downloads (Gopeed) Watcher ---

    def _expected_queue_hints(self) -> tuple[set[str], set[str]]:
        ids: set[str] = set()
        keywords: set[str] = set()
        for item in self.dl_queue:
            if item["state"] in ("queued", "resolving", "bg_work", "captcha", "downloading"):
                ids.add(item["id"])
                for word in re.findall(r"[a-zA-Z0-9]{4,}", item["name"].lower()):
                    if word not in ("stellaris", "workshop", "patch", "version", "standard"):
                        keywords.add(word)
        return ids, keywords

    def scan_recent_downloads_manual(self) -> None:
        """Проверяет папку Downloads на моды Stellaris, скачанные за последние 10 минут."""
        self.downloads_watch_since = min(self.downloads_watch_since, time.time() - 600.0)
        self._dl_stability.clear()
        self.scan_downloads_dir(force_notify=True, skip_stability=True)

    def scan_downloads_dir(self, force_notify: bool = False, skip_stability: bool = False) -> None:
        raw = self.var_downloads_dir.get().strip()
        if not raw:
            return
        folder = Path(raw)
        if not folder.is_dir():
            return

        now = time.time()
        processed: dict = self.config.setdefault("processed_downloads", {})
        expected_ids, expected_keywords = self._expected_queue_hints()
        ready_archives: list[Path] = []

        hybrid_bridge = getattr(self, "_smm_hybrid_bridge", None)
        hybrid_active_ids: set[str] = set()
        if hybrid_bridge is not None and getattr(hybrid_bridge, "download_mode", "") == "gopeed":
            try:
                hybrid_active_ids = {
                    str(j["mod_id"])
                    for j in hybrid_bridge.snapshot()
                    if j.get("state") in ("resolving", "captcha", "downloading", "installing")
                }
            except Exception:
                hybrid_active_ids = set()
        installing_paths: set[str] = getattr(self, "_smm_installing_paths", set())

        for f in sorted(folder.iterdir()):
            if not f.is_file() or f.suffix.lower() not in SUPPORTED_ARCHIVES:
                continue
            try:
                if str(f.resolve()) in installing_paths:
                    continue
                st = f.stat()
            except OSError:
                continue

            fname_ids = set(re.findall(r"\d{7,12}", f.name))
            if fname_ids & hybrid_active_ids:
                continue
            in_active_queue = bool(fname_ids & expected_ids)
            fresh_ts = max(st.st_mtime, st.st_ctime)
            if fresh_ts < self.downloads_watch_since and not in_active_queue:
                continue

            sig = f"{st.st_size}:{int(st.st_mtime)}"
            if processed.get(f.name) == sig:
                continue
            if not force_notify and self.failed_sigs.get(f"dl:{f.name}") == sig:
                continue
            if st.st_size == 0 or has_active_download_temp(f):
                self._dl_stability.pop(f.name, None)
                continue

            if not skip_stability:
                prev = self._dl_stability.get(f.name)
                if prev is None or prev[0] != st.st_size or prev[1] != st.st_mtime_ns:
                    self._dl_stability[f.name] = (st.st_size, st.st_mtime_ns, now)
                    continue
                if (now - prev[2]) < 1.8:
                    continue

            is_mod, _ = is_candidate_download_mod(f, expected_ids, expected_keywords)
            if is_mod:
                ready_archives.append(f)

        if not ready_archives:
            if force_notify:
                self.var_status.set("Новых модов Stellaris в папке Downloads не найдено.")
            return

        log_event(f"DOWNLOADS detected: {[p.name for p in ready_archives]}")
        self._run_install_batch(ready_archives, source_mode="downloads")

    # --- Existing Mod Manager Actions ---

    def _on_select_row(self, _event: tk.Event | None) -> None:
        idxs = self._selected_indices()
        if len(idxs) == 1:
            m = self.mods[idxs[0]]
            self.var_selected_path.set(f"Файл: {m['file_path'].name}   |   path = \"{m['path']}\"")
        elif len(idxs) > 1:
            self.var_selected_path.set(f"Выбрано модов: {len(idxs)}")
        else:
            self.var_selected_path.set("")

    def _on_drag_start(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        self._drag_iid = row if row else None
        self._drag_y = event.y
        self._dragging = False

    def _on_drag_motion(self, event: tk.Event) -> None:
        if not self._drag_iid:
            return
        if not self._dragging and abs(event.y - self._drag_y) < 6:
            return
        target = self.tree.identify_row(event.y)
        if not target or target == self._drag_iid:
            return
        src_idx = int(self._drag_iid)
        dst_idx = int(target)
        if not (0 <= src_idx < len(self.mods) and 0 <= dst_idx < len(self.mods)):
            return
        self._dragging = True
        item = self.mods.pop(src_idx)
        self.mods.insert(dst_idx, item)
        self._drag_iid = str(dst_idx)
        self._drag_y = event.y
        self._redraw_tree(keep_keys={item["mod_key"]})

    def _on_drag_end(self, _event: tk.Event) -> None:
        if self._dragging:
            self.persist_mod_state(write_dlc=True, silent=False)
        self._drag_iid = None
        self._dragging = False

    def _on_paths_changed(self) -> None:
        self.save_config()
        self.refresh_mods()

    def _clear_launch_args(self) -> None:
        self.var_launch_args.set("")
        self.save_config()

    def _browse_game_exe(self) -> None:
        p = filedialog.askopenfilename(
            title="Выберите stellaris.exe",
            filetypes=[("Stellaris", "stellaris.exe"), ("Исполняемые файлы", "*.exe")],
        )
        if p:
            self.var_game_exe.set(p)
            self._on_paths_changed()

    def _browse_user_dir(self) -> None:
        p = filedialog.askdirectory(title="Выберите папку Documents\\Paradox Interactive\\Stellaris")
        if p:
            self.var_user_dir.set(p)
            self._on_paths_changed()

    def _browse_storage_dir(self) -> None:
        p = filedialog.askdirectory(title="Выберите папку для распакованных модов")
        if p:
            self.var_storage_dir.set(p)
            self._on_paths_changed()

    def _browse_archives_dir(self) -> None:
        p = filedialog.askdirectory(title="Выберите папку с архивами модов")
        if p:
            self.var_archives_dir.set(p)
            self.save_config()
            self.scan_archives_dir(force_notify=False)

    def _browse_downloads_dir(self) -> None:
        p = filedialog.askdirectory(title="Выберите папку загрузок Gopeed (обычно Downloads)")
        if p:
            self.var_downloads_dir.set(p)
            self.save_config()

    def _browse_browser_exe(self) -> None:
        p = filedialog.askopenfilename(
            title="Выберите браузер (vivaldi.exe / chrome.exe / msedge.exe)",
            filetypes=[("Браузер", "*.exe")],
        )
        if p:
            self.var_browser_exe.set(p)
            self.save_config()

    def read_dlc_load(self) -> tuple[list[str], list[str]]:
        dlc_path = self.get_user_dir() / "dlc_load.json"
        if dlc_path.is_file():
            try:
                data = json.loads(dlc_path.read_text(encoding="utf-8-sig"))
                enabled = [str(x).replace("\\", "/") for x in data.get("enabled_mods", [])]
                disabled_dlcs = list(data.get("disabled_dlcs", []))
                return enabled, disabled_dlcs
            except Exception:
                pass
        return [], []

    def refresh_mods(self, sync_files: bool = False) -> None:
        keep_keys = {self.mods[i]["mod_key"] for i in self._selected_indices() if i < len(self.mods)}

        user_dir = self.get_user_dir()
        mod_dir = user_dir / "mod"
        mod_dir.mkdir(parents=True, exist_ok=True)

        dlc_enabled_order, _ = self.read_dlc_load()

        found_mods: list[dict] = []
        for f in sorted(mod_dir.glob("*.mod")):
            if f.name.lower() == "descriptor.mod":
                continue
            try:
                text = f.read_text(encoding="utf-8-sig", errors="ignore")
            except OSError:
                continue
            fields = parse_mod_fields(text)
            rel_key = f"mod/{f.name}"
            found_mods.append(
                {
                    "enabled": False,
                    "mod_key": rel_key,
                    "file_path": f,
                    "name": fields.get("name", f.stem),
                    "version": fields.get("version", "—"),
                    "supported_version": fields.get("supported_version", "—"),
                    "remote_file_id": fields.get("remote_file_id", ""),
                    "path": fields.get("path", ""),
                }
            )

        self.mods = resolve_mods_order_and_states(
            found_mods=found_mods,
            saved_order=self.config.get("mod_order"),
            saved_states=self.config.get("mod_states"),
            dlc_enabled_order=dlc_enabled_order,
        )
        self._redraw_tree(keep_keys=keep_keys)

        if sync_files and self.mods:
            self.persist_mod_state(write_dlc=True, silent=True)

        self._update_status_summary()
        self.tree.update_idletasks()

    def _update_status_summary(self) -> None:
        game_ver = self.get_game_version()
        ver_note = f" | Игра: {game_ver}" if game_ver else ""
        enabled_cnt = sum(1 for m in self.mods if m["enabled"])
        dl_note = " | Downloads-монитор: ВКЛ" if self.var_watch_downloads.get() else ""
        self.var_status.set(f"Модов: {len(self.mods)} (активно: {enabled_cnt}){ver_note}{dl_note}")

    def _redraw_tree(self, keep_keys: set[str] | None = None) -> None:
        self.tree.delete(*self.tree.get_children())
        game_ver = self.get_game_version()
        to_select = []
        for idx, m in enumerate(self.mods):
            compat = versions_compatible(m["supported_version"], game_ver)
            sup_text = m["supported_version"]
            if compat == "warn":
                sup_text = f"⚠ {sup_text}"
            elif compat == "ok":
                sup_text = f"✓ {sup_text}"

            tags = []
            if not m["enabled"]:
                tags.append("disabled")
            elif compat == "warn":
                tags.append("warn")

            iid = str(idx)
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    str(idx + 1),
                    "✓" if m["enabled"] else "",
                    m["name"],
                    m["version"],
                    sup_text,
                    m["file_path"].name,
                    m["path"],
                ),
                tags=tuple(tags),
            )
            if keep_keys and m["mod_key"] in keep_keys:
                to_select.append(iid)
        if to_select:
            self.tree.selection_set(to_select)
            self.tree.see(to_select[0])
        self._on_select_row(None)

    def _selected_indices(self) -> list[int]:
        return sorted(int(iid) for iid in self.tree.selection())

    def toggle_selected(self) -> None:
        idxs = self._selected_indices()
        if not idxs:
            return
        keys = {self.mods[i]["mod_key"] for i in idxs}
        for i in idxs:
            self.mods[i]["enabled"] = not self.mods[i]["enabled"]
        self._redraw_tree(keep_keys=keys)
        self.persist_mod_state(write_dlc=True, silent=True)
        self._update_status_summary()

    def set_all_enabled(self, state: bool) -> None:
        for m in self.mods:
            m["enabled"] = state
        self._redraw_tree()
        self.persist_mod_state(write_dlc=True, silent=True)
        self._update_status_summary()

    def move_selected(self, delta: int) -> None:
        idxs = self._selected_indices()
        if not idxs:
            return
        keys = {self.mods[i]["mod_key"] for i in idxs}
        selected_set = set(idxs)
        changed = False
        if delta < 0:
            for i in idxs:
                if i > 0 and (i - 1) not in selected_set:
                    self.mods[i], self.mods[i - 1] = self.mods[i - 1], self.mods[i]
                    selected_set.remove(i)
                    selected_set.add(i - 1)
                    changed = True
        elif delta > 0:
            for i in reversed(idxs):
                if i < len(self.mods) - 1 and (i + 1) not in selected_set:
                    self.mods[i], self.mods[i + 1] = self.mods[i + 1], self.mods[i]
                    selected_set.remove(i)
                    selected_set.add(i + 1)
                    changed = True

        if changed:
            self._redraw_tree(keep_keys=keys)
            self.persist_mod_state(write_dlc=True, silent=True)

    def delete_selected(self) -> None:
        idxs = self._selected_indices()
        if not idxs:
            return
        names = "\n".join(f"• {self.mods[i]['name']}" for i in idxs[:15])
        if len(idxs) > 15:
            names += f"\n... и ещё {len(idxs) - 15}"
        if not messagebox.askyesno("Удаление модов", f"Удалить выбранные моды и их файлы?\n\n{names}"):
            return

        user_dir = self.get_user_dir()
        storage_dir = self.get_storage_dir()
        for i in reversed(idxs):
            m = self.mods[i]
            mod_file: Path = m["file_path"]
            p = resolve_mod_folder_path(m["path"], user_dir)
            if p and p.exists() and p.is_dir() and not is_protected_path(p, user_dir, storage_dir):
                shutil.rmtree(p, ignore_errors=True)
            if mod_file.exists():
                mod_file.unlink(missing_ok=True)
            self.mods.pop(i)

        self.persist_mod_state(write_dlc=True, silent=True)
        self.refresh_mods()

    def apply_dlc_load(self, silent: bool = False) -> None:
        user_dir = self.get_user_dir()
        user_dir.mkdir(parents=True, exist_ok=True)
        _, disabled_dlcs = self.read_dlc_load()

        enabled_mods = [m["mod_key"] for m in self.mods if m["enabled"]]
        payload = {
            "enabled_mods": enabled_mods,
            "disabled_dlcs": disabled_dlcs,
        }
        dlc_path = user_dir / "dlc_load.json"
        dlc_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        if not silent:
            self.var_status.set(
                f"Порядок и состояния сохранены (активных модов: {len(enabled_mods)})"
            )

    def launch_game(self) -> None:
        self.persist_mod_state(write_dlc=True, silent=True)
        exe = self.var_game_exe.get().strip()
        if not exe or not Path(exe).is_file():
            messagebox.showerror("Не найден stellaris.exe", "Укажите правильный путь к stellaris.exe.")
            return

        raw_args = self.var_launch_args.get().strip()
        try:
            if raw_args:
                if os.name == "nt":
                    cmd: str | list[str] = f'"{exe}" {raw_args}'
                else:
                    cmd = [exe] + shlex.split(raw_args)
            else:
                cmd = [exe]

            subprocess.Popen(cmd, cwd=str(Path(exe).parent))
            args_note = f" ({raw_args})" if raw_args else ""
            self.var_status.set(f"Stellaris запущен{args_note}")
        except Exception as exc:
            messagebox.showerror("Ошибка запуска", str(exc))

    def _cancel_batch(self) -> None:
        self._cancel_event.set()
        self.var_status.set("Отмена после завершения текущих архивов...")

    def rename_all_installed_mods(self) -> None:
        if self.is_busy:
            return
        self.save_config()
        mod_files = [m["file_path"] for m in self.mods if m["file_path"].is_file()]
        if not mod_files:
            self.refresh_mods()
            return

        self.is_busy = True
        self._cancel_event.clear()
        self.progress.configure(maximum=len(mod_files), value=0)
        self.btn_cancel.configure(state="normal")
        self.var_status.set(f"Переименование и обновление путей (0/{len(mod_files)})...")

        user_dir = self.get_user_dir()
        storage_dir = self.get_storage_dir()

        def worker() -> None:
            renames: dict[str, str] = {}
            errors: list[str] = []
            changed_cnt = 0
            total = len(mod_files)

            for idx, mf in enumerate(mod_files, start=1):
                if self._cancel_event.is_set():
                    break
                try:
                    old_key, new_key, changed = rename_installed_mod(mf, user_dir, storage_dir)
                    if changed:
                        changed_cnt += 1
                    if old_key != new_key:
                        renames[old_key] = new_key
                except Exception as exc:
                    errors.append(f"{mf.name}: {exc}")
                self._ui_queue.put(("progress", idx, total, f"Обработано: {mf.name}", False))

            self._ui_queue.put(("rename_done", renames, changed_cnt, errors))

        threading.Thread(target=worker, daemon=True).start()

    def install_selected_archives(self) -> None:
        files = filedialog.askopenfilenames(
            title="Выберите архивы модов (можно 10–100+ штук сразу)",
            filetypes=[("Архивы модов", "*.zip *.rar *.7z"), ("Все файлы", "*.*")],
        )
        if not files:
            return
        self._run_install_batch([Path(f) for f in files], source_mode="manual")

    def install_folder_archives(self) -> None:
        folder = filedialog.askdirectory(title="Выберите папку с архивами модов")
        if not folder:
            return
        archives = sorted(
            p for p in Path(folder).iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_ARCHIVES
        )
        if not archives:
            messagebox.showinfo("Архивы не найдены", "В выбранной папке нет файлов .zip, .rar или .7z.")
            return
        self._run_install_batch(archives, source_mode="manual")

    def scan_archives_dir(self, force_notify: bool = False) -> None:
        raw = self.var_archives_dir.get().strip()
        if not raw:
            if force_notify:
                messagebox.showinfo("Папка не указана", "Сначала выберите папку с архивами.")
            return
        folder = Path(raw)
        if not folder.is_dir():
            return

        processed: dict = self.config.setdefault("processed_archives", {})
        to_install: list[Path] = []
        for f in sorted(folder.iterdir()):
            if not f.is_file() or f.suffix.lower() not in SUPPORTED_ARCHIVES:
                continue
            try:
                stat = f.stat()
            except OSError:
                continue
            sig = f"{stat.st_size}:{int(stat.st_mtime)}"
            if processed.get(f.name) == sig:
                continue
            if not force_notify and self.failed_sigs.get(f"arc:{f.name}") == sig:
                continue
            to_install.append(f)

        if not to_install:
            if force_notify:
                self.var_status.set("Новых архивов в папке нет.")
            return

        self._run_install_batch(to_install, source_mode="archives_dir")

    def _run_install_batch(self, archives: list[Path], source_mode: str) -> None:
        if self.is_busy:
            if source_mode == "manual":
                messagebox.showinfo(
                    "Идёт установка",
                    "Сейчас уже выполняется установка архивов. Подождите завершения или нажмите «Отмена».",
                )
            return
        self.is_busy = True
        self._cancel_event.clear()
        self.save_config()

        total = len(archives)
        self.progress.configure(maximum=total, value=0)
        self.btn_cancel.configure(state="normal")
        self.var_status.set(f"Установка архивов: 0/{total}...")

        user_dir = self.get_user_dir()
        storage_dir = self.get_storage_dir()
        move_proc = (
            self.var_move_downloads.get()
            if source_mode == "downloads"
            else (self.var_move_processed.get() if source_mode == "archives_dir" else False)
        )
        max_workers = min(4, max(2, (os.cpu_count() or 2) // 2))
        commit_lock = threading.Lock()

        def process_one(arc: Path) -> tuple[Path, str, dict | None, str | None]:
            if self._cancel_event.is_set():
                return arc, "", None, None
            sig = ""
            if arc.exists():
                st = arc.stat()
                sig = f"{st.st_size}:{int(st.st_mtime)}"
            try:
                info = install_archive(arc, user_dir, storage_dir, commit_lock=commit_lock)
                if move_proc and arc.exists():
                    with commit_lock:
                        done_dir = arc.parent / "_installed"
                        done_dir.mkdir(exist_ok=True)
                        target = done_dir / arc.name
                        if target.exists():
                            target.unlink()
                        shutil.move(str(arc), str(target))
                return arc, sig, info, None
            except Exception as exc:
                return arc, sig, None, str(exc)

        def coordinator() -> None:
            installed: list[dict] = []
            processed_updates: dict[str, str] = {}
            failed_updates: dict[str, str] = {}
            errors: list[str] = []
            done = 0

            try:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = [pool.submit(process_one, arc) for arc in archives]
                    for fut in as_completed(futures):
                        arc, sig, info, err = fut.result()
                        done += 1
                        if info is not None:
                            installed.append(info)
                            if source_mode in ("archives_dir", "downloads") and sig:
                                processed_updates[arc.name] = sig
                            label = f"Установка {done}/{total}: {info['name']}"
                        elif err is not None:
                            if source_mode == "downloads" and sig:
                                tries = self._dl_retry_counts.get(arc.name, 0) + 1
                                self._dl_retry_counts[arc.name] = tries
                                if tries >= 3:
                                    failed_updates[f"dl:{arc.name}"] = sig
                                    errors.append(f"{arc.name}: {err}")
                            elif source_mode == "archives_dir" and sig:
                                failed_updates[f"arc:{arc.name}"] = sig
                                errors.append(f"{arc.name}: {err}")
                            else:
                                errors.append(f"{arc.name}: {err}")
                            label = f"Установка {done}/{total}: ожидание/ошибка ({arc.name})"
                        else:
                            label = f"Отменено ({done}/{total})"

                        self._ui_queue.put(("progress", done, total, label, info is not None))
            except Exception as exc:
                errors.append(f"Внутренняя ошибка установки: {exc}")
            finally:
                self._ui_queue.put(
                    (
                        "install_done",
                        source_mode,
                        installed,
                        processed_updates,
                        failed_updates,
                        errors,
                        self._cancel_event.is_set(),
                    )
                )

        threading.Thread(target=coordinator, daemon=True).start()

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                msg = self._ui_queue.get_nowait()
                kind = msg[0]

                if kind == "progress":
                    _, done, total, label, installed_ok = msg
                    self.progress.configure(maximum=max(1, total), value=done)
                    self.var_status.set(label)
                    if installed_ok:
                        self._pending_live_refresh = True

                elif kind == "steam_resolved":
                    _, resolved, auto_start, *rest = msg
                    probe = rest[0] if rest else None
                    if not self.is_busy:
                        self.progress.stop()
                        self.progress.configure(mode="determinate", value=0)
                    if hasattr(self, "btn_parse_links"):
                        self.btn_parse_links.configure(
                            state="normal", text="▶ Разобрать ссылки и открыть капчи"
                        )
                    chosen_src = choose_skymods_source(probe, self.var_skymods_source.get()) if probe else "smods"
                    ping_note = format_skymods_ping_summary(probe, chosen_src) if probe else ""
                    if resolved:
                        self.txt_links.delete("1.0", "end")
                        suffix = f" | {ping_note}" if ping_note else ""
                        self.var_dl_busy.set(f"✓ Получено модов из Steam: {len(resolved)}{suffix}")
                    else:
                        self.var_dl_busy.set("⚠ Steam не ответил — попробуйте ещё раз.")
                    existing_q = {item["id"] for item in self.dl_queue}
                    installed_ids = self._installed_remote_ids()
                    skip_inst = self.var_skip_installed.get()
                    added = 0
                    skipped = 0

                    for r in resolved:
                        wid = r["id"]
                        if wid in existing_q:
                            continue
                        already = wid in installed_ids
                        if already and skip_inst:
                            self.dl_queue.append(
                                {
                                    "id": wid,
                                    "name": r["name"],
                                    "state": "skipped",
                                    "status": "Уже стоит",
                                    "url": "",
                                    "source": "",
                                    "hwnd": None,
                                    "slot": None,
                                }
                            )
                            skipped += 1
                        else:
                            self.dl_queue.append(
                                {
                                    "id": wid,
                                    "name": r["name"],
                                    "state": "queued",
                                    "status": "В очереди",
                                    "url": "",
                                    "source": "",
                                    "hwnd": None,
                                    "slot": None,
                                }
                            )
                            added += 1

                    self._redraw_dl_tree()
                    self.var_status.set(
                        f"В очередь добавлено: {added}"
                        + (f" (пропущено уже установленных: {skipped})" if skipped else "")
                    )
                    if auto_start and added > 0:
                        if probe is not None and chosen_src is None:
                            self.var_status.set(ping_note or "⚠ Сервисы скачивания не отвечают.")
                            messagebox.showwarning(
                                "Сервисы недоступны",
                                "Не удалось достучаться ни до stellaris.smods.ru, ни до beta.skymods.io.\n"
                                "Проверьте интернет/VPN и попробуйте снова («След. пачка»).",
                            )
                        else:
                            self.open_next_captcha_batch()

                elif kind == "captcha_opened":
                    _, wid, url, src_label, hwnd, stealth = msg
                    for item in self.dl_queue:
                        if item["id"] == wid and item["state"] == "resolving":
                            item["url"] = url
                            item["source"] = src_label
                            item["hwnd"] = hwnd
                            item["opened_at"] = time.monotonic()
                            if stealth:
                                item["state"] = "bg_work"
                                item["status"] = "В фоне (идёт к капче)..."
                            else:
                                item["state"] = "captcha"
                                if "modsbase" in url or "sharemods" in url:
                                    item["status"] = "⏳ Загрузка ModsBase..."
                                else:
                                    item["status"] = "🔎 Переход по сайту (поиск)..."
                                if self.var_dock_captchas.get() and not item.get("undocked_manual"):
                                    self._dock_captcha_item(item)
                            break
                    self._redraw_dl_tree()

                elif kind == "install_done":
                    _, source_mode, installed, proc_upd, fail_upd, errors, was_cancelled = msg
                    self.is_busy = False
                    self.btn_cancel.configure(state="disabled")
                    self.progress.configure(value=0)

                    if source_mode == "downloads":
                        proc_map = self.config.setdefault("processed_downloads", {})
                        prefix_key = "dl:"
                    else:
                        proc_map = self.config.setdefault("processed_archives", {})
                        prefix_key = "arc:"

                    proc_map.update(proc_upd)
                    for k in proc_upd:
                        self.failed_sigs.pop(f"{prefix_key}{k}", None)
                        self._dl_retry_counts.pop(k, None)
                    self.failed_sigs.update(fail_upd)

                    saved_order: list[str] = list(self.config.get("mod_order") or [])
                    saved_states: dict[str, bool] = dict(self.config.get("mod_states") or {})

                    for info in installed:
                        new_key = info["mod_file"]
                        old_key = info.get("old_mod_file", "")
                        if old_key and old_key != new_key:
                            if old_key in saved_order:
                                idx = saved_order.index(old_key)
                                if new_key in saved_order:
                                    saved_order.remove(old_key)
                                else:
                                    saved_order[idx] = new_key
                            if old_key in saved_states:
                                saved_states[new_key] = saved_states.pop(old_key)

                        if new_key not in saved_order:
                            saved_order.append(new_key)
                        if new_key not in saved_states:
                            saved_states[new_key] = True

                    self.config["mod_order"] = saved_order
                    self.config["mod_states"] = saved_states
                    self.save_config()

                    self.refresh_mods(sync_files=True)
                    self._pending_live_refresh = False

                    if installed or errors:
                        inst_names = [i.get("name") for i in installed]
                        log_event(f"INSTALL_DONE mode={source_mode} ok={len(installed)} err={len(errors)} names={inst_names} errors={errors[:5]}")
                    if installed:
                        self._mark_queue_installed(installed)
                        prefix = "Остановлено. " if was_cancelled else ""
                        src_note = " (из Downloads)" if source_mode == "downloads" else ""
                        self.var_status.set(
                            f"{prefix}Установлено/обновлено модов{src_note}: {len(installed)}"
                        )
                    elif was_cancelled:
                        self.var_status.set("Установка отменена.")

                    if errors:
                        shown = "\n".join(errors[:15])
                        if len(errors) > 15:
                            shown += f"\n... и ещё {len(errors) - 15} ошибок"
                        messagebox.showwarning("Ошибки установки", shown)

                elif kind == "rename_done":
                    _, renames, changed_cnt, errors = msg
                    self.is_busy = False
                    self.btn_cancel.configure(state="disabled")
                    self.progress.configure(value=0)

                    if renames:
                        saved_order = list(self.config.get("mod_order") or [])
                        saved_states = dict(self.config.get("mod_states") or {})
                        self.config["mod_order"] = [renames.get(k, k) for k in saved_order]
                        self.config["mod_states"] = {
                            renames.get(k, k): v for k, v in saved_states.items()
                        }
                        self.save_config()

                    self.refresh_mods(sync_files=True)
                    self._pending_live_refresh = False
                    self.var_status.set(f"Обновлено модов (имена и пути): {changed_cnt}")

                    if errors:
                        messagebox.showwarning("Ошибки переименования", "\n".join(errors[:15]))

        except queue.Empty:
            pass

        if self._pending_live_refresh and (time.monotonic() - self._last_live_refresh) >= 0.6:
            self._pending_live_refresh = False
            self._last_live_refresh = time.monotonic()
            self.refresh_mods(sync_files=False)

        self.root.after(100, self._poll_ui_queue)

    def _poll_stealth_windows(self) -> None:
        if self.dl_queue:
            max_slots = max(1, min(20, int(self.var_max_popups.get() or 3)))
            stealth = self.var_stealth_mode.get()
            screen_w = self.root.winfo_screenwidth()
            screen_h = self.root.winfo_screenheight()
            now = time.monotonic()
            changed = False
            need_refill = False

            for item in self.dl_queue:
                st = item["state"]
                hwnd = item.get("hwnd")
                if st not in ("bg_work", "captcha", "downloading") or not hwnd:
                    continue

                if not self._popup_helper.is_window_alive(hwnd):
                    self._undock_captcha_card(item["id"])
                    item["hwnd"] = None
                    item["slot"] = None
                    item["vis_slot"] = None
                    if st != "downloading":
                        item["state"] = "skipped"
                        item["status"] = "Окно закрыто"
                    changed = True
                    need_refill = True
                    continue

                title = self._popup_helper.get_window_title(hwnd)
                title_low = title.lower()

                if title and item.get("_last_logged_title") != title:
                    item["_last_logged_title"] = title
                    log_event(f"[mod {item['id']}] state={st} title={title}")

                if "[SMM:NAV:" in title:
                    if item.get("status") != "🔎 Поиск ссылки...":
                        item["status"] = "🔎 Поиск ссылки..."
                        changed = True
                        self._redraw_dl_tree()
                    continue

                if "[SMM:WAIT:" in title:
                    mw = re.search(r"\[SMM:WAIT:([^\]]+)\]", title)
                    info_w = mw.group(1) if mw else ""
                    new_st = f"⏳ Проверка Cloudflare ({info_w})" if info_w else "⏳ Проверка Cloudflare..."
                    if item.get("status") != new_st:
                        item["status"] = new_st
                        changed = True
                    continue



                if "[SMM:RETRY:" in title:
                    mr = re.search(r"\[SMM:RETRY:([^\]]+)\]", title)
                    info_r = mr.group(1) if mr else ""
                    item["last_click_sig"] = None
                    new_st = f"🔄 Обновление капчи ({info_r})" if info_r else "🔄 Обновление капчи..."
                    if item.get("status") != new_st:
                        item["status"] = new_st
                        changed = True
                    continue

                if "[SMM:CLICK:" in title:
                    if True:  # Manual CAPTCHA verification only
                        if item.get("status") != "⏳ Ждёт проверку / ручной клик":
                            item["status"] = "⏳ Ждёт проверку / ручной клик"
                            changed = True
                        continue

                    if st == "bg_work":
                        vslot = self._alloc_visual_slot(max_slots)
                        item["vis_slot"] = vslot
                        if self.var_dock_captchas.get() and not item.get("undocked_manual"):
                            self._dock_captcha_item(item)
                        else:
                            rect = self._popup_helper.compute_slot_rect(
                                vslot, max_slots, screen_w, screen_h, mini=True
                            )
                            self._popup_helper.show_on_screen(hwnd, rect)
                        item["state"] = "captcha"
                        item["docked_at"] = now
                        item["status"] = "⏳ Подготовка автоклика..."
                        changed = True
                        continue

                    if now - item.get("docked_at", 0.0) < 0.45:
                        continue

                    m = re.search(
                        r"\[SMM:CLICK:(\d+),(\d+)(?:,(\d+),(\d+)(?:,(\d+))?)?\]",
                        title,
                    )
                    if m:
                        cx, cy = int(m.group(1)), int(m.group(2))
                        vw = int(m.group(3)) if m.group(3) else 0
                        vh = int(m.group(4)) if m.group(4) else 0
                        attempt = m.group(5) or "1"
                        click_sig = f"{cx},{cy},{vw},{vh},{attempt}"
                        if item.get("last_click_sig") != click_sig:
                            ok = self._popup_helper.send_background_click(hwnd, cx, cy, vw, vh)
                            log_event(
                                f"[mod {item['id']}] AUTOCLICK attempt={attempt} "
                                f"pt=({cx},{cy}) vp=({vw},{vh}) ok={ok}"
                            )
                            if ok:
                                item["last_click_sig"] = click_sig
                                item["status"] = f"🤖 Клик #{attempt} ({cx}x{cy})"
                                changed = True
                            elif item.get("status") != "👆 Открой вкладку Капчи":
                                item["status"] = "👆 Открой вкладку Капчи"
                                changed = True
                    continue

                if "[SMM:NOTFOUND:" in title:
                    log_event(f"[mod {item['id']}] NOTFOUND -> skipped")
                    self._undock_captcha_card(item["id"])
                    self._popup_helper.close_window(hwnd)
                    item["hwnd"] = None
                    item["slot"] = None
                    item["vis_slot"] = None
                    item["state"] = "skipped"
                    item["status"] = "Не найден на Skymods"
                    changed = True
                    need_refill = True
                    continue

                if "[SMM:PASSED:" in title:
                    if item.get("status") != "⏳ Создаём ссылку...":
                        item["status"] = "⏳ Создаём ссылку..."
                        changed = True
                    continue

                if "[SMM:DL:" in title:
                    if st != "downloading":
                        log_event(f"[mod {item['id']}] DOWNLOAD STARTED")
                        if item["id"] in self._docked_cards:
                            self._undock_captcha_card(item["id"], park_offscreen=True)
                        elif stealth:
                            self._popup_helper.park_offscreen(hwnd)
                        item["vis_slot"] = None
                        item["state"] = "downloading"
                        item["status"] = "⬇ Скачивается..."
                        changed = True
                        need_refill = True
                    continue

                age = now - item.get("opened_at", now)
                is_smm_show = "[SMM:SHOW:" in title
                is_smm_captcha = "[SMM:CAPTCHA:" in title
                is_native_modsbase = (
                    "[smm:" not in title_low
                    and title_low.startswith("download ")
                    and "file download link generated" not in title_low
                )
                cf_interstitial = (
                    st == "bg_work"
                    and age > 2.5
                    and any(
                        k in title_low
                        for k in ("just a moment", "один момент", "attention required")
                    )
                )
                stuck_bg = st == "bg_work" and age > 35.0

                need_show = (
                    (is_smm_show or is_smm_captcha or is_native_modsbase or cf_interstitial or stuck_bg)
                    and st == "bg_work"
                ) or (
                    (is_smm_captcha or is_smm_show) and st == "downloading"
                )

                if need_show:
                    vslot = self._alloc_visual_slot(max_slots)
                    item["vis_slot"] = vslot
                    if self.var_dock_captchas.get() and not item.get("undocked_manual") and not stuck_bg:
                        self._dock_captcha_item(item)
                    else:
                        rect = self._popup_helper.compute_slot_rect(
                            vslot, max_slots, screen_w, screen_h, mini=not stuck_bg
                        )
                        self._popup_helper.show_on_screen(hwnd, rect)
                    item["state"] = "captcha"
                    if stuck_bg:
                        item["status"] = "⚠ Проверьте окно"
                    elif is_native_modsbase:
                        item["status"] = "👆 Ждёт капчу (обновите расш. ↻)"
                    elif is_smm_show and not is_smm_captcha:
                        item["status"] = "⏳ Загрузка капчи..."
                    elif st == "downloading":
                        item["status"] = "👆 Повторите капчу"
                    else:
                        item["status"] = "👆 Ждёт капчу"
                    changed = True
                elif st == "captcha" and is_smm_captcha and item.get("status") != "👆 Ждёт капчу":
                    item["status"] = "👆 Ждёт капчу"
                    changed = True

            if changed:
                self._redraw_dl_tree()
                self._update_captcha_board_stats()
            if need_refill and self._active_dl_run and self.var_auto_next_popup.get():
                self._fill_captcha_slots()

        self.root.after(200, self._poll_stealth_windows)
    def _check_closed_popups(self) -> None:
        if not self.dl_queue:
            return
        freed = False
        for item in self.dl_queue:
            if item["state"] == "captcha" and item.get("hwnd"):
                if not self._popup_helper.is_window_alive(item["hwnd"]):
                    item["hwnd"] = None
                    item["slot"] = None
                    item["vis_slot"] = None
                    item["state"] = "skipped"
                    item["status"] = "Окно закрыто"
                    freed = True
        if freed:
            self._redraw_dl_tree()
            if self._active_dl_run and self.var_auto_next_popup.get():
                self._fill_captcha_slots()

    def _schedule_watch(self) -> None:
        if not self.is_busy:
            if self.var_watch_downloads.get():
                self.scan_downloads_dir(force_notify=False)
            if not self.is_busy and self.var_auto_watch.get():
                self.scan_archives_dir(force_notify=False)
        self.root.after(2000, self._schedule_watch)


if __name__ == "__main__":
    root = tk.Tk()
    app = StellarisModManagerApp(root)
    root.mainloop()