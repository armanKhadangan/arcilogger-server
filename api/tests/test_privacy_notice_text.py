"""The organisation's own KVKK privacy notice text through the API (sales-readiness finding E3).

Ayarlar → Uygulama ayarları → "Oturum, parola ve gizlilik" stores the notice text the
organisation's counsel approved (``privacy.notice_text_tr``, optionally ``privacy.notice_text_en``)
through the ordinary ``PATCH /settings``: administrators only, with a recent re-authentication,
audited as ``settings.change`` like every setting, and only together with a new
``privacy.notice_version``. ``GET /auth/me`` (and ``POST /auth/privacy-notice``) hand the stored
text to every fully signed-in user, so the acceptance dialog shows it instead of the built-in
draft; ``null`` keeps the draft. Every text is fictional.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from arcilogger_api.auth.accounts import accept_privacy
from arcilogger_api.security import hash_token
from arcilogger_api.testing import LoggedIn
from arcilogger_db.models import AuditLog, UserSession
from arcilogger_db.settings import SETTING_ERRORS, get_setting

Login = Callable[..., LoggedIn]
URL = "/api/v1/settings"
ME = "/api/v1/auth/me"
TR = "privacy.notice_text_tr"
EN = "privacy.notice_text_en"
VERSION = "privacy.notice_version"
TEXT_TR = "Örnek A.Ş. çalışan aydınlatma metni.\n\n<b>İkinci</b> paragraf."
TEXT_EN = "Örnek A.Ş. employee privacy notice.\n\n<b>Second</b> paragraph."


def recent(factory: sessionmaker[Session], who: LoggedIn) -> None:
    with factory() as session:
        session.execute(
            update(UserSession)
            .where(UserSession.token_hash == hash_token(who.session_token))
            .values(reauthenticated_at=datetime.now(UTC))
        )
        session.commit()


def accept(factory: sessionmaker[Session], who: LoggedIn, version: str) -> None:
    with factory() as session:
        accept_privacy(session, who.user_id, version, ip=None)
        session.commit()


def stored(factory: sessionmaker[Session], key: str) -> object:
    with factory() as session:
        return get_setting(session, key)


def audited(factory: sessionmaker[Session]) -> list[tuple[str | None, object]]:
    with factory() as session:
        return [
            (entry.target, entry.details)
            for entry in session.scalars(
                select(AuditLog).where(AuditLog.action == "settings.change").order_by(AuditLog.id)
            )
        ]


def test_the_texts_are_listed_in_the_privacy_group(client: TestClient, login_as: Login) -> None:
    login_as(client, "admin")
    groups = client.get(URL).json()["groups"]
    security = next(group for group in groups if group["id"] == "security")
    listed = {item["key"]: item for item in security["settings"]}
    for key in (TR, EN):
        item = listed[key]
        assert (item["type"], item["value"], item["default"]) == ("string", "", "")
        assert (item["reauth"], item["locked"], item["is_default"]) == (True, False, True)


def test_a_text_is_stored_with_a_new_version_and_audited(
    client: TestClient, login_as: Login, app_session_factory: sessionmaker[Session]
) -> None:
    who = login_as(client, "admin")
    accept(app_session_factory, who, "1")
    body = {"changes": [{"key": TR, "old": "", "value": TEXT_TR}]}
    recent(app_session_factory, who)

    alone = client.patch(URL, json=body)
    assert alone.status_code == 422, alone.text
    error = alone.json()["error"]
    assert error["code"] == "setting_invalid"
    assert error["details"] == [
        {
            "key": TR,
            "code": "setting_notice_version_required",
            "message_tr": SETTING_ERRORS["setting_notice_version_required"][0],
            "message_en": SETTING_ERRORS["setting_notice_version_required"][1],
        }
    ]
    assert "İkinci" not in alone.text  # the submitted text is never repeated
    assert stored(app_session_factory, TR) == ""

    # The version first in the body, the text after it: one write, the order does not matter.
    body["changes"] = [
        {"key": VERSION, "old": "1", "value": "2026-1"},
        {"key": TR, "old": "", "value": TEXT_TR.replace("\n", "\r\n") + "  "},
        {"key": EN, "old": "", "value": TEXT_EN},
    ]
    done = client.patch(URL, json=body)
    assert done.status_code == 200, done.text
    assert stored(app_session_factory, TR) == TEXT_TR  # plain text, line ends normalised
    assert stored(app_session_factory, EN) == TEXT_EN
    assert stored(app_session_factory, VERSION) == "2026-1"
    assert audited(app_session_factory) == [
        (f"setting:{VERSION}", {"old": "1", "new": "2026-1"}),
        (f"setting:{TR}", {"old": "", "new": TEXT_TR}),
        (f"setting:{EN}", {"old": "", "new": TEXT_EN}),
    ]


def test_a_text_change_needs_a_recent_reauthentication(
    client: TestClient, login_as: Login, app_session_factory: sessionmaker[Session]
) -> None:
    login_as(client, "admin")
    body = {
        "changes": [
            {"key": TR, "old": "", "value": TEXT_TR},
            {"key": VERSION, "old": "1", "value": "2"},
        ]
    }
    response = client.patch(URL, json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "reauth_required")
    assert stored(app_session_factory, TR) == ""


def test_only_administrators_store_the_text(
    client: TestClient, login_as: Login, app_session_factory: sessionmaker[Session]
) -> None:
    for role in ("auditor", "hr", "viewer"):
        who = login_as(client, role)
        recent(app_session_factory, who)
        response = client.patch(
            URL,
            json={
                "changes": [
                    {"key": TR, "old": "", "value": TEXT_TR},
                    {"key": VERSION, "old": "1", "value": "2"},
                ]
            },
        )
        assert (response.status_code, response.json()["error"]["code"]) == (403, "forbidden")
    assert stored(app_session_factory, TR) == ""


def test_a_reset_or_a_used_version_is_refused(
    client: TestClient, login_as: Login, app_session_factory: sessionmaker[Session]
) -> None:
    """Back to the built-in draft is a text change too (it needs a new version), and a version
    users accepted before cannot be taken again."""
    who = login_as(client, "admin")
    recent(app_session_factory, who)
    client.patch(
        URL,
        json={
            "changes": [
                {"key": TR, "old": "", "value": TEXT_TR},
                {"key": VERSION, "old": "1", "value": "2"},
            ]
        },
    )
    accept(app_session_factory, who, "2")
    reset = client.post(f"{URL}/{TR}/reset")
    assert reset.status_code == 422, reset.text
    assert [(item["key"], item["code"]) for item in reset.json()["error"]["details"]] == [
        (TR, "setting_notice_version_required")
    ]
    back = client.patch(URL, json={"changes": [{"key": VERSION, "old": "2", "value": "1"}]})
    assert back.status_code == 200, back.text  # nobody accepted "1" in this test
    accept(app_session_factory, who, "1")
    again = client.patch(URL, json={"changes": [{"key": VERSION, "old": "1", "value": "2"}]})
    assert again.status_code == 422
    assert [(item["key"], item["code"]) for item in again.json()["error"]["details"]] == [
        (VERSION, "setting_notice_version_used")
    ]
    assert stored(app_session_factory, VERSION) == "1"


def test_me_hands_the_stored_text_to_the_user_who_must_accept_it(
    app: FastAPI,
    client: TestClient,
    login_as: Login,
    app_session_factory: sessionmaker[Session],
) -> None:
    with TestClient(app, base_url="http://testserver") as admin:
        _the_text_reaches_the_viewer(admin, client, login_as, app_session_factory)


def _the_text_reaches_the_viewer(
    admin: TestClient,
    client: TestClient,
    login_as: Login,
    app_session_factory: sessionmaker[Session],
) -> None:
    boss = login_as(admin, "admin")
    recent(app_session_factory, boss)

    who = login_as(client, "viewer")
    notice = client.get(ME).json()["privacy_notice"]
    assert notice == {
        "version": "1",
        "accepted": False,
        "required": True,
        "text_tr": None,  # the built-in draft
        "text_en": None,
    }
    accept(app_session_factory, who, "1")

    saved = admin.patch(
        URL,
        json={
            "changes": [
                {"key": TR, "old": "", "value": TEXT_TR},
                {"key": VERSION, "old": "1", "value": "2026-1"},
            ]
        },
    )
    assert saved.status_code == 200, saved.text
    me = client.get(ME).json()
    assert me["next"] == "privacy_notice"  # a new text: everyone accepts again
    assert me["privacy_notice"] == {
        "version": "2026-1",
        "accepted": False,
        "required": True,
        "text_tr": TEXT_TR,
        "text_en": None,  # no English text: the dialog shows the Turkish one
    }
    accepted = client.post("/api/v1/auth/privacy-notice", json={"version": "2026-1"})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json() == {
        "version": "2026-1",
        "accepted": True,
        "required": True,
        "text_tr": TEXT_TR,
        "text_en": None,
    }
    assert client.get(ME).json()["next"] == "done"


def test_a_session_waiting_for_its_second_factor_gets_no_text(
    app: FastAPI,
    client: TestClient,
    login_as: Login,
    app_session_factory: sessionmaker[Session],
) -> None:
    with TestClient(app, base_url="http://testserver") as admin:
        recent(app_session_factory, login_as(admin, "admin"))
        saved = admin.patch(
            URL,
            json={
                "changes": [
                    {"key": TR, "old": "", "value": TEXT_TR},
                    {"key": EN, "old": "", "value": TEXT_EN},
                    {"key": VERSION, "old": "1", "value": "2"},
                ]
            },
        )
        assert saved.status_code == 200, saved.text
    login_as(client, "auditor", mfa_passed=False)
    notice = client.get(ME).json()["privacy_notice"]
    assert (notice["text_tr"], notice["text_en"]) == (None, None)
