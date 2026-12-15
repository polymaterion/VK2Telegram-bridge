#!/bin/sh
# Виртуальный экран для Chromium: вход в ВК и обновление токена идут в окне, как у обычного пользователя.
set -e
N="${DISPLAY_NUM:-99}"
# после `docker restart` в слое контейнера остаются файлы блокировки прошлого Xvfb — иначе он не стартует
rm -f "/tmp/.X${N}-lock" "/tmp/.X11-unix/X${N}"
mkdir -p /tmp/.X11-unix
Xvfb ":${N}" -screen 0 1366x768x24 -nolisten tcp >/dev/null 2>&1 &
i=0
while [ ! -e "/tmp/.X11-unix/X${N}" ] && [ "$i" -lt 100 ]; do i=$((i + 1)); sleep 0.1; done
export DISPLAY=":${N}"
exec "$@"   # основной процесс получает сигналы остановки напрямую
