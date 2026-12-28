# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Run (auto-detects GUI vs headless based on $DISPLAY)
python main.py

# Force headless
python usb_monitor.py

# Syntax check
python3 -m py_compile gui.py usb_monitor.py main.py updater.py

# Tests (pure stdlib unittest, no GUI/X11 needed)
python3 -m unittest discover -s tests -v

# Windows launcher
run_gui.bat

```

Run `py_compile` and the unittest suite before committing Python changes. The
tests in `tests/` cover the GUI-free core logic in `usb_monitor.py` (formatting,
the search date filter, lsblk parsing, scanning, and the copy/auto-delete
safety guarantees) — extend them when you touch that logic.

## Architecture

Four top-level modules:

**`usb_monitor.py`** — core engine (no GUI dependency)
- `monitor_usb(interval, stop_event, progress_queue)` — main loop; detects USB attach/detach via polling `lsblk` (Linux) or `GetDriveTypeW` (Windows). Removal is debounced: a device must be missing for ≥1.5× the poll interval before it is confirmed gone.
- `copy_task()` → `_copy_files()` — incremental backup: skips files matching size+mtime, renames changed files with `_YYYYMMDD_HHMMSS` suffix. `_copy_files` returns the set of source paths that are safely present at the destination (copied or already identical) plus a failed-copy count; only backed-up paths are passed to `_delete_source_videos()`, so a video whose copy failed is never deleted from the source. Failures surface as an `error` progress state (red in the GUI) instead of a false "Done".
- Повторное использование монтирования: установщик задаёт `UDISKS_AUTO=0` через правило `99-astra-usb-monitor-udisks.rules`. `copy_task_linux` всё равно ждёт до `USB_MOUNT_GRACE` секунд уже существующее монтирование (`_wait_for_system_mount`, `_find_existing_mount` через `/proc/mounts`) и только при его отсутствии вызывает `_mount_device`. Два параллельных монтирования FAT/exFAT на запись опасны для файловой системы. `should_unmount` устанавливается только для собственного монтирования под `MOUNT_BASE`; чужое станция не отключает.
- Destination stability across mountpoints: a GUI-selected destination now stores not just the chosen path but also the filesystem UUID/serial plus the relative path inside that filesystem. If native mode later mounts the same disk under `/mnt/usb_backup/<dev>`, `get_dest_base()` resolves the live path there, so the destination disk is still recognised as destination (not as source) and backups keep landing on the real disk without requiring the desktop's old mountpoint.
- Destination availability: a GUI-selected `backup_dest` is stamped with a `.astra_dest` marker (`ensure_dest_marker`) at selection time, and `copy_task` refuses to write (state `error`) while the marker is absent (`dest_available()`) — a missing marker means the destination disk is not mounted at that path, and `makedirs` would otherwise silently back up into a shadow directory on the root/overlay FS. The drive hosting the destination (`_is_dest_path`) is never treated as a backup source and is kept mounted (`copy_task_linux` skips it, `_mount_device` tolerates an existing mount); reconnecting it re-stamps the marker.
- Размер пула копирования равен числу гнёзд: `bay_count` в `config.json`, от 1 до `MAX_BAY_COUNT` (24), по умолчанию 10. Монитор перечитывает его на каждом опросе и при изменении заменяет пул: начатые копии дорабатывают в старом, ожидавшие переходят в новый.
- Each backup runs in its own `ThreadPoolExecutor` worker and opens its own SQLite connection via `_connect()` (sharing one connection across the pool is not safe for concurrent writes). `_init_db()` is called once at startup to create the schema / run migrations, then closed.
- `_read_device_id()` читает положительный числовой ID: из последней строки `#ID:` в самом свежем по дате изменения журнале `LOG` (более старые журналы не читаются, битый журнал — ошибка) и из самой свежей записи `DCIM` с корректным номером. Разные ID или отсутствие номера вызывают ошибку, копирование не начинается. `DeviceIdentifier` в Avalonia следует тем же правилам. `_resolve_device_id()` сохраняет тот же номер в `devices.id` с `id_source='device'`, отвергает старую строку с таким ключом и одновременно подключённый дубликат. `_connected_devices` хранит список подключений, `_connected_device_ids` сохраняет владельцев ID до подтверждённого отключения. USB-серийник остаётся служебным сведением. `.astra_id` и `.bestcam_id` не читаются, не записываются и исключаются из сканирования и копирования.
- Циклическая запись (настройка `cyclic_enabled` в `config.json`, блок в «Настройки»). `_copy_task` передаёт настройку `cyclic` и набор `protected` в `_copy_files`. Защита действует и при выключенном вытеснении, поскольку соседнее гнездо может начать циклическую запись позже. Перед каждым файлом и новой папкой `reclaim_space()` при нехватке места удаляет самые старые по `mtime` видео во всех `DeviceN`. Освобождается размер файла плюс запас `USB_CYCLIC_RESERVE_MB`. Удаление останавливается и по сумме размеров удалённого: btrfs показывает освобождённое место с задержкой. Не трогаются пути из `_cyclic_protected`: файлы, которые активные сеансы копируют или уже засчитали в `backed_up`. Защита держится до конца удаления исходников. ctime для этого не годится: в exFAT и FAT его нет на диске, а `chown -R` его сдвигает. Корень архива `_copy_files` берёт до открытия каталога, потому что на Linux открытый каталог выглядит как `/proc/self/fd/N`. Если места нет, файл считается не скопированным (ENOSPC) и с источника не удаляется. ENOSPC во время записи даёт ещё одну попытку после освобождения места. Нарезки нет: регистраторы сами пишут много небольших файлов.
- Отпускание регистратора: после успешного копирования на Linux `_release_usb()` пишет `0` в `authorized` USB-устройства, чтобы извлечение не заставляло хаб сбрасывать соседние порты. Карта с несколькими разделами не отпускается. Монитор забирает устройство из `_released` без сообщения об отключении и шлёт `("_removed_", "usb:<порт>")`, только когда каталог в `/sys` пропал (`_pulled`). В GUI плитка соседа, пропавшего во время сканирования или копирования, `DETACH_QUIET` секунд держит прежний вид (`_go_quiet`), а опознание вернувшейся карты не занимает свободное гнездо (`_tile_rows`).
- `_parse_lsblk_tree()` — pure helper over parsed `lsblk -J` output (unit-tested); partitions of a USB disk are listed exactly once, a whole-disk filesystem yields the disk itself.
- SQLite в `data/devices.db`: `devices` хранит ID регистратора, `id_source`, серийник, метку и человека; `backups` хранит статистику сеансов. Время `started_at` и `finished_at` записывается через `datetime.isoformat()` с разделителем `T`.
- `format_filter_dt()` — builds search range bounds with the same `T` separator as stored `started_at` so lexicographic SQL comparisons are correct (a space would sort before `T` and wrongly exclude same-day backups).
- Очередь GUI получает `(device_id, display_id, state, current, total, msg, devname)`. После определения `display_id` содержит только число; до него состояние `identifying` показывается без имени. `"_removed_"` и `"_status_"` обозначают отключение и общий статус.
- `read_version()` — parses the `VERSION` file (`<tag> <YYYY-MM-DD>`, written by the release workflow / `install_native.sh`, never by hand) into `(tag, date)`, or `None` if it's missing or malformed. Read by the GUI (Настройки tab) and by `updater.py`.
- `touch_copying_marker()` / `is_copying()` — `data/.copying` is the interface between the GUI and `updater.py`: the GUI stamps its mtime whenever a device is scanning or copying, and `updater.py` treats the point as busy while the marker is younger than 60s. A stale or missing marker means idle, so a crashed GUI doesn't block updates forever.

