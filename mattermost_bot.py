import asyncio
import json
import logging
import ssl
import time
from datetime import datetime
from threading import Event

import requests as _requests_mod
import urllib3
from mattermostdriver import Driver
from requests.adapters import HTTPAdapter

from config import Config
from date_parser import DateParser
from excel_generator import ExcelGenerator
from jira_client import JiraClient
from user_auth import UserAuthManager

# Отключаем SSL предупреждения для production среды
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

PAT_SETUP_INSTRUCTIONS = """
Подключение к **серверной Jira** выполняется по Personal Access Token (PAT).
Логин и пароль больше не используются.

**Как создать PAT:**
1. В Jira откройте профиль (аватар справа сверху) → **Profile** / **Профиль**
2. Слева выберите **Personal Access Tokens** / **Персональные токены доступа**
3. Нажмите **Create token**, укажите имя и срок действия
4. Скопируйте токен — он показывается только один раз
""".strip()

PAT_REAUTH_MESSAGE = f"""
🔐 **Нужно заново подключить Jira**

Авторизация по логину и паролю больше не поддерживается. Сохранённые подключения сброшены.

Напишите `настройка` или `подключение` и отправьте Personal Access Token (PAT).

{PAT_SETUP_INSTRUCTIONS}
""".strip()

# Точные команды бота: пока бот ждёт PAT, только они не считаются токеном
BOT_COMMANDS = {
    "помощь",
    "help",
    "команды",
    "настройка",
    "подключение",
    "авторизация",
    "проекты",
    "список проектов",
    "отчет",
    "трудозатраты",
    "сброс",
    "очистить",
}


class _StandardSSLAdapter(HTTPAdapter):
    """HTTPAdapter, использующий стандартный SSL-контекст Python вместо
    кастомного urllib3-контекста, который вызывает таймаут SSL-хендшейка
    с некоторыми реверс-прокси (например, nginx с HTTP/2)."""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        if not Config.MATTERMOST_SSL_VERIFY:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        kwargs["ssl_context"] = ctx
        super().init_poolmanager(*args, **kwargs)


# Глобальная сессия с правильным SSL для всех запросов к Mattermost
_mm_session = _requests_mod.Session()
_mm_session.mount("https://", _StandardSSLAdapter())


