#!/bin/bash
# Установка USB Backup Manager на Astra Linux.
#
# Что делает скрипт:
#   1. Ставит все зависимости через apt (python3, tkinter, утилиты монтирования).
#   2. Ставит udev-правило: в нативном режиме рабочий стол больше НЕ
#      auto-mount'ит новые USB-носители сам, чтобы не было позднего второго
#      RW-mount поверх нашего.
#   3. Копирует приложение в /opt/astra-usb-monitor.
#   4. Кладёт на рабочий стол ярлык «BestCam USB» (поднять сервис после
#      парольного выхода: systemctl start уже запущенный сервис не трогает).
#   5. Ставит один systemd-сервис (start_native.sh), который ждёт X-сервер,
#      находит cookie сессии через /proc и поднимает GUI, как только
#      графическая сессия готова. Мониторинг USB работает внутри GUI
#      (gui.py сам запускает monitor_usb фоновым потоком). Парольный
#      «Выход» из GUI останавливает сервис до следующей перезагрузки.
#      Автозапуск рабочего стола (fly/.config/autostart) НЕ используется —
#      он в Astra срабатывает не во всех конфигурациях; systemd надёжнее,
#      и все логи видны через journalctl.
#
# Сервис работает от root: приложение само вызывает mount/umount для флешек
# и видит те же точки монтирования, что и файловый менеджер.
#
# Запускать: ./install_native.sh (от обычного пользователя, sudo спросится
# сам) или sudo ./install_native.sh.
set -e

cd "$(dirname "$0")"
SRC_DIR="$(pwd)"
APP_DIR="/opt/astra-usb-monitor"
SERVICE_NAME="astra-usb-monitor"

if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    exec sudo --preserve-env=USB_DB_PATH bash "$SRC_DIR/install_native.sh" "$@"
fi

echo "=== Установка USB Backup Manager ==="

# Блокировка удерживается до завершения установки и перезапуска службы.
OPERATIONS_LOCK="${USB_DB_PATH:-$APP_DIR/data/devices.db}.operations.lock"
mkdir -p "$(dirname "$OPERATIONS_LOCK")"
if [ -n "${ASTRA_OPERATIONS_LOCK_FD:-}" ]; then
    case "$ASTRA_OPERATIONS_LOCK_FD" in
        *[!0-9]*) echo "ОШИБКА: неверный дескриптор блокировки"; exit 1 ;;
    esac
    if [ ! "/proc/self/fd/$ASTRA_OPERATIONS_LOCK_FD" -ef "$OPERATIONS_LOCK" ]; then
        echo "ОШИБКА: блокировка относится к другой базе"
        exit 1
    fi
else
    exec 9>>"$OPERATIONS_LOCK"
    ASTRA_OPERATIONS_LOCK_FD=9
fi
if ! flock -n -x "$ASTRA_OPERATIONS_LOCK_FD"; then
    echo "ОШИБКА: станция занята, установка отложена"
    exit 1
fi

# --- 1. Зависимости ----------------------------------------------------------
echo ""
echo "--- Установка системных пакетов..."
export DEBIAN_FRONTEND=noninteractive
# На киоске без интернета/репозиториев apt может не работать — это не повод
# прерывать установку: ниже мы проверяем фактическое наличие python3/tkinter,
# и падаем только если их реально нет.
$SUDO apt-get update || echo "ВНИМАНИЕ: apt-get update не сработал (нет сети/репозиториев?), пробуем продолжить"

# Критичные пакеты — без них приложение не работает.
$SUDO apt-get install -y python3 python3-tk util-linux mount udev \
    || echo "ВНИМАНИЕ: apt не смог поставить пакеты, проверяем что уже есть в системе"

# Необязательные пакеты. x11-utils даёт xdpyinfo — им честно проверяется
# доступность X-сервера (без него запуск GUI будет пробоваться вслепую).
# python3-pil + python3-pil.imagetk дают превью фото (JPEG и т.п.) во вкладке
# «Поиск» — без них tkinter умеет только GIF/PNG и окно просмотра остаётся
# пустым. mpv/vlc/eog — плеер и просмотрщик для открытия видео/фото по
# двойному клику (xdg-open в киоске часто без обработчика и молча ничего не
# открывает). Остальное — поддержка NTFS/exFAT-флешек и pip для rich. Имена
# различаются между версиями Astra, поэтому ставим по одному и не падаем,
# если пакета нет.
for pkg in x11-utils ntfs-3g exfat-fuse exfatprogs exfat-utils python3-pip \
           python3-rich python3-pil python3-pil.imagetk mpv vlc eog; do
    if $SUDO apt-get install -y "$pkg" 2>/dev/null; then
        echo "  установлен: $pkg"
    else
        echo "  пропущен (нет в репозитории): $pkg"
    fi
