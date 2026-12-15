FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app
COPY requirements.txt .
# libatomic1 нужен встроенному в Playwright Node.js: без него `playwright install` падает
# с «libatomic.so.1: cannot open shared object file» (код 127) ещё до установки браузера.
# Затем: Chromium с системными библиотеками + Xvfb/x11vnc (виртуальный экран и вход в ВК через VNC).
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 xvfb x11vnc \
 && pip install -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY app ./app
RUN chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "-m", "app.main"]
