#!/usr/bin/env python3
r"""Stellaris Mini Mod Manager — Hybrid Engine Core v2 (smm_core_v2.py).

Отдельный модульный движок без Win32-окон и автокликеров Gopeed:
1. Структурированный логгер (loguru + JSONL-трассировка в logs/smm_events.jsonl).
2. Безопасный распаковщик архивов (UTF-8 / GB18030 / GBK / Big5 / Shift-JIS / CP1251,
   очистка запрещённых символов Windows, длинные пути \\?\ , py7zr / 7z / WinRAR).
3. Многопоточный HTTP Range-загрузчик (httpx с фолбэком на urllib) с точным прогрессом,
   скоростью, ретраями и мгновенной отменой с зачисткой .part-файлов.
4. Локальный HTTP-мост (127.0.0.1) для фоновых вкладок Vivaldi-расширения.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

try:
    import httpx  # type: ignore
except ImportError:
    httpx = None  # type: ignore

try:
    from loguru import logger as _loguru_logger  # type: ignore
except ImportError:
    _loguru_logger = None

try:
    import chardet  # type: ignore
except ImportError:
    chardet = None  # type: ignore

try:
    import py7zr  # type: ignore
except ImportError:
    py7zr = None  # type: ignore


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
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
_INVALID_WIN_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


# ---------------------------------------------------------------------------
# 1. Structured Diagnostic Logger (Text + JSONL)
# ---------------------------------------------------------------------------

class SMMLogger:
    """Пишет читаемый лог (smm_debug.log) и машинный JSONL (smm_events.jsonl) для анализа багов."""

    def __init__(self, log_dir: Path, session_id: str | None = None) -> None:
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.text_log_path = self.log_dir / "smm_debug.log"
        self.jsonl_path = self.log_dir / "smm_events.jsonl"
        self.session_id = session_id or time.strftime("%Y%m%d_%H%M%S")
        self._lock = threading.Lock()
        self._sink_id: int | None = None
        self._std_logger: logging.Logger | None = None
        self._setup()

    def _setup(self) -> None:
        if _loguru_logger is not None:
            self._sink_id = _loguru_logger.add(
                str(self.text_log_path),
                rotation="5 MB",
                retention=5,
                encoding="utf-8",
                backtrace=True,
                diagnose=True,
                level="DEBUG",
                format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<7} | {message}",
            )
        else:
            lg = logging.getLogger(f"smm_core_v2.{id(self)}")
            lg.setLevel(logging.DEBUG)
            lg.propagate = False
            fh = logging.FileHandler(self.text_log_path, encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s"))
            lg.addHandler(fh)
            self._std_logger = lg

    def event(
        self,
        component: str,
        action: str,
        level: str = "INFO",
        mod_id: str = "",
        **fields: Any,
    ) -> None:
        lvl = level.upper()
        rec: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "session": self.session_id,
            "level": lvl,
            "component": component,
            "action": action,
        }
        if mod_id:
            rec["mod_id"] = str(mod_id)
        if fields:
            rec["data"] = fields

        summary_parts = [f"[{component}] {action}"]
        if mod_id:
            summary_parts.append(f"mod={mod_id}")
        if fields:
            kv = " ".join(f"{k}={v!r}" for k, v in fields.items())
            summary_parts.append(kv)
        msg = " | ".join(summary_parts)

        with self._lock:
            if _loguru_logger is not None:
                _loguru_logger.log(lvl, msg)
            elif self._std_logger is not None:
                self._std_logger.log(getattr(logging, lvl, logging.INFO), msg)
            try:
                with self.jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            except OSError:
                pass

    def exception(self, component: str, action: str, exc: BaseException, mod_id: str = "", **fields: Any) -> None:
        import traceback

        tb = traceback.format_exc()
        self.event(
            component,
            action,
            level="ERROR",
            mod_id=mod_id,
            error_type=type(exc).__name__,
            error=str(exc),
            traceback=tb[-1500:],
            **fields,
        )

    def close(self) -> None:
        if _loguru_logger is not None and self._sink_id is not None:
            try:
                _loguru_logger.remove(self._sink_id)
            except Exception:
                pass
            self._sink_id = None
        if self._std_logger is not None:
            for h in list(self._std_logger.handlers):
                try:
                    h.close()
                except Exception:
                    pass
                self._std_logger.removeHandler(h)
            self._std_logger = None


# ---------------------------------------------------------------------------
# 2. Safe CJK/GBK Archive Extractor & Mod Installer
# ---------------------------------------------------------------------------

def read_bytes_smart(raw: bytes) -> str:
    """Надёжно декодирует .mod / имена файлов (UTF-8, GB18030/GBK, Big5, Shift-JIS, CP949, CP1251)."""
    if not raw:
        return ""
    for enc in ("utf-8-sig", "gb18030", "big5", "shift_jis", "cp949", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    if chardet is not None:
        try:
            guess = chardet.detect(raw) or {}
            enc = guess.get("encoding")
            if enc:
                return raw.decode(enc, errors="replace")
        except Exception:
            pass
    return raw.decode("utf-8-sig", errors="replace")


def parse_mod_fields(text: str) -> dict[str, str]:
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


def make_mod_slug(name: str, fallback: str = "", remote_id: str = "") -> str:
    """Генерирует безопасный ASCII-слаг для папки и .mod (корректно для CJK и версий вроде «3.12»)."""
    raw = (name or "").strip() or (fallback or "").strip()
    s = transliterate_cyrillic(raw)
    s = re.sub(r"['’`]", "", s)
    s = re.sub(r"[^a-zA-Z0-9.]+", "_", s)
    s = re.sub(r"(?<!\d)\.(?!\d)", "_", s)
    s = re.sub(r"_+", "_", s).strip("_.")

    if len(re.findall(r"[a-zA-Z]", s)) < 3:
        rid = (remote_id or "").strip()
        if not rid and fallback:
            m_id = re.search(r"\d{7,12}", fallback)
            if m_id:
                rid = m_id.group(0)
        if rid:
            s = f"mod_{rid}"
        elif fallback:
            fb_s = re.sub(r"[^a-zA-Z0-9_]+", "_", transliterate_cyrillic(fallback)).strip("_")
            if re.search(r"[a-zA-Z]", fb_s):
                s = fb_s
            else:
                s = f"mod_{zlib.crc32((raw or fallback).encode('utf-8')) & 0xFFFFFFFF}"
        else:
            s = f"mod_{zlib.crc32(raw.encode('utf-8')) & 0xFFFFFFFF}"

    if len(s) > 80:
        s = s[:80].rstrip("_.")
    if s.upper() in _WINDOWS_RESERVED:
        s = f"mod_{s}"
    return s


def _win_long_path(p: Path) -> str:
    s = str(p.resolve())
    if os.name == "nt" and len(s) >= 220 and not s.startswith("\\\\?\\"):
        if s.startswith("\\\\"):
            return "\\\\?\\UNC\\" + s[2:]
        return "\\\\?\\" + s
    return s


def _decode_zip_filename(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", "gb18030", "gbk", "big5", "shift_jis", "cp949", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def _sanitize_rel_path(rel: str) -> Path | None:
    rel = rel.replace("\\", "/")
    parts: list[str] = []
    for part in rel.split("/"):
        if not part or part in (".", ".."):
            continue
        cleaned = _INVALID_WIN_CHARS.sub("_", part).rstrip(" .")
        if not cleaned:
            cleaned = "_"
        if cleaned.upper() in _WINDOWS_RESERVED:
            cleaned = f"_{cleaned}"
        parts.append(cleaned)
    return Path(*parts) if parts else None


def find_external_extractor() -> tuple[str, str] | None:
    """Ищет 7-Zip, WinRAR или UnRAR в стандартных папках Windows и PATH."""
    candidates = [
        ("7z", r"C:\Program Files\7-Zip\7z.exe"),
        ("7z", r"C:\Program Files (x86)\7-Zip\7z.exe"),
        ("WinRAR", r"C:\Program Files\WinRAR\WinRAR.exe"),
        ("WinRAR", r"C:\Program Files (x86)\WinRAR\WinRAR.exe"),
        ("UnRAR", r"C:\Program Files\WinRAR\UnRAR.exe"),
        ("UnRAR", r"C:\Program Files (x86)\WinRAR\UnRAR.exe"),
    ]
    for kind, path in candidates:
        if os.path.isfile(path):
            return kind, path
    for exe_name in ("7z", "WinRAR", "UnRAR"):
        found = shutil.which(exe_name)
        if found:
            return exe_name, found
    return None


def test_archive_integrity(archive_path: Path) -> bool:
    """Проверяет целостность .zip / .7z / .rar (включая нулевые дыры в чанках Gopeed)."""
    ext = archive_path.suffix.lower()
    if ext == ".zip":
        try:
            if not zipfile.is_zipfile(archive_path):
                return False
            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if not infos:
                    return False
                with archive_path.open("rb") as raw:
                    for info in infos:
                        raw.seek(info.header_offset)
                        if raw.read(4) != b"PK\x03\x04":
                            return False
                return zf.testzip() is None
        except Exception:
            return False

    if ext == ".7z" and py7zr is not None:
        try:
            with py7zr.SevenZipFile(archive_path, mode="r") as sz:
                return bool(sz.getnames()) and bool(sz.testzip() is None)
        except Exception:
            return False

    extractor = find_external_extractor()
    if not extractor:
        return False
    kind, exe = extractor
    cmd = (
        [exe, "t", "-y", str(archive_path)]
        if kind == "7z"
        else [exe, "t", "-ibck", "-y", str(archive_path)]
    )
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return res.returncode == 0
    except Exception:
        return False


def extract_archive_safe(archive_path: Path, dest_dir: Path) -> None:
    """Безопасная распаковка .zip / .7z / .rar с фиксом CJK-кодировок, zip-slip и длинных путей."""
    ext = archive_path.suffix.lower()
    dest_resolved = dest_dir.resolve()

    if ext == ".zip" and zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                decoded = _decode_zip_filename(info)
                rel_path = _sanitize_rel_path(decoded)
                if rel_path is None:
                    continue
                target = (dest_resolved / rel_path).resolve()
                try:
                    target.relative_to(dest_resolved)
                except ValueError:
                    continue
                if info.is_dir() or decoded.endswith(("/", "\\")):
                    os.makedirs(_win_long_path(target), exist_ok=True)
                    continue
                os.makedirs(_win_long_path(target.parent), exist_ok=True)
                with zf.open(info, "r") as src_f, open(_win_long_path(target), "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f, length=65536)
        return

    if ext == ".7z" and py7zr is not None:
        with py7zr.SevenZipFile(archive_path, mode="r") as sz:
            sz.extractall(path=dest_resolved)
        return

    # Фолбэк на 7z / WinRAR CLI (без text=True, чтобы не падать на китайских именах в CP1251)
    extractor = find_external_extractor()
    if extractor:
        exe_name, exe = extractor
        cmd = (
            [exe, "x", "-y", f"-o{dest_resolved}", str(archive_path)]
            if exe_name == "7z"
            else [exe, "x", "-o+", "-ibck", str(archive_path), str(dest_resolved) + os.sep]
        )
        res = subprocess.run(cmd, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if res.returncode == 0:
            return
        raise RuntimeError(f"Extractor {exe_name} failed: {read_bytes_smart(res.stderr or res.stdout or b'')}")

    raise RuntimeError(f"Unsupported or unreadable archive: {archive_path.name}")


def install_mod_archive_safe(
    archive_path: Path,
    user_dir: Path,
    storage_dir: Path | None = None,
    known_remote_id: str = "",
) -> dict[str, str]:
    """Распаковывает и устанавливает мод Stellaris в UTF-8 с гарантированной очисткой .tmp_extract."""
    mod_dir = user_dir / "mod"
    store = storage_dir or mod_dir
    mod_dir.mkdir(parents=True, exist_ok=True)
    store.mkdir(parents=True, exist_ok=True)

    tmp_root = store / ".tmp_extract"
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="mod_", dir=str(tmp_root)))

    try:
        extract_archive_safe(archive_path, tmp_dir)
        all_mods = list(tmp_dir.rglob("*.mod"))
        descriptors = sorted([p for p in all_mods if p.name.lower() == "descriptor.mod"], key=lambda p: len(p.parts))
        outer_mods = sorted([p for p in all_mods if p.name.lower() != "descriptor.mod"], key=lambda p: len(p.parts))

        outer_mod_file = outer_mods[0] if outer_mods else None
        descriptor_file = descriptors[0] if descriptors else None
        if not outer_mod_file and not descriptor_file:
            raise ValueError(f"В архиве «{archive_path.name}» не найдены ни .mod, ни descriptor.mod.")

        content_dir = descriptor_file.parent if descriptor_file else (outer_mod_file.parent if outer_mod_file else tmp_dir)
        if descriptor_file is None and outer_mod_file is not None:
            subdirs = [p for p in content_dir.iterdir() if p.is_dir() and p.name != "__MACOSX"]
            if len(subdirs) == 1:
                content_dir = subdirs[0]

        outer_text = read_bytes_smart(outer_mod_file.read_bytes()) if outer_mod_file else ""
        desc_text = read_bytes_smart(descriptor_file.read_bytes()) if descriptor_file else ""
        base_text = outer_text if outer_text.strip() else desc_text
        fields = parse_mod_fields(desc_text)
        fields.update(parse_mod_fields(outer_text))

        macosx_dir = content_dir / "__MACOSX"
        if macosx_dir.exists():
            shutil.rmtree(macosx_dir, ignore_errors=True)
        if outer_mod_file and outer_mod_file.exists() and content_dir.resolve() == outer_mod_file.parent.resolve():
            outer_mod_file.unlink(missing_ok=True)

        dest_desc = content_dir / "descriptor.mod"
        if not dest_desc.exists():
            desc_clean = re.sub(r'(?m)^\s*(path|archive)\s*=.*\r?\n?', "", base_text)
            dest_desc.write_text(desc_clean.strip() + "\n", encoding="utf-8")

        fallback_raw = (outer_mod_file.stem if outer_mod_file else "") or archive_path.stem
        mod_name = fields.get("name") or fallback_raw
        remote_id = known_remote_id or fields.get("remote_file_id", "")
        if not remote_id:
            m_fn = re.search(r"(\d{7,12})", archive_path.name)
            if m_fn:
                remote_id = m_fn.group(1)

        slug = make_mod_slug(mod_name, fallback=fallback_raw, remote_id=remote_id)
        dest_folder = store / slug
        if dest_folder.exists():
            shutil.rmtree(dest_folder)
        try:
            os.replace(str(content_dir), str(dest_folder))
        except OSError:
            shutil.move(str(content_dir), str(dest_folder))

        try:
            rel = dest_folder.resolve().relative_to(mod_dir.resolve())
            paradox_path = "mod/" + rel.as_posix()
        except ValueError:
            paradox_path = dest_folder.resolve().as_posix()

        lines = [ln for ln in base_text.splitlines() if not re.match(r"^\s*(path|archive)\s*=", ln)]
        if not any(re.match(r"^\s*name\s*=", ln) for ln in lines):
            lines.insert(0, f'name="{mod_name}"')
        if remote_id and not any(re.match(r"^\s*remote_file_id\s*=", ln) for ln in lines):
            lines.append(f'remote_file_id="{remote_id}"')
        lines.append(f'path="{paradox_path}"')
        (mod_dir / f"{slug}.mod").write_text("\n".join(lines).strip() + "\n", encoding="utf-8")

        return {
            "id": slug,
            "remote_file_id": remote_id,
            "name": mod_name,
            "mod_file": f"mod/{slug}.mod",
            "path": paradox_path,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        try:
            if tmp_root.exists() and not any(tmp_root.iterdir()):
                tmp_root.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 3. Multi-Threaded HTTP Range Downloader (replaces Gopeed GUI completely)
# ---------------------------------------------------------------------------

class DownloadCancelledError(Exception):
    """Исключение при штатной отмене загрузки пользователем."""


@dataclass
class DownloadResult:
    file_path: Path
    size_bytes: int
    elapsed_sec: float
    connections_used: int
    sha256: str


class NonArchiveResponseError(RuntimeError):
    """Сервер вернул текст/HTML (например «Expired» или «No file») вместо архива."""


_ARCHIVE_MAGICS = (
    b"PK\x03\x04",        # ZIP
    b"PK\x05\x06",        # Empty ZIP
    b"Rar!\x1a\x07",      # RAR4 / RAR5
    b"7z\xbc\xaf\x27\x1c",  # 7-Zip
)


def _looks_like_archive_head(head: bytes, content_type: str = "") -> bool:
    if any(head.startswith(m) for m in _ARCHIVE_MAGICS):
        return True
    low_ct = (content_type or "").lower()
    if any(t in low_ct for t in ("text/html", "text/plain", "application/json", "application/xml")):
        return False
    # Если это бинарный поток достаточного размера (нечитаемый как ASCII-текст), пропускаем
    if len(head) >= 512 and any(b == 0 for b in head[:256]):
        return True
    return False


def _merge_headers_ci(base: dict[str, str], extra: dict[str, str] | None) -> dict[str, str]:
    merged = dict(base)
    if not extra:
        return merged
    low_map = {k.lower(): k for k in merged}
    for k, v in extra.items():
        if v is None or v == "":
            continue
        existing = low_map.get(k.lower())
        if existing and existing != k:
            del merged[existing]
        merged[k] = str(v)
        low_map[k.lower()] = k
    return merged


class RangeDownloader:
    """Многопоточный HTTP Range-загрузчик (до 8 потоков, БЕЗ разрушающего HEAD на dl.cgi).

    Ключевые гарантии:
    - Не шлёт HEAD на одноразовые ссылки вроде ModsBase dl.cgi (и на GET-подписанные AWS S3 URL).
    - Начинает с одного GET-запроса: если сервер редиректит на S3 (final_url) и поддерживает Range,
      оставшиеся части докачиваются параллельно уже напрямую с final_url.
    - Проверяет магические байты архива (ZIP/RAR/7z) до сохранения — если сервер отдал 7-байтное
      «Expired» / «No file» или HTML-ошибку, сразу пишет точный текст ответа в лог.
    """

    def __init__(
        self,
        logger: SMMLogger | None = None,
        max_connections: int = 8,
        min_multipart_bytes: int = 512 * 1024,
        retries: int = 3,
        timeout_sec: float = 30.0,
    ) -> None:
        self.logger = logger
        self.max_connections = max(1, min(16, int(max_connections)))
        self.min_multipart_bytes = int(min_multipart_bytes)
        self.retries = max(1, int(retries))
        self.timeout_sec = float(timeout_sec)

    def _log(self, action: str, level: str = "INFO", mod_id: str = "", **kw: Any) -> None:
        if self.logger:
            self.logger.event("downloader", action, level=level, mod_id=mod_id, **kw)

    @staticmethod
    def _filename_from_headers_or_url(url: str, content_disposition: str = "", fallback_id: str = "") -> str:
        name = ""
        if content_disposition:
            m_star = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)", content_disposition)
            if m_star:
                name = urllib.parse.unquote(m_star.group(1).strip().strip('"'))
            else:
                m_plain = re.search(r'filename\s*=\s*"?([^";]+)"?', content_disposition)
                if m_plain:
                    name = urllib.parse.unquote(m_plain.group(1).strip())
        if not name:
            parsed = urllib.parse.urlparse(url)
            name = urllib.parse.unquote(Path(parsed.path).name)
        name = _INVALID_WIN_CHARS.sub("_", name).strip(" .")
        if not name or "." not in name:
            name = f"{fallback_id or 'mod'}.zip"
        return name

    def _download_chunk(
        self,
        url: str,
        headers: dict[str, str],
        start: int,
        end: int,
        part_path: Path,
        cancel_event: threading.Event,
        on_bytes: Callable[[int], None],
    ) -> None:
        chunk_headers = dict(headers)
        chunk_headers["Range"] = f"bytes={start}-{end}"
        expected = end - start + 1

        for attempt in range(1, self.retries + 1):
            if cancel_event.is_set():
                raise DownloadCancelledError("Cancelled before chunk")
            written = 0
            try:
                if httpx is not None:
                    with httpx.Client(follow_redirects=True, timeout=self.timeout_sec, headers=chunk_headers) as client:
                        with client.stream("GET", url) as resp:
                            if resp.status_code in (429, 500, 502, 503, 504):
                                raise RuntimeError(f"Transient HTTP {resp.status_code}")
                            if resp.status_code != 206:
                                raise RuntimeError(f"Range HTTP {resp.status_code}")
                            with open(part_path, "r+b") as fh:
                                fh.seek(start)
                                for block in resp.iter_bytes(chunk_size=65536):
                                    if cancel_event.is_set():
                                        raise DownloadCancelledError("Cancelled during chunk")
                                    fh.write(block)
                                    written += len(block)
                                    on_bytes(len(block))
                else:
                    req = urllib.request.Request(url, headers=chunk_headers)
                    with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                        if getattr(resp, "status", 200) != 206:
                            raise RuntimeError(f"Range HTTP {getattr(resp, 'status', 200)}")
                        with open(part_path, "r+b") as fh:
                            fh.seek(start)
                            while True:
                                if cancel_event.is_set():
                                    raise DownloadCancelledError("Cancelled during chunk")
                                block = resp.read(65536)
                                if not block:
                                    break
                                fh.write(block)
                                written += len(block)
                                on_bytes(len(block))

                if written != expected:
                    raise RuntimeError(f"Short chunk {written}/{expected}")
                return
            except DownloadCancelledError:
                raise
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    on_bytes(-written)
                    time.sleep(0.25 * attempt)
                    continue
                raise RuntimeError(f"HTTP {e.code}") from e
            except Exception:
                on_bytes(-written)
                if attempt < self.retries and not cancel_event.is_set():
                    time.sleep(0.25 * attempt)
                    continue
                raise

    def _run_initial_get(
        self,
        url: str,
        headers: dict[str, str],
        dest_dir: Path,
        mod_id: str,
        requested_filename: str,
        cancel: threading.Event,
        on_bytes: Callable[[int, int], None],
    ) -> tuple[Path, Path, str, int, int, bool]:
        """Открывает единственный начальный GET-поток (без HEAD!).

        Возвращает: (final_path, part_path, final_url, total_size, already_written, can_multipart_rest).
        Если файл небольшой или Range не поддерживается, докачивает целиком в этом же потоке.
        """
        last_exc: Exception | None = None
        for attempt in range(1, self.retries + 1):
            if cancel.is_set():
                raise DownloadCancelledError("Cancelled")
            part_path: Path | None = None
            written = 0
            try:
                if httpx is not None:
                    with httpx.Client(follow_redirects=True, timeout=self.timeout_sec, headers=headers) as client:
                        with client.stream("GET", url) as resp:
                            if resp.status_code in (429, 500, 502, 503, 504):
                                raise RuntimeError(f"Transient HTTP {resp.status_code}")
                            if resp.status_code >= 400:
                                raise RuntimeError(f"HTTP {resp.status_code}")

                            final_url = str(resp.url)
                            total_size = int(resp.headers.get("content-length") or 0)
                            accept_ranges = "bytes" in (resp.headers.get("accept-ranges") or "").lower()
                            cd = resp.headers.get("content-disposition") or ""
                            ct = resp.headers.get("content-type") or ""

                            final_name = requested_filename or self._filename_from_headers_or_url(
                                final_url, cd, fallback_id=mod_id
                            )
                            if mod_id and mod_id not in final_name:
                                final_name = f"{mod_id}_{final_name}"
                            final_path = dest_dir / final_name
                            part_path = dest_dir / f"{final_name}.smmpart"

                            it = resp.iter_bytes(chunk_size=65536)
                            first_block = next(it, b"")
                            if not first_block:
                                raise NonArchiveResponseError("Сервер вернул пустой ответ (0 Б)")

                            if not _looks_like_archive_head(first_block, ct):
                                sample = bytearray(first_block[:512])
                                while len(sample) < 512:
                                    nxt = next(it, b"")
                                    if not nxt:
                                        break
                                    sample.extend(nxt[: 512 - len(sample)])
                                preview = read_bytes_smart(bytes(sample)).strip().replace("\r", " ").replace("\n", " ")[:180]
                                self._log(
                                    "non_archive_response",
                                    level="ERROR",
                                    mod_id=mod_id,
                                    content_type=ct,
                                    content_length=total_size,
                                    final_url=final_url[:160],
                                    body_preview=preview,
                                )
                                raise NonArchiveResponseError(
                                    f"Сервер вернул не архив ({len(sample)} Б): «{preview[:60]}»"
                                )

                            want_multipart = (
                                accept_ranges
                                and total_size >= self.min_multipart_bytes
                                and self.max_connections > 1
                                and len(first_block) < total_size
                            )

                            with open(part_path, "wb") as fh:
                                if want_multipart:
                                    fh.truncate(total_size)
                                    fh.seek(0)
                                fh.write(first_block)
                                written = len(first_block)
                                on_bytes(written, total_size)

                                if want_multipart:
                                    return final_path, part_path, final_url, total_size, written, True

                                for blk in it:
                                    if cancel.is_set():
                                        raise DownloadCancelledError("Cancelled during stream")
                                    fh.write(blk)
                                    written += len(blk)
                                    on_bytes(len(blk), total_size)

                            return final_path, part_path, final_url, total_size or written, written, False
                else:
                    req = urllib.request.Request(url, headers=headers)
                    with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                        final_url = resp.geturl()
                        total_size = int(resp.headers.get("Content-Length") or 0)
                        accept_ranges = "bytes" in (resp.headers.get("Accept-Ranges") or "").lower()
                        cd = resp.headers.get("Content-Disposition") or ""
                        ct = resp.headers.get("Content-Type") or ""

                        final_name = requested_filename or self._filename_from_headers_or_url(
                            final_url, cd, fallback_id=mod_id
                        )
                        if mod_id and mod_id not in final_name:
                            final_name = f"{mod_id}_{final_name}"
                        final_path = dest_dir / final_name
                        part_path = dest_dir / f"{final_name}.smmpart"

                        first_block = resp.read(65536)
                        if not first_block:
                            raise NonArchiveResponseError("Сервер вернул пустой ответ (0 Б)")

                        if not _looks_like_archive_head(first_block, ct):
                            sample = bytearray(first_block[:512])
                            if len(sample) < 512:
                                sample.extend(resp.read(512 - len(sample)))
                            preview = read_bytes_smart(bytes(sample)).strip().replace("\r", " ").replace("\n", " ")[:180]
                            self._log(
                                "non_archive_response",
                                level="ERROR",
                                mod_id=mod_id,
                                content_type=ct,
                                content_length=total_size,
                                final_url=final_url[:160],
                                body_preview=preview,
                            )
                            raise NonArchiveResponseError(
                                f"Сервер вернул не архив ({len(sample)} Б): «{preview[:60]}»"
                            )

                        want_multipart = (
                            accept_ranges
                            and total_size >= self.min_multipart_bytes
                            and self.max_connections > 1
                            and len(first_block) < total_size
                        )

                        with open(part_path, "wb") as fh:
                            if want_multipart:
                                fh.truncate(total_size)
                                fh.seek(0)
                            fh.write(first_block)
                            written = len(first_block)
                            on_bytes(written, total_size)

                            if want_multipart:
                                return final_path, part_path, final_url, total_size, written, True

                            while True:
                                if cancel.is_set():
                                    raise DownloadCancelledError("Cancelled during stream")
                                blk = resp.read(65536)
                                if not blk:
                                    break
                                fh.write(blk)
                                written += len(blk)
                                on_bytes(len(blk), total_size)

                        return final_path, part_path, final_url, total_size or written, written, False

            except (DownloadCancelledError, NonArchiveResponseError):
                if part_path and part_path.exists():
                    part_path.unlink(missing_ok=True)
                raise
            except urllib.error.HTTPError as e:
                if part_path and part_path.exists():
                    part_path.unlink(missing_ok=True)
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    on_bytes(-written, 0)
                    time.sleep(0.25 * attempt)
                    last_exc = e
                    continue
                raise RuntimeError(f"HTTP {e.code}") from e
            except Exception as exc:
                if part_path and part_path.exists():
                    part_path.unlink(missing_ok=True)
                last_exc = exc
                if attempt < self.retries and not cancel.is_set():
                    on_bytes(-written, 0)
                    time.sleep(0.25 * attempt)
                    continue
                raise

        raise RuntimeError(f"Download failed: {last_exc}")

    def download(
        self,
        url: str,
        dest_dir: Path,
        mod_id: str = "",
        filename: str = "",
        extra_headers: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[int, int, float], None] | None = None,
    ) -> DownloadResult:
        t0 = time.monotonic()
        dest_dir.mkdir(parents=True, exist_ok=True)
        cancel = cancel_event or threading.Event()
        headers = _merge_headers_ci(DEFAULT_HEADERS, extra_headers)

        self._log("download_start", mod_id=mod_id, url=url[:160])

        prog_lock = threading.Lock()
        downloaded = [0]
        known_total = [0]

        def on_bytes(delta: int, total_hint: int = 0) -> None:
            with prog_lock:
                if total_hint > 0:
                    known_total[0] = total_hint
                downloaded[0] = max(0, downloaded[0] + delta)
                cur = downloaded[0]
                tot = known_total[0]
            if progress_cb:
                elapsed = max(0.001, time.monotonic() - t0)
                progress_cb(cur, tot, cur / elapsed)

        part_path: Path | None = None
        used_conns = 1
        try:
            final_path, part_path, final_url, total_size, already_written, can_mp = self._run_initial_get(
                url=url,
                headers=headers,
                dest_dir=dest_dir,
                mod_id=mod_id,
                requested_filename=filename,
                cancel=cancel,
                on_bytes=on_bytes,
            )

            if can_mp and already_written < total_size:
                remaining = total_size - already_written
                used_conns = min(self.max_connections, max(2, remaining // (128 * 1024)))
                chunk_sz = remaining // used_conns
                ranges: list[tuple[int, int]] = []
                for idx in range(used_conns):
                    s = already_written + idx * chunk_sz
                    e = (total_size - 1) if idx == used_conns - 1 else (s + chunk_sz - 1)
                    ranges.append((s, e))

                # Если был редирект на S3 (другой хост), не шлём туда чужие Cookie от modsbase
                mp_headers = dict(headers)
                if urllib.parse.urlparse(final_url).netloc != urllib.parse.urlparse(url).netloc:
                    for hk in list(mp_headers.keys()):
                        if hk.lower() == "cookie":
                            del mp_headers[hk]

                with ThreadPoolExecutor(max_workers=used_conns) as pool:
                    futs = [
                        pool.submit(
                            self._download_chunk,
                            final_url,
                            mp_headers,
                            s,
                            e,
                            part_path,
                            cancel,
                            lambda d: on_bytes(d, total_size),
                        )
                        for s, e in ranges
                    ]
                    for fut in as_completed(futs):
                        fut.result()
                final_size = total_size
            else:
                final_size = already_written

            if cancel.is_set():
                raise DownloadCancelledError("Cancelled after transfer")

            h = hashlib.sha256()
            with open(part_path, "rb") as fh:
                while True:
                    blk = fh.read(131072)
                    if not blk:
                        break
                    h.update(blk)

            if final_path.exists():
                final_path.unlink()
            os.replace(str(part_path), str(final_path))
            elapsed = time.monotonic() - t0
            self._log(
                "download_done",
                mod_id=mod_id,
                file=final_path.name,
                size=final_size,
                conns=used_conns,
                sec=round(elapsed, 2),
                redirected=(final_url != url),
            )
            return DownloadResult(
                file_path=final_path,
                size_bytes=final_size,
                elapsed_sec=elapsed,
                connections_used=used_conns,
                sha256=h.hexdigest(),
            )
        except Exception as exc:
            try:
                if part_path and part_path.exists():
                    part_path.unlink()
            except OSError:
                pass
            lvl = "WARNING" if isinstance(exc, DownloadCancelledError) else "ERROR"
            self._log("download_failed", level=lvl, mod_id=mod_id, error=str(exc))
            raise

# ---------------------------------------------------------------------------
# 4. Local HTTP Bridge Server for Vivaldi Background Tabs
# ---------------------------------------------------------------------------

@dataclass
class BridgeJob:
    mod_id: str
    name: str
    start_url: str
    state: str = "queued"          # queued | resolving | captcha | downloading | installing | done | skipped | error | cancelled
    status_text: str = "В очереди"
    download_url: str = ""
    download_headers: dict[str, str] = field(default_factory=dict)
    worker_id: str = ""
    claimed_at: float = 0.0
    last_heartbeat: float = 0.0
    progress_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    error: str = ""
    reclaim_count: int = 0
    tab_retry_count: int = 0
    gopeed_retry_count: int = 0
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "mod_id": self.mod_id,
            "name": self.name,
            "start_url": self.start_url,
            "state": self.state,
            "status_text": self.status_text,
            "download_url": self.download_url,
            "progress_bytes": self.progress_bytes,
            "total_bytes": self.total_bytes,
            "speed_bps": round(self.speed_bps, 1),
            "error": self.error,
        }


class BridgeServer:
    """Локальный HTTP-мост 127.0.0.1 между Python-менеджером и расширением Vivaldi."""

    def __init__(
        self,
        downloads_dir: Path,
        logger: SMMLogger | None = None,
        downloader: RangeDownloader | None = None,
        on_archive_ready: Callable[[BridgeJob, Path], dict[str, str] | None] | None = None,
        host: str = "127.0.0.1",
        port: int = 17845,
        token: str | None = None,
        max_parallel_downloads: int = 3,
        stale_job_timeout_sec: float = 45.0,
    ) -> None:
        self.host = host
        self.downloads_dir = Path(downloads_dir)
        self.logger = logger
        self.downloader = downloader or RangeDownloader(logger=logger)
        self.on_archive_ready = on_archive_ready
        self.token = token or secrets.token_hex(16)
        self.stale_job_timeout_sec = float(stale_job_timeout_sec)

        self._lock = threading.Lock()
        self._jobs: dict[str, BridgeJob] = {}
        self._order: list[str] = []
        self._reclaimed_close_ids: set[str] = set()
        self.max_reclaims: int = 3
        self._dl_pool = ThreadPoolExecutor(max_workers=max(1, int(max_parallel_downloads)), thread_name_prefix="SMM-DL")
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._requested_port = port
        self.port: int = port

    def _log(self, action: str, level: str = "INFO", mod_id: str = "", **kw: Any) -> None:
        if self.logger:
            self.logger.event("bridge", action, level=level, mod_id=mod_id, **kw)

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass  # Тихо, пишем структурированно через SMMLogger

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-SMM-Token")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                tok = self.headers.get("X-SMM-Token", "")
                if tok != bridge.token:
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
                path = urllib.parse.urlparse(self.path).path
                if path == "/api/health":
                    self._send_json(200, {"ok": True, "version": "2.0", "jobs": len(bridge._jobs)})
                    return
                if not self._check_auth():
                    return
                if path == "/api/next_job":
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    wid = (q.get("worker") or ["ext"])[0]
                    job = bridge.claim_next_job(worker_id=wid)
                    self._send_json(200, {"ok": True, "job": job.to_public_dict() if job else None})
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
                if path == "/api/cancel":
                    ok = bridge.cancel_job(mod_id)
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

        self._httpd = ThreadingHTTPServer((self.host, self._requested_port), _Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="SMM-BridgeHTTP", daemon=True)
        self._thread.start()
        self._log("server_started", host=self.host, port=self.port)
        return self.port

    def stop(self) -> None:
        with self._lock:
            for job in self._jobs.values():
                job.cancel_event.set()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        self._dl_pool.shutdown(wait=False, cancel_futures=True)
        self._log("server_stopped")

    def enqueue(self, mod_id: str, name: str, start_url: str) -> BridgeJob:
        with self._lock:
            existing = self._jobs.get(mod_id)
            if existing and existing.state not in ("error", "cancelled", "skipped"):
                return existing
            job = BridgeJob(mod_id=mod_id, name=name, start_url=start_url)
            self._jobs[mod_id] = job
            if mod_id not in self._order:
                self._order.append(mod_id)
            self._log("job_enqueued", mod_id=mod_id, name=name)
            return job

    def reclaim_stale_jobs(self, now: float | None = None) -> int:
        t = time.monotonic() if now is None else now
        reclaimed = 0
        with self._lock:
            for job in self._jobs.values():
                if job.state in ("resolving", "captcha") and job.last_heartbeat > 0:
                    if (t - job.last_heartbeat) > self.stale_job_timeout_sec:
                        job.reclaim_count += 1
                        self._reclaimed_close_ids.add(job.mod_id)
                        job.worker_id = ""
                        job.claimed_at = 0.0
                        job.last_heartbeat = 0.0
                        if job.reclaim_count > self.max_reclaims:
                            job.state = "error"
                            job.error = "tab_timeout"
                            job.status_text = "⚠ Тайм-аут вкладки (2x клик)"
                            self._log("job_timeout_failed", level="WARNING", mod_id=job.mod_id, attempts=job.reclaim_count)
                        else:
                            job.state = "queued"
                            job.status_text = f"Перезапуск ({job.reclaim_count}/{self.max_reclaims})..."
                            self._log("job_reclaimed_stale", level="WARNING", mod_id=job.mod_id, attempt=job.reclaim_count)
                        reclaimed += 1
        return reclaimed

    def pop_reclaimed_close_ids(self) -> list[str]:
        with self._lock:
            if not self._reclaimed_close_ids:
                return []
            ids = list(self._reclaimed_close_ids)
            self._reclaimed_close_ids.clear()
            return ids

    def claim_next_job(self, worker_id: str = "ext") -> BridgeJob | None:
        self.reclaim_stale_jobs()
        now = time.monotonic()
        with self._lock:
            for mid in self._order:
                job = self._jobs[mid]
                if job.state == "queued":
                    job.state = "resolving"
                    job.status_text = "Поиск ссылки (фоновая вкладка)..."
                    job.worker_id = worker_id
                    job.claimed_at = now
                    job.last_heartbeat = now
                    self._log("job_claimed", mod_id=mid, worker=worker_id)
                    return job
        return None

    def update_status(self, mod_id: str, state: str = "", status_text: str = "") -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state in ("cancelled", "done", "skipped"):
                return False
            job.last_heartbeat = time.monotonic()
            if state in ("resolving", "captcha"):
                job.state = state
            if status_text:
                job.status_text = status_text
            self._log("job_status", mod_id=mod_id, state=job.state, text=job.status_text)
            return True

    def report_error(self, mod_id: str, error: str, not_found: bool = False) -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state in ("done", "cancelled"):
                return False
            job.error = error
            if not_found:
                job.state = "skipped"
                job.status_text = "Не найден на Skymods"
            else:
                job.state = "error"
                job.status_text = f"⚠ {error[:48]}"
            self._log("job_error", level="WARNING", mod_id=mod_id, not_found=not_found, error=error)
            return True

    def cancel_job(self, mod_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job:
                return False
            job.cancel_event.set()
            job.state = "cancelled"
            job.status_text = "✕ Отменено"
            self._log("job_cancelled", level="WARNING", mod_id=mod_id)
            return True

    def submit_download_url(
        self,
        mod_id: str,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> bool:
        if not url.startswith(("http://", "https://")):
            return False
        with self._lock:
            job = self._jobs.get(mod_id)
            if not job or job.state in ("downloading", "installing", "done", "cancelled"):
                return False
            job.download_url = url
            job.download_headers = dict(headers or {})
            job.state = "downloading"
            job.status_text = "⬇ Скачивается..."
            job.last_heartbeat = time.monotonic()
            self._log("download_url_received", mod_id=mod_id, url=url[:160])

        self._dl_pool.submit(self._run_download_job, job)
        return True

    def _run_download_job(self, job: BridgeJob) -> None:
        def on_prog(cur: int, total: int, speed: float) -> None:
            job.progress_bytes = cur
            job.total_bytes = total
            job.speed_bps = speed
            if total > 0:
                pct = min(100, int(cur * 100 / total))
                mb_s = speed / (1024 * 1024)
                job.status_text = f"⬇ {pct}% ({mb_s:.1f} MB/s)"
            else:
                mb = cur / (1024 * 1024)
                job.status_text = f"⬇ {mb:.1f} MB"

        try:
            dl_res = self.downloader.download(
                url=job.download_url,
                dest_dir=self.downloads_dir,
                mod_id=job.mod_id,
                extra_headers=job.download_headers,
                cancel_event=job.cancel_event,
                progress_cb=on_prog,
            )
            if job.cancel_event.is_set():
                return

            if self.on_archive_ready is not None:
                with self._lock:
                    job.state = "installing"
                    job.status_text = "📦 Установка..."
                self.on_archive_ready(job, dl_res.file_path)

            with self._lock:
                if not job.cancel_event.is_set():
                    job.state = "done"
                    job.status_text = "Установлен ✓"
            self._log("job_done", mod_id=job.mod_id, file=dl_res.file_path.name)
        except DownloadCancelledError:
            with self._lock:
                job.state = "cancelled"
                job.status_text = "✕ Отменено"
        except NonArchiveResponseError as exc:
            msg = str(exc)
            low = msg.lower()
            if "no file" in low or "not found" in low or "deleted" in low:
                short_st = "✕ Удалён на ModsBase"
                new_state = "skipped"
            elif "expired" in low:
                short_st = "⚠ Ссылка истекла (2x клик)"
                new_state = "error"
            else:
                short_st = f"⚠ Не архив: {msg[:30]}"
                new_state = "error"
            if self.logger:
                self.logger.event("bridge", "job_non_archive", level="WARNING", mod_id=job.mod_id, error=msg)
            with self._lock:
                if not job.cancel_event.is_set():
                    job.state = new_state
                    job.error = msg
                    job.status_text = short_st
        except Exception as exc:
            if self.logger:
                self.logger.exception("bridge", "job_download_exception", exc, mod_id=job.mod_id)
            with self._lock:
                if not job.cancel_event.is_set():
                    job.state = "error"
                    job.error = str(exc)
                    job.status_text = f"⚠ Ошибка: {str(exc)[:38]}"

    def get_job(self, mod_id: str) -> BridgeJob | None:
        with self._lock:
            return self._jobs.get(mod_id)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._jobs[mid].to_public_dict() for mid in self._order if mid in self._jobs]
