#!/usr/bin/env python3
"""Автотесты изолированного 2-го рабочего стола (smm_worker_desktop.py) и статуса «No file».

Запуск всех тестов сразу:
    py -3 -m pytest test_smm_suite.py test_hybrid_v2.py test_worker_desktop.py -v --timeout=25
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import smm_core_v2 as core
import smm_hybrid_v2 as hybrid
import smm_worker_desktop as wd


class TestWorkerDesktopIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.logger = core.SMMLogger(self.root / "logs", session_id="wd_test")

    def tearDown(self) -> None:
        self.logger.close()
        self._tmp.cleanup()

    def test_01_worker_ext_uses_isolated_port_and_token_from_main_vivaldi(self) -> None:
        main_cfg = hybrid.install_vivaldi_extension_v3(self.root, port=17845)
        work_cfg = wd.ensure_worker_extension(self.root, port=wd.WORKER_BRIDGE_PORT)

        self.assertEqual(work_cfg["port"], 17846)
        self.assertNotEqual(work_cfg["port"], main_cfg["port"])
        self.assertNotEqual(work_cfg["token"], main_cfg["token"])

        ext_dir = Path(work_cfg["ext_dir"])
        manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], wd.WORKER_EXT_VERSION)
        self.assertIn("http://127.0.0.1:17846/*", manifest["host_permissions"])
        bg = (ext_dir / "background.js").read_text(encoding="utf-8")
        self.assertIn("closeAllManagedTabs", bg)
        self.assertIn("desktop2_v38", bg)
        self.assertIn("closing_stale_reclaimed_tab", bg)

        # Повторный вызов сохраняет тот же токен
        work_cfg2 = wd.ensure_worker_extension(self.root, port=wd.WORKER_BRIDGE_PORT)
        self.assertEqual(work_cfg["token"], work_cfg2["token"])

    def test_02_worker_browser_cmd_has_anti_throttle_and_silent_debugger_flags(self) -> None:
        cmd = wd.build_worker_browser_cmd(
            r"C:\Program\Application\vivaldi.exe",
            self.root / "_smm_worker_profile",
            self.root / "_smm_worker_ext",
            disable_gpu=False,
        )
        joined = " ".join(cmd)
        self.assertIn("--user-data-dir=", joined)
        self.assertIn("--load-extension=", joined)
        self.assertIn("--disable-features=DisableLoadExtensionCommandLineSwitch", joined)
        self.assertIn("--silent-debugger-extension-api", joined)
        self.assertIn("--disable-background-timer-throttling", joined)
        self.assertIn("--disable-backgrounding-occluded-windows", joined)
        self.assertNotIn("--disable-gpu", joined)

        cmd_gpu_off = wd.build_worker_browser_cmd(
            r"C:\Program\Application\vivaldi.exe",
            self.root / "_smm_worker_profile",
            self.root / "_smm_worker_ext",
            disable_gpu=True,
        )
        self.assertIn("--disable-gpu", cmd_gpu_off)

    def test_03_guardian_script_compiles_cleanly(self) -> None:
        compile(wd._VD_GUARDIAN_SCRIPT, "<vd_guardian>", "exec")
        self.assertIn("WaitForSingleObject", wd._VD_GUARDIAN_SCRIPT)
        self.assertIn("target_guid", wd._VD_GUARDIAN_SCRIPT)
        self.assertIn("d.remove", wd._VD_GUARDIAN_SCRIPT)

    def test_04_fallback_from_virtual_desktop_to_win32_hidden_desktop(self) -> None:
        ext_cfg = wd.ensure_worker_extension(self.root)
        fake_exe = self.root / "vivaldi.exe"
        fake_exe.write_bytes(b"MZ")

        ctrl = wd.IsolatedWorkerDesktop(
            base_dir=self.root,
            browser_exe_fn=lambda: str(fake_exe),
            ext_dir=Path(ext_cfg["ext_dir"]),
            logger=self.logger,
            prefer_virtual_desktop=True,
        )
        with mock.patch.object(wd.os, "name", "nt"), \
             mock.patch.object(ctrl, "_install_exit_hooks"), \
             mock.patch.object(ctrl, "_prepare_profile_and_exts", return_value=[]), \
             mock.patch.object(ctrl, "_start_on_virtual_desktop", return_value=False) as m_vd, \
             mock.patch.object(ctrl, "_start_minimized_manual_fallback", return_value=True) as m_w32:
            self.assertTrue(ctrl.ensure_started())
            m_vd.assert_called_once()
            m_w32.assert_called_once()

        # Повторный stop() безопасен и идемпотентен
        ctrl.stop()
        ctrl.stop()
        self.assertFalse(ctrl.is_running)

    def test_05_deleted_file_on_modsbase_shows_clean_russian_status(self) -> None:
        class _NoFileHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", "7")
                self.end_headers()
                self.wfile.write(b"No file")

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _NoFileHandler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0)
        bridge.start()
        try:
            bridge.enqueue("2572843550", "Deleted Mod", "https://modsbase.com/test")
            bridge.claim_next_job("desktop2_v32")
            bridge.submit_download_url("2572843550", f"http://127.0.0.1:{port}/cgi-bin/dl.cgi/x/mod.zip")

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                st = bridge.get_job("2572843550").state
                if st in ("skipped", "error", "done"):
                    break
                time.sleep(0.05)

            job = bridge.get_job("2572843550")
            self.assertEqual(job.state, "skipped")
            self.assertEqual(job.status_text, "✕ Удалён на ModsBase")
        finally:
            bridge.stop()
            httpd.shutdown()
            httpd.server_close()

    @unittest.skipUnless(os.name == "nt", "Windows-only live desktop test")
    def test_06_windows_live_virtual_desktop_or_win32_create_and_cleanup(self) -> None:
        """Реальный тест на Windows: проверяет создание и мгновенное автоудаление 2-го рабочего стола."""
        job = wd.WinJobObject()
        self.assertGreater(job._handle, 0, "WinJobObject handle should be valid on Windows")
        job.close()
        self.assertEqual(job._handle, 0)

        try:
            import comtypes  # type: ignore
            comtypes.CoInitialize()
        except Exception:
            pass

        try:
            from pyvda import VirtualDesktop, get_virtual_desktops  # type: ignore
        except ImportError:
            # Если pyvda не стоит — тестируем реальный Win32 CreateDesktopW + CloseDesktop
            import ctypes
            u32 = ctypes.windll.user32
            hdesk = u32.CreateDesktopW(f"SMM_Test_{os.getpid()}", None, None, 0, 0x10000000, None)
            self.assertTrue(bool(hdesk), "CreateDesktopW must succeed on Windows")
            self.assertTrue(bool(u32.CloseDesktop(hdesk)))
            return

        before = get_virtual_desktops()
        vd_new = VirtualDesktop.create()
        try:
            after_create = get_virtual_desktops()
            self.assertEqual(len(after_create), len(before) + 1)
            self.assertIn(str(vd_new.id), [str(d.id) for d in after_create])
        finally:
            vd_new.remove(fallback=before[0])

        after_remove = get_virtual_desktops()
        self.assertEqual(len(after_remove), len(before))


    def test_07_cookie_seeder_copies_only_os_crypt_and_cookies(self) -> None:
        main_ud = self.root / "MainVivaldiUserData"
        (main_ud / "Profile 2" / "Network").mkdir(parents=True)
        (main_ud / "Local State").write_text(
            json.dumps(
                {
                    "os_crypt": {"encrypted_key": "BASE64_TEST_KEY"},
                    "profile": {"last_used": "Profile 2"},
                    "extensions": {"gopeed": "should_not_be_copied"},
                }
            ),
            encoding="utf-8",
        )
        (main_ud / "Profile 2" / "Network" / "Cookies").write_bytes(b"SQLITE_FAKE_COOKIES_DATA")

        worker_prof = self.root / "_smm_worker_profile"
        res = wd.seed_worker_cookies_from_main(worker_prof, main_user_data=main_ud, logger=self.logger)
        self.assertTrue(res["ok"])
        self.assertEqual(res["src_profile"], "Profile 2")

        copied_ls = json.loads((worker_prof / "Local State").read_text(encoding="utf-8"))
        self.assertEqual(copied_ls, {"os_crypt": {"encrypted_key": "BASE64_TEST_KEY"}})
        self.assertNotIn("extensions", copied_ls)
        self.assertEqual((worker_prof / "Default" / "Network" / "Cookies").read_bytes(), b"SQLITE_FAKE_COOKIES_DATA")

        # Повторный вызов без force пропускается
        res2 = wd.seed_worker_cookies_from_main(worker_prof, main_user_data=main_ud)
        self.assertEqual(res2.get("skipped"), "already_seeded")

    def test_08_cookie_seeder_handles_locked_cookies_gracefully(self) -> None:
        main_ud = self.root / "LockedUserData"
        (main_ud / "Default" / "Network").mkdir(parents=True)
        (main_ud / "Local State").write_text(json.dumps({"os_crypt": {"encrypted_key": "K"}}), encoding="utf-8")
        cookie_path = main_ud / "Default" / "Network" / "Cookies"
        cookie_path.write_bytes(b"LOCKED")

        worker_prof = self.root / "_smm_worker_profile_locked"
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("WinError 32")):
            res = wd.seed_worker_cookies_from_main(worker_prof, main_user_data=main_ud, logger=self.logger)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "locked_by_running_browser")


    def test_09_extension_sync_finds_localized_gopeed_strips_metadata_and_skips_smm(self) -> None:
        main_ud = self.root / "VivaldiMain"
        ext_root = main_ud / "Default" / "Extensions"

        # 1. Расширение Gopeed с локализованным именем __MSG_extName__ + _metadata + update_url
        gopeed_ver = ext_root / "gopeedexttestid11111111111111111" / "1.5.2_0"
        (gopeed_ver / "_locales" / "en").mkdir(parents=True)
        (gopeed_ver / "_metadata").mkdir(parents=True)
        (gopeed_ver / "_metadata" / "verified_contents.json").write_text("{}", encoding="utf-8")
        (gopeed_ver / "manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 3,
                    "name": "__MSG_extName__",
                    "default_locale": "en",
                    "version": "1.5.2",
                    "update_url": "https://clients2.google.com/service/update2/crx",
                    "key": "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A",
                }
            ),
            encoding="utf-8",
        )
        (gopeed_ver / "_locales" / "en" / "messages.json").write_text(
            json.dumps({"extName": {"message": "Gopeed Extension"}}),
            encoding="utf-8",
        )

        # 2. Наше старое расширение Stellaris Mod Helper — НЕ должно переноситься!
        smm_ver = ext_root / "smmoldtestid22222222222222222222" / "3.1_0"
        smm_ver.mkdir(parents=True)
        (smm_ver / "manifest.json").write_text(
            json.dumps({"manifest_version": 3, "name": "Stellaris Mod Helper (Hybrid Bridge v3)", "version": "3.1"}),
            encoding="utf-8",
        )

        # 3. Отключённое расширение в Preferences — НЕ должно переноситься!
        dis_ver = ext_root / "disabledtestid333333333333333333" / "1.0_0"
        dis_ver.mkdir(parents=True)
        (dis_ver / "manifest.json").write_text(
            json.dumps({"manifest_version": 3, "name": "Disabled Ext", "version": "1.0"}),
            encoding="utf-8",
        )

        (main_ud / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")
        (main_ud / "Default" / "Preferences").write_text(
            json.dumps(
                {
                    "extensions": {
                        "settings": {
                            "disabledtestid333333333333333333": {"state": 0},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        res = wd.sync_worker_extensions_from_main(self.root, main_user_data=main_ud, logger=self.logger)
        self.assertTrue(res["has_gopeed"])
        self.assertEqual(res["names"], ["Gopeed Extension"])
        self.assertEqual(len(res["dirs"]), 1)

        staged = res["dirs"][0]
        self.assertFalse((staged / "_metadata").exists(), "_metadata must be stripped for --load-extension")
        staged_mf = json.loads((staged / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("update_url", staged_mf)
        self.assertIn("key", staged_mf)

        # Проверяем, что --load-extension объединяет оба расширения через запятую
        cmd = wd.build_worker_browser_cmd(
            r"C:\Program\Application\vivaldi.exe",
            self.root / "_smm_worker_profile",
            self.root / "_smm_worker_ext",
            extra_ext_dirs=res["dirs"],
        )
        load_arg = next(a for a in cmd if a.startswith("--load-extension="))
        self.assertIn(",", load_arg)
        self.assertIn(str(staged), load_arg)

    def test_10_gopeed_mode_api_and_external_install_sync(self) -> None:
        import urllib.request

        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0)
        bridge.set_download_mode("gopeed")
        port = bridge.start()
        try:
            bridge.enqueue("2810064268", "BlueArchive", "https://stellaris.smods.ru/?s=2810064268")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/next_job?worker=desktop2_v33&active_tabs=0",
                headers={"X-SMM-Token": bridge.token},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                d = json.loads(r.read().decode("utf-8"))
            self.assertEqual(d["download_mode"], "gopeed")
            self.assertEqual(d["job"]["mod_id"], "2810064268")

            # Расширение сообщает о передаче в Gopeed
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/gopeed_started",
                data=json.dumps({"mod_id": "2810064268", "url": "https://mbuploads3.s3/file.zip"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "X-SMM-Token": bridge.token},
            )
            with urllib.request.urlopen(req2, timeout=5) as r:
                self.assertEqual(r.status, 200)

            self.assertEqual(bridge.get_job("2810064268").state, "downloading")
            self.assertIn("Gopeed", bridge.get_job("2810064268").status_text)

            # После установки из Downloads статус фиксируется в done
            self.assertTrue(bridge.mark_done("2810064268"))
            self.assertEqual(bridge.get_job("2810064268").state, "done")
            self.assertEqual(bridge.get_job("2810064268").status_text, "Установлен ✓")
        finally:
            bridge.stop()


    def test_11_worker_v34_has_cf_visibility_rotation_and_smods_gate(self) -> None:
        wcfg = wd.ensure_worker_extension(self.root, port=wd.WORKER_BRIDGE_PORT)
        ext_dir = Path(wcfg["ext_dir"])
        bg = (ext_dir / "background.js").read_text(encoding="utf-8")
        ct = (ext_dir / "content.js").read_text(encoding="utf-8")

        self.assertIn("activateWorkerTabSilently", bg)
        self.assertIn("smm_heartbeat", bg)
        self.assertNotIn("cdp_click", bg)
        self.assertIn("closeBlankTabsIfAny", bg)

        self.assertIn("smm_need_visible", ct)
        self.assertIn("smm_cf_cleared", ct)
        self.assertIn("smm_heartbeat", ct)
        self.assertIn("cf-turnstile-response", ct)


    def test_12_v35_blocks_vpn_and_ua_switcher_keeps_gopeed_and_disables_win_occlusion(self) -> None:
        main_ud = self.root / "VivaldiVPN"
        ext_root = main_ud / "Default" / "Extensions"

        for eid, name in (
            ("gopeedid111111111111111111111111", "Gopeed"),
            ("vpnid222222222222222222222222222", "Browsec VPN - Free VPN for Chrome"),
            ("uaswitcher3333333333333333333333", "User-Agent Switcher and Manager"),
            ("exporter444444444444444444444444", "Gemini All Chat Downloader"),
        ):
            vdir = ext_root / eid / "1.0_0"
            vdir.mkdir(parents=True)
            (vdir / "manifest.json").write_text(
                json.dumps({"manifest_version": 3, "name": name, "version": "1.0"}),
                encoding="utf-8",
            )
        (main_ud / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")

        res = wd.sync_worker_extensions_from_main(self.root, main_user_data=main_ud, logger=self.logger)
        self.assertTrue(res["has_gopeed"])
        self.assertEqual(res["names"], ["Gopeed"])
        self.assertEqual(len(res["dirs"]), 1)

        cmd = wd.build_worker_browser_cmd(
            r"C:\Program\Application\vivaldi.exe",
            self.root / "_smm_worker_profile",
            self.root / "_smm_worker_ext",
            extra_ext_dirs=res["dirs"],
        )
        joined = " ".join(cmd)
        self.assertIn("CalculateNativeWinOcclusion", joined)
        self.assertIn("--disable-background-mode", joined)
        self.assertIn("--window-position=-3200,0", joined)

        # Проверяем сброс Service Worker кэша без удаления Cookies
        prof = self.root / "_smm_worker_profile"
        (prof / "Default" / "Service Worker").mkdir(parents=True)
        (prof / "Default" / "Service Worker" / "old.cache").write_bytes(b"OLD")
        (prof / "Default" / "Network").mkdir(parents=True)
        (prof / "Default" / "Network" / "Cookies").write_bytes(b"KEEP_ME")

        self.assertTrue(wd._invalidate_worker_sw_cache_if_needed(self.root, "3.5"))
        self.assertFalse((prof / "Default" / "Service Worker").exists())
        self.assertEqual((prof / "Default" / "Network" / "Cookies").read_bytes(), b"KEEP_ME")


    def test_13_v36_disables_vivaldi_dl_prompt_cleans_sessions_and_tracks_gopeed_events(self) -> None:
        import urllib.request

        # 1. Проверяем configure_worker_preferences: отключает диалог «Загрузить?» и чистит старые Sessions
        main_ud = self.root / "MainVivPrefs"
        (main_ud / "Default").mkdir(parents=True)
        (main_ud / "Local State").write_text(json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8")
        (main_ud / "Default" / "Preferences").write_text(
            json.dumps({"vivaldi": {"downloads": {"custom_flag": True}}}),
            encoding="utf-8",
        )

        wprof = self.root / "_smm_worker_profile"
        (wprof / "Default" / "Sessions").mkdir(parents=True)
        (wprof / "Default" / "Sessions" / "Tabs_old").write_bytes(b"OLD_TABS")
        (wprof / "Default" / "Network").mkdir(parents=True)
        (wprof / "Default" / "Network" / "Cookies").write_bytes(b"KEEP_COOKIES")

        res = wd.configure_worker_preferences(
            wprof,
            downloads_dir=self.root / "MyDownloads",
            main_user_data=main_ud,
            logger=self.logger,
        )
        self.assertTrue(res["ok"])
        self.assertFalse((wprof / "Default" / "Sessions").exists(), "Stale Sessions must be wiped")
        self.assertEqual((wprof / "Default" / "Network" / "Cookies").read_bytes(), b"KEEP_COOKIES")

        prefs = json.loads((wprof / "Default" / "Preferences").read_text(encoding="utf-8"))
        self.assertFalse(prefs["download"]["prompt_for_download"])
        self.assertTrue(prefs["vivaldi"]["downloads"]["save_automatically"])
        self.assertTrue(prefs["vivaldi"]["downloads"]["start_automatically"])
        self.assertEqual(prefs["session"]["restore_on_startup"], 5)

        # 2. Проверяем chrome.downloads.download + /api/gopeed_event в расширении и мосте
        wcfg = wd.ensure_worker_extension(self.root, port=wd.WORKER_BRIDGE_PORT)
        bg = (Path(wcfg["ext_dir"]) / "background.js").read_text(encoding="utf-8")
        self.assertIn("chrome.downloads.download", bg)
        self.assertIn("/api/gopeed_event", bg)
        self.assertIn("gopeed_intercepted", bg)

        bridge = hybrid.HybridBridgeServer(self.root / "dl", logger=self.logger, port=0)
        port = bridge.start()
        try:
            bridge.enqueue("2810064268", "BlueArchive", "https://stellaris.smods.ru/?s=2810064268")
            bridge.claim_next_job("desktop2_v36")
            bridge.mark_gopeed_started("2810064268", "https://mbuploads3.s3/file.zip")
            self.assertEqual(bridge.get_job("2810064268").status_text, "⏳ Отправлено в Gopeed...")

            # Симулируем подтверждение перехвата от расширения Gopeed
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/gopeed_event",
                data=json.dumps({"mod_id": "2810064268", "event": "gopeed_intercepted", "detail": "USER_CANCELED"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "X-SMM-Token": bridge.token},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)
            self.assertIn("Перехвачено Gopeed", bridge.get_job("2810064268").status_text)

            # Симулируем ошибку старта
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/gopeed_event",
                data=json.dumps({"mod_id": "2810064268", "event": "download_failed", "detail": "NETWORK_FAILED"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "X-SMM-Token": bridge.token},
            )
            with urllib.request.urlopen(req2, timeout=5) as r:
                self.assertEqual(r.status, 200)
            self.assertEqual(bridge.get_job("2810064268").state, "error")
            self.assertIn("Не началось", bridge.get_job("2810064268").status_text)
        finally:
            bridge.stop()


    def test_14_v37_offscreen_window_placement_and_cf_hold_lock(self) -> None:
        wprof = self.root / "_smm_worker_profile_v37"
        res = wd.configure_worker_preferences(wprof, downloads_dir=self.root / "dl", logger=self.logger)
        self.assertTrue(res["ok"])
        prefs = json.loads((wprof / "Default" / "Preferences").read_text(encoding="utf-8"))
        wp = prefs["browser"]["window_placement"]
        self.assertEqual(wp["left"], -3200)
        self.assertFalse(wp["maximized"])

        wcfg = wd.ensure_worker_extension(self.root, port=wd.WORKER_BRIDGE_PORT)
        bg = (Path(wcfg["ext_dir"]) / "background.js").read_text(encoding="utf-8")
        ct = (Path(wcfg["ext_dir"]) / "content.js").read_text(encoding="utf-8")
        self.assertIn("smm_heartbeat", bg)
        self.assertNotIn("performCdpClick", bg)
        self.assertNotIn("cdp_click", ct)
        self.assertIn('smm_cf_cleared", site: "modsbase"', ct)

        import smm_dm_clicker_v4 as dm4
        self.assertTrue(hasattr(dm4.DownloadManagerAutoClicker, "_capture_window_bgra_printwindow"))
        self.assertTrue(hasattr(dm4.DownloadManagerAutoClicker, "_send_silent_bg_click"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
