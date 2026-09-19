# Деплой game_py на VPS

## Что делает скрипт

Скрипт идемпотентный — повторный запуск НЕ переустанавливает уже готовое
(Node.js, venv, node_modules и т.д. пропускаются).

Команды:
- `bash deploy.sh` — полный деплой (всё с нуля, можно перезапускать сколько угодно)
- `bash deploy.sh build` — только пересобрать фронт и перезапустить сервисы
- `bash deploy.sh restart` — просто перезапустить сервисы (бэкенд + nginx)

Полный деплой:
1. Обновляет систему, ставит Python, nginx, Node.js
2. Клонирует репозиторий (если ещё нет)
3. Создаёт виртуальное окружение и ставит Python-зависимости
4. Ставит npm-зависимости и собирает фронтенд (`npm run build`)
5. Инициализирует базу данных (создаёт таблицы)
6. Ставит systemd-сервис `game_py` (бэкенд на gunicorn, порт 5001)
7. Настраивает nginx (статику фронта + reverse-proxy на бэкенд + WebSocket)
8. Открывает порты 22, 80 (и 443 при наличии домена) в firewall
9. Проверяет что всё работает

## Как запустить

### 1. Скопируйте файлы на VPS

Подключитесь к VPS через Termius (SSH). Скопируйте проект на сервер одним из способов:

**Через git** (репозиторий уже на GitHub):
```bash
git clone https://github.com/Zivi793150/game.git
cd game
```

**Или вручную** — загрузите файлы проекта на сервер (например, в `/var/www/game_py/`).

### 2. Запустите скрипт деплоя

Скрипт можно запускать из корня проекта (где лежит `main.py`) или из папки `deploy`:

```bash
# Вариант А: из корня проекта (рекомендуется)
bash deploy/deploy.sh

# Вариант Б: из папки deploy
cd deploy
bash deploy.sh
```

Скрипт сам определит, где находится проект, установит Node.js (npm), соберёт фронт, настроит бэкенд, nginx и firewall. Работает и от root, и от обычного пользователя.

### 3. Откройте в браузере

```
http://<IP-вашего-VPS>
```

---

## Привязка домена admiral-igra.ru (пошагово)

> Проект уже работает по IP. Чтобы повесить на домен admiral-igra.ru — следуйте шагам ниже.

### Шаг 1. Привяжите DNS (домен куплен на BeGet)

1. Домен **admiral-igra.ru** уже зарегистрирован и куплен на **BeGet**.
2. Зайдите в панель BeGet → нужный домен → раздел **DNS** (безопасные/внешние NS).
   Если домен на DNS BeGet, добавьте там **A-записи**, указывающие на IP вашего VPS:
   - Для типа `A` в поле «Имя/Host» с пустым поддоменом (или `@`) и для поддомена `www`.
3. В панели управления DNS (доп. поле) при необходимости укажите A-записи:

| Тип | Имя/Host | Значение (Value) |
|-----|----------|------------------|
| A   | `@`      | `<IP-вашего-VPS>` |
| A   | `www`    | `<IP-вашего-VPS>` |

Узнать IP сервера: `curl -s ifconfig.me` (на сервере) или посмотрите в панели VPS-провайдера.

4. Подождите, пока DNS распространится (обычно от нескольких минут до 24 часов). Проверить:
   ```bash
   nslookup admiral-igra.ru
   nslookup www.admiral-igra.ru
   ```
   Оба должны вернуть ваш IP.

> ⚠️ HTTPS (шаг 3) сработает ТОЛЬКО когда DNS уже указывает на сервер.

### Шаг 2. Передеплойте проект с доменом

На VPS, в папке проекта, запустите полный деплой, передав домен через переменную окружения:

```bash
cd ~/game_py
# подтянуть последние изменения скрипта (если репозиторий клонирован через git)
git pull origin main

# полный деплой с привязкой домена
DOMAIN=admiral-igra.ru bash deploy/deploy.sh
```

