import logging
import re
import time
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from jira import JIRA
from jira.exceptions import JIRAError
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout

from config import Config

logger = logging.getLogger(__name__)

# Cache for projects list: token -> (timestamp, projects_list)
_PROJECTS_CACHE = {}
_PROJECTS_CACHE_TTL = 3600  # 1 hour in seconds
_PROJECTS_CACHE_MAX_SIZE = 1000


class JiraClient:
    """Клиент для работы с Jira Server API по Personal Access Token"""

    def __init__(self, token: str = None):
        """
        Инициализация клиента Jira по Personal Access Token (PAT)

        Args:
            token: Personal Access Token пользователя для Jira Server
        """
        self.jira = None
        self.token = token
        if token:
            self._connect(token)

    @staticmethod
    def _request_timeout() -> tuple[int, int]:
        """Единый таймаут для connect/read в requests."""
        timeout = Config.JIRA_REQUEST_TIMEOUT
        return (timeout, timeout)

    def _connect(self, token: str):
        """Подключение к Jira Server по PAT"""
        try:
            self.jira = JIRA(
                server=Config.JIRA_URL,
                token_auth=token,
                timeout=self._request_timeout(),
            )
            logger.info("Успешно подключились к Jira по PAT")
        except Exception as e:
            logger.error(f"Ошибка подключения к Jira по PAT: {e}")
            raise

    def test_connection(self, token: str) -> tuple[bool, str]:
        """
        Проверить соединение с Jira для указанного PAT

        Returns:
            tuple: (успешно, сообщение или отображаемое имя пользователя)
        """
        try:
            test_jira = JIRA(
                server=Config.JIRA_URL,
                token_auth=token,
                timeout=self._request_timeout(),
            )
            user = test_jira.current_user()
            display_name = str(user)
            logger.info(f"Тестовое подключение к Jira успешно для: {display_name}")
            return True, display_name
        except Timeout:
            timeout_sec = Config.JIRA_REQUEST_TIMEOUT
            error_msg = (
                f"Таймаут подключения к Jira ({timeout_sec} сек). "
                "Проверьте доступность Jira и сеть, затем попробуйте снова."
            )
            logger.error(error_msg)
            return False, error_msg
        except RequestsConnectionError:
            error_msg = "Не удалось подключиться к Jira. Проверьте адрес Jira и сетевую доступность."
            logger.error(error_msg)
            return False, error_msg
        except JIRAError as e:
            status_code = getattr(e, "status_code", None)
            if status_code in (401, 403):
                error_msg = (
                    "Ошибка авторизации Jira (401/403). "
                    "Проверьте Personal Access Token (PAT): он мог истечь или быть отозван."
                )
            else:
                error_msg = f"Ошибка Jira API: {e!s}"
            logger.error(error_msg)
            return False, error_msg
        except Exception as e:
            error_msg = f"Ошибка подключения к Jira: {e!s}"
            logger.error(error_msg)
            return False, error_msg

    def get_projects(self) -> list[dict]:
        """Получить список доступных проектов"""
        if not self.jira:
            logger.error("Jira клиент не инициализирован")
            return []

        # Check cache
        if self.token:
            cached_data = _PROJECTS_CACHE.get(self.token)
            if cached_data:
                timestamp, cached_projects = cached_data
                if time.time() - timestamp < _PROJECTS_CACHE_TTL:
                    return cached_projects
                else:
                    # Remove expired entry safely to prevent race conditions
                    _PROJECTS_CACHE.pop(self.token, None)

        try:
            projects = self.jira.projects()
            result = [{"key": p.key, "name": p.name} for p in projects]

            # Save to cache
            if self.token:
                # Prevent unbounded memory growth
                if len(_PROJECTS_CACHE) >= _PROJECTS_CACHE_MAX_SIZE:
                    # Simple strategy: clear the cache if it gets too large
                    _PROJECTS_CACHE.clear()

                _PROJECTS_CACHE[self.token] = (time.time(), result)

            return result
        except Exception as e:
            logger.error(f"Ошибка получения списка проектов: {e}")
            return []

    def get_worklogs_for_project(
        self, project_key: str, start_date: str, end_date: str
    ) -> list[dict]:
        """
        Получить трудозатраты по проекту за период

        Args:
            project_key: Ключ проекта в Jira
            start_date: Дата начала в формате YYYY-MM-DD
            end_date: Дата окончания в формате YYYY-MM-DD

        Returns:
            Список словарей с данными о трудозатратах
        """
        if not self.jira:
            logger.error("Jira клиент не инициализирован")
            return []

        try:
            start_dt = datetime.strptime(start_date, "%Y-%m-%d")
            end_dt = datetime.strptime(end_date, "%Y-%m-%d")

            # JQL запрос для поиска задач проекта с worklog в указанном периоде.
            # Ключ проекта в кавычках: защита от JQL-инъекции через ввод пользователя
            safe_key = project_key.replace("\\", "").replace('"', "")
            jql = f'project = "{safe_key}" AND worklogDate >= "{start_date}" AND worklogDate <= "{end_date}"'

            # maxResults=False — постраничная выгрузка всех задач, без обрезки на 1000.
            # Worklog'и всё равно запрашиваются отдельно, поэтому expand не нужен
            issues = self.jira.search_issues(
                jql, fields="summary,project", maxResults=False
            )

            worklogs_data = []

            for issue in issues:
                # Получаем все worklog для задачи
                worklogs = self.jira.worklogs(issue.key)

                for worklog in worklogs:
                    # Проверяем что worklog попадает в наш период
                    worklog_date = datetime.strptime(worklog.started[:10], "%Y-%m-%d")

                    if start_dt <= worklog_date <= end_dt:
                        # Получаем автора worklog
                        # На Jira Server email может быть скрыт (пустая строка)
                        author_email = (
                            getattr(worklog.author, "emailAddress", None)
                            or getattr(worklog.author, "name", None)
                            or ""
                        )
                        author_name = (
                            author_email.split("@")[0]
                            if "@" in author_email
                            else author_email
                        )

                        # Получаем часы (timeSpentSeconds переводим в часы) с точностью до сотых
                        # Используем Decimal, чтобы избежать проблем двоичной точности и лишнего округления
                        hours_decimal = (
                            Decimal(worklog.timeSpentSeconds) / Decimal(3600)
                        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        # Убираем незначащие нули (например, 1.50 -> 1.5), но сохраняем 2 знака, если они значимы (например, 0.25)
                        hours_str = format(hours_decimal.normalize(), "f")

                        # Формируем месяц для проектной задачи
                        month_names = {
                            1: "Январь",
                            2: "Февраль",
                            3: "Март",
                            4: "Апрель",
                            5: "Май",
                            6: "Июнь",
                            7: "Июль",
                            8: "Август",
                            9: "Сентябрь",
                            10: "Октябрь",
                            11: "Ноябрь",
                            12: "Декабрь",
                        }
                        month_name = month_names.get(
                            worklog_date.month, f"Месяц {worklog_date.month}"
                        )

                        # Получаем тему задачи для отдельного столбца
                        issue_summary = (
                            issue.fields.summary
                            if hasattr(issue.fields, "summary")
                            else "Без темы"
                        )

                        # Формируем описание работы в формате "Номер задачи - Тема задачи: Состав работ"
                        # У worklog без комментария атрибута comment может не быть
                        worklog_comment = getattr(worklog, "comment", None)
                        if worklog_comment:
                            ticket_description = (
                                f"{issue.key} - {issue_summary}: {worklog_comment}"
                            )
                        else:
                            ticket_description = f"{issue.key} - {issue_summary}"

                        # Определяем название проектной задачи:
                        # Если проект AKR и тема задачи начинается с T****, используем только этот код
                        # Начиная с 2026 года добавляем год к названию
                        if worklog_date.year >= 2026:
                            project_task_value = (
                                f"Сопровождение {month_name} {worklog_date.year}"
                            )
                        else:
                            project_task_value = f"Сопровождение {month_name}"
                        try:
                            if project_key == "AKR" and isinstance(issue_summary, str):
                                m = re.match(r"^(T\d+)", issue_summary.strip())
                                if m:
                                    project_task_value = m.group(1)
                        except Exception:
                            # В случае любых проблем оставляем значение по умолчанию
                            if worklog_date.year >= 2026:
                                project_task_value = (
                                    f"Сопровождение {month_name} {worklog_date.year}"
                                )
                            else:
                                project_task_value = f"Сопровождение {month_name}"

                        worklog_data = {
                            # Дата с ведущими нулями: строки сортируются по дате корректно
                            "date": worklog_date.strftime("%Y-%m-%d %H:%M"),
                            "executor": author_name,
                            "hours": hours_str.replace(
                                ".", ","
                            ),  # Заменяем точку на запятую для Excel
                            "description": ticket_description,
                            "project_task": project_task_value,
                            "task_summary": issue_summary,  # Тема задачи в отдельном столбце
                            "project": issue.fields.project.name,
                        }

                        worklogs_data.append(worklog_data)

            logger.info(
                f"Найдено {len(worklogs_data)} записей трудозатрат для проекта {project_key}"
            )
            return worklogs_data

        except Exception as e:
            # Пробрасываем ошибку: иначе сбой Jira (истёкший PAT, таймаут)
            # выглядит для пользователя как «трудозатраты не найдены»
            logger.error(f"Ошибка получения трудозатрат: {e}")
            raise

    def test_current_connection(self) -> bool:
        """Проверить текущее соединение с Jira"""
        if not self.jira:
            logger.error("Jira клиент не инициализирован")
            return False

        try:
            user = self.jira.current_user()
            logger.info(f"Подключен к Jira как: {user}")
            return True
        except Exception as e:
            logger.error(f"Ошибка тестирования соединения с Jira: {e}")
            return False