## ID регистратора и папки архива

- Python и Avalonia называют архивную папку `Device{id}` и показывают на главном экране только числовой ID. Его уникальность при последовательном подключении обеспечивает оператор. Пользовательское имя доступно во вкладке «Устройства» и поиске, но не меняет папку.
- Старые `.astra_id`, `.bestcam_id`, строки базы и папки остаются без изменений. Маркеры не участвуют в идентификации и не копируются; автоматического переноса архивов нет.
- На Linux обе службы рекурсивно передают прямые папки с положительным числовым именем `DeviceN` владельцу и группе корня архива. При запуске исправляются существующие папки, после копирования текущая папка устройства. Содержимое выбранных `DeviceN` также меняет владельца, а каталоги вне них не затрагиваются.

**`gui.py`** — Tkinter fullscreen GUI
- Раздел «О программе» через `updater.read_update_status()` читает состояние отдельной службы и её journal в фоновом потоке. Результат передаётся в Tk через `root.after`; поколение запроса защищает от старого ответа. Время запуска службы отличает новую попытку от прежнего результата. При старте GUI также восстанавливается последняя попытка, включая работающую службу. Команды чтения имеют таймауты и не меняют установку.
- `App` class owns the notebook (4 tabs: Загрузка, Поиск, Устройства, Настройки)
- Runs `monitor_usb` in a daemon thread; polls `progress_queue` every 200ms via `root.after`; `_poll_queue` also stamps `touch_copying_marker()` on every tick (via the pure `_is_busy(workers_data)` helper, keyed off the raw `scanning`/`copying` state, not the localized label) — this runs regardless of queue traffic, since a single large file can copy for minutes with no progress message in between.
- Tab access protection: tabs at indices 1–3 require a password; `_prompt_unlock()` is modal, sized to 1/4 screen. Unlocked tabs re-lock after `lock_timeout_minutes` of inactivity (`_check_lock_timeout`).
- Search tab runs queries in a background thread (`_search_worker`, generation-guarded), walks the matched backup folders on disk, and can export the matched files (`_export_worker`). Results are capped at 500.
- Exit is password-protected: the header has a visible "⏻ Выход" button (only way out in fullscreen kiosk mode, since the window has no close button); it calls `_on_close()`, a modal password dialog that on success runs `stop_event.set()` + `root.destroy()`. Same dialog is bound to `WM_DELETE_WINDOW`.
- Password stored in `data/config.json`; default `exit`; also reads `APP_EXIT_PASSWORD` env var on first run; change via Настройки tab (`_change_password`). The Настройки tab also configures the backup destination, lock timeout, and auto-cleanup of old videos.