Что сделает скрипт:
- Впишет в nginx `server_name admiral-igra.ru www.admiral-igra.ru;`
- Откроет порт **443** в firewall
- Включит **Secure-cookie** (`SESSION_COOKIE_SECURE=true`) — нужно для HTTPS

Проверьте, что сайт открывается по домену (пока по HTTP):
```
http://admiral-igra.ru
```

> Если сайт не открывается по домену — проверьте, что DNS уже указывает на IP (Шаг 1).

### Шаг 3. Включите HTTPS (SSL-сертификат через Let's Encrypt)

На VPS установите certbot и выпустите сертификат для домена:

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d admiral-igra.ru -d www.admiral-igra.ru
```

По запросу выберите редирект HTTP → HTTPS (**2: Redirect**).

certbot автоматически:
- Добавит блок `listen 443 ssl` в nginx-конфиг `game_py`
- Создаст редирект с `http://` на `https://`
- Настроит автоматическое продление сертификата

Проверьте продление (Let's Encrypt валиден 90 дней):
```bash
sudo certbot renew --dry-run
```

> Если `www` не нужен — выпускайте сертификат только для `admiral-igra.ru`:
> `sudo certbot --nginx -d admiral-igra.ru`

### Шаг 4. Проверьте работу

Откройте в браузере:
```
https://admiral-igra.ru
```
- Должен открыться сайт, в адресной строке — замок (HTTPS).
- Войдите/зарегистрируйтесь и проверьте бой (WebSocket работает через `/socket.io/`).

---

## Обновление после изменений в коде

```bash
cd ~/game_py
git pull origin main
bash deploy/deploy.sh build   # пересобрать фронт и перезапустить
```
Либо, если просто перезапустить сервисы без пересборки:
```bash
bash deploy/deploy.sh restart
```

> ⚠️ `build` и `restart` НЕ перезаписывают nginx-конфиг, поэтому настройка домена и HTTPS сохраняется.

---

## Что если что-то пошло не так

### Проверить статус бэкенда
```bash
sudo systemctl status game_py
```

### Посмотреть логи бэкенда
```bash
sudo journalctl -u game_py -f
```

### Перезапустить бэкенд
```bash
sudo systemctl restart game_py
```

### Проверить nginx
```bash
sudo nginx -t
sudo systemctl status nginx
```

### Перезапустить nginx
```bash
sudo systemctl restart nginx
```

---

## Важные замечания

### Деплой по IP (без домена)
- Работает на HTTP (порт 80)
- Cookie сессий: `SameSite=Lax`, `Secure=false` — корректно для HTTP
- Фронт и бэк на одном домене (same-origin) — CORS не нужен

### С HTTPS (домен)
- Скрипт включает `SESSION_COOKIE_SECURE=true` (Secure-cookie для HTTPS)
- Бэкенд уже умеет читать эту переменную (`SESSION_COOKIE_SECURE` в `main.py`)

### Секретный ключ
Скрипт генерирует случайный `SECRET_KEY` при установке. Если нужно поменять вручную:
```bash
sudo nano /etc/systemd/system/game_py.service
# поменяйте SECRET_KEY
sudo systemctl daemon-reload
sudo systemctl restart game_py
```

### База данных
- SQLite файл `users.db` создаётся автоматически в `~/game_py/`
- При обновлении кода база сохраняется (не удаляется)

---

## Архитектура

```
Браузер → nginx (порт 80 / 443)
              ├── / (статика) → frontend/dist (собранный Vite)
              ├── /api, /login, /battle и т.д. → gunicorn (127.0.0.1:5001)
              └── /socket.io/ (WebSocket) → gunicorn (127.0.0.1:5001)
```

- **Бэкенд**: Flask + SocketIO, запускается через gunicorn с gthread worker
- **Фронтенд**: React/Vite, собирается в `frontend/dist`
- **WebSocket**: для realtime-обновлений боя (socket.io)