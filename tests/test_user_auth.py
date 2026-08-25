import json

from user_auth import AUTH_SCHEME_PAT, UserAuthManager


def test_legacy_login_password_sessions_are_reset(tmp_path):
    sessions_file = tmp_path / "user_sessions.json"
    sessions_file.write_text(
        json.dumps(
            {
                "user-1": {
                    "jira_username": "encrypted-login",
                    "jira_token": "encrypted-password",
                    "authenticated": True,
                }
            }
        ),
        encoding="utf-8",
    )

    manager = UserAuthManager(str(sessions_file))

    assert manager.is_user_authenticated("user-1") is False
    assert manager.needs_pat_reauth("user-1") is True
    assert manager.get_user_token("user-1") is None
    assert "user-1" in manager.get_users_pending_pat_notice()

    saved = json.loads(sessions_file.read_text(encoding="utf-8"))
    assert saved["user-1"]["authenticated"] is False
    assert "jira_username" not in saved["user-1"]
    assert "jira_token" not in saved["user-1"]


def test_pat_session_is_kept(tmp_path):
    sessions_file = tmp_path / "user_sessions.json"
    manager = UserAuthManager(str(sessions_file))
    manager.save_user_credentials("user-2", "server-pat", display_name="j.doe")

    reloaded = UserAuthManager(str(sessions_file))

    assert reloaded.is_user_authenticated("user-2") is True
    assert reloaded.needs_pat_reauth("user-2") is False
    assert reloaded.get_user_token("user-2") == "server-pat"
    assert reloaded.get_jira_display_name("user-2") == "j.doe"
    assert reloaded.get_authenticated_users_count() == 1


def test_old_username_flow_is_cleared(tmp_path):
    sessions_file = tmp_path / "user_sessions.json"
    sessions_file.write_text(
        json.dumps(
            {
                "user-3": {
                    "step": "waiting_token",
                    "temp_username": "john.doe",
                    "authenticated": False,
                }
            }
        ),
        encoding="utf-8",
    )

    manager = UserAuthManager(str(sessions_file))
    session = manager.get_user_session("user-3")

    assert session.get("step") is None
    assert "temp_username" not in session
    assert manager.needs_pat_reauth("user-3") is True


def test_new_pat_waiting_flow_is_not_reset(tmp_path):
    sessions_file = tmp_path / "user_sessions.json"
    sessions_file.write_text(
        json.dumps(
            {
                "user-4": {
                    "step": "waiting_token",
                    "authenticated": False,
                }
            }
        ),
        encoding="utf-8",
    )

    manager = UserAuthManager(str(sessions_file))
    session = manager.get_user_session("user-4")

    assert session.get("step") == "waiting_token"
    assert manager.needs_pat_reauth("user-4") is False
    assert session.get("auth_scheme") != AUTH_SCHEME_PAT