done

# rich — только красивый прогресс в консоли, GUI без него работает.
if ! python3 -c "import rich" 2>/dev/null; then
    if command -v pip3 >/dev/null 2>&1; then
        $SUDO pip3 install rich 2>/dev/null \
            || $SUDO pip3 install --break-system-packages rich 2>/dev/null \
            || echo "  rich не установился — не страшно, приложение работает без него"
    fi
fi

# Pillow — превью фото во вкладке «Поиск». Если apt-пакета нет (имя зависит от
# версии Astra), пробуем через pip. GUI и без него работает — просто вместо
# превью откроется внешний просмотрщик.
if ! python3 -c "import PIL.ImageTk" 2>/dev/null; then
    if command -v pip3 >/dev/null 2>&1; then
        $SUDO pip3 install Pillow 2>/dev/null \
            || $SUDO pip3 install --break-system-packages Pillow 2>/dev/null \
            || echo "  Pillow не установился — превью фото будет открываться внешним просмотрщиком"
    fi
fi

# Проверяем, что всё критичное реально есть в системе (независимо от того,
# поставил его apt сейчас или оно уже было).
if ! command -v python3 >/dev/null 2>&1; then
    echo "ОШИБКА: нет python3 и apt не смог его установить."
    exit 1
fi
if ! python3 -c "import tkinter" 2>/dev/null; then
    echo "ОШИБКА: нет python3-tk (tkinter), GUI работать не будет."
    exit 1
fi
if ! command -v lsblk >/dev/null 2>&1; then
    echo "ОШИБКА: нет lsblk (пакет util-linux) — без него флешки не обнаруживаются."
    exit 1
fi

# --- 2. Останавливаем docker-версию и артефакты старых установок -------------
echo ""
echo "--- Очистка предыдущих вариантов установки..."
# Останавливаем контейнер прежней установки перед запуском нативной службы,
# чтобы они не монтировали одни флешки одновременно.
if command -v docker >/dev/null 2>&1; then
    $SUDO docker rm -f astra-usb-monitor 2>/dev/null \
        && echo "  остановлен docker-контейнер astra-usb-monitor" || true
fi
# Артефакты прошлой версии этого скрипта (автозапуск через рабочий стол + sudo).
$SUDO rm -f /etc/sudoers.d/astra-usb-monitor \
    "$APP_DIR/start_gui.sh" "$APP_DIR/autostart_gui.sh"
