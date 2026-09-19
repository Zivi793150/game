#!/bin/bash
# =============================================================================
# Скрипт деплоя game_py на Ubuntu VPS
#
# Использование:
#   bash deploy.sh            — Полный деплой (всё с нуля, идемпотентно)
#   bash deploy.sh build      — Только пересобрать фронт и перезапустить сервисы
#   bash deploy.sh restart    — Только перезапустить сервисы (бэкенд + nginx)
#
# Домен:
#   DOMAIN=admiral-igra.ru bash deploy.sh   — полный деплой с привязкой домена
#   (впишет домен в nginx, откроет порт 443, включит Secure-cookie для HTTPS)
#
# Если DOMAIN не задан при полном деплое, скрипт попробует восстановить домен
# из уже существующего nginx-конфига (чтобы не сбросить настройку при
# повторном деплое с уже настроенным HTTPS).
#
# Скрипт идемпотентный: повторный запуск НЕ переустанавливает то, что уже есть
# (Node.js, npm, venv, node_modules и т.д. пропускаются).
# =============================================================================
set -e

# Параметры
ACTION="${1:-deploy}"

# Домен из окружения (необязательно)
DOMAIN="${DOMAIN:-}"

# Если запущены от root — sudo не нужен
if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    SUDO="sudo"
fi

# -----------------------------------------------------------------------------
# Быстрые действия (build / restart)
# -----------------------------------------------------------------------------
if [ "$ACTION" = "restart" ]; then
    echo "Перезапуск сервисов..."
    $SUDO systemctl restart game_py
    $SUDO systemctl restart nginx
    echo "✅ Готово. Бэкенд и nginx перезапущены."
    exit 0
fi

# Определяем директорию проекта (для всех действий)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$SCRIPT_DIR/main.py" ]; then
    PROJECT_DIR="$SCRIPT_DIR"
elif [ -f "main.py" ]; then
    PROJECT_DIR="$(pwd)"
elif [ -d "$HOME/game_py" ]; then
    PROJECT_DIR="$HOME/game_py"
else
    PROJECT_DIR="$SCRIPT_DIR"
fi
cd "$PROJECT_DIR"
echo "Проект: $PROJECT_DIR"

# -----------------------------------------------------------------------------
# Вспомогательная функция: определить домен (из окружения или из конфига)
# -----------------------------------------------------------------------------
detect_domain() {
    if [ -n "$DOMAIN" ]; then
        echo "$DOMAIN"
        return 0
    fi
    if [ -f /etc/nginx/sites-available/game_py ]; then
        # Берём первый server_name (если это не заглушка "_")
        local sn
        sn=$($SUDO grep -oP 'server_name\s+\K[^;]+' /etc/nginx/sites-available/game_py 2>/dev/null | head -1 | tr -d ' ')
        if [ -n "$sn" ] && [ "$sn" != "_" ]; then
            # Если там указано несколько (домен + www), берём первый
            echo "$sn" | cut -d' ' -f1
            return 0
        fi
    fi
    echo ""
}

# Резолвим домен для этого запуска (для build/restart просто используем текущий)
RESOLVED_DOMAIN="$(detect_domain)"

if [ "$ACTION" = "build" ]; then
    echo "Пересборка фронтенда и перезапуск..."
    cd "$PROJECT_DIR/frontend"
    # Всегда выполняем npm install: это гарантирует, что новые зависимости из
    # package.json (например socket.io-client) установятся даже если node_modules
    # уже существует (раньше пропускали и сборка падала с "failed to resolve import").
    # npm install идемпотентен и быстр, если всё уже установлено.
    npm install
    export VITE_API_URL=""
    npm run build
    cd "$PROJECT_DIR"
    # Инициализация БД (на случай новых таблиц)
    if [ -f ".venv/bin/python" ]; then
        .venv/bin/python -c "import main; main.init_db()" || true
    fi
    $SUDO systemctl restart game_py
    $SUDO systemctl restart nginx
    echo "✅ Готово. Фронт пересобран, сервисы перезапущены."
    exit 0
