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