**`web/`**: веб-панель по HTTPS в процессе GUI, только стандартная библиотека.
- В JSON номера регистраторов передаются десятичными строками. В Python и SQLite номера остаются числами. GET `/api/archive/filters` доступен с `view`, GET `/api/devices` с `devices`, GET `/api/staff` с `staff`. Очистка всего регистратора требует `devices` и `delete`.
- Тесты действий в браузере запускаются командой `node --test tests/js/*.test.mjs` на Node.js 24. Для работы станции Node.js не требуется.
- Ответы `/api/search` и `/api/devices` содержат `archive_id` для выбранного каталога. Браузер возвращает его при работе с файлами. Для изменения комментария, отметки и удаления, включая `/api/devices/clean`, сверка обязательна и проходит под блокировкой. При редактировании пользователя поле `expected` содержит исходные публичные поля карточки. Сервис сверяет их с базой в той же транзакции, в которой меняет права.
- Пока установщик или апдейтер держит исключительную блокировку, `_migrate_notes` откладывает переход со старого ключа `path`. В случае отката прежняя версия по-прежнему сможет записывать отметки. `App._prepare_web` повторяет попытку через секунду и запускает панель после подготовки базы.
- Слои: `models/` (dataclass), `repositories/` (SQL, таблицы `web_users`, `file_notes`, `employees`, `audit` и столбец `devices.employee_id`, миграции в `db.migrate`), `services/` (права через `auth.require`, проверки, запись в журнал), `server.py` (`WebPanel`: `ThreadingHTTPServer`, TLS на каждое соединение, редирект с 80 при порте 443), `static/` (HTML, CSS, ES-модули без сборки, строгий CSP без inline).
- Права пользователя хранятся списком кодов из `web.models.user.PERMISSIONS`. `admin` создаётся с паролем выхода и `must_change`, но только если пароль не `exit` и не короче 8 символов (иначе первого пользователя заводят на станции); до смены пароля доступны только `/api/me`, `/api/password`, `/api/logout`. Сессия в cookie `Secure; HttpOnly; SameSite=Strict`, POST только с JSON и `X-Requested-With: fetch`, блокировка входа после 5 ошибок.
- Для отметок и комментариев `file_notes` использует пару `archive_id` и `path`. `usb_monitor.archive_note_id()` учитывает UUID или серийный номер диска и папку внутри него. Без этих сведений используется путь. При миграции прежние отметки относятся к текущему архиву. `archive.resolve` принимает ключи `DeviceN/...` с прямыми косыми чертами. Запись отметок и удаление берут `operation_guard`, затем `_reclaim_lock`. Для удаления нужна исключительная блокировка. `kept_archive_keys()` защищает записи от всех трёх видов очистки.
- GUI публикует снимок плиток через `web.services.bays.publish(_bay_states(...))`; номер гнезда равен номеру плитки, ФИО `/api/bays` берёт из `devices.person`. Настройки, изменённые в панели, приходят в GUI через `on_settings_changed(changed)` и применяются без перезапуска.
- Конфиг: `web_enabled` (по умолчанию `true`), `web_port` (443), `web_cert`/`web_key` (пусто: самоподписанный в `data/web/`, нужен `openssl`).

**`main.py`** — entry point; launches GUI if `$DISPLAY` is set or on Windows, otherwise falls back to headless `monitor_usb()`.

**`updater.py`**: обновление вручную или с флешки через отдельную службу `astra-usb-update.service`. Автоматический запуск отключён. Отдельная служба позволяет завершить установку при перезапуске GUI.
- `_service_healthy()` используется апдейтером и установщиком: принимает `active/running` без перезапусков либо `inactive/dead` с успешным обычным выходом 0, без перезапусков и с ненулевыми временами запуска и выхода. Выход по паролю во время проверки сохраняет обновление и оставляет GUI закрытым; авария и неверный VERSION по-прежнему вызывают откат.
- `run()` включает общий `astra-usb-monitor.log` до проверки релиза. Вывод установщика, проверки импорта и отката записывается туда напрямую. После попытки добавляется диагностический снимок. При запуске GUI и экспорте также собираются версии, сбойный тег, состояния и последние сообщения служб и относящиеся к станции сообщения ядра. `export_logs()` возвращает один `.log` прямо в выбранном каталоге, без подпапки. Запасные записи при возвращении диска добавляются в основной журнал без удаления исходника.
- `main()`: reads `VERSION`, polls `releases/latest` of the public `h1nigami/AstraUsbInstaller` repo, compares tags for inequality (not ordering — the point is always brought to whatever GitHub marks latest), skips while `usb_monitor.is_copying()` or while the latest tag is the one already recorded as failed, downloads the release asset + `.sha256` and refuses to install on a mismatch, then hands off to `_apply()`.
- `_apply()`: сохраняет код в `APP_DIR.prev`, сбрасывает счётчик перезапусков до установки и запускает `install_native.sh`. Затем проверяет импорт Python, активность службы, отсутствие перезапусков и совпадение `VERSION` с тегом. Любая ошибка сохраняет неудачный тег и вызывает откат; резервная копия удаляется только после всех проверок. `start_native.sh` запускает GUI через `exec`, поэтому systemd видит падения процесса.
- `_rollback()` restores only `APP_DIR`; the systemd units and udev rule it installs are not reverted (deliberate — see the comment in the function and the spec's rollback section for the ceiling this implies).
- Only stdlib (`urllib`, `hashlib`, `tarfile`, `shutil`, `subprocess`); no secrets on the point since the repo is public.

## Key environment variables

| Variable | Default | Effect |
|---|---|---|
| `USB_BACKUP_DEST` | `./USB_Backups` | Корень архива с папками `Device{id}/`. Значение `backup_dest` из `data/config.json` имеет приоритет (см. `get_dest_base`). |
| `USB_DB_PATH` | `./data/devices.db` | SQLite DB path |
| `USB_MOUNT_GRACE` | `4` | Seconds to wait for an existing system mount before self-mounting (upgrade/manual-mount fallback). Native installs normally suppress desktop auto-mount via `UDISKS_AUTO=0`, so this is mostly a safety net now. |
| `USB_DEBUG` | `0` | Enable debug output |
| `APP_EXIT_PASSWORD` | `exit` | Initial exit/unlock password (only used on first run, then persisted to `config.json`) |

## Установка и проверки

Python устанавливается через `install_native.sh`. Docker больше не используется для установки станции.
Контейнеры допустимы только как изолированная среда тестов.

`tests.yml` проверяет Python и синтаксис shell-скриптов на pull request
и при изменении master. `release.yml` собирает Python-архив и SHA256;
C# выпускается из отдельного приватного репозитория.
В нативном установщике сохраняется остановка старого контейнера
`astra-usb-monitor` для безопасного перехода прежних установок.

## Version and auto-update

- `VERSION` (one line, `<tag> <YYYY-MM-DD>`) is the only interface between a
  GitHub release and the running app. It ships inside the release archive and
  is never hand-edited; `install_native.sh` also derives it from
  `git describe --tags` when installing from a git clone that has no
  `VERSION` file (best-effort — a tagless clone installs with no version, not
  an error). Shown in Настройки via `usb_monitor.read_version()`; the GUI
  never fails over a missing/malformed version.
- `install_native.sh` устанавливает `astra-usb-update.service` для ручного
  обновления и обновления с флешки. Старый `astra-usb-update.timer`
  останавливается, отключается и удаляется; новый таймер не создаётся.
  Если git-клон не содержит тегов, `VERSION` отсутствует. Ручная проверка
  обновления может заменить такую сборку последним стабильным Python-релизом.
- Сбойный релиз нельзя исправить повторной публикацией того же тега:
  он сохраняется в `APP_DIR.failed` и пропускается при следующих попытках.
  Для исправления выпустите новый тег. Подробнее в разделе «Обновления»
  файла `README.md` и в
  `docs/superpowers/specs/2026-09-01-version-and-auto-update-design.md`.

## Выпуск Python

В этом репозитории выпускается только Python, теги v1.* и архивы
astra-usb-monitor-<tag>.tar.gz с SHA-256. latest предназначен для Python.
Тег должен указывать на коммит, уже включённый в master. Перед коммитом
запускай py_compile и unittest. VERSION вручную не редактируется.
Avalonia перенесена в приватный h1nigami/BestCamStation.
Исторические ветки, теги и релизы сохраняются; историю не переписываем.
Код установщика Python, сохраняющий чужую установленную станцию,
не удалять: это защита от случайной миграции между продуктами.

## Development branch

Active feature branch: `claude/avalonia-rewrite`. Base: `master`.