fi

# -----------------------------------------------------------------------------
# ПОЛНЫЙ ДЕПЛОЙ
# -----------------------------------------------------------------------------
echo "=============================================="
echo "  Полный деплой game_py на VPS"
echo "=============================================="

# --- 1. Обновление системы и установка базовых пакетов (идемпотентно) ---
echo "[1/8] Проверка системы и базовых пакетов..."
$SUDO apt-get update -y >/dev/null 2>&1 || true
$SUDO apt-get install -y python3 python3-venv python3-pip nginx git curl ca-certificates

# --- 2. Установка Node.js (ставим ТОЛЬКО если не установлен) ---
echo "[2/8] Проверка Node.js..."
if ! command -v node >/dev/null 2>&1; then
    echo "  Устанавливаю Node.js 20 LTS..."
    if [ -n "$SUDO" ]; then
        curl -fsSL https://deb.nodesource.com/setup_20.x | $SUDO -E bash -
    else
        curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
    fi
    $SUDO apt-get install -y nodejs
else
    echo "  Node.js уже установлен: $(node -v) (пропускаем)"
fi

# --- 3. Клонирование проекта (если ещё нет) ---
if [ ! -f "$PROJECT_DIR/main.py" ]; then
    echo "[3/8] Клонирование репозитория..."
    git clone https://github.com/Zivi793150/game.git "$PROJECT_DIR"
else
    echo "[3/8] Проект уже на месте (пропускаем клонирование)"
fi
cd "$PROJECT_DIR"

# --- 4. Python-зависимости (venv создаётся один раз) ---
echo "[4/8] Установка Python-зависимостей..."
if [ ! -d ".venv" ]; then
    echo "  Создаю виртуальное окружение..."
    python3 -m venv .venv
else
    echo "  Виртуальное окружение уже есть (пропускаем создание)"
fi
source .venv/bin/activate
pip install --upgrade pip >/dev/null 2>&1 || true
pip install -r requirements.txt

# --- 5. Фронтенд (сборка всегда) ---
echo "[5/8] Установка и сборка фронтенда..."
cd "$PROJECT_DIR/frontend"
# Всегда выполняем npm install: гарантирует установку новых зависимостей из
# package.json (например socket.io-client) даже если node_modules уже существует.
# npm install идемпотентен и быстр, если всё уже установлено.
echo "  Устанавливаю/обновляю npm-зависимости..."
npm install
export VITE_API_URL=""
npm run build

cd "$PROJECT_DIR"

# --- 6. Инициализация БД ---
echo "[6/8] Инициализация базы данных..."
.venv/bin/python -c "import main; main.init_db()" || echo "  (БД уже готова, продолжаем)"

# --- 7. systemd unit ---
echo "[7/8] Установка systemd unit..."
RUN_USER="$(whoami)"
SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")

# Если unit уже существует — сохраняем текущий SECRET_KEY (не сбрасываем сессии)
if [ -f /etc/systemd/system/game_py.service ]; then
    OLD_SECRET=$(grep 'SECRET_KEY=' /etc/systemd/system/game_py.service | head -1 | cut -d= -f2)
    [ -n "$OLD_SECRET" ] && SECRET="$OLD_SECRET"
fi

# Включаем Secure-cookie ТОЛЬКО если используется HTTPS (есть домен)
SECURE_COOKIE_LINE=""
if [ -n "$RESOLVED_DOMAIN" ]; then
    SECURE_COOKIE_LINE="
Environment=SESSION_COOKIE_SECURE=true"
fi

cat > /tmp/game_py.service << EOF
[Unit]
Description=game_py (Flask via Gunicorn)
After=network.target

