# Развёртывание нового кейса — generic-гайд

Коробочный продукт (`supportbot`): AI-ассистент первой линии поддержки в
мессенджере с эскалацией на оператора. Этот документ — последовательность
команд, чтобы поднять **новый кейс с нуля**. Как оно устроено внутри —
`platform_architecture.md`. Специфику кейса (чатфлоу, базу знаний, матрицу
эскалаций, ops-runbook деплоя) держите в `deployments/<кейс>/`.

## 0. Идентичность кейса

Выберите короткое имя кейса (`<кейс>`) = `STACK_NAME`: им именуются
Docker-проект, сеть и тома. Задайте **одинаковое** значение в трёх
env-файлах — `.env`, `chatwoot/.env`, `evolution/.env`. По умолчанию
(если не задавать) — `supportbot`.

> Перенос существующего деплоя: укажите `STACK_NAME=<старое-имя-проекта>`,
> чтобы Compose продолжил использовать существующие тома, а не создал пустые.

## Фаза A — коннектор + инбокс (без WhatsApp)

```powershell
# 1. venv + зависимости
python -m venv .venv
.venv\Scripts\python.exe -m pip install --only-binary=:all: -r fastapi\requirements-dev.txt

# 2. env-файлы
Copy-Item .env.example .env
Copy-Item chatwoot\.env.example chatwoot\.env
# Заполнить: STACK_NAME, DIFY_BASE_URL (https + /v1), DIFY_API_KEY,
# SECRET_KEY_BASE, POSTGRES_PASSWORD, REDIS_PASSWORD, TIMEZONE, рабочие часы.

# 3. Секреты (при необходимости)
.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(64))"   # SECRET_KEY_BASE
.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(16))"   # пароли

# 4. Корневой стек (создаёт сеть ${STACK_NAME}_net)
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build

# 5. Chatwoot
cd chatwoot
docker compose -f docker-compose.yml -f docker-compose.dev.yml run --rm rails bundle exec rails db:chatwoot_prepare
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
cd ..

# 6. В Chatwoot UI (http://localhost:3000): создать админа; Access Token →
#    в .env как CHATWOOT_API_TOKEN; Settings → Inboxes → Add Inbox → API.

# 7. Импортировать чатфлоу кейса (deployments/<кейс>/*.yml) в Dify;
#    скопировать API-ключ → .env как DIFY_API_KEY.

# 8. Поднять Agent Bot
docker compose -f chatwoot\docker-compose.yml -f chatwoot\docker-compose.dev.yml cp scripts\bootstrap_chatwoot_bot.rb rails:/tmp/bootstrap_bot.rb
docker compose -f chatwoot\docker-compose.yml -f chatwoot\docker-compose.dev.yml exec rails bundle exec rails runner /tmp/bootstrap_bot.rb
# Скопировать CHATWOOT_ACCOUNT_ID и BOT_HMAC_TOKEN в .env

# 9. Перезапустить коннектор
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --force-recreate fastapi

# 10. Smoke-тест
.venv\Scripts\python.exe scripts\diag_dify.py
docker compose logs fastapi --tail=40
```

## Фаза B — WhatsApp через Evolution API

Фаза A должна быть зелёной.

```powershell
# 1. env Evolution
Copy-Item evolution\.env.example evolution\.env
# Заполнить STACK_NAME, AUTHENTICATION_API_KEY, POSTGRES_PASSWORD, REDIS_PASSWORD.

# 2. Поднять Evolution
docker compose --env-file evolution\.env -f evolution\docker-compose.yml -f evolution\docker-compose.dev.yml up -d

# 3. Создать инстанс + QR (имя инстанса = EVOLUTION_INSTANCE_NAME)
.venv\Scripts\python.exe scripts\setup_evolution_instance.py
# На телефоне: WhatsApp → Связанные устройства → сканировать

# 4. Перепривязать бота к свежесозданному инбоксу
docker compose -f chatwoot\docker-compose.yml -f chatwoot\docker-compose.dev.yml cp scripts\bootstrap_chatwoot_bot.rb rails:/tmp/bootstrap_bot.rb
docker compose -f chatwoot\docker-compose.yml -f chatwoot\docker-compose.dev.yml exec rails bundle exec rails runner /tmp/bootstrap_bot.rb

# 5. E2E: написать с другого телефона на привязанный номер
docker compose logs fastapi --tail=0 --follow
```

## Дальше

- Наполнить `deployments/<кейс>/`: чатфлоу-yml, `knowledge_base.md`
  (по `docs/operator_knowledge_intake.md`) и `escalation_matrix.md`
  (по `docs/escalation_matrix.md`).
- Мониторинг: `scripts\setup_uptime_kuma.py` (идемпотентен).
- Тексты/языки уведомлений и таймзона — `fastapi/main.py` + env
  (см. `platform_architecture.md` §15 «Адаптация под свой кейс»).
```
