#!/usr/bin/env python3
"""Полная серия локальных автоматических тестов для Stellaris Mini Mod Manager v2.

Запуск через pytest (рекомендуется):
    pytest test_smm_suite.py -v

Запуск без pytest (на стандартном Python):
    python test_smm_suite.py
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import smm_core_v2 as core


class _MockFileServer:
    """Локальный HTTP-сервер для тестов (Range-загрузки, 503-ретраи, медленный поток, 404)."""

    def __init__(self, files: dict[str, bytes], slow_delay: float = 0.0, fail_once_keys: set[str] | None = None, disable_ranges: bool = False) -> None:
        self.files = files
        self.slow_delay = slow_delay
        self.fail_once_keys = set(fail_once_keys or ())
        self.disable_ranges = disable_ranges
        self._lock = threading.Lock()
        self.hit_counts: dict[str, int] = {}
        self._httpd: ThreadingHTTPServer | None = None
        self.base_url = ""

    def __enter__(self) -> "_MockFileServer":
        srv = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _serve(self, head_only: bool) -> None:
                key = self.path.lstrip("/")
                with srv._lock:
                    srv.hit_counts[key] = srv.hit_counts.get(key, 0) + 1
                    if key in srv.fail_once_keys:
                        srv.fail_once_keys.remove(key)
                        self.send_response(503)
                        self.end_headers()
                        return

                data = srv.files.get(key)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return

                rng = self.headers.get("Range")
                if rng and not srv.disable_ranges:
                    m = re.match(r"bytes=(\d+)-(\d*)", rng)
                    if m:
                        s = int(m.group(1))
                        e = int(m.group(2)) if m.group(2) else len(data) - 1
                        chunk = data[s : e + 1]
                        self.send_response(206)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {s}-{e}/{len(data)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.send_header("Content-Disposition", f'attachment; filename="{key}"')
                        self.end_headers()
                        if not head_only:
                            self._write_paced(chunk)
                        return

                self.send_response(200)
                if not srv.disable_ranges:
                    self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f'attachment; filename="{key}"')
                self.end_headers()
                if not head_only:
                    self._write_paced(data)

            def _write_paced(self, payload: bytes) -> None:
                if srv.slow_delay <= 0:
                    self.wfile.write(payload)
                    return
                step = 32768
                for i in range(0, len(payload), step):
                    try:
                        self.wfile.write(payload[i : i + step])
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    time.sleep(srv.slow_delay)

            def do_HEAD(self) -> None:
                self._serve(head_only=True)

            def do_GET(self) -> None:
                self._serve(head_only=False)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


def _build_gbk_chinese_mod_zip(path: Path, mod_id: str = "2068768158") -> bytes:
    gbk_folder = "少女前线群星故事集".encode("gbk").decode("cp437")
    gbk_mod = (
        'version="1.2"\n'
        'name="少女前线群星故事集【正史线：危机联合】"\n'
        'supported_version="3.14.*"\n'
        f'remote_file_id="{mod_id}"\n'
    ).encode("gbk")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        z1 = zipfile.ZipInfo(f"{gbk_folder}/descriptor.mod")
        z1.flag_bits = 0  # Старый китайский ZIP без UTF-8 флага!
        zf.writestr(z1, gbk_mod)

        z2 = zipfile.ZipInfo(f"{gbk_folder}/common/illegal:name*test?.txt")
        z2.flag_bits = 0
        zf.writestr(z2, b"stellaris_data=1\n")

        z3 = zipfile.ZipInfo("../../evil_zip_slip.txt")
        zf.writestr(z3, b"should_not_escape")
    return path.read_bytes()


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-SMM-Token"] = token
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=raw, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        finally:
            e.close()


class TestSMMCoreV2Suite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.logger = core.SMMLogger(self.root / "logs", session_id="test")

    def tearDown(self) -> None:
        self.logger.close()
        self._tmp.cleanup()

    # --- 1. Logger tests ---
    def test_01_logger_writes_text_and_valid_jsonl(self) -> None:
        self.logger.event("test", "hello", mod_id="1234567", speed=4.2)
        try:
            _ = 1 / 0
        except ZeroDivisionError as exc:
            self.logger.exception("test", "boom", exc, mod_id="1234567")

        self.assertTrue(self.logger.text_log_path.is_file())
        self.assertTrue(self.logger.jsonl_path.is_file())
        lines = self.logger.jsonl_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        rec0 = json.loads(lines[0])
        rec1 = json.loads(lines[1])
        self.assertEqual(rec0["mod_id"], "1234567")
        self.assertEqual(rec1["level"], "ERROR")
        self.assertEqual(rec1["data"]["error_type"], "ZeroDivisionError")

    # --- 2. CJK / GBK ZIP & Slug tests ---
    def test_02_chinese_gbk_zip_extraction_and_zip_slip_protection(self) -> None:
        arc = self.root / "2068768158_cn.zip"
        _build_gbk_chinese_mod_zip(arc, "2068768158")

        user_dir = self.root / "user"
        info = core.install_mod_archive_safe(arc, user_dir, known_remote_id="2068768158")
        self.assertEqual(info["id"], "mod_2068768158")
        self.assertEqual(info["name"], "少女前线群星故事集【正史线：危机联合】")
        self.assertTrue((user_dir / "mod" / "mod_2068768158.mod").is_file())
        self.assertFalse((self.root / "evil_zip_slip.txt").exists())

        mod_txt = (user_dir / "mod" / "mod_2068768158.mod").read_text(encoding="utf-8")
        self.assertIn('path="mod/mod_2068768158"', mod_txt)
        self.assertIn('remote_file_id="2068768158"', mod_txt)

    def test_03_slug_generation_edge_cases(self) -> None:
        self.assertEqual(core.make_mod_slug("【3.12】少女前线", remote_id="2068768158"), "mod_2068768158")
        self.assertEqual(core.make_mod_slug("Русский Мод v2.0!"), "Russkiy_Mod_v2.0")
        self.assertEqual(core.make_mod_slug("CON"), "mod_CON")
        self.assertTrue(core.make_mod_slug("完全中文没有ID").startswith("mod_"))
        self.assertTrue(core.make_mod_slug("完全中文").startswith("mod_"))

    def test_04_corrupted_or_non_mod_zip_cleans_tmp_extract(self) -> None:
        bad_zip = self.root / "not_a_mod.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("readme.txt", "no mod file here")
        user_dir = self.root / "user"
        with self.assertRaises(ValueError):
            core.install_mod_archive_safe(bad_zip, user_dir)
        tmp_extract = user_dir / "mod" / ".tmp_extract"
        self.assertFalse(tmp_extract.exists())

    # --- 3. Multi-threaded Range Downloader tests ---
    def test_05_multipart_range_download_exact_sha256(self) -> None:
        payload = b"PK\x03\x04" + os.urandom(1_500_000)  # 1.5 MB ZIP archive
        expected_sha = hashlib.sha256(payload).hexdigest()
        dl_dir = self.root / "dl"

        with _MockFileServer({"bigmod.zip": payload}) as srv:
            dl = core.RangeDownloader(logger=self.logger, max_connections=6)
            progress_hits = []
            res = dl.download(
                f"{srv.base_url}/bigmod.zip",
                dl_dir,
                mod_id="999000111",
                progress_cb=lambda c, t, s: progress_hits.append((c, t)),
            )
            self.assertGreaterEqual(res.connections_used, 2)
            self.assertEqual(res.size_bytes, len(payload))
            self.assertEqual(res.sha256, expected_sha)
            self.assertTrue(res.file_path.is_file())
            self.assertGreater(len(progress_hits), 0)

    def test_06_single_stream_fallback_when_no_accept_ranges(self) -> None:
        payload = b"PK\x03\x04" + (b"ABCD" * 100_000)
        expected_sha = hashlib.sha256(payload).hexdigest()
        with _MockFileServer({"noranges.zip": payload}, disable_ranges=True) as srv:
            dl = core.RangeDownloader(logger=self.logger, max_connections=8)
            res = dl.download(f"{srv.base_url}/noranges.zip", self.root / "dl", mod_id="111222333")
            self.assertEqual(res.connections_used, 1)
            self.assertEqual(res.sha256, expected_sha)

    def test_07_transient_503_auto_retry_succeeds(self) -> None:
        payload = b"PK\x03\x04" + (b"RETRY_OK" * 50_000)
        with _MockFileServer({"flaky.zip": payload}, fail_once_keys={"flaky.zip"}) as srv:
            dl = core.RangeDownloader(logger=self.logger, max_connections=4, retries=3)
            res = dl.download(f"{srv.base_url}/flaky.zip", self.root / "dl", mod_id="333444555")
            self.assertEqual(res.size_bytes, len(payload))
            self.assertGreaterEqual(srv.hit_counts["flaky.zip"], 2)

    def test_08_mid_download_cancellation_cleans_part_file(self) -> None:
        payload = b"PK\x03\x04" + (b"Z" * (600 * 1024))
        cancel = threading.Event()
        dl_dir = self.root / "dl_cancel"

        def trigger_cancel() -> None:
            time.sleep(0.12)
            cancel.set()

        with _MockFileServer({"slow.zip": payload}, slow_delay=0.06, disable_ranges=True) as srv:
            threading.Thread(target=trigger_cancel, daemon=True).start()
            dl = core.RangeDownloader(logger=self.logger, max_connections=2)
            t0 = time.monotonic()
            with self.assertRaises(core.DownloadCancelledError):
                dl.download(f"{srv.base_url}/slow.zip", dl_dir, mod_id="555666777", cancel_event=cancel)
            self.assertLess(time.monotonic() - t0, 1.5)
            # Никаких недокачанных .smmpart или битых .zip остаться не должно
            self.assertEqual(list(dl_dir.glob("*")), [])

    def test_09_http_404_fails_fast(self) -> None:
        with _MockFileServer({}) as srv:
            dl = core.RangeDownloader(logger=self.logger, retries=2)
            with self.assertRaises(RuntimeError) as ctx:
                dl.download(f"{srv.base_url}/missing.zip", self.root / "dl", mod_id="777888999")
            self.assertIn("404", str(ctx.exception))

    # --- 4. Local Bridge Server & Full E2E tests ---
    def test_10_bridge_health_and_token_auth(self) -> None:
        bridge = core.BridgeServer(self.root / "dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            code, body = _http_json(f"http://127.0.0.1:{port}/api/health")
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])

            code_no_tok, _ = _http_json(f"http://127.0.0.1:{port}/api/next_job")
            self.assertEqual(code_no_tok, 401)

            code_bad_tok, _ = _http_json(f"http://127.0.0.1:{port}/api/next_job", token="wrong")
            self.assertEqual(code_bad_tok, 401)

            code_ok, body_ok = _http_json(f"http://127.0.0.1:{port}/api/next_job", token=bridge.token)
            self.assertEqual(code_ok, 200)
            self.assertIsNone(body_ok["job"])
        finally:
            bridge.stop()

    def test_11_bridge_concurrent_claim_no_duplicates(self) -> None:
        bridge = core.BridgeServer(self.root / "dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            for i in range(5):
                bridge.enqueue(f"100000{i}", f"Mod {i}", f"https://example.test/{i}")

            def claim(worker_idx: int) -> str | None:
                c, d = _http_json(f"http://127.0.0.1:{port}/api/next_job?worker=w{worker_idx}", token=bridge.token)
                self.assertEqual(c, 200)
                return d["job"]["mod_id"] if d["job"] else None

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = [r for r in pool.map(claim, range(8)) if r is not None]

            self.assertEqual(len(results), 5)
            self.assertEqual(len(set(results)), 5)  # Ни один мод не выдан дважды!
        finally:
            bridge.stop()

    def test_12_bridge_not_found_and_error_reporting(self) -> None:
        bridge = core.BridgeServer(self.root / "dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            bridge.enqueue("2000001", "Missing Mod", "https://example.test/1")
            bridge.enqueue("2000002", "Broken Mod", "https://example.test/2")

            _http_json(f"http://127.0.0.1:{port}/api/next_job", token=bridge.token)
            _http_json(f"http://127.0.0.1:{port}/api/next_job", token=bridge.token)

            c1, _ = _http_json(
                f"http://127.0.0.1:{port}/api/error",
                method="POST",
                body={"mod_id": "2000001", "error": "Not on Skymods", "not_found": True},
                token=bridge.token,
            )
            c2, _ = _http_json(
                f"http://127.0.0.1:{port}/api/error",
                method="POST",
                body={"mod_id": "2000002", "error": "Cloudflare timeout", "not_found": False},
                token=bridge.token,
            )
            self.assertEqual(c1, 200)
            self.assertEqual(c2, 200)
            self.assertEqual(bridge.get_job("2000001").state, "skipped")
            self.assertEqual(bridge.get_job("2000002").state, "error")
        finally:
            bridge.stop()

    def test_13_bridge_cancelled_job_rejects_late_download_url(self) -> None:
        bridge = core.BridgeServer(self.root / "dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            bridge.enqueue("3000001", "Cancel Me", "https://example.test/c")
            _http_json(f"http://127.0.0.1:{port}/api/next_job", token=bridge.token)
            bridge.cancel_job("3000001")

            code, body = _http_json(
                f"http://127.0.0.1:{port}/api/download_url",
                method="POST",
                body={"mod_id": "3000001", "url": "http://127.0.0.1/file.zip"},
                token=bridge.token,
            )
            self.assertEqual(code, 409)
            self.assertFalse(body["ok"])
            self.assertEqual(bridge.get_job("3000001").state, "cancelled")
        finally:
            bridge.stop()

    def test_14_bridge_reclaims_stale_crashed_tab_job(self) -> None:
        bridge = core.BridgeServer(self.root / "dl", logger=self.logger, port=0, stale_job_timeout_sec=0.15)
        bridge.start()
        try:
            bridge.enqueue("4000001", "Stuck Tab", "https://example.test/s")
            j1 = bridge.claim_next_job("tab1")
            self.assertIsNotNone(j1)
            time.sleep(0.22)
            j2 = bridge.claim_next_job("tab2")
            self.assertIsNotNone(j2)
            self.assertEqual(j2.mod_id, "4000001")
            self.assertEqual(j2.worker_id, "tab2")
        finally:
            bridge.stop()

    def test_15_full_end_to_end_bridge_download_and_chinese_mod_install(self) -> None:
        src_zip = self.root / "src_cn.zip"
        zip_bytes = _build_gbk_chinese_mod_zip(src_zip, "2068768158")
        # Увеличим архив пустым padding-файлом внутри, чтобы сработала многопоточная Range-скачка
        with zipfile.ZipFile(src_zip, "a", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("少女前线群星故事集/music/pad.bin", b"M" * (400 * 1024))
        zip_bytes = src_zip.read_bytes()

        user_dir = self.root / "stellaris_user"
        installed_results: list[dict] = []

        def on_ready(job: core.BridgeJob, arc_path: Path) -> dict[str, str]:
            info = core.install_mod_archive_safe(arc_path, user_dir, known_remote_id=job.mod_id)
            installed_results.append(info)
            return info

        with _MockFileServer({"2068768158_cn.zip": zip_bytes}) as file_srv:
            bridge = core.BridgeServer(
                self.root / "downloads",
                logger=self.logger,
                on_archive_ready=on_ready,
                port=0,
            )
            port = bridge.start()
            try:
                bridge.enqueue("2068768158", "少女前线群星故事集", "https://stellaris.smods.ru/?s=2068768158")
                # 1. Расширение забирает задачу
                c, d = _http_json(f"http://127.0.0.1:{port}/api/next_job?worker=vivaldi", token=bridge.token)
                self.assertEqual(c, 200)
                self.assertEqual(d["job"]["mod_id"], "2068768158")
                # 2. Расширение шлёт статус капчи
                c, _ = _http_json(
                    f"http://127.0.0.1:{port}/api/status",
                    method="POST",
                    body={"mod_id": "2068768158", "state": "captcha", "status_text": "🤖 Тихий клик..."},
                    token=bridge.token,
                )
                self.assertEqual(c, 200)
                # 3. Расширение отдаёт прямую S3-ссылку (без открытия Gopeed!)
                c, _ = _http_json(
                    f"http://127.0.0.1:{port}/api/download_url",
                    method="POST",
                    body={"mod_id": "2068768158", "url": f"{file_srv.base_url}/2068768158_cn.zip"},
                    token=bridge.token,
                )
                self.assertEqual(c, 200)

                # Ждём авто-скачивания и авто-установки
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if bridge.get_job("2068768158").state in ("done", "error"):
                        break
                    time.sleep(0.05)

                job = bridge.get_job("2068768158")
                self.assertEqual(job.state, "done", f"Job failed: {job.error}")
                self.assertEqual(len(installed_results), 1)
                self.assertEqual(installed_results[0]["name"], "少女前线群星故事集【正史线：危机联合】")
                self.assertTrue((user_dir / "mod" / "mod_2068768158.mod").is_file())
            finally:
                bridge.stop()


    def test_16_single_use_dl_cgi_redirect_to_s3_never_sends_head(self) -> None:
        """Проверяет реальный сценарий ModsBase: dl.cgi одноразовый (HEAD сжигает токен -> 7 Б «Expired»),
        а редирект ведёт на S3, где работают параллельные Range GET-потоки."""
        payload = b"PK\x03\x04" + os.urandom(900_000)
        expected_sha = hashlib.sha256(payload).hexdigest()
        state = {"dl_cgi_hits": 0, "head_hits": 0, "s3_range_hits": 0}

        class _ModsbaseMock(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_HEAD(self) -> None:
                state["head_hits"] += 1
                self.send_response(200)
                self.send_header("Content-Length", "7")
                self.end_headers()

            def do_GET(self) -> None:
                if self.path.startswith("/cgi-bin/dl.cgi/"):
                    state["dl_cgi_hits"] += 1
                    if state["dl_cgi_hits"] == 1:
                        self.send_response(302)
                        self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/s3/mod.zip")
                        self.end_headers()
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain")
                        self.send_header("Content-Length", "7")
                        self.end_headers()
                        self.wfile.write(b"Expired")
                    return

                if self.path == "/s3/mod.zip":
                    rng = self.headers.get("Range")
                    if rng:
                        state["s3_range_hits"] += 1
                        m = re.match(r"bytes=(\d+)-(\d*)", rng)
                        s = int(m.group(1))
                        e = int(m.group(2)) if m.group(2) else len(payload) - 1
                        chunk = payload[s : e + 1]
                        self.send_response(206)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {s}-{e}/{len(payload)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    self.send_response(200)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    try:
                        self.wfile.write(payload)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

                self.send_response(404)
                self.end_headers()

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _ModsbaseMock)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            dl = core.RangeDownloader(logger=self.logger, max_connections=4, min_multipart_bytes=256 * 1024)
            res = dl.download(f"http://127.0.0.1:{port}/cgi-bin/dl.cgi/token123/mod.zip", self.root / "dl_s3", mod_id="2572843550")
            self.assertEqual(state["head_hits"], 0, "HEAD must NEVER be sent!")
            self.assertEqual(state["dl_cgi_hits"], 1, "dl.cgi must be hit only ONCE!")
            self.assertGreaterEqual(state["s3_range_hits"], 2, "S3 must serve parallel Range chunks!")
            self.assertEqual(res.sha256, expected_sha)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_17_non_archive_7byte_error_detected_and_logged(self) -> None:
        """Если сервер вернул 7 байт («Expired» / «No file»), загрузчик ловит это сразу с текстом ошибки."""
        with _MockFileServer({"dead.zip": b"Expired"}, disable_ranges=True) as srv:
            dl = core.RangeDownloader(logger=self.logger)
            dl_dir = self.root / "dl_err"
            with self.assertRaises(core.NonArchiveResponseError) as ctx:
                dl.download(f"{srv.base_url}/dead.zip", dl_dir, mod_id="2572843550")
            self.assertIn("Expired", str(ctx.exception))
            self.assertEqual(list(dl_dir.glob("*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
