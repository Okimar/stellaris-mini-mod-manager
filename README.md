# Stellaris Mini Mod Manager

Лёгкий менеджер модов для Stellaris на Python (Tkinter) с автоматической установкой из архивов, управлением порядком загрузки (`dlc_load.json`) и полуавтоматическим скачиванием модов и коллекций из Steam Workshop через Skymods / ModsBase + расширение для Chromium/Vivaldi.

## Возможности
- Установка одиночных архивов и папок (`.zip`, `.rar`, `.7z`) с автоматическим переименованием по имени мода.
- Управление порядком загрузки (перетаскивание мышью) и синхронизация с `dlc_load.json`.
- Разбор ссылок Steam Workshop (одиночные моды и коллекции) и авто-подхват новых архивов из `Downloads` (Gopeed / браузер).
- Встроенная вкладка капч (Win32 docking) + расширение `vivaldi_helper` (v2.0) с тихим фоновым кликом Cloudflare Turnstile через `chrome.debugger` без перехвата мыши.
- Встроенный логгер (`smm_debug.log`) для диагностики.

## Установка и запуск
1. Установите Python 3.10+ (Windows).
2. В Vivaldi / Chrome откройте `vivaldi://extensions` (или `chrome://extensions`), включите **Режим разработчика** и нажмите **Загрузить распакованное расширение** → выберите папку `vivaldi_helper`.
3. Запустите `Запуск.bat` или `python stellaris_mod_manager.py`.