class MattermostBot:
    """Бот для Mattermost с интеграцией Jira"""

    def __init__(self):
        """Инициализация бота"""
        self._stop_event = Event()
        self._connected = False

        self.driver = self._create_driver()
        self.excel_generator = ExcelGenerator()
        self.user_auth = (
            UserAuthManager()
        )  # Управление индивидуальными учетными данными
        self.date_parser = DateParser()  # Парсер дат в свободном формате
        self.loop = None  # Будет установлен в connect()

    def _create_driver(self) -> Driver:
        """Создание нового Mattermost Driver."""
        # Правильная очистка URL от протокола
        clean_url = Config.MATTERMOST_URL if Config.MATTERMOST_URL else ""
        if clean_url.startswith("https://"):
            clean_url = clean_url[8:]  # Удаляем 'https://'
        elif clean_url.startswith("http://"):
            clean_url = clean_url[7:]  # Удаляем 'http://'

        driver = Driver(
            {
                "url": clean_url,
                "token": Config.MATTERMOST_TOKEN,
                "scheme": "https",
                "port": 443,
                "basepath": "/api/v4",
                "verify": Config.MATTERMOST_SSL_VERIFY,
                "request_timeout": Config.MATTERMOST_REQUEST_TIMEOUT,
                "websocket_kw_args": {
                    "sslopt": (
                        {"cert_reqs": None} if not Config.MATTERMOST_SSL_VERIFY else {}
                    )
                },
            }
        )

        self._patch_driver_ssl(driver)
        return driver

    @staticmethod
    def _patch_driver_ssl(driver):
        """Подменяем HTTP-вызовы драйвера на сессию со стандартным SSL-контекстом.

        mattermostdriver использует requests.get/post/… напрямую; urllib3 создаёт
        собственный SSL-контекст, несовместимый с некоторыми реверс-прокси.
        """
        import mattermostdriver.client as _mc

        _mc.requests = _mm_session

    async def connect(self):
        """Подключение к Mattermost"""
        # Сохраняем текущий event loop
        self.loop = asyncio.get_event_loop()

        attempts = max(1, Config.MATTERMOST_CONNECT_RETRIES)
        base_delay = max(1, Config.MATTERMOST_CONNECT_RETRY_DELAY)

        last_error = None
        for attempt in range(1, attempts + 1):
            try:
                # Создаем fresh session для каждой попытки: помогает при SSL EOF
                self.driver = self._create_driver()
                self.driver.login()
                # Получаем информацию о боте.
                # get_user("me") обычно стабильнее, чем поиск по username.
                self.bot_user = self.driver.users.get_user("me")
                if not self.bot_user:
                    self.bot_user = self.driver.users.get_user_by_username(
                        Config.BOT_NAME
                    )

                logger.info(f"Бот запущен как: {self.bot_user['username']}")
                self._connected = True
                logger.info("Успешно подключились к Mattermost")

                # Проверяем доступность существующих DM каналов
                await self._verify_dm_channels()
                self._notify_legacy_users_about_pat()
                return
            except Exception as e:
                last_error = e
                logger.warning(
                    f"Подключение к Mattermost не удалось (попытка {attempt}/{attempts}): {e}"
                )
                if attempt < attempts:
                    delay = base_delay * attempt
                    logger.info(f"Повтор подключения через {delay} сек...")
                    self._sleep_with_stop(delay)

        logger.error(f"Ошибка подключения к Mattermost: {last_error}")
        raise last_error

    def start_listening(self):
        """Запуск прослушивания сообщений"""
        self._stop_event.clear()

        if Config.MATTERMOST_USE_WEBSOCKET:
            try:
                logger.info("Запускаем WebSocket соединение...")
                # Запускаем WebSocket синхронно
                self.driver.init_websocket(event_handler=self.handle_event)
                logger.info("WebSocket соединение завершено")
            except Exception as e:
                logger.error(f"Ошибка в WebSocket соединении: {e}")
                logger.info("Переключаемся на HTTP polling режим...")
                self.start_http_polling()
        else:
            logger.info("Запускаем HTTP polling режим (WebSocket отключен)...")
            self.start_http_polling()

    def start_http_polling(self):
        """HTTP polling для получения сообщений"""
        logger.info("Начинаем HTTP polling для получения сообщений...")
        logger.info("🔍 Бот готов к поиску новых DM каналов и сообщений")

        last_check = int(time.time() * 1000)  # Миллисекунды
        dm_channels_cache = set()  # Кэш найденных DM каналов
        dm_channels = []
        last_channels_refresh = 0.0
        channels_refresh_interval_sec = 60.0

        team_id = Config.MATTERMOST_TEAM_ID
        if not team_id:
            logger.warning(
                "MATTERMOST_TEAM_ID не задан. Будет использовано автоопределение команды."
            )

        while not self._stop_event.is_set():
            try:
                current_time = int(time.time() * 1000)
                logger.debug(f"Проверка новых сообщений в {current_time}")

                # Получаем все DM каналы, где участвует бот
                try:
                    now = time.time()
                    should_refresh_channels = (
                        not dm_channels
                        or (now - last_channels_refresh)
                        >= channels_refresh_interval_sec
                    )

                    if should_refresh_channels:
                        if not team_id:
                            teams = self.driver.teams.get_user_teams(
                                self.bot_user["id"]
                            )
                            if teams:
                                team_id = teams[0]["id"]
                                logger.info(
                                    f"Автоматически определен team_id для polling: {team_id}"
                                )
                            else:
                                logger.warning("Не найдено команд для пользователя")
                                self._sleep_with_stop(5)
                                continue

                        all_channels = self.driver.channels.get_channels_for_user(
                            self.bot_user["id"], team_id
                        )
                        # Фильтруем только DM каналы (тип 'D')
                        dm_channels = [
                            ch for ch in all_channels if ch.get("type") == "D"
                        ]
                        last_channels_refresh = now

                    # Логируем найденные каналы
                    current_dm_ids = {ch["id"] for ch in dm_channels}
                    new_channels = current_dm_ids - dm_channels_cache

                    if new_channels:
                        logger.info(
                            f"🆕 Обнаружено новых DM каналов: {len(new_channels)}"
                        )
                        for channel_id in new_channels:
                            logger.info(f"   Новый DM канал: {channel_id}")
                        dm_channels_cache.update(new_channels)

                    logger.debug(f"Мониторим {len(dm_channels)} DM каналов...")

                    # Проверяем каждый DM канал на новые сообщения
                    for channel in dm_channels:
                        channel_id = channel["id"]

                        try:
                            # Получаем последние посты в канале
                            posts_response = self.driver.posts.get_posts_for_channel(
                                channel_id
                            )

                            if posts_response and "posts" in posts_response:
                                posts = posts_response["posts"]

                                for post_id, post in posts.items():
                                    post_time = int(post["create_at"])

                                    # Проверяем новые посты
                                    if post_time > last_check:
                                        user_id = post.get("user_id")
                                        message = post.get("message", "")

                                        # Игнорируем сообщения от бота
                                        if user_id != self.bot_user["id"]:
                                            preview = self._message_preview(
                                                message, user_id, 100
                                            )
                                            logger.info(
                                                f"🔥 НОВОЕ СООБЩЕНИЕ! От пользователя {user_id} в канале {channel_id}: {preview}"
                                            )

                                            # Обрабатываем команду
                                            self.handle_message_sync(
                                                message, channel_id, user_id
                                            )

                        except Exception as e:
                            # Проверяем на ошибку авторизации
                            if (
                                "неверная или истекшая сессия" in str(e).lower()
                                or "unauthorized" in str(e).lower()
                            ):
                                logger.warning(
                                    "🔄 Переподключаемся из-за истекшей сессии..."
                                )
                                try:
                                    self.driver.login()
                                    logger.info("✅ Переподключение успешно")
                                except Exception as reconnect_error:
                                    logger.error(
                                        f"❌ Ошибка переподключения: {reconnect_error}"
                                    )
                            else:
                                logger.debug(
                                    f"Ошибка проверки канала {channel_id}: {e}"
                                )

                    # Проверяем подключение к боту
                    bot_info = self.driver.users.get_user(self.bot_user["id"])
                    logger.debug(
                        f"Статус бота: {bot_info.get('username', 'unknown')} - активен"
                    )

                except Exception as e:
                    # Проверяем на ошибку авторизации
                    if (
                        "неверная или истекшая сессия" in str(e).lower()
                        or "unauthorized" in str(e).lower()
                    ):
                        logger.warning("🔄 Переподключаемся из-за истекшей сессии...")
                        try:
                            self.driver.login()
                            logger.info("✅ Переподключение успешно")
                        except Exception as reconnect_error:
                            logger.error(
                                f"❌ Ошибка переподключения: {reconnect_error}"
                            )
                    else:
                        logger.error(f"Ошибка получения DM каналов: {e}")

                last_check = current_time

                # Пауза между проверками
                self._sleep_with_stop(10)

            except KeyboardInterrupt:
                logger.info("Получен сигнал остановки HTTP polling")
                break
            except Exception as e:
                logger.error(f"Ошибка в HTTP polling: {e}")
                self._sleep_with_stop(15)  # Пауза при ошибке

    def request_stop(self):
        """Запрос на остановку фоновых циклов бота."""
        self._stop_event.set()

    def _sleep_with_stop(self, seconds: int):
        """Прерываемый сон для быстрого graceful shutdown."""
        end_time = time.time() + max(0, seconds)
        while time.time() < end_time:
            if self._stop_event.is_set():
                break
            time.sleep(0.2)

    def handle_post_sync(self, post):
        """Синхронная обработка поста из HTTP polling"""
        try:
            logger.debug(f"Обрабатываем пост: {post.get('id', 'unknown')}")

            # Игнорируем сообщения от самого бота
            if post.get("user_id") == self.bot_user["id"]:
                logger.debug("Игнорируем сообщение от самого бота")
                return

            # Обрабатываем только прямые сообщения боту
            message = post.get("message", "").strip()
            channel_id = post.get("channel_id")
            user_id = post.get("user_id")

            logger.info(
                f"Пост от пользователя {user_id}: {self._message_preview(message, user_id)} в канале {channel_id}"
            )

            # Проверяем что это прямое сообщение
            if self._is_direct_message(channel_id):
                logger.info(f"Обрабатываем DM сообщение от пользователя {user_id}")
                self.handle_message_sync(message, channel_id, user_id)
            else:
                logger.debug(f"Канал {channel_id} не является прямым сообщением")

        except Exception as e:
            logger.error(f"Ошибка обработки поста: {e}")

    def handle_event(self, event):
        """Обработка событий из Mattermost"""
        try:
            event_type = event.get("event")

            # Обрабатываем создание новых DM каналов
            if event_type == "channel_created":
                self._handle_channel_created_sync(event)

            # Обрабатываем сообщения
            elif event_type == "posted":
                post = json.loads(event["data"]["post"])

                # Игнорируем сообщения от самого бота
                if post.get("user_id") == self.bot_user["id"]:
                    return

                # Обрабатываем только прямые сообщения боту
                message = post.get("message", "").strip()
                channel_id = post.get("channel_id")
                user_id = post.get("user_id")

                # Проверяем что это прямое сообщение
                if self._is_direct_message(channel_id):
                    logger.info(
                        f"🔥 WEBSOCKET: Получено сообщение от пользователя {user_id} в канале {channel_id}"
                    )
                    self.handle_message_sync(message, channel_id, user_id)
                else:
                    # Логируем, что бот не отвечает в каналах
                    logger.debug(
                        f"Игнорируем сообщение в канале {channel_id}: бот работает только в прямых сообщениях"
                    )

            # Обрабатываем добавление пользователей в каналы (включая DM)
            elif event_type == "user_added":
                self._handle_user_added_sync(event)

            # Обрабатываем события пользователей (может помочь при создании новых DM)
            elif event_type == "hello":
                logger.info("🔄 WebSocket подключение установлено")

            elif event_type == "status_change":
                # Игнорируем изменения статуса
                pass

            else:
                logger.debug(f"Получено неизвестное событие: {event_type}")

        except Exception as e:
            logger.error(f"Ошибка обработки события: {e}")

    def _handle_channel_created_sync(self, event):
        """Обработка создания нового канала"""
        try:
            # data приходит словарём: {"channel_id": ..., "team_id": ...}
            channel_id = event.get("data", {}).get("channel_id")

            if channel_id and self._is_direct_message(channel_id):
                logger.info(f"Создан новый DM канал: {channel_id}")
                # Дополнительная логика при необходимости

        except Exception as e:
            logger.error(f"Ошибка обработки создания канала: {e}")

    def _handle_user_added_sync(self, event):
        """Обработка добавления пользователя в канал"""
        try:
            broadcast = event.get("broadcast", {})
            channel_id = broadcast.get("channel_id")
            user_id = event["data"].get("user_id")

            if channel_id and self._is_direct_message(channel_id):
                logger.info(f"Пользователь {user_id} добавлен в DM канал {channel_id}")

        except Exception as e:
            logger.error(f"Ошибка обработки добавления пользователя: {e}")

    def _is_direct_message(self, channel_id: str) -> bool:
        """Проверка, является ли канал приватным сообщением"""
        try:
            channel = self.driver.channels.get_channel(channel_id)
            is_dm = channel.get("type") == "D"

            # Логируем информацию о канале для отладки
            if is_dm:
                logger.debug(f"Канал {channel_id} является DM каналом")
            else:
                logger.debug(
                    f"Канал {channel_id} НЕ является DM каналом (тип: {channel.get('type')})"
                )

            return is_dm
        except Exception as e:
            logger.error(f"Ошибка проверки типа канала {channel_id}: {e}")
            return False

    def _message_preview(self, message: str, user_id: str, limit: int = 50) -> str:
        """Фрагмент сообщения для логов. PAT в лог не попадает."""
        step = self.user_auth.get_user_session(user_id).get("step")
        if step == "waiting_token":
            return "<скрыто: ожидается PAT>"
        return f"'{message[:limit]}{'...' if len(message) > limit else ''}'"

    def handle_message_sync(self, message: str, channel_id: str, user_id: str):
        """Обработка сообщения пользователя"""
        try:
            logger.info(
                f"📝 Обрабатываем сообщение от {user_id}: {self._message_preview(message, user_id)}"
            )

            # Получаем информацию о пользователе для логирования
            try:
                user_info = self.driver.users.get_user(user_id)
                username = user_info.get("username", "unknown")
                logger.info(f"👤 Пользователь: {username} (ID: {user_id})")
            except Exception as e:
                logger.debug(
                    f"Не удалось получить информацию о пользователе {user_id}: {e}"
                )
                username = "unknown"

            # Проверяем, что это действительно DM канал
            if not self._is_direct_message(channel_id):
                logger.warning(
                    f"⚠️ Сообщение получено в не-DM канале {channel_id}, игнорируем"
                )
                return

            message_lower = message.lower().strip()
            session_step = self.user_auth.get_user_session(user_id).get("step")

            # Пока ждём PAT, всё кроме точной команды считается токеном:
            # иначе токен с подстрокой вроде "help" уйдёт в обработку команд
            if session_step == "waiting_token" and message_lower not in BOT_COMMANDS:
                logger.info(f"🔐 Получен PAT от пользователя {username}")
                self.handle_session_input_sync(message, channel_id, user_id)

            # Команды бота
            elif any(cmd in message_lower for cmd in ["помощь", "help", "команды"]):
                logger.info(f"🔍 Команда 'помощь' от пользователя {username}")
                self.send_help_sync(channel_id)

            elif any(
                cmd in message_lower
                for cmd in ["настройка", "подключение", "авторизация"]
            ):
                logger.info(f"🔐 Команда 'настройка' от пользователя {username}")
                self.start_jira_auth_sync(channel_id, user_id)

            elif any(cmd in message_lower for cmd in ["проекты", "список проектов"]):
                logger.info(f"📋 Команда 'проекты' от пользователя {username}")
                self.send_projects_list_sync(channel_id, user_id)

            elif "отчет" in message_lower or "трудозатраты" in message_lower:
                logger.info(f"📊 Команда 'отчет' от пользователя {username}")
                self.start_report_generation_sync(channel_id, user_id)

            elif "сброс" in message_lower or "очистить" in message_lower:
                logger.info(f"🗑️ Команда 'сброс' от пользователя {username}")
                self.reset_user_auth_sync(channel_id, user_id)

            elif session_step:
                logger.info(f"📊 Обработка ввода сессии от пользователя {username}")
                self.handle_session_input_sync(message, channel_id, user_id)

            else:
                logger.info(
                    f"❓ Неизвестная команда от пользователя {username}: {self._message_preview(message, user_id, 30)}"
                )
                self.send_unknown_command_sync(channel_id)

        except Exception as e:
            logger.error(f"Ошибка обработки сообщения: {e}")
            self.send_error_message_sync(
                channel_id, "Произошла ошибка при обработке команды"
            )

    def send_help_sync(self, channel_id: str):
        """Отправка справки по командам"""
        help_text = f"""
**Бот для выгрузки трудозатрат из Jira** 📊

**Первый запуск / подключение:**
• `настройка` или `подключение` — сохранить Personal Access Token (PAT) серверной Jira
• Логин и пароль не нужны и больше не принимаются

{PAT_SETUP_INSTRUCTIONS}

**Доступные команды:**
• `настройка` / `подключение` / `авторизация` — подключение к Jira по PAT
• `проекты` — показать список доступных проектов
• `отчет` или `трудозатраты` — сгенерировать отчет по трудозатратам
• `сброс` — удалить сохранённый PAT
• `помощь` — показать эту справку

**Для генерации отчета:**
1. Подключитесь к Jira командой `настройка` и отправьте PAT
2. Введите команду `отчет`
3. Выберите один или несколько проектов:
   • Один проект: `PROJ`
   • Несколько проектов: `PROJ1, PROJ2, PROJ3`
4. Укажите период (начальную и конечную дату)
5. Получите Excel файл с трудозатратами

**📅 Указание периода (в свободном формате):**
• `прошлая неделя`, `эта неделя`
• `прошлый квартал`, `этот квартал`
• `2 квартал 2024`, `первый квартал`, `II квартал`
• `прошлый месяц`, `этот месяц` 
• `май`, `июнь 2024`
• `с мая по июнь`
• `с 15 мая по 20 июня`
• `последние 7 дней`, `последние 2 недели`
• `2024-01-01` (один день)
• `с 2024-01-01 по 2024-01-31`

**Безопасность:**
• Каждый пользователь подключается своим PAT
• Доступны только те проекты, к которым у вас есть права
• Токен хранится в зашифрованном виде

**Дополнительные возможности:**
• При выборе нескольких проектов создается сводный отчет
• Данные сортируются по дате и включают статистику по каждому проекту
• Поддерживается неограниченное количество проектов в одном отчете

**📚 Полезные ссылки:**
• Инструкция по загрузке эксель файла в КСУП - https://confluence.1solution.ru/x/ZgwgGQ
        """
        self.send_message_sync(channel_id, help_text)

    def start_jira_auth_sync(self, channel_id: str, user_id: str):
        """Начало процесса подключения к Jira по PAT"""
        try:
            if self.user_auth.is_user_authenticated(user_id):
                display_name = self.user_auth.get_jira_display_name(user_id)
                current_user_line = (
                    f"**Текущий пользователь:** {display_name}\n\n"
                    if display_name
                    else ""
                )
                message = f"""
✅ **Вы уже подключены к Jira по PAT**

{current_user_line}Чтобы заменить токен, введите команду `сброс`, а затем `настройка` заново.
                """
                self.send_message_sync(channel_id, message)
                return

            message = f"""
🔐 **Настройка подключения к Jira**

{PAT_SETUP_INSTRUCTIONS}

Отправьте PAT следующим сообщением.

⚠️ Не отправляйте логин или пароль — нужен только токен.
            """
            self.send_message_sync(channel_id, message)

            self.user_auth.update_user_session(
                user_id, step="waiting_token", channel_id=channel_id
            )

        except Exception as e:
            logger.error(f"Ошибка начала аутентификации: {e}")
            self.send_error_message_sync(channel_id, "Ошибка инициализации настройки")

    def reset_user_auth_sync(self, channel_id: str, user_id: str):
        """Сброс аутентификации пользователя"""
        try:
            self.user_auth.remove_user_credentials(user_id)
            message = """
🗑️ **Данные авторизации очищены**

Сохранённый Personal Access Token удалён.

Для повторного подключения введите `настройка` или `подключение` и отправьте новый PAT.
            """
            self.send_message_sync(channel_id, message)

        except Exception as e:
            logger.error(f"Ошибка сброса аутентификации: {e}")
            self.send_error_message_sync(channel_id, "Ошибка сброса данных")

    def _jira_auth_required_message(self, user_id: str) -> str:
        """Текст, если пользователь ещё не подключил Jira по PAT"""
        if self.user_auth.needs_pat_reauth(user_id):
            return PAT_REAUTH_MESSAGE
        return (
            "❌ **Требуется подключение к Jira**\n\n"
            "Введите `настройка` или `подключение` и отправьте Personal Access Token (PAT)."
        )

    def send_projects_list_sync(self, channel_id: str, user_id: str):
        """Отправка списка проектов"""
        try:
            # Проверяем аутентификацию пользователя
            if not self.user_auth.is_user_authenticated(user_id):
                self.send_message_sync(
                    channel_id,
                    self._jira_auth_required_message(user_id),
                )
                return

            token = self.user_auth.get_user_token(user_id)

            if not token:
                self.send_message_sync(
                    channel_id,
                    "❌ PAT не найден. Выполните команду `настройка` или `подключение`",
                )
                return

            jira_client = JiraClient(token)
            projects = jira_client.get_projects()

            if not projects:
                self.send_message_sync(
                    channel_id, "❌ Не удалось получить список проектов"
                )
                return

            projects_text = "**Доступные проекты:**\n\n"
            for project in projects[:20]:  # Ограничиваем до 20 проектов
                projects_text += f"• `{project['key']}` - {project['name']}\n"

            if len(projects) > 20:
                projects_text += f"\n... и еще {len(projects) - 20} проектов"

            self.send_message_sync(channel_id, projects_text)

        except Exception as e:
            logger.error(f"Ошибка получения списка проектов: {e}")
            self.send_error_message_sync(channel_id, "Ошибка получения списка проектов")

    def start_report_generation_sync(self, channel_id: str, user_id: str):
        """Начало процесса генерации отчета"""
        try:
            # Проверяем аутентификацию пользователя
            if not self.user_auth.is_user_authenticated(user_id):
                self.send_message_sync(
                    channel_id,
                    self._jira_auth_required_message(user_id),
                )
                return

            # Инициализируем сессию пользователя
            self.user_auth.update_user_session(
                user_id, step="project_selection", channel_id=channel_id
            )

            self.send_message_sync(
                channel_id,
                "📋 **Генерация отчета по трудозатратам**\n\n"
                "Введите ключ проекта или несколько ключей через запятую:\n"
                "• Один проект: `PROJ`\n"
                "• Несколько проектов: `PROJ1, PROJ2, PROJ3`\n"
                "• Введите `проекты` для просмотра списка доступных проектов",
            )
        except Exception as e:
            logger.error(f"Ошибка начала генерации отчета: {e}")
            self.send_error_message_sync(
                channel_id, "Ошибка инициализации генерации отчета"
            )

    def handle_session_input_sync(self, message: str, channel_id: str, user_id: str):
        """Обработка ввода в рамках сессии пользователя"""
        try:
            session = self.user_auth.get_user_session(user_id)
            step = session.get("step")

            if self.user_auth.needs_pat_reauth(user_id) and step != "waiting_token":
                self.user_auth.update_user_session(
                    user_id,
                    step=None,
                    projects=None,
                    start_date=None,
                    end_date=None,
                )
                self.send_message_sync(channel_id, PAT_REAUTH_MESSAGE)
                return

            if step == "waiting_token":
                self._handle_token_input_sync(message, channel_id, user_id)
                return

            # Генерация отчета
            if step == "project_selection":
                if "проекты" in message.lower():
                    self.send_projects_list_sync(channel_id, user_id)
                    return

                token = self.user_auth.get_user_token(user_id)

                if not token:
                    self.send_message_sync(
                        channel_id,
                        "❌ PAT не найден. Выполните команду `настройка` или `подключение`",
                    )
                    return

                jira_client = JiraClient(token)

                # Обрабатываем несколько проектов через запятую
                # Пустые ключи (лишние запятые) и повторы отбрасываем
                project_keys = list(
                    dict.fromkeys(
                        key.strip().upper() for key in message.split(",") if key.strip()
                    )
                )
                projects = jira_client.get_projects()

                # Проверяем все указанные проекты
                selected_projects = []
                invalid_projects = []

                for project_key in project_keys:
                    project = next(
                        (p for p in projects if p["key"] == project_key), None
                    )
                    if project:
                        selected_projects.append(project)
                    else:
                        invalid_projects.append(project_key)

                # Если есть несуществующие проекты
                if invalid_projects:
                    self.send_message_sync(
                        channel_id,
                        f"❌ Проекты не найдены: `{', '.join(invalid_projects)}`\n"
                        f"Введите корректные ключи проектов или `проекты` для просмотра списка.",
                    )
                    return

                # Если не выбран ни один проект
                if not selected_projects:
                    self.send_message_sync(
                        channel_id,
                        "❌ Не указан ни один проект. Введите ключ проекта или `проекты` для просмотра списка.",
                    )
                    return

                self.user_auth.update_user_session(
                    user_id, projects=selected_projects, step="date_period"
                )

                # Формируем сообщение о выбранных проектах
                if len(selected_projects) == 1:
                    projects_text = f"**{selected_projects[0]['name']}** ({selected_projects[0]['key']})"
                else:
                    projects_list = [
                        f"• **{p['name']}** ({p['key']})" for p in selected_projects
                    ]
                    projects_text = f"{len(selected_projects)} проектов:\n" + "\n".join(
                        projects_list
                    )

                help_text = """
**Примеры периодов:**
• `прошлая неделя` или `эта неделя`
• `прошлый квартал` или `этот квартал`
• `2 квартал 2024` или `первый квартал`
• `прошлый месяц` или `этот месяц`  
• `май` или `июнь 2024`
• `с мая по июнь`
• `с 15 мая по 20 июня`
• `последние 7 дней`
• `последние 2 недели`
• `2024-01-01` (один день)
• `с 2024-01-01 по 2024-01-31`

**Или стандартный формат:** YYYY-MM-DD"""

                self.send_message_sync(
                    channel_id,
                    f"✅ Выбрано {projects_text}\n\n"
                    "📅 **Укажите период для отчета:**\n"
                    f"{help_text}",
                )

            elif step == "date_period":
                # Парсим период с помощью нового парсера
                start_date, end_date, explanation = self.date_parser.parse_period(
                    message
                )

                if not start_date or not end_date:
                    # Показываем ошибку и примеры
                    help_text = """
**Попробуйте один из примеров:**
• `прошлая неделя` - за прошлую неделю
• `этот месяц` - текущий месяц
• `май 2024` - май конкретного года  
• `с мая по июнь` - период между месяцами
• `последние 7 дней` - последняя неделя
• `2024-01-01` - конкретный день
• `с 2024-01-01 по 2024-01-31` - точный период"""

                    self.send_message_sync(channel_id, f"{explanation}\n\n{help_text}")
                    return

                # Сохраняем распознанные даты
                self.user_auth.update_user_session(
                    user_id, start_date=start_date, end_date=end_date
                )

                # Показываем что распознали и генерируем отчет
                self.send_message_sync(channel_id, explanation)

                session = self.user_auth.get_user_session(
                    user_id
                )  # Получаем обновленную сессию

                # Генерируем отчет
                self.generate_and_send_report_sync(session, user_id)

                # Очищаем сессию
                self.user_auth.update_user_session(
                    user_id,
                    step=None,
                    projects=None,
                    start_date=None,
                    end_date=None,
                    channel_id=None,
                )

        except Exception as e:
            logger.error(f"Ошибка обработки сессии: {e}")
            self.send_error_message_sync(channel_id, "Ошибка обработки команды")

    def _handle_token_input_sync(self, token: str, channel_id: str, user_id: str):
        """Обработка ввода PAT"""
        try:
            token = token.strip()

            if not token:
                self.send_message_sync(
                    channel_id,
                    "❌ Токен не может быть пустым. Отправьте Personal Access Token (PAT).",
                )
                return

            self.send_message_sync(
                channel_id, "🔄 Проверяю подключение к Jira по PAT..."
            )

            jira_client = JiraClient()
            success, result = jira_client.test_connection(token)

            if success:
                self.user_auth.save_user_credentials(
                    user_id, token, display_name=result
                )
                self.user_auth.update_user_session(user_id, step=None)

                self.send_message_sync(
                    channel_id,
                    f"✅ **Подключение к Jira установлено!**\n\n"
                    f"Подключен как: **{result}**\n\n"
                    f"Теперь вы можете использовать:\n"
                    f"• `проекты` - список доступных проектов\n"
                    f"• `отчет` - генерация отчета по трудозатратам",
                )
            else:
                self.send_message_sync(
                    channel_id,
                    f"❌ **Ошибка подключения**\n\n"
                    f"{result}\n\n"
                    f"Проверьте PAT и отправьте токен ещё раз. "
                    f"Логин и пароль не подходят — нужен Personal Access Token.",
                )

        except Exception as e:
            logger.error(f"Ошибка обработки PAT: {e}")
            self.send_error_message_sync(channel_id, "Ошибка обработки токена")

    def _validate_date(self, date_str: str) -> bool:
        """Валидация формата даты"""
        try:
            datetime.strptime(date_str.strip(), "%Y-%m-%d")
            return True
        except ValueError:
            return False

    def generate_and_send_report_sync(self, session: dict, user_id: str):
        """Генерация и отправка отчета"""
        try:
            channel_id = session["channel_id"]
            projects = session["projects"]
            start_date = session["start_date"]
            end_date = session["end_date"]

            self.send_message_sync(
                channel_id, "⏳ Генерирую отчет... Это может занять некоторое время."
            )

            token = self.user_auth.get_user_token(user_id)

            if not token:
                raise ValueError("PAT пользователя не найден")

            jira_client = JiraClient(token)

            # Получаем трудозатраты из Jira для всех проектов
            all_worklogs = []
            project_stats = []

            for project in projects:
                project_worklogs = jira_client.get_worklogs_for_project(
                    project["key"], start_date, end_date
                )

                if project_worklogs:
                    all_worklogs.extend(project_worklogs)
                    project_hours = sum(
                        float(w["hours"].replace(",", ".")) for w in project_worklogs
                    )
                    project_stats.append(
                        {
                            "name": project["name"],
                            "key": project["key"],
                            "records": len(project_worklogs),
                            "hours": project_hours,
                        }
                    )
                    logger.info(
                        f"Проект {project['key']}: {len(project_worklogs)} записей, {project_hours:.1f} ч"
                    )

            if not all_worklogs:
                projects_names = [p["name"] for p in projects]
                self.send_message_sync(
                    channel_id,
                    f"📭 Трудозатраты по проектам **{', '.join(projects_names)}** "
                    f"за период с {start_date} по {end_date} не найдены.",
                )
                return

            # Сортируем записи по дате
            all_worklogs.sort(key=lambda x: x["date"])

            # Генерируем название для отчета
            if len(projects) == 1:
                report_name = projects[0]["name"]
            else:
                report_name = f"Сводный отчет по {len(projects)} проектам"

            # Генерируем Excel файл
            excel_data = self.excel_generator.generate_timesheet_report(
                all_worklogs, report_name, start_date, end_date, projects
            )

            filename = self.excel_generator.generate_filename_for_multiple_projects(
                projects, start_date, end_date
            )

            # Формируем статистику для сообщения
            total_records = len(all_worklogs)
            total_hours = sum(float(w["hours"].replace(",", ".")) for w in all_worklogs)

            # Формируем детальную статистику по проектам
            stats_text = ""
            if len(projects) > 1:
                stats_text = "\n\n**Статистика по проектам:**\n"
                for stat in project_stats:
                    stats_text += f"• **{stat['name']}** ({stat['key']}): {stat['records']} записей, {stat['hours']:.1f} ч\n"

            # Отправляем файл
            self.send_file_sync(
                channel_id,
                excel_data,
                filename,
                f"📊 **Отчет по трудозатратам готов!**\n\n"
                f"**Проекты:** {', '.join([p['name'] for p in projects])}\n"
                f"**Период:** с {start_date} по {end_date}\n"
                f"**Всего записей:** {total_records}\n"
                f"**Общее время:** {total_hours:.1f} ч"
                f"{stats_text}",
            )

            # Отправляем подсказку о том, как сформировать новый отчёт
            help_message = """
🔄 **Хотите создать новый отчёт?**

**Быстрые команды:**
• `отчет` - создать новый отчёт
• `проекты` - посмотреть доступные проекты
• `помощь` - полная справка по командам

**💡 Совет:** Можете сразу написать `отчет` для быстрого создания нового отчёта!
            """
            self.send_message_sync(channel_id, help_message)

        except Exception as e:
            logger.error(f"Ошибка генерации отчета: {e}")
            self.send_error_message_sync(
                session["channel_id"], "Произошла ошибка при генерации отчета"
            )

    def send_message_sync(self, channel_id: str, message: str):
        """Отправка сообщения в канал"""
        try:
            # Ограничиваем длину сообщения (лимит Mattermost ~16384 символа)
            max_length = 15000
            if len(message) > max_length:
                # Обрезаем сообщение и добавляем предупреждение
                truncated_message = (
                    message[: max_length - 200]
                    + "\n\n⚠️ **Сообщение обрезано из-за ограничений длины**"
                )
                logger.warning(
                    f"Сообщение обрезано с {len(message)} до {len(truncated_message)} символов"
                )
                message = truncated_message

            self.driver.posts.create_post(
                {"channel_id": channel_id, "message": message}
            )
        except Exception as e:
            logger.error(f"Ошибка отправки сообщения: {e}")
            # Попытка отправить короткое сообщение об ошибке
            try:
                error_msg = f"❌ Произошла ошибка при отправке сообщения.\n\nОшибка: {str(e)[:200]}..."
                self.driver.posts.create_post(
                    {"channel_id": channel_id, "message": error_msg}
                )
            except Exception:
                logger.error("Не удалось отправить даже сообщение об ошибке")

    def send_file_sync(
        self, channel_id: str, file_data: bytes, filename: str, message: str = ""
    ):
        """Отправка файла в канал"""
        try:
            # Загружаем файл
            file_response = self.driver.files.upload_file(
                channel_id=channel_id,
                files={
                    "files": (
                        filename,
                        file_data,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )

            file_id = file_response["file_infos"][0]["id"]

            # Отправляем сообщение с файлом
            self.driver.posts.create_post(
                {"channel_id": channel_id, "message": message, "file_ids": [file_id]}
            )

        except Exception as e:
            logger.error(f"Ошибка отправки файла: {e}")
            self.send_error_message_sync(channel_id, "Ошибка отправки файла")

    def send_error_message_sync(self, channel_id: str, error_msg: str):
        """Отправка сообщения об ошибке"""
        self.send_message_sync(channel_id, f"❌ **Ошибка:** {error_msg}")

    def send_unknown_command_sync(self, channel_id: str):
        """Отправка сообщения о неизвестной команде"""
        message = """
❓ **Не понимаю команду**

**Попробуйте:**
• `помощь` - список всех команд
• `настройка` или `подключение` - сохранить PAT для Jira
• `отчет` - создать отчет по трудозатратам

**Для новых пользователей:** начните с команды `настройка` и отправьте Personal Access Token
        """
        self.send_message_sync(channel_id, message)

    def disconnect(self):
        """Отключение от Mattermost"""
        self.request_stop()
        if not self._connected:
            logger.info(
                "Пропускаем logout: соединение с Mattermost не было установлено"
            )
            return
        try:
            self.driver.logout()
            logger.info("Отключились от Mattermost")
        except Exception as e:
            logger.error(f"Ошибка отключения: {e}")

    def _notify_legacy_users_about_pat(self):
        """Сообщить пользователям со сброшенным логином/паролем, что нужна настройка PAT"""
        user_ids = self.user_auth.get_users_pending_pat_notice()
        if not user_ids:
            return

        logger.info(
            f"Отправляем уведомление о переходе на PAT {len(user_ids)} пользователям"
        )
        for user_id in user_ids:
            try:
                channel_id = self.create_or_get_dm_channel(user_id, send_welcome=False)
                if not channel_id:
                    logger.warning(
                        f"Не удалось найти DM для уведомления о PAT: {user_id}"
                    )
                    continue
                self.send_message_sync(channel_id, PAT_REAUTH_MESSAGE)
                self.user_auth.mark_pat_reauth_notified(user_id)
            except Exception as e:
                logger.warning(
                    f"Не удалось уведомить пользователя {user_id} о переходе на PAT: {e}"
                )

    async def _verify_dm_channels(self):
        """Проверка доступности DM каналов для аутентифицированных пользователей"""
        try:
            authenticated_count = self.user_auth.get_authenticated_users_count()
            if authenticated_count > 0:
                logger.info(
                    f"Найдено {authenticated_count} аутентифицированных пользователей"
                )
            else:
                logger.info("Нет аутентифицированных пользователей")

        except Exception as e:
            logger.error(f"Ошибка проверки пользователей: {e}")

    def _ensure_dm_channel_access(self, user_id: str, channel_id: str):
        """Обеспечение доступа к DM каналу"""
        try:
            # Получаем информацию о канале
            channel = self.driver.channels.get_channel(channel_id)

            if channel.get("type") != "D":
                logger.warning(f"Канал {channel_id} не является DM каналом")
                return False

            # Проверяем, что бот является участником канала
            members = self.driver.channels.get_channel_members(channel_id)
            bot_is_member = any(
                member["user_id"] == self.bot_user["id"] for member in members
            )

            if not bot_is_member:
                logger.warning(f"Бот не является участником DM канала {channel_id}")
                # В DM каналах бот автоматически становится участником при создании
                return False

            logger.debug(f"Доступ к DM каналу {channel_id} подтвержден")
            return True

        except Exception as e:
            logger.error(f"Ошибка проверки доступа к каналу {channel_id}: {e}")
            return False

    def create_or_get_dm_channel(self, user_id: str, send_welcome: bool = True):
        """Создает или получает DM канал с пользователем"""
        try:
            logger.info(f"🔍 Ищем/создаем DM канал с пользователем {user_id}...")

            # Сначала проверяем, существует ли уже DM канал
            teams = self.driver.teams.get_user_teams(self.bot_user["id"])
            all_channels = []

            if teams:
                team_id = teams[0]["id"]
                all_channels = self.driver.channels.get_channels_for_user(
                    self.bot_user["id"], team_id
                )
            else:
                logger.warning(
                    "Не найдено команд для пользователя при создании DM канала"
                )
            dm_channels = [ch for ch in all_channels if ch.get("type") == "D"]

            # Ищем существующий канал с этим пользователем
            for channel in dm_channels:
                channel_id = channel["id"]
                try:
                    # Получаем участников канала
                    members = self.driver.channels.get_channel_members(channel_id)
                    member_ids = {member["user_id"] for member in members}

                    # Проверяем, что в канале только бот и указанный пользователь
                    if (
                        user_id in member_ids
                        and self.bot_user["id"] in member_ids
                        and len(member_ids) == 2
                    ):
                        logger.info(f"✅ Найден существующий DM канал: {channel_id}")
                        return channel_id

                except Exception as e:
                    logger.debug(f"Ошибка проверки канала {channel_id}: {e}")
                    continue

            # Если не найден, создаем новый DM канал
            logger.info(f"📱 Создаем новый DM канал с пользователем {user_id}...")

            dm_channel = self.driver.channels.create_direct_message_channel(
                [self.bot_user["id"], user_id]
            )
            channel_id = dm_channel["id"]

            logger.info(f"✅ Создан новый DM канал: {channel_id}")

            if send_welcome:
                welcome_message = """
🤖 **Добро пожаловать!**

Я бот для выгрузки трудозатрат из Jira в Excel формат.

Подключение — по Personal Access Token (PAT) серверной Jira, без логина и пароля.

**Для начала работы введите:** `настройка` или `подключение`

**Или посмотрите справку:** `помощь`
                """
                self.send_message_sync(channel_id, welcome_message)

            return channel_id

        except Exception as e:
            logger.error(f"Ошибка создания DM канала с пользователем {user_id}: {e}")
            return None

    def connect_sync(self):
        """Подключение к Mattermost (синхронная версия)"""
        attempts = max(1, Config.MATTERMOST_CONNECT_RETRIES)
        base_delay = max(1, Config.MATTERMOST_CONNECT_RETRY_DELAY)

        last_error = None
        for attempt in range(1, attempts + 1):
            try:
                # Создаем fresh session для каждой попытки: помогает при SSL EOF
                self.driver = self._create_driver()
                self.driver.login()
                # Получаем информацию о боте.
                # get_user("me") обычно стабильнее, чем поиск по username.
                self.bot_user = self.driver.users.get_user("me")
                if not self.bot_user:
                    self.bot_user = self.driver.users.get_user_by_username(
                        Config.BOT_NAME
                    )

                logger.info(f"Бот запущен как: {self.bot_user['username']}")
                self._connected = True
                logger.info("Успешно подключились к Mattermost")

                # Проверяем сохраненные пользователи
                authenticated_users = self.user_auth.get_authenticated_users_count()
                if authenticated_users > 0:
                    logger.info(
                        f"Загружено {authenticated_users} аутентифицированных пользователей"
                    )
                else:
                    logger.info("Нет аутентифицированных пользователей")
                self._notify_legacy_users_about_pat()
                return
            except Exception as e:
                last_error = e
                logger.warning(
                    f"Подключение к Mattermost не удалось (попытка {attempt}/{attempts}): {e}"
                )
                if attempt < attempts:
                    delay = base_delay * attempt
                    logger.info(f"Повтор подключения через {delay} сек...")
                    self._sleep_with_stop(delay)

        logger.error(f"Ошибка подключения к Mattermost: {last_error}")
        raise last_error

    def test_send_message(self, channel_id=None, message=None):
        """Тестовая функция для отправки сообщения"""
        try:
            if not channel_id:
                # Если канал не указан, попробуем найти любой доступный DM канал
                teams = self.driver.teams.get_user_teams(self.bot_user["id"])
                channels = []

                if teams:
                    team_id = teams[0]["id"]
                    channels = self.driver.channels.get_channels_for_user(
                        self.bot_user["id"], team_id
                    )
                else:
                    logger.error("Не найдено команд для тестирования")
                    return False

                dm_channels = [ch for ch in channels if ch.get("type") == "D"]
                if dm_channels:
                    channel_id = dm_channels[0]["id"]
                else:
                    logger.error("Не найдено DM каналов для тестирования")
                    return False

            if not message:
                message = (
                    "🤖 **ТЕСТОВОЕ СООБЩЕНИЕ**\n\nБот работает и может отправлять сообщения!\nВремя: "
                    + str(time.time())
                )

            self.send_message_sync(channel_id, message)
            logger.info(
                f"✅ Тестовое сообщение успешно отправлено в канал {channel_id}"
            )
            return True

        except Exception as e:
            logger.error(f"❌ Ошибка отправки тестового сообщения: {e}")
            return False
