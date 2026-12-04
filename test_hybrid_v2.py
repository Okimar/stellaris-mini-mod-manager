#!/usr/bin/env python3
"""Автоматические тесты для Hybrid Bridge v2 (smm_hybrid_v2.py) и расширения vivaldi_helper v3.0.

Запуск:
    py -3 -m pytest test_smm_suite.py test_hybrid_v2.py -v --timeout=20
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import smm_core_v2 as core
import smm_hybrid_v2 as hybrid


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None, timeout: float = 6.0) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-SMM-Token"] = token
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=raw, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        finally:
            e.close()


class _HeaderEchoFileServer:
    """Локальный сервер, проверяющий переданные Cookie/Referer и отдающий ZIP."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.last_headers: dict[str, str] = {}
        self._httpd: ThreadingHTTPServer | None = None
        self.base_url = ""

    def __enter__(self) -> "_HeaderEchoFileServer":
        srv = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_HEAD(self) -> None:
                srv.last_headers = {k.lower(): v for k, v in self.headers.items()}
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(srv.payload)))
                self.end_headers()

            def do_GET(self) -> None:
                srv.last_headers = {k.lower(): v for k, v in self.headers.items()}
                self.send_response(200)
                self.send_header("Content-Length", str(len(srv.payload)))
                self.end_headers()
                self.wfile.write(srv.payload)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


