# Настройка переменных окружения

## Короткий чеклист: установка в проде через Docker

1. Подготовить сервер: установить `git`, `docker`, `docker compose` (или `docker-compose`).
2. Запустить первичную установку:
```bash
./scripts/install_prod.sh /opt/jira2excel main
```
3. Если скрипт создал `.env` и завершился - заполнить `.env` и повторить команду установки.
4. Проверить запуск:
```bash
./scripts/status_prod.sh /opt/jira2excel
docker compose -f docker-compose.prod.yml logs -f --tail=100
```
5. Обновлять прод через:
```bash
./scripts/update_prod.sh /opt/jira2excel main
```

## Создание файла .env

1. Скопируйте файл `env.example` в `.env`:
```bash
cp env.example .env
```

2. Отредактируйте `.env` файл, заполнив все необходимые параметры:

## Параметры конфигурации

### Mattermost настройки

- **MATTERMOST_URL** - URL вашего сервера Mattermost (например: https://chat.company.com)
- **MATTERMOST_TOKEN** - токен бота, который вы получите при создании бота в Mattermost
- **MATTERMOST_TEAM_ID** - ID команды в Mattermost (можно получить из URL или API)

### Jira настройки

- **JIRA_URL** - URL вашего сервера Jira (например: https://jira.company.local)

Учетные данные в `.env` не задаются: каждый пользователь подключается своим Personal Access Token (PAT) через бота.

### Настройки бота

- **BOT_NAME** - имя бота в Mattermost (по умолчанию: jira-timesheet-bot)
- **LOG_LEVEL** - уровень логирования (DEBUG, INFO, WARNING, ERROR)

## Получение токенов

### Mattermost Bot Token

1. Войдите в Mattermost как администратор
2. Перейдите в **System Console** → **Integrations** → **Bot Accounts**
3. Нажмите **Add Bot Account**
4. Заполните информацию о боте:
   - **Username**: jira-timesheet-bot
   - **Display Name**: Jira Timesheet Bot
   - **Description**: Бот для выгрузки трудозатрат из Jira
5. Скопируйте сгенерированный токен

### Personal Access Token в серверной Jira

Подключение к Jira идёт только по PAT. Логин и пароль не используются.

1. Войдите в серверную Jira
2. Откройте профиль (аватар справа сверху) → **Profile** / **Профиль**
3. Слева выберите **Personal Access Tokens** / **Персональные токены доступа**
4. Нажмите **Create token**, укажите имя и срок действия
5. Скопируйте токен и отправьте его боту командой `настройка` или `подключение`

**Важно:** Каждый пользователь бота настраивает подключение индивидуально. PAT хранится в зашифрованном виде.

### Team ID в Mattermost

Получить Team ID можно несколькими способами:

**Способ 1 - из URL:**
- Откройте Mattermost в браузере
- Посмотрите на URL: `https://your-mattermost.com/team-name/channels/channel-name`
- `team-name` и есть Team ID

**Способ 2 - через API:**
```bash
curl -H "Authorization: Bearer YOUR_BOT_TOKEN" \
  https://your-mattermost.com/api/v4/teams
```

## Пример заполненного .env файла

```env
# Mattermost настройки
MATTERMOST_URL=https://chat.mycompany.com
MATTERMOST_TOKEN=your_mattermost_bot_token_here
MATTERMOST_TEAM_ID=myteam

# Jira настройки (только URL, каждый пользователь подключается своим PAT)
JIRA_URL=https://jira.mycompany.local

# Настройки бота
BOT_NAME=jira-timesheet-bot
LOG_LEVEL=INFO
```

## Индивидуальная аутентификация

**Важно:** Начиная с этой версии каждый пользователь подключается к Jira под своим собственным аккаунтом.

### Преимущества:
- Каждый пользователь видит только свои доступные проекты
- Повышенная безопасность - нет общих учетных данных
- Соответствие корпоративным политикам безопасности
- Учетные данные хранятся в зашифрованном виде

### Первое использование:
1. Пользователь отправляет боту команду `настройка` или `подключение`
2. Бот объясняет, как создать PAT в серверной Jira
3. Пользователь отправляет Personal Access Token
4. Бот проверяет подключение и сохраняет токен в зашифрованном виде

## Проверка настроек

После заполнения `.env` файла, запустите бота:

```bash
python main.py
```

Если настройки правильные, вы увидите в логах:
```
INFO - Конфигурация проверена успешно
INFO - Успешно подключились к Mattermost
INFO - Успешно подключились к Jira
INFO - Бот успешно запущен и готов к работе
``` 