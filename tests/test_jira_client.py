import pytest
from jira.exceptions import JIRAError
from requests.exceptions import Timeout

from jira_client import JiraClient


def test_test_connection_uses_configured_timeout(monkeypatch):
    captured_kwargs = {}

    class FakeJira:
        def __init__(self, *args, **kwargs):
            captured_kwargs.update(kwargs)

        def current_user(self):
            return "demo-user"

    monkeypatch.setattr("jira_client.JIRA", FakeJira)
    monkeypatch.setattr("jira_client.Config.JIRA_REQUEST_TIMEOUT", 7, raising=False)

    client = JiraClient()
    success, display_name = client.test_connection("pat-token")

    assert success is True
    assert display_name == "demo-user"
    assert captured_kwargs["timeout"] == (7, 7)
    assert captured_kwargs["token_auth"] == "pat-token"
    assert "basic_auth" not in captured_kwargs


def test_test_connection_returns_human_message_on_timeout(monkeypatch):
    class FakeJira:
        def __init__(self, *args, **kwargs):
            raise Timeout("jira did not respond in time")

    monkeypatch.setattr("jira_client.JIRA", FakeJira)
    monkeypatch.setattr("jira_client.Config.JIRA_REQUEST_TIMEOUT", 5, raising=False)

    client = JiraClient()
    success, message = client.test_connection("pat-token")

    assert success is False
    assert "Таймаут" in message


def test_test_connection_mentions_pat_on_unauthorized(monkeypatch):
    class FakeJira:
        def __init__(self, *args, **kwargs):
            raise JIRAError(status_code=401, text="Unauthorized")

    monkeypatch.setattr("jira_client.JIRA", FakeJira)

    client = JiraClient()
    success, message = client.test_connection("bad-token")

    assert success is False
    assert "Personal Access Token" in message
    assert "пароль" not in message.lower()


class _Obj:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def test_worklogs_handle_missing_comment_and_hidden_email():
    captured = {}

    class FakeJira:
        def search_issues(self, jql, **kwargs):
            captured["jql"] = jql
            captured["kwargs"] = kwargs
            fields = _Obj(summary="Задача", project=_Obj(name="Проект"))
            return [_Obj(key="PRJ-1", fields=fields)]

        def worklogs(self, issue_key):
            author = _Obj(name="j.doe", emailAddress="")
            # Нет атрибута comment — так Jira отдаёт worklog без комментария
            return [
                _Obj(
                    started="2025-09-05T10:00:00.000+0300",
                    author=author,
                    timeSpentSeconds=5400,
                )
            ]

    client = JiraClient()
    client.jira = FakeJira()
    worklogs = client.get_worklogs_for_project("PRJ", "2025-09-01", "2025-09-30")

    assert captured["kwargs"]["maxResults"] is False
    assert 'project = "PRJ"' in captured["jql"]
    assert len(worklogs) == 1
    assert worklogs[0]["executor"] == "j.doe"
    assert worklogs[0]["hours"] == "1,5"
    assert worklogs[0]["description"] == "PRJ-1 - Задача"
    # Дата с ведущими нулями, чтобы сортировка строк совпадала с хронологией
    assert worklogs[0]["date"] == "2025-09-05 00:00"


def test_worklogs_errors_are_raised():
    class FakeJira:
        def search_issues(self, jql, **kwargs):
            raise JIRAError(status_code=401, text="Unauthorized")

    client = JiraClient()
    client.jira = FakeJira()

    with pytest.raises(JIRAError):
        client.get_worklogs_for_project("PRJ", "2025-09-01", "2025-09-30")