class TestHybridBridgeV2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.logger = core.SMMLogger(self.root / "logs", session_id="hybrid_test")

    def tearDown(self) -> None:
        self.logger.close()
        self._tmp.cleanup()

    def test_01_long_poll_wakes_immediately_on_enqueue(self) -> None:
        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0, max_tabs=4)
        port = bridge.start()
        try:
            self.assertFalse(bridge.is_extension_connected())
            result: dict = {}

            def _waiter() -> None:
                t0 = time.monotonic()
                code, body = _http_json(
                    f"http://127.0.0.1:{port}/api/wait_job?worker=vivaldi_v3&active_tabs=0&timeout=10",
                    token=bridge.token,
                    timeout=12.0,
                )
                result["elapsed"] = time.monotonic() - t0
                result["code"] = code
                result["body"] = body

            th = threading.Thread(target=_waiter, daemon=True)
            th.start()
            time.sleep(0.15)
            self.assertTrue(bridge.is_extension_connected())
            bridge.enqueue("9001001", "Instant Mod", "https://stellaris.smods.ru/?s=9001001")
            th.join(timeout=3.0)

            self.assertEqual(result.get("code"), 200)
            self.assertIsNotNone(result["body"]["job"])
            self.assertEqual(result["body"]["job"]["mod_id"], "9001001")
            self.assertLess(result["elapsed"], 1.5)
        finally:
            bridge.stop()

    def test_02_max_tabs_limit_respected(self) -> None:
        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0, max_tabs=2)
        port = bridge.start()
        try:
            bridge.enqueue("9002001", "Mod A", "https://example.test/a")
            code_full, body_full = _http_json(
                f"http://127.0.0.1:{port}/api/next_job?worker=vivaldi_v3&active_tabs=2",
                token=bridge.token,
            )
            self.assertEqual(code_full, 200)
            self.assertIsNone(body_full["job"])
            self.assertEqual(body_full["max_tabs"], 2)

            code_ok, body_ok = _http_json(
                f"http://127.0.0.1:{port}/api/next_job?worker=vivaldi_v3&active_tabs=1",
                token=bridge.token,
            )
            self.assertEqual(code_ok, 200)
            self.assertEqual(body_ok["job"]["mod_id"], "9002001")
        finally:
            bridge.stop()

    def test_03_unified_debug_log_and_tab_closed_endpoints(self) -> None:
        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            bridge.enqueue("9003001", "Close Tab Mod", "https://example.test/c")
            bridge.claim_next_job("vivaldi_v3")

            c_log, _ = _http_json(
                f"http://127.0.0.1:{port}/api/debug_log",
                method="POST",
                body={"action": "cdp_click_result", "mod_id": "9003001", "extra": {"ok": True, "x": 120, "y": 80}},
                token=bridge.token,
            )
            self.assertEqual(c_log, 200)

            c_cls, _ = _http_json(
                f"http://127.0.0.1:{port}/api/tab_closed",
                method="POST",
                body={"mod_id": "9003001"},
                token=bridge.token,
            )
            self.assertEqual(c_cls, 200)
            self.assertEqual(bridge.get_job("9003001").state, "skipped")

            events = [json.loads(ln) for ln in self.logger.jsonl_path.read_text(encoding="utf-8").splitlines()]
            vivaldi_ev = [e for e in events if e.get("component") == "vivaldi" and e.get("action") == "cdp_click_result"]
            self.assertEqual(len(vivaldi_ev), 1)
            self.assertTrue(vivaldi_ev[0]["data"]["ok"])
        finally:
            bridge.stop()

    def test_04_cancelled_ids_synced_to_extension(self) -> None:
        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            bridge.enqueue("9004001", "Cancel Sync Mod", "https://example.test/x")
            bridge.claim_next_job("vivaldi_v3")
            bridge.cancel_job("9004001")

            code, body = _http_json(
                f"http://127.0.0.1:{port}/api/next_job?worker=vivaldi_v3&active_tabs=1",
                token=bridge.token,
            )
            self.assertEqual(code, 200)
            self.assertIn("9004001", body["cancelled_ids"])
        finally:
            bridge.stop()

    def test_05_vivaldi_extension_installer_creates_valid_v3_files_and_persists_token(self) -> None:
        cfg1 = hybrid.install_vivaldi_extension_v3(self.root, port=17845)
        cfg2 = hybrid.install_vivaldi_extension_v3(self.root, port=17845)
        self.assertEqual(cfg1["token"], cfg2["token"])
        self.assertEqual(cfg1["port"], 17845)

        hdir = self.root / "vivaldi_helper"
        manifest = json.loads((hdir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(manifest["version"], "3.1")
        for perm in ("tabs", "alarms", "downloads", "cookies"):
            self.assertIn(perm, manifest["permissions"])
        self.assertNotIn("debugger", manifest["permissions"])
        self.assertIn("http://127.0.0.1:17845/*", manifest["host_permissions"])

        bg = (hdir / "background.js").read_text(encoding="utf-8")
        ct = (hdir / "content.js").read_text(encoding="utf-8")
        self.assertNotIn("performCdpClick", bg)
        self.assertIn("/api/heartbeat", bg)
        self.assertIn("active: false", bg)
        self.assertIn("/api/wait_job", bg)
        self.assertIn("smm_heartbeat", ct)
        self.assertIn("smm_who_am_i", ct)
        self.assertIn("smm_found_download_url", ct)

    def test_06_hook_replaces_old_theme_hook_and_unhooks_cleanly(self) -> None:
        mgr_sample = (
            "class App:\n"
            "    def __init__(self):\n"
            "        self._build_ui()\n"
            "        # [SMM-THEME-HOOK]\n"
            "        try:\n"
            "            import smm_theme_v7 as _smm_ui\n"
            "            _smm_ui.apply_theme(self)\n"
            "        except Exception:\n"
            "            pass\n"
            "        self.after_init()\n"
        )
        mgr_path = self.root / "stellaris_mod_manager.py"
        mgr_path.write_text(mgr_sample, encoding="utf-8")

        self.assertEqual(hybrid.install_hook(self.root), 0)
        hooked = mgr_path.read_text(encoding="utf-8")
        self.assertEqual(hooked.count("# [SMM-THEME-HOOK]"), 1)
        self.assertIn("import smm_hybrid_v2 as _smm_ui", hooked)
        self.assertNotIn("smm_theme_v7", hooked)
        compile(hooked, str(mgr_path), "exec")

        # Идемпотентность
        self.assertEqual(hybrid.install_hook(self.root), 0)
        # Откат
        self.assertEqual(hybrid.remove_hook(self.root), 0)
        unhooked = mgr_path.read_text(encoding="utf-8")
        self.assertNotIn("# [SMM-THEME-HOOK]", unhooked)
        compile(unhooked, str(mgr_path), "exec")

    def test_07_e2e_handoff_with_cookies_and_referer_headers(self) -> None:
        arc_src = self.root / "sample.zip"
        with zipfile.ZipFile(arc_src, "w") as zf:
            zf.writestr("descriptor.mod", 'name="Hybrid Test Mod"\nremote_file_id="9007777"\n')
        payload = arc_src.read_bytes()

        user_dir = self.root / "stellaris_user"
        done_list: list[dict] = []

        def on_ready(job: core.BridgeJob, p: Path) -> dict[str, str]:
            info = core.install_mod_archive_safe(p, user_dir, known_remote_id=job.mod_id)
            done_list.append(info)
            return info

        with _HeaderEchoFileServer(payload) as srv:
            bridge = hybrid.HybridBridgeServer(
                self.root / "cache_dl",
                logger=self.logger,
                on_archive_ready=on_ready,
                port=0,
            )
            port = bridge.start()
            try:
                bridge.enqueue("9007777", "Hybrid Test Mod", "https://stellaris.smods.ru/?s=9007777")
                c1, d1 = _http_json(f"http://127.0.0.1:{port}/api/next_job?worker=vivaldi_v3", token=bridge.token)
                self.assertEqual(c1, 200)
                self.assertEqual(d1["job"]["mod_id"], "9007777")

                c2, _ = _http_json(
                    f"http://127.0.0.1:{port}/api/download_url",
                    method="POST",
                    body={
                        "mod_id": "9007777",
                        "url": f"{srv.base_url}/9007777.zip",
                        "headers": {
                            "Referer": "https://modsbase.com/test/",
                            "Cookie": "cf_clearance=test_cookie_123",
                        },
                    },
                    token=bridge.token,
                )
                self.assertEqual(c2, 200)

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if bridge.get_job("9007777").state in ("done", "error"):
                        break
                    time.sleep(0.05)

                self.assertEqual(bridge.get_job("9007777").state, "done")
                self.assertEqual(srv.last_headers.get("referer"), "https://modsbase.com/test/")
                self.assertEqual(srv.last_headers.get("cookie"), "cf_clearance=test_cookie_123")
                self.assertEqual(len(done_list), 1)
                self.assertTrue((user_dir / "mod" / "Hybrid_Test_Mod.mod").is_file())
            finally:
                bridge.stop()

    def test_08_gopeed_event_does_not_revert_skipped_or_progress(self) -> None:
        bridge = hybrid.HybridBridgeServer(self.root / "cache_dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            bridge.enqueue("2838756648", "FGO", "https://stellaris.smods.ru/?s=2838756648")
            bridge.claim_next_job("w")
            bridge.mark_gopeed_started("2838756648", "https://mbuz.modsbase.com/cgi-bin/dl.cgi/x/2838756648.zip")
            bridge.update_external_download_progress("2838756648", "✕ Удалён на ModsBase", state="skipped")

            # Запоздалый gopeed_intercepted НЕ должен возвращать skipped в downloading
            self.assertFalse(bridge.handle_gopeed_event("2838756648", "gopeed_intercepted", "USER_CANCELED"))
            self.assertEqual(bridge.get_job("2838756648").state, "skipped")
            self.assertEqual(bridge.get_job("2838756648").status_text, "✕ Удалён на ModsBase")

            # И у активной закачки с реальным прогрессом (МБ) НЕ должен откатывать текст назад
            bridge.enqueue("1747099270", "WGR", "https://stellaris.smods.ru/?s=1747099270")
            bridge.claim_next_job("w")
            bridge.mark_gopeed_started("1747099270", "https://mbuploads3.s3/1747099270.zip")
            bridge.update_external_download_progress("1747099270", "⬇ Качает Gopeed (1105.1 МБ)...")
            self.assertTrue(bridge.handle_gopeed_event("1747099270", "gopeed_intercepted", "USER_CANCELED"))
            self.assertEqual(bridge.get_job("1747099270").status_text, "⬇ Качает Gopeed (1105.1 МБ)...")
        finally:
            bridge.stop()

    def test_09_reclaim_stale_even_when_tabs_full_and_max_reclaims(self) -> None:
        bridge = hybrid.HybridBridgeServer(
            self.root / "cache_dl",
            logger=self.logger,
            port=0,
            max_tabs=1,
            stale_job_timeout_sec=0.12,
        )
        bridge.max_reclaims = 2
        port = bridge.start()
        try:
            bridge.enqueue("2572843550", "Hung Tab", "https://stellaris.smods.ru/?s=2572843550")
            c1, d1 = _http_json(f"http://127.0.0.1:{port}/api/wait_job?worker=w&active_tabs=0&timeout=0.5", token=bridge.token)
            self.assertEqual(c1, 200)
            self.assertEqual(d1["job"]["mod_id"], "2572843550")

            # Даже при active_tabs == max_tabs (1 == 1) stale-проверка должна сработать и вернуть reclaimed_ids
            time.sleep(0.18)
            c2, d2 = _http_json(f"http://127.0.0.1:{port}/api/wait_job?worker=w&active_tabs=1&timeout=0.3", token=bridge.token)
            self.assertEqual(c2, 200)
            self.assertIsNone(d2["job"])
            self.assertEqual(d2["reclaimed_ids"], ["2572843550"])
            self.assertEqual(bridge.get_job("2572843550").state, "queued")

            # После превышения max_reclaims задача уходит в error вместо вечного цикла
            j = bridge.get_job("2572843550")
            j.state = "resolving"
            j.last_heartbeat = time.monotonic() - 1.0
            bridge.reclaim_stale_jobs()
            j.state = "resolving"
            j.last_heartbeat = time.monotonic() - 1.0
            bridge.reclaim_stale_jobs()
            self.assertEqual(j.state, "error")
            self.assertIn("Тайм-аут", j.status_text)
        finally:
            bridge.stop()

    def test_10_worker_ready_gate_blocks_jobs_until_desktop_verified(self) -> None:
        bridge = hybrid.HybridBridgeServer(self.root / "cache_dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            bridge.set_worker_ready(False)
            bridge.enqueue("1199002146", "Test Gate", "https://stellaris.smods.ru/?s=1199002146")

            # Пока рабочий стол #2 не подтверждён, задачи НЕ выдаются воркеру
            c1, d1 = _http_json(
                f"http://127.0.0.1:{port}/api/wait_job?worker=desktop2_v38&active_tabs=0&timeout=0.25",
                token=bridge.token,
            )
            self.assertEqual(c1, 200)
            self.assertIsNone(d1["job"])
            self.assertEqual(bridge.get_job("1199002146").state, "queued")

            # После подтверждения рабочего стола #2 задача выдаётся мгновенно
            bridge.set_worker_ready(True)
            c2, d2 = _http_json(
                f"http://127.0.0.1:{port}/api/wait_job?worker=desktop2_v38&active_tabs=0&timeout=0.5",
                token=bridge.token,
            )
            self.assertEqual(c2, 200)
            self.assertIsNotNone(d2["job"])
            self.assertEqual(d2["job"]["mod_id"], "1199002146")
        finally:
            bridge.stop()

    def test_11_zip_with_zero_holes_fails_integrity_check(self) -> None:
        import zipfile
        zp = self.root / "partial_gopeed.zip"
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("descriptor.mod", 'name="ZeroHole"\n')
            zf.writestr("common/test.txt", "abc" * 2000)

        self.assertTrue(core.test_archive_integrity(zp))

        # Зануляем локальный заголовок первой записи (имитация многопоточной недокачки Gopeed при целом EOCD в хвосте)
        raw = bytearray(zp.read_bytes())
        raw[0:4] = b"\x00\x00\x00\x00"
        zp.write_bytes(bytes(raw))
        self.assertTrue(zipfile.is_zipfile(zp))
        self.assertFalse(core.test_archive_integrity(zp))

    def test_12_chinese_mod_install_does_not_mark_english_queue_done(self) -> None:
        import stellaris_mod_manager as smm
        dummy = type("DummyApp", (), {})()
        dummy.dl_queue = [
            {"id": "2068768158", "name": "少女前线群星故事集", "state": "downloading", "status": "...", "hwnd": None},
            {"id": "1199002146", "name": "! Reworked Advanced Ascension", "state": "queued", "status": "В очереди", "hwnd": None},
            {"id": "1623423360", "name": "UI Overhaul Dynamic", "state": "downloading", "status": "...", "hwnd": None},
            {"id": "3002188516", "name": "UI Overhaul Dynamic + Gigastructural Engineering", "state": "queued", "status": "В очереди", "hwnd": None},
        ]
        dummy.var_auto_close_popup = type("V", (), {"get": lambda self: False})()
        dummy.var_auto_next_popup = type("V", (), {"get": lambda self: False})()
        dummy._active_dl_run = False
        dummy._undock_captcha_card = lambda _id: None
        dummy._redraw_dl_tree = lambda: None
        dummy._fill_captcha_slots = lambda: None

        smm.StellarisModManagerApp._mark_queue_installed(
            dummy,
            [
                {"remote_file_id": "2068768158", "archive_name": "2068768158.zip", "name": "少女前线群星故事集【正史线：危机联合】"},
                {"remote_file_id": "1623423360", "archive_name": "1623423360_UI_Overhaul_Dynamic.zip", "name": "UI Overhaul Dynamic"},
            ],
        )
        self.assertEqual(dummy.dl_queue[0]["state"], "done")
        self.assertEqual(dummy.dl_queue[1]["state"], "queued")
        self.assertEqual(dummy.dl_queue[2]["state"], "done")
        self.assertEqual(dummy.dl_queue[3]["state"], "queued")

    def test_13_skymods_service_ping_and_beta_fallback(self) -> None:
        from unittest import mock
        import stellaris_mod_manager as smm
        import smm_worker_desktop as wd

        self.assertIn("/stellaris?q=", wd.WORKER_CONTENT_JS)
        self.assertIn(r"\/stellaris\/", wd.WORKER_CONTENT_JS)
        self.assertIn("/stellaris?q=", hybrid.CONTENT_JS_V33)

        probe_only_beta = {
            "smods": {"key": "smods", "label": "stellaris.smods.ru", "reachable": False, "direct_ok": False, "status": 0, "latency_ms": 4000},
            "beta": {"key": "beta", "label": "beta.skymods.io", "reachable": True, "direct_ok": True, "status": 200, "latency_ms": 420},
        }
        self.assertEqual(smm.choose_skymods_source(probe_only_beta, "auto"), "beta")
        self.assertEqual(smm.choose_skymods_source(probe_only_beta, "smods"), "beta")
        self.assertEqual(smm.choose_skymods_source(probe_only_beta, "beta"), "beta")

        probe_all_down = {
            "smods": {"key": "smods", "label": "stellaris.smods.ru", "reachable": False, "direct_ok": False, "status": 0, "latency_ms": 4000},
            "beta": {"key": "beta", "label": "beta.skymods.io", "reachable": False, "direct_ok": False, "status": 0, "latency_ms": 4000},
        }
        self.assertIsNone(smm.choose_skymods_source(probe_all_down, "auto"))

        # Проверка реального HTTP-пинга на локальном сервере (без зависимости от внешнего интернета)
        class _ProbeHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass
            def do_HEAD(self):
                self.send_response(200)
                self.end_headers()
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
        srv_t = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_t.start()
        try:
            url_ok = f"http://127.0.0.1:{srv.server_port}/"
            with mock.patch.object(smm, "_SKYMODS_ENDPOINTS", {
                "smods": ("stellaris.smods.ru", "http://127.0.0.1:1/"),
                "beta": ("beta.skymods.io", url_ok),
            }):
                probe_live = smm.probe_skymods_services(timeout=2.0, use_cache=False)
                self.assertIn("smods", probe_live)
                self.assertIn("beta", probe_live)
                self.assertTrue(probe_live["beta"]["reachable"])
                self.assertFalse(probe_live["smods"]["reachable"])
                self.assertEqual(smm.choose_skymods_source(probe_live, "auto"), "beta")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_14_sequential_downloads_block_new_tabs_until_finished(self) -> None:
        bridge = hybrid.HybridBridgeServer(
            self.root / "dl",
            logger=self.logger,
            port=0,
            max_tabs=3,
            sequential_downloads=True,
        )
        port = bridge.start()
        try:
            bridge.enqueue("7001", "First Big Mod", "https://example.test/1")
            bridge.enqueue("7002", "Second Mod", "https://example.test/2")

            j1 = bridge.claim_next_job("w")
            self.assertIsNotNone(j1)
            self.assertEqual(j1.mod_id, "7001")
            bridge.mark_gopeed_started("7001", "https://example.test/1.zip")

            # Пока 7001 качается, 7002 НЕ должен стартовать ни через claim, ни через wait_job
            self.assertIsNone(bridge.claim_next_job("w"))
            c_blk, d_blk = _http_json(
                f"http://127.0.0.1:{port}/api/wait_job?worker=w&active_tabs=0&timeout=0.2",
                token=bridge.token,
            )
            self.assertEqual(c_blk, 200)
            self.assertIsNone(d_blk["job"])

            # Переводим в installing — тоже ждём окончания установки
            bridge.update_external_download_progress("7001", "⚙ Устанавливаю...", state="installing")
            self.assertIsNone(bridge.claim_next_job("w"))

            # После mark_done следующий мод 7002 мгновенно разблокируется
            bridge.mark_done("7001")
            c_ok, d_ok = _http_json(
                f"http://127.0.0.1:{port}/api/wait_job?worker=w&active_tabs=0&timeout=0.5",
                token=bridge.token,
            )
            self.assertEqual(c_ok, 200)
            self.assertIsNotNone(d_ok["job"])
            self.assertEqual(d_ok["job"]["mod_id"], "7002")
        finally:
            bridge.stop()

    def test_15_gopeed_stall_auto_retries_and_resumed_download_revives(self) -> None:
        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0)
        try:
            bridge.enqueue("7003", "Gopeed Retry Mod", "https://example.test/3")
            for expected_attempt in (1, 2):
                j = bridge.claim_next_job("w")
                self.assertIsNotNone(j)
                bridge.mark_gopeed_started("7003", "https://example.test/3.zip")
                self.assertTrue(bridge.retry_stalled_gopeed("7003", max_retries=2))
                self.assertEqual(bridge.get_job("7003").state, "queued")
                self.assertIn(f"({expected_attempt}/2)", bridge.get_job("7003").status_text)

            # На 3-ю неудачу уходит в error, но при возобновлении в Gopeed оживает в downloading -> done
            j3 = bridge.claim_next_job("w")
            self.assertIsNotNone(j3)
            bridge.mark_gopeed_started("7003", "https://example.test/3.zip")
            self.assertFalse(bridge.retry_stalled_gopeed("7003", max_retries=2))
            self.assertEqual(bridge.get_job("7003").state, "error")

            self.assertTrue(
                bridge.update_external_download_progress("7003", "⬇ Качает Gopeed (50.0 МБ)...", state="downloading")
            )
            self.assertEqual(bridge.get_job("7003").state, "downloading")
            bridge.mark_done("7003")
            self.assertEqual(bridge.get_job("7003").state, "done")
        finally:
            bridge.stop()

    def test_16_tab_closed_auto_retries_when_enabled(self) -> None:
        bridge = hybrid.HybridBridgeServer(
            self.root / "dl",
            logger=self.logger,
            port=0,
            auto_retry_closed_tabs=True,
        )
        try:
            bridge.enqueue("7004", "Auto Retry Tab", "https://example.test/4")
            for attempt in (1, 2):
                j = bridge.claim_next_job("w")
                self.assertIsNotNone(j)
                self.assertTrue(bridge.mark_tab_closed("7004"))
                self.assertEqual(bridge.get_job("7004").state, "queued")
                self.assertIn(f"({attempt}/2)", bridge.get_job("7004").status_text)

            bridge.claim_next_job("w")
            self.assertTrue(bridge.mark_tab_closed("7004"))
            self.assertEqual(bridge.get_job("7004").state, "skipped")
        finally:
            bridge.stop()

    def test_17_requeue_stranded_jobs_recovers_orphaned_worker_tabs(self) -> None:
        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0)
        try:
            bridge.enqueue("7005", "Orphan Resolving", "https://example.test/5")
            bridge.enqueue("7006", "Orphan Captcha", "https://example.test/6")
            bridge.claim_next_job("w")
            bridge.claim_next_job("w")
            bridge.update_status("7006", state="captcha", status_text="⏳ Cloudflare")

            recovered = bridge.requeue_stranded_jobs()
            self.assertEqual(recovered, 2)
            self.assertEqual(bridge.get_job("7005").state, "queued")
            self.assertEqual(bridge.get_job("7006").state, "queued")
        finally:
            bridge.stop()

    def test_18_all_ui_buttons_and_switches_have_tooltips_and_work(self) -> None:
        import tkinter as tk
        from unittest import mock
        import stellaris_mod_manager as smm

        temp_dir = Path(tempfile.mkdtemp(prefix="smm_ui_audit_"))
        user_dir = temp_dir / "Documents_Stellaris"
        mod_dir = user_dir / "mod"
        mod_dir.mkdir(parents=True, exist_ok=True)
        archives_dir = temp_dir / "archives"
        archives_dir.mkdir(parents=True, exist_ok=True)
        downloads_dir = temp_dir / "downloads"
        downloads_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = temp_dir / "smm_config.json"

        # Два тестовых .mod файла для проверки Вкл/Выкл/Вверх/Вниз/Обновить на вкладке 1
        for key, title in (("alpha_mod", "Alpha Test Mod"), ("beta_mod", "Beta Test Mod")):
            (mod_dir / key).mkdir(exist_ok=True)
            (mod_dir / f"{key}.mod").write_text(
                f'name="{title}"\nversion="1.0"\nsupported_version="4.*"\npath="mod/{key}"\n',
                encoding="utf-8",
            )
        cfg_file.write_text(
            json.dumps({
                "user_dir": str(user_dir),
                "storage_dir": str(mod_dir),
                "archives_dir": str(archives_dir),
                "downloads_dir": str(downloads_dir),
                "auto_watch": False,
                "watch_downloads": False,
                "auto_next_popup": True,
                "stealth_mode": True,
                "max_popups": 3,
                "skymods_source": "auto",
            }),
            encoding="utf-8",
        )

        opened_paths: list[str] = []
        root = None
        app = None
        try:
            with (
                mock.patch.object(smm, "CONFIG_PATH", cfg_file),
                mock.patch.object(hybrid, "_THIS_DIR", temp_dir),
                mock.patch.object(hybrid, "_open_path_os", side_effect=lambda p: opened_paths.append(str(p))),
                mock.patch.object(smm.messagebox, "showinfo"),
                mock.patch.object(smm.messagebox, "showwarning"),
            ):
                root = tk.Tk()
                root.withdraw()
                app = smm.StellarisModManagerApp(root)
                app.var_user_dir.set(str(user_dir))
                app.var_storage_dir.set(str(mod_dir))
                app.var_archives_dir.set(str(archives_dir))
                app.var_downloads_dir.set(str(downloads_dir))
                app.refresh_mods(sync_files=False)
                root.update_idletasks()

                bridge = getattr(app, "_smm_hybrid_bridge", None)
                logger_v2 = getattr(app, "_smm_hybrid_logger", None)
                wd = getattr(app, "_smm_worker_desktop", None)
                hdr_refs = getattr(app, "_smm_hdr_refs", {})
                self.assertIsNotNone(bridge)
                self.assertIsNotNone(logger_v2)
                wd_patch = mock.patch.object(wd, "ensure_started", return_value=True) if wd is not None else mock.MagicMock()
                wd_patch.__enter__()
                try:
                    # 1. Все кнопки и переключатели имеют осмысленные русские hover-подсказки
                    self.assertGreaterEqual(len(app._smm_tooltips), 28)
                    for name, w in app._ui_widgets.items():
                        if w in app._smm_v1_only_widgets:
                            continue
                        self.assertIn(w, app._smm_tooltips, f"Нет подсказки для виджета {name}")
                        self.assertGreater(len(app._smm_tooltips[w].text.strip()), 12, f"Пустая подсказка у {name}")
                    for hname in ("btn_theme", "btn_log_v2", "btn_dl_mode", "ext_lbl", "pill"):
                        hw = hdr_refs.get(hname)
                        self.assertIsNotNone(hw, f"Нет виджета шапки {hname}")
                        self.assertIn(hw, app._smm_tooltips, f"Нет подсказки у шапки {hname}")

                    # 2. Мёртвые v1-переключатели скрыты в Hybrid v2 (не вводят пользователя в заблуждение)
                    for dead_w in app._smm_v1_only_widgets:
                        self.assertEqual(dead_w.winfo_manager(), "")

                    # 3. Шапка: Тема, Лог v2, Режим скачивания (Gopeed <-> Python), Авто-клик Gopeed
                    old_theme = app._smm_theme_name
                    hdr_refs["btn_theme"].invoke()
                    self.assertNotEqual(app._smm_theme_name, old_theme)

                    old_mode = bridge.download_mode
                    hdr_refs["btn_dl_mode"].invoke()
                    self.assertNotEqual(bridge.download_mode, old_mode)
                    hdr_refs["btn_dl_mode"].invoke()
                    self.assertEqual(bridge.download_mode, old_mode)

                    hdr_refs["btn_log_v2"].invoke()
                    self.assertIn(str(logger_v2.log_dir), opened_paths)

                    if hdr_refs.get("chk_dm") is not None and getattr(app, "_smm_dm_clicker", None) is not None:
                        dm_c = app._smm_dm_clicker
                        before_dm = bool(dm_c.enabled)
                        hdr_refs["chk_dm"].invoke()
                        self.assertEqual(bool(dm_c.enabled), not before_dm)
                        hdr_refs["chk_dm"].invoke()

                    # 4. Вкладка 1 («Моды и запуск»): Вкл все / Выкл все / Вверх / Вниз / Обновить / Авто-импорт / Downloads
                    app._ui_widgets["btn_all_on"].invoke()
                    self.assertTrue(all(m["enabled"] for m in app.mods))
                    app._ui_widgets["btn_all_off"].invoke()
                    self.assertTrue(all(not m["enabled"] for m in app.mods))
                    first_key = app.mods[0]["mod_key"]
                    app.tree.selection_set("0")
                    app._ui_widgets["btn_down"].invoke()
                    self.assertEqual(app.mods[1]["mod_key"], first_key)
                    app._ui_widgets["btn_up"].invoke()
                    self.assertEqual(app.mods[0]["mod_key"], first_key)

                    with mock.patch.object(app, "scan_archives_dir") as m_scan_arc:
                        app._ui_widgets["chk_auto_watch"].invoke()
                        self.assertTrue(app.var_auto_watch.get())
                        m_scan_arc.assert_called_once_with(force_notify=False)

                    app._ui_widgets["chk_move_processed"].invoke()
                    saved_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                    self.assertEqual(bool(saved_cfg.get("move_processed")), bool(app.var_move_processed.get()))

                    with mock.patch.object(app, "scan_downloads_dir") as m_scan_dl:
                        app._ui_widgets["chk_watch_downloads_1"].invoke()
                        self.assertTrue(app.var_watch_downloads.get())
                        m_scan_dl.assert_called_once_with(force_notify=False)
                        self.assertIn("Downloads-монитор: ВКЛ", app.var_status.get())

                    # 5. Вкладка 2 и 3: Источник, Окошек сразу, Авто-открытие, След. пачка, Пропустить, Очистить, Лог, Второй рабочий стол
                    app.dl_queue = [{
                        "id": "999001",
                        "name": "UI Switch Test Mod",
                        "state": "queued",
                        "status": "В очереди",
                        "url": "https://stellaris.smods.ru/?s=999001&app=281990",
                        "source": "stellaris.smods.ru",
                        "hwnd": None,
                        "slot": None,
                    }]
                    bridge.enqueue("999001", "UI Switch Test Mod", app.dl_queue[0]["url"])
                    app._redraw_dl_tree()

                    app.var_skymods_source.set("beta")
                    app._ui_widgets["src_combo"].event_generate("<<ComboboxSelected>>")
                    root.update()
                    self.assertEqual(app.dl_queue[0]["source"], "beta.skymods.io")
                    self.assertEqual(bridge.get_job("999001").smods_url, "https://beta.skymods.io/stellaris?q=999001")

                    app.var_max_popups.set(7)
                    app._on_max_popups_changed()
                    self.assertEqual(bridge.max_tabs, 7)

                    # Отключаем «Авто-открывать следующие окошки» -> забрать задачу без «След. пачка» нельзя
                    self.assertTrue(bridge.auto_next_enabled)
                    app._ui_widgets["chk_auto_next_popup"].invoke()
                    self.assertFalse(app.var_auto_next_popup.get())
                    self.assertFalse(bridge.auto_next_enabled)
                    self.assertIsNone(bridge.claim_next_job("ext"))

                    # Нажимаем «След. пачка» -> разрешение открывается и задача забирается
                    app._ui_widgets["btn_next_tab3"].invoke()
                    claimed = bridge.claim_next_job("ext")
                    self.assertIsNotNone(claimed)
                    self.assertEqual(claimed.mod_id, "999001")

                    # Переключатель «Второй рабочий стол» меняет allow_isolation на лету
                    if wd is not None:
                        before_iso = bool(wd.allow_isolation)
                        app._ui_widgets["chk_stealth_mode"].invoke()
                        self.assertEqual(bool(wd.allow_isolation), not before_iso)

                    # Кнопка «📄 Лог» на вкладке «Мост» реально открывает Hybrid v2 log (не старый smm_debug.log)
                    opened_paths.clear()
                    app._ui_widgets["btn_open_log"].invoke()
                    self.assertEqual(opened_paths, [str(logger_v2.text_log_path)])

                    # Кнопка «Пропустить выбранный» реально отменяет задачу в HybridBridgeServer
                    app.dl_tree.selection_set("0")
                    app._ui_widgets["btn_skip_q"].invoke()
                    self.assertEqual(bridge.get_job("999001").state, "cancelled")
                    self.assertEqual(app.dl_queue[0]["state"], "skipped")

                    # Кнопка «✕ Закрыть все» на вкладке Мост и «Очистить очередь» реально чистят мост
                    bridge.enqueue("999002", "Another Mod", "https://example.test/2")
                    app.dl_queue.append({
                        "id": "999002",
                        "name": "Another Mod",
                        "state": "resolving",
                        "status": "Поиск",
                        "url": "https://example.test/2",
                        "source": "example",
                        "hwnd": None,
                        "slot": None,
                    })
                    bridge.claim_next_job("ext")
                    app._ui_widgets["btn_close_all"].invoke()
                    self.assertEqual(bridge.get_job("999002").state, "cancelled")

                    app._ui_widgets["btn_clear_q"].invoke()
                    self.assertEqual(bridge.snapshot(), [])
                    self.assertEqual(app.dl_queue, [])
                finally:
                    wd_patch.__exit__(None, None, None)
                    if app is not None and hasattr(app, "_on_app_close"):
                        try:
                            app._on_app_close()
                        except Exception:
                            pass
                    elif root is not None:
                        try:
                            root.destroy()
                        except Exception:
                            pass
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