for d in /home/*/.config/autostart /root/.config/autostart; do
    if [ -f "$d/usb-backup-manager.desktop" ]; then
        $SUDO rm -f "$d/usb-backup-manager.desktop"
        echo "  удалён автозапуск рабочего стола: $d/usb-backup-manager.desktop"
    fi
done

# --- 3. Правило udev / udisks ------------------------------------------------
echo "--- Настройка udev-правила против desktop auto-mount..."
UDEV_RULE_DST="/etc/udev/rules.d/99-astra-usb-monitor-udisks.rules"
$SUDO cp "$SRC_DIR/99-astra-usb-monitor-udisks.rules" "$UDEV_RULE_DST"
$SUDO chmod 644 "$UDEV_RULE_DST"
if command -v udevadm >/dev/null 2>&1; then
    $SUDO udevadm control --reload-rules || true
fi

# --- 4. Копируем приложение в /opt -------------------------------------------
echo "--- Установка приложения в $APP_DIR..."
$SUDO mkdir -p "$APP_DIR"
$SUDO cp "$SRC_DIR/main.py" "$SRC_DIR/gui.py" "$SRC_DIR/usb_monitor.py" \
         "$SRC_DIR/updater.py" "$SRC_DIR/start_native.sh" "$APP_DIR/"
$SUDO chmod 755 "$APP_DIR/start_native.sh"
# Веб-панель: каталог заменяется целиком, чтобы не оставались удалённые файлы.
$SUDO rm -rf "$APP_DIR/web"
$SUDO cp -r "$SRC_DIR/web" "$APP_DIR/web"

# VERSION приезжает в архиве релиза. При установке из git-клона его нет —
# собираем из тега, чтобы в Настройках было видно, что именно стоит.
FROM_RELEASE=0
if [ -f "$SRC_DIR/VERSION" ]; then
    $SUDO cp "$SRC_DIR/VERSION" "$APP_DIR/VERSION"
    FROM_RELEASE=1
elif [ -d "$SRC_DIR/.git" ] && command -v git >/dev/null 2>&1; then
    _tag=$(cd "$SRC_DIR" && git describe --tags --abbrev=0 2>/dev/null || true)
    if [ -n "$_tag" ]; then
        _date=$(cd "$SRC_DIR" && git log -1 --format=%cd --date=format:%Y-%m-%d "$_tag" 2>/dev/null || true)
        if [ -n "$_date" ]; then
            echo "$_tag $_date" | $SUDO tee "$APP_DIR/VERSION" > /dev/null
        fi
    fi
fi
# data/ (база и конфиг) при переустановке не трогаем, но логотип — часть
# приложения, его кладём/обновляем всегда (GUI ищет data/LOGO-1.png рядом
# с gui.py).
$SUDO mkdir -p "$APP_DIR/data" "$APP_DIR/USB_Backups"
# Здесь лежит закрытый ключ сертификата веб-панели.
$SUDO install -d -m 700 "$APP_DIR/data/web"
if ! command -v openssl >/dev/null 2>&1; then
    echo "ВНИМАНИЕ: openssl не найден. Веб-панель не создаст сертификат и не запустится,"
    echo "          пока не установлен openssl или не указан свой сертификат на станции."
fi
if [ -f "$SRC_DIR/data/LOGO-1.png" ]; then
    $SUDO cp "$SRC_DIR/data/LOGO-1.png" "$APP_DIR/data/LOGO-1.png"
else
    echo "ВНИМАНИЕ: $SRC_DIR/data/LOGO-1.png не найден — GUI покажет заглушку вместо логотипа"
fi

# --- 5. Systemd-сервис --------------------------------------------------------
echo "--- Настройка systemd-сервиса..."
$SUDO tee "/etc/systemd/system/$SERVICE_NAME.service" > /dev/null << EOF
[Unit]
Description=Astra USB Monitor (GUI, мониторинг USB работает внутри GUI)
After=multi-user.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/start_native.sh
# on-failure: парольный «Выход» из GUI завершает сервис с кодом 0, и systemd
# НЕ перезапускает его — иначе kiosk-выход был бы бессмысленным.
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
$SUDO systemctl daemon-reload
$SUDO systemctl enable "$SERVICE_NAME.service"
$SUDO systemctl restart "$SERVICE_NAME.service"

# --- 6б. Ярлык на рабочем столе ------------------------------------------------
# Ярлык «BestCam USB»: поднимает сервис после парольного выхода из GUI
# (systemctl start уже запущенный сервис не трогает; restart тут нельзя —
# убил бы копирование). Ничего не делает, если каталога рабочего стола нет.
# ASTRA_ROOT — префикс путей, ASTRA_DESKTOP_DIR — готовый каталог стола:
# в бою пустые/не заданы, в тестах ведут во временный каталог.
install_desktop_shortcut() {
    local root="${ASTRA_ROOT:-}"
    local desktop_dir="${ASTRA_DESKTOP_DIR:-}"
    if [ -z "$desktop_dir" ]; then
        local target_user="${SUDO_USER:-$(whoami)}"
        local user_home
        if [ "$target_user" = "root" ]; then
            user_home="$root/root"
        else
            user_home="$root/home/$target_user"
        fi
        local candidate
        for candidate in "$user_home/Desktop" "$user_home/Рабочий стол"; do
            if [ -d "$candidate" ]; then
                desktop_dir="$candidate"
                break
            fi
        done
        if [ -z "$desktop_dir" ] && command -v xdg-user-dir >/dev/null 2>&1; then
            desktop_dir="$(HOME="$user_home" xdg-user-dir DESKTOP 2>/dev/null || true)"
            [ "$desktop_dir" = "$user_home" ] && desktop_dir=""
        fi
    fi
    [ -n "$desktop_dir" ] && [ -d "$desktop_dir" ] || return 0

    local shortcut="$desktop_dir/BestCam-USB.desktop"
    # Имена зашиты буквально, а не из переменных скрипта: функция обязана
    # работать и отдельно от него (так её гоняют тесты).
    $SUDO tee "$shortcut" > /dev/null << EOF
[Desktop Entry]
Type=Application
Name=BestCam USB
Comment=Поднять интерфейс BestCam USB Backup Manager
Exec=pkexec systemctl start astra-usb-monitor
TryExec=pkexec
Icon=/opt/astra-usb-monitor/data/LOGO-1.png
Terminal=false
Categories=Utility;
EOF
    $SUDO chmod +x "$shortcut"
    # Установщик работает от root (перезапускает себя через sudo), поэтому
    # ярлык отдаём пользователю, а «доверенным» его отмечаем от его имени:
    # иначе рабочий стол Fly переспрашивает или отказывается запускать.
    if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
        $SUDO chown "$SUDO_USER": "$shortcut" 2>/dev/null || true
        if command -v gio >/dev/null 2>&1; then
            if command -v runuser >/dev/null 2>&1; then
                $SUDO runuser -u "$SUDO_USER" -- gio set "$shortcut" metadata::trusted true 2>/dev/null || true
            else
                $SUDO su -s /bin/sh "$SUDO_USER" -c "gio set '$shortcut' metadata::trusted true" 2>/dev/null || true
            fi
        fi
    fi
    echo "  ярлык на рабочем столе: $shortcut"
}

# --- 6. Ручное обновление -----------------------------------------------------
echo "--- Настройка обновления вручную и с флешки..."
$SUDO tee "/etc/systemd/system/astra-usb-update.service" > /dev/null << EOF
[Unit]
Description=Astra USB Monitor — проверка и установка обновлений с GitHub
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$APP_DIR
ExecStart=/usr/bin/python3 $APP_DIR/updater.py
Environment=PYTHONUNBUFFERED=1
EOF

if [ -e "/etc/systemd/system/astra-usb-update.timer" ] || [ -L "/etc/systemd/system/astra-usb-update.timer" ]; then
    $SUDO systemctl disable --now astra-usb-update.timer
    $SUDO rm -f "/etc/systemd/system/astra-usb-update.timer"
fi
$SUDO systemctl daemon-reload

# --- 7. Ярлык на рабочем столе ------------------------------------------------
echo "--- Ярлык на рабочем столе..."
install_desktop_shortcut

# Не рапортуем «Готово», пока служба не запустилась или не завершилась штатно.
sleep 3
if ! (cd "$APP_DIR" && $SUDO python3 -c 'import updater; raise SystemExit(0 if updater._service_healthy() else 1)'); then
    echo ""
    echo "ОШИБКА: сервис не запустился. Последние строки лога:"
    $SUDO journalctl -u "$SERVICE_NAME" -n 20 --no-pager 2>/dev/null || true
    echo ""
    echo "Соберите полную диагностику: sudo bash $SRC_DIR/diagnose.sh"
    exit 1
fi

echo ""
echo "=== Готово ==="
echo "Служба настроена. Интерфейс запускается в графической сессии."
echo "После штатного выхода откройте программу ярлыком BestCam USB."
echo "Мониторинг USB работает внутри GUI."
echo ""
echo "Статус:  systemctl status $SERVICE_NAME"
echo "Логи:    journalctl -u $SERVICE_NAME -f"
echo ""
echo "База и настройки: $APP_DIR/data"
echo "Папку назначения выбирайте в GUI на вкладке «Настройки» —"
echo "диски видны как в файловом менеджере, пробрасывать ничего не нужно."
echo "Новые USB-носители рабочий стол теперь не auto-mount'ит намеренно:"
echo "это защищает от двойного mount. Если нужно выбрать НОВЫЙ USB-диск как"
echo "диск назначения, сначала смонтируйте его вручную в файловом менеджере."
echo ""
if [ "$FROM_RELEASE" -ne 1 ]; then
    echo "ВНИМАНИЕ: установка не из релизного архива GitHub (файла VERSION в"
    echo "исходниках не было). Версия может не отображаться. Обновление"
    echo "запускается только вручную или с флешки через «Настройки»."
    echo ""
fi
echo "Удаление: systemctl disable --now $SERVICE_NAME"