[Service]
User=$RUN_USER
Group=$RUN_USER
WorkingDirectory=$PROJECT_DIR
Environment=FLASK_ENV=production
Environment=SECRET_KEY=$SECRET$SECURE_COOKIE_LINE
ExecStart=$PROJECT_DIR/.venv/bin/gunicorn -w 1 -k gthread -b 127.0.0.1:5001 main:app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

$SUDO cp /tmp/game_py.service /etc/systemd/system/game_py.service
$SUDO systemctl daemon-reload
$SUDO systemctl enable game_py
$SUDO systemctl restart game_py
echo "  systemd unit установлен и запущен"

# --- 8. nginx конфиг ---
echo "[8/8] Установка nginx конфига..."

# Формируем server_name: либо домен (+www), либо заглушка "_"
if [ -n "$RESOLVED_DOMAIN" ]; then
    SERVER_NAME="$RESOLVED_DOMAIN www.$RESOLVED_DOMAIN"
    echo "  Домен в nginx: $SERVER_NAME"
else
    SERVER_NAME="_"
    echo "  Домен не задан, nginx слушает любой IP/домен (сервер_name: _)"
fi

cat > /tmp/game_py_nginx << EOF
server {
    listen 80;
    server_name $SERVER_NAME;

    client_max_body_size 20M;

    root $PROJECT_DIR/frontend/dist;
    index index.html;

    location / {
        try_files \$uri \$uri/ /index.html;
    }

    location /assets/ {
        expires 30d;
        add_header Cache-Control "public, immutable";
    }

    location ~ ^/(api|login|register|logout|menu|stats|find_random|start_search|stop_search|online_players|heartbeat|ping|check_game|play_friend|check_opponent|leave_game|setup_done|check_setup_done|save_ships|auto_setup|battle|lobby|create_private_room|notify_opponent_joined|chat|invite|search|timer|pause|game)/ {
        proxy_pass http://127.0.0.1:5001;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    location /socket.io/ {
        proxy_pass http://127.0.0.1:5001;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
    }
}
EOF

$SUDO cp /tmp/game_py_nginx /etc/nginx/sites-available/game_py
$SUDO rm -f /etc/nginx/sites-enabled/default
$SUDO ln -sf /etc/nginx/sites-available/game_py /etc/nginx/sites-enabled/game_py
$SUDO nginx -t
$SUDO systemctl restart nginx
echo "  nginx настроен и перезапущен"

# --- 9. Firewall ---
echo "[9/9] Настройка firewall..."
$SUDO ufw allow 22/tcp >/dev/null 2>&1 || true
$SUDO ufw allow 80/tcp >/dev/null 2>&1 || true
$SUDO ufw allow 443/tcp >/dev/null 2>&1 || true   # HTTPS (нужен при наличии домена)
$SUDO ufw --force enable >/dev/null 2>&1 || true
echo "  Firewall настроен (22, 80 и 443 порты открыты)"

# --- Проверка ---
echo ""
echo "=============================================="
echo "  Проверка статуса:"
echo "=============================================="
systemctl status game_py --no-pager | head -8 || true
echo ""
echo "  Проверка HTTP-ответа:"
curl -s -o /dev/null -w "  HTTP статус: %{http_code}\n" http://127.0.0.1/ || echo "  Ошибка: сервер не отвечает"
echo ""
echo "=============================================="
echo "  ✅ Деплой завершён!"
IP=$(curl -s ifconfig.me)
echo "  IP сервера: $IP"
if [ -n "$RESOLVED_DOMAIN" ]; then
    echo "  Домен: $RESOLVED_DOMAIN (HTTP). Для HTTPS выполните certbot (см. deploy/README.md)."
    echo "  Откройте в браузере: http://$RESOLVED_DOMAIN"
else
    echo "  Откройте в браузере: http://$IP"
fi
echo ""
echo "  Быстрые команды:"
echo "    bash deploy/deploy.sh build     # пересобрать фронт и перезапустить"
echo "    bash deploy/deploy.sh restart   # просто перезапустить сервисы"
echo "=============================================="