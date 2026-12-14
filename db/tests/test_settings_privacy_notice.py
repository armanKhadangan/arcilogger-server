"""The organisation's own KVKK privacy notice text (sales-readiness finding E3).

``privacy.notice_text_tr`` and ``privacy.notice_text_en`` hold the notice the organisation's
counsel approved, as plain text; empty (the shipped default) keeps the built-in draft. A text
change must come with a new ``privacy.notice_version`` in the same write, one no user accepted
yet, so everyone accepts the new text again; a version change may never go back to a version
users already accepted (their acceptance was of another text). The English text is optional but
never stands without the Turkish one. Every text below is fictional.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from arcilogger_db.models import AuditLog, PrivacyNoticeAcceptance, User
from arcilogger_db.settings import (
    DEFAULT_SETTINGS,
    PRIVACY_NOTICE_CODES,
    PRIVACY_NOTICE_TEXT_KEYS,
    PRIVACY_NOTICE_TEXT_MAX,
    REAUTH_KEYS,
    SETTING_ERRORS,
    SettingValueError,
    check_settings_together,
    get_setting,
    validate_setting,
)
from arcilogger_db.settings_admin import change_setting, reset_setting
from arcilogger_db.settings_meta import setting_meta

TR = "privacy.notice_text_tr"
EN = "privacy.notice_text_en"
VERSION = "privacy.notice_version"
#: A fictional approved text of Örnek A.Ş. (two paragraphs).
TEXT_TR = "Örnek A.Ş. çalışan aydınlatma metni.\n\nİkinci paragraf: ayrıntılar."
TEXT_EN = "Örnek A.Ş. employee privacy notice.\n\nSecond paragraph: details."


def _accept(session: Session, version: str, username: str = "ayse.yilmaz") -> None:
    user = session.scalar(select(User).where(User.username == username))
    if user is None:
        user = User(username=username, display_name="Ayşe Yılmaz", role="hr", password_hash="!")
        session.add(user)
        session.flush()
    session.add(PrivacyNoticeAcceptance(user_id=user.id, version=version))
    session.flush()


def _entries(session: Session) -> list[AuditLog]:
    return list(
        session.scalars(
            select(AuditLog).where(AuditLog.action == "settings.change").order_by(AuditLog.id)
        )
    )


# -- the settings and their values -----------------------------------------------------------------


def test_the_texts_are_empty_by_default_and_need_a_reauthentication() -> None:
    assert PRIVACY_NOTICE_TEXT_KEYS == (TR, EN)
    assert (DEFAULT_SETTINGS[TR], DEFAULT_SETTINGS[EN]) == ("", "")
    assert {TR, EN, VERSION} <= REAUTH_KEYS
    for key in (TR, EN):
        meta = setting_meta(key)
        assert (meta.group, meta.type, meta.reauth, meta.locked) == (
            "security",
            "string",
            True,
            False,
        )


@pytest.mark.parametrize("key", [TR, EN])
@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("", ""),
        ("   \n ", ""),
        (TEXT_TR, TEXT_TR),
        # Windows line ends become \n, the text is trimmed, tabs and inner spaces stay.
        ("  Birinci\r\nikinci\r\rüçüncü\tsatır  \n", "Birinci\nikinci\n\nüçüncü\tsatır"),
        # Markup is kept as typed: it is plain text, never interpreted.
        ("<b>Kalın</b> **değil**", "<b>Kalın</b> **değil**"),
        # (An id of its own: a 20000-character id would not fit in PYTEST_CURRENT_TEST.)
        pytest.param("x" * PRIVACY_NOTICE_TEXT_MAX, "x" * PRIVACY_NOTICE_TEXT_MAX, id="longest"),
    ],
)
def test_a_text_is_stored_as_plain_text(key: str, value: str, stored: str) -> None:
    assert validate_setting(key, value) == stored


@pytest.mark.parametrize("key", [TR, EN])
@pytest.mark.parametrize(
    ("value", "code"),
    [
        pytest.param("x" * (PRIVACY_NOTICE_TEXT_MAX + 1), "setting_text_too_long", id="too-long"),
        ("Metin\x00sonu", "setting_text_characters"),
        ("Metin\x1bsonu", "setting_text_characters"),
        ("Metin\u202esonu", "setting_text_characters"),  # right-to-left override
        ("Metin\u2066sonu", "setting_text_characters"),  # left-to-right isolate
        (["liste"], "setting_type"),
    ],
)
def test_a_text_is_refused_with_its_code(key: str, value: Any, code: str) -> None:
    with pytest.raises(SettingValueError) as caught:
        validate_setting(key, value)
    assert (caught.value.key, caught.value.code) == (key, code)
    assert caught.value.message_tr
    assert caught.value.message_en
    assert "{" not in caught.value.message_tr + caught.value.message_en
    if code == "setting_text_too_long":
        assert str(PRIVACY_NOTICE_TEXT_MAX) in caught.value.message_tr
        assert str(PRIVACY_NOTICE_TEXT_MAX) in caught.value.message_en


def test_the_rules_have_both_texts() -> None:
    assert set(PRIVACY_NOTICE_CODES) == {
        "setting_notice_version_required",
        "setting_notice_version_used",
        "setting_notice_text_tr_required",
    }
    for code in (*PRIVACY_NOTICE_CODES, "setting_text_too_long", "setting_text_characters"):
        message_tr, message_en = SETTING_ERRORS[code]
        assert message_tr.endswith(".")
        assert message_en.endswith(".")
        assert message_tr != message_en


# -- a text change needs a new version -----------------------------------------------------------


def test_a_text_change_without_a_new_version_is_refused(db_session: Session) -> None:
    """Refused even before anyone accepted: the version must be chosen with the text."""
    with pytest.raises(SettingValueError) as caught:
        change_setting(db_session, TR, TEXT_TR, actor="ayse")
    refusal = caught.value
    assert (refusal.key, refusal.code) == (TR, "setting_notice_version_required")
    assert refusal.message_tr == SETTING_ERRORS["setting_notice_version_required"][0]
    assert refusal.message_en == SETTING_ERRORS["setting_notice_version_required"][1]
    assert get_setting(db_session, TR) == ""
    assert not _entries(db_session)


@pytest.mark.parametrize("order", [(TR, VERSION), (VERSION, TR)])
def test_a_text_with_a_new_version_is_written_and_audited(
    db_session: Session, order: tuple[str, str]
) -> None:
    """``PATCH /settings`` writes one key after the other with the others as ``together``: the
    order does not matter, and each key gets its own ``settings.change`` entry."""
    _accept(db_session, "1")
    values = {TR: TEXT_TR, VERSION: "2026-1"}
    for key in order:
        change_setting(db_session, key, values[key], actor="ayse", together=values)
    assert (get_setting(db_session, TR), get_setting(db_session, VERSION)) == (TEXT_TR, "2026-1")
    audited = {entry.target: entry.details for entry in _entries(db_session)}
    assert audited == {
        f"setting:{TR}": {"old": "", "new": TEXT_TR},
        f"setting:{VERSION}": {"old": "1", "new": "2026-1"},
    }


def test_the_new_version_must_be_one_nobody_accepted(db_session: Session) -> None:
    """A version someone accepted (here of an earlier text) is refused on the version's field;
    nothing is written."""
    _accept(db_session, "1")
    _accept(db_session, "2026-1")
    errors = check_settings_together(db_session, {TR: TEXT_TR, VERSION: "2026-1"})
    assert [(error.key, error.code) for error in errors] == [
        (VERSION, "setting_notice_version_used")
    ]
    with pytest.raises(SettingValueError):
        change_setting(
            db_session, TR, TEXT_TR, actor="ayse", together={TR: TEXT_TR, VERSION: "2026-1"}
        )
    assert get_setting(db_session, TR) == ""
    assert not _entries(db_session)


def test_a_version_users_accepted_before_is_never_taken_again(db_session: Session) -> None:
    """Their acceptance was of the text of that time: going back to it would count it for
    another text. Refused for a change and for a reset alike; a new version passes."""
    _accept(db_session, "1")
    change_setting(db_session, VERSION, "2", actor="ayse")
    with pytest.raises(SettingValueError) as caught:
        change_setting(db_session, VERSION, "1", actor="ayse")
    assert (caught.value.key, caught.value.code) == (VERSION, "setting_notice_version_used")
    assert caught.value.message_tr == SETTING_ERRORS["setting_notice_version_used"][0]
    with pytest.raises(SettingValueError) as caught:
        reset_setting(db_session, VERSION, actor="ayse")
    assert caught.value.code == "setting_notice_version_used"
    assert get_setting(db_session, VERSION) == "2"
    change_setting(db_session, VERSION, "3", actor="ayse")
    assert get_setting(db_session, VERSION) == "3"


def test_an_unchanged_version_in_the_write_counts_only_while_nobody_accepted_it(
    db_session: Session,
) -> None:
    """An API client may send the version in force with the text: allowed only while no user
    accepted it, so nobody's acceptance is of another text."""
    assert check_settings_together(db_session, {TR: TEXT_TR, VERSION: "1"}) == []
    _accept(db_session, "1")
    errors = check_settings_together(db_session, {TR: TEXT_TR, VERSION: "1"})
    assert [(error.key, error.code) for error in errors] == [
        (TR, "setting_notice_version_required")
    ]


def test_going_back_to_the_built_in_text_needs_a_new_version_too(db_session: Session) -> None:
    values = {TR: TEXT_TR, VERSION: "2"}
    for key, value in values.items():
        change_setting(db_session, key, value, actor="ayse", together=values)
    _accept(db_session, "2")
    with pytest.raises(SettingValueError) as caught:
        reset_setting(db_session, TR, actor="ayse")
    assert (caught.value.key, caught.value.code) == (TR, "setting_notice_version_required")
    cleared = {TR: "", VERSION: "3"}
    for key, value in cleared.items():
        change_setting(db_session, key, value, actor="ayse", together=cleared)
    assert (get_setting(db_session, TR), get_setting(db_session, VERSION)) == ("", "3")


def test_the_english_text_needs_the_turkish_one(db_session: Session) -> None:
    errors = check_settings_together(db_session, {EN: TEXT_EN, VERSION: "2"})
    assert [(error.key, error.code) for error in errors] == [
        (EN, "setting_notice_text_tr_required")
    ]
    both = {TR: TEXT_TR, EN: TEXT_EN, VERSION: "2"}
    for key, value in both.items():
        change_setting(db_session, key, value, actor="ayse", together=both)
    # Clearing the Turkish text alone would leave the English one without it.
    errors = check_settings_together(db_session, {TR: "", VERSION: "3"})
    assert [(error.key, error.code) for error in errors] == [
        (TR, "setting_notice_text_tr_required")
    ]
    # The English text alone may go: the Turkish one is shown in both languages.
    assert check_settings_together(db_session, {EN: "", VERSION: "3"}) == []


def test_other_settings_are_not_affected(db_session: Session) -> None:
    _accept(db_session, "1")
    assert check_settings_together(db_session, {"lookup.tolerance_seconds": 90}) == []
    assert check_settings_together(db_session, {TR: "", EN: ""}) == []  # unchanged
