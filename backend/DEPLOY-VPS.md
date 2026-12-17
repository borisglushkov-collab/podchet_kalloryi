# Деплой backend на VPS (Timeweb)

## Быстрый деплой с Windows

```powershell
cd backend
.\deploy\deploy-to-vps.ps1
```

По умолчанию сервер: `root@5.42.111.122`

Перед деплоем убедитесь, что в `backend\.env` указан `CURSOR_API_KEY`.

## Проверка

```powershell
curl http://5.42.111.122/health
curl "http://5.42.111.122/api/search-food?query=омлет"
```

В приложении: **Настройки → Адрес сервера → `http://5.42.111.122`**

nginx проксирует порт **80** → uvicorn **8000** на localhost. Снаружи `:8000` в URL не нужен.

## Архив на GitHub

### Опубликовать (на ПК)

```powershell
cd backend
.\deploy\publish-github.ps1
```

При первом запуске: `gh auth login` (браузер).

Архив без секретов: `releases/podchet_backend_deploy.zip`

### Скачать на VPS из GitHub (консоль Timeweb)

```bash
# замените YOUR_GITHUB_USER на ваш логин
curl -fsSL -o /tmp/podchet_backend_deploy.zip \
  https://github.com/YOUR_GITHUB_USER/podchet_kalloriy/releases/download/v1.0.0-deploy/podchet_backend_deploy.zip

apt-get install -y unzip
mkdir -p /opt/podchet_kalloriy/backend
unzip -o /tmp/podchet_backend_deploy.zip -d /opt/podchet_kalloriy/backend
cd /opt/podchet_kalloriy/backend && bash deploy/install-vps.sh
nano .env   # CURSOR_API_KEY
systemctl restart podchet-kalloriy
```

Или: `bash deploy/deploy-from-github.sh YOUR_GITHUB_USER`

## Если SSH не работает (ручная загрузка zip)

1. Создайте архив на ПК:
   ```powershell
   cd backend
   .\deploy\pack-for-vps.ps1
   ```
   Файл: `podchet_backend_deploy.zip` в корне проекта.

2. Загрузите zip на VPS в `/tmp/` (SFTP или файловый менеджер Timeweb).

3. В **веб-консоли** Timeweb (root) выполните:

   ```bash
   apt-get update -qq && apt-get install -y unzip
   mkdir -p /opt/podchet_kalloriy/backend
   unzip -o /tmp/podchet_backend_deploy.zip -d /opt/podchet_kalloriy/backend
   cd /opt/podchet_kalloriy/backend
   bash deploy/install-vps.sh
   ```

4. Если ключ не скопировался — отредактируйте `.env`:
   ```bash
   nano /opt/podchet_kalloriy/backend/.env
   systemctl restart podchet-kalloriy
   ```

5. Проверка (должно быть `cursor_api_configured`):
   ```bash
   curl -s http://127.0.0.1/health
   ```

## Запись еды «Робот-питомец» в FatSecret

`POST /api/pet/food/log` больше не вызывает `food.create.v2`: на ключе Basic этот метод отвечает Error 10 (Unknown method), он только Premier. Дневник пишется через `foods.search` (метод `foods.search`, без `region` и `language` — на Basic это база US/English), `food.get.v2` и `food_entry.create`. Имя блюда уходит в `food_entry_name`. КБЖУ набираются из готовых продуктов. Если `measurement_description` порции — `g` или `ml`, `number_of_units` — это граммы, не доля от 100 г. Калории могут отличаться на несколько процентов; после записи ответ берёт фактические КБЖУ из `food_entries.get` (`logged_source`). Поле `deviation_percent` считает отклонение от присланных чисел. Если FatSecret отказывает, строка остаётся в журнале хаба. `dry_run: true` показывает точные параметры вызовов и не создаёт строку дневника.

## Токен «Робот-питомец» (PET_API_TOKEN)

Новые адреса `/api/pet/*` читают переменную `PET_API_TOKEN` из `backend/.env` на VPS.
Пока переменной нет или она пустая, эти адреса работают без заголовка — так деплой не ломает хаб.
Перед тем как приложению ходить на прод, задайте длинный случайный токен. Деплой сохраняет уже существующий `.env`.

```bash
# на VPS, файл не коммитится
nano /opt/podchet_kalloriy/backend/.env
```

Добавьте строку (значение сгенерируйте на сервере, не присылайте его в чат и не кладите в git):

```bash
PET_API_TOKEN=$(openssl rand -hex 32)
# впишите в .env: PET_API_TOKEN=<вывод команды>
systemctl restart podchet-kalloriy
```

Приложение шлёт тот же секрет в заголовке `X-Pet-Token`. Проверка без печати секрета:

```bash
curl -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1/api/pet/health
# 401, если PET_API_TOKEN задан и заголовка нет; 200, если переменная пустая
```

## Управление на сервере

```bash
systemctl status podchet-kalloriy
systemctl restart podchet-kalloriy
journalctl -u podchet-kalloriy -f
```

## HTTPS (опционально)

```bash
apt install certbot python3-certbot-nginx -y
certbot --nginx -d yourdomain.ru
```

В приложении: `https://yourdomain.ru`
