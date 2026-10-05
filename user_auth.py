import base64
import json
import logging
import os

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

logger = logging.getLogger(__name__)

AUTH_SCHEME_PAT = "pat"


class UserAuthManager:
    """Управление индивидуальными учетными данными пользователей для Jira"""

    def __init__(self, sessions_file="user_sessions.json"):
        self.sessions_file = sessions_file
        self._sessions = {}
        self._load_sessions()

        # Генерируем ключ шифрования на основе BOT_NAME (в реальном проекте лучше использовать отдельный SECRET_KEY)
        self._encryption_key = self._generate_key()

    def _generate_key(self):
        """Генерация ключа шифрования"""
        # В реальном проекте лучше использовать отдельную переменную SECRET_KEY
        password = os.getenv("BOT_NAME", "jira-timesheet-bot").encode()
        salt = (
            b"stable_salt_for_consistency"  # В продакшене должна быть уникальная соль
        )
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=100000,
        )
        key = base64.urlsafe_b64encode(kdf.derive(password))
        return Fernet(key)

    def _encrypt_data(self, data):
        """Шифрование данных"""
        if isinstance(data, str):
            data = data.encode()
        return self._encryption_key.encrypt(data).decode()

    def _decrypt_data(self, encrypted_data):
        """Расшифровка данных"""
        return self._encryption_key.decrypt(encrypted_data.encode()).decode()

    def _load_sessions(self):
        """Загрузка сессий пользователей"""
        if os.path.exists(self.sessions_file):
            try:
                with open(self.sessions_file, "r", encoding="utf-8") as f:
                    self._sessions = json.load(f)
                logger.info(f"Загружено {len(self._sessions)} пользовательских сессий")
            except Exception as e:
                logger.error(f"Ошибка загрузки сессий: {e}")
                self._sessions = {}
        else:
            self._sessions = {}

        self._reset_legacy_credentials()

    def _is_pat_session(self, session: dict) -> bool:
        """Сессия считается актуальной только при PAT без логина/пароля."""
        return bool(
            session.get("authenticated")
            and session.get("auth_scheme") == AUTH_SCHEME_PAT
            and session.get("jira_token")
        )

    def _reset_legacy_credentials(self):
        """Сброс подключений, сохранённых по логину/паролю или без схемы PAT."""
        reset_count = 0
        for user_id, session in self._sessions.items():
            if not isinstance(session, dict):
                continue
            if self._is_pat_session(session):
                continue
            has_legacy_auth = bool(
                session.get("authenticated")
                or session.get("jira_username")
                or session.get("jira_token")
            )
            in_old_auth_flow = session.get("step") == "waiting_username" or (
                session.get("step") == "waiting_token" and session.get("temp_username")
            )
            if not has_legacy_auth and not in_old_auth_flow:
                continue

            session.pop("jira_username", None)
            session.pop("jira_token", None)
            session.pop("temp_username", None)
            session["authenticated"] = False
            session["auth_scheme"] = None
            session["needs_pat_reauth"] = True
            if in_old_auth_flow:
                session["step"] = None
            reset_count += 1
            logger.info(
                f"Сброшено устаревшее подключение Jira для пользователя {user_id}"
            )

        if reset_count:
            self._save_sessions()
            logger.info(
                f"Сброшено {reset_count} подключений: нужна повторная настройка по PAT"
            )

    def _save_sessions(self):
        """Сохранение сессий пользователей"""
        try:
            os.makedirs(
                (
                    os.path.dirname(self.sessions_file)
                    if os.path.dirname(self.sessions_file)
                    else "."
                ),
                exist_ok=True,
            )
            # Пишем во временный файл с правами 0600 и атомарно подменяем:
            # файл содержит токены и не должен повреждаться при сбое записи
            tmp_file = f"{self.sessions_file}.tmp"
            fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._sessions, f, ensure_ascii=False, indent=2)
            os.replace(tmp_file, self.sessions_file)
            logger.debug("Сессии пользователей сохранены")
        except Exception as e:
            logger.error(f"Ошибка сохранения сессий: {e}")

    def is_user_authenticated(self, user_id):
        """Проверка, аутентифицирован ли пользователь в Jira по PAT"""
        return self._is_pat_session(self._sessions.get(user_id, {}))

    def needs_pat_reauth(self, user_id):
        """Нужно ли показать пользователю просьбу перенастроить подключение на PAT"""
        session = self._sessions.get(user_id, {})
        return bool(session.get("needs_pat_reauth")) and not self.is_user_authenticated(
            user_id
        )

    def get_users_pending_pat_notice(self):
        """Пользователи, которым ещё не отправили уведомление о сбросе на PAT"""
        return [
            user_id
            for user_id, session in self._sessions.items()
            if isinstance(session, dict)
            and session.get("needs_pat_reauth")
            and not session.get("pat_reauth_notified")
            and not self._is_pat_session(session)
        ]

    def mark_pat_reauth_notified(self, user_id):
        """Отметить, что пользователь получил уведомление о переходе на PAT"""
        if user_id not in self._sessions:
            return
        self._sessions[user_id]["pat_reauth_notified"] = True
        self._save_sessions()

    def save_user_credentials(self, user_id, token, display_name=None):
        """Сохранение PAT пользователя"""
        if user_id not in self._sessions:
            self._sessions[user_id] = {}

        session_update = {
            "jira_token": self._encrypt_data(token),
            "authenticated": True,
            "auth_scheme": AUTH_SCHEME_PAT,
            "needs_pat_reauth": False,
            "pat_reauth_notified": False,
        }
        if display_name:
            session_update["jira_display_name"] = display_name

        self._sessions[user_id].pop("jira_username", None)
        self._sessions[user_id].pop("temp_username", None)
        self._sessions[user_id].update(session_update)

        self._save_sessions()
        logger.info(f"PAT Jira сохранён для пользователя {user_id}")

    def get_user_token(self, user_id):
        """Получение PAT пользователя"""
        user_session = self._sessions.get(user_id, {})

        if not self.is_user_authenticated(user_id):
            return None

        try:
            return self._decrypt_data(user_session["jira_token"])
        except Exception as e:
            logger.error(f"Ошибка расшифровки PAT для пользователя {user_id}: {e}")
            return None

    def get_jira_display_name(self, user_id):
        """Отображаемое имя пользователя Jira после успешного подключения по PAT"""
        if not self.is_user_authenticated(user_id):
            return None
        return self._sessions.get(user_id, {}).get("jira_display_name")

    def get_user_credentials(self, user_id):
        """Совместимость: (display_name, token). Для авторизации нужен только token."""
        return self.get_jira_display_name(user_id), self.get_user_token(user_id)

    def remove_user_credentials(self, user_id):
        """Удаление учетных данных пользователя"""
        if user_id in self._sessions:
            self._sessions[user_id].pop("jira_username", None)
            self._sessions[user_id].pop("jira_token", None)
            self._sessions[user_id].pop("jira_display_name", None)
            self._sessions[user_id].pop("temp_username", None)
            self._sessions[user_id]["authenticated"] = False
            self._sessions[user_id]["auth_scheme"] = None
            self._sessions[user_id]["needs_pat_reauth"] = False
            self._sessions[user_id]["pat_reauth_notified"] = False
            self._save_sessions()
            logger.info(f"Учетные данные Jira удалены для пользователя {user_id}")

    def get_user_session(self, user_id):
        """Получение сессии пользователя"""
        return self._sessions.get(user_id, {})

    def update_user_session(self, user_id, **kwargs):
        """Обновление сессии пользователя"""
        if user_id not in self._sessions:
            self._sessions[user_id] = {}

        self._sessions[user_id].update(kwargs)
        self._save_sessions()

    def get_authenticated_users_count(self):
        """Получение количества аутентифицированных пользователей"""
        return sum(
            1
            for session in self._sessions.values()
            if isinstance(session, dict) and self._is_pat_session(session)
        )
