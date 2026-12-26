"""Exercise repeated starts and polls with scripted Steam replies and real on-disk history."""

import csv
import json
import socket
from collections import Counter
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import steam_monitor as monitor
from test_email_html import STEAM_ID, ScriptedSteamWebAPI, StopScenario, cycle, structural_diff


FIRST = "76561198000999101"
SECOND = "76561198000999102"
BEFORE = cycle(personaname="Before", level=11, xp=1111, friends=(FIRST,))
AFTER = cycle(personaname="After", level=12, xp=1222, friends=(SECOND,))
EVENTS = {"name_change", "steam_level_change", "total_xp_change", "friends_count_change", "friend_added", "friend_removed"}
START = 1800000000
CSV_PATH = Path("profile.csv")
LEVEL = "IPlayerService.GetSteamLevel"
BADGES = "IPlayerService.GetBadges"
FRIENDS = "ISteamUser.GetFriendList"
GROUPS = {
    "level_xp": ("STEAM_LEVEL_XP_NOTIFICATION", "WEBHOOK_LEVEL_XP_NOTIFICATION"),
    "friends": ("FRIENDS_NOTIFICATION", "WEBHOOK_FRIENDS_NOTIFICATION"),
    "name": ("NAME_CHANGE_NOTIFICATION", "WEBHOOK_NAME_CHANGE_NOTIFICATION"),
}


@pytest.fixture(autouse=True)
# Keep all files in the test directory and all external delivery behind test doubles.
def isolate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = {
        "STEAM_LEVEL_XP_CHECK": True, "FRIENDS_CHECK": True, "GAMES_LIBRARY_CHECK": False,
        "REPORT_CHANGES_AFTER_RESTART": True, "STEAM_STATUS_FILE": "", "FILE_SUFFIX": "",
        "STEAM_CHECK_INTERVAL": 60, "LIVENESS_REMINDER_SECONDS": 0, "WEBHOOK_ENABLED": True,
        "ERROR_NOTIFICATION": False, "WEBHOOK_ERROR_NOTIFICATION": False, "REPORTS_PRINTED": 0,
        "DEBUG_MODE": False, "VERBOSE_MODE": False, "MONITORING_ACTIVE": False,
    }
    for email, webhook in GROUPS.values():
        settings[email] = settings[webhook] = True
    for key, value in settings.items():
        monkeypatch.setattr(monitor, key, value)
    monkeypatch.setattr(monitor, "email_settings_problem", lambda: None)
    monkeypatch.setattr(monitor, "webhook_settings_problem", lambda: None)
    monkeypatch.setattr(socket.socket, "connect", lambda *_args: pytest.fail("Unexpected network access"))


# Each call starts a new monitor in the same directory. The first cycle ends at the first sleep.
def run(monkeypatch, *cycles, start=START, friend_delay=0):
    api = ScriptedSteamWebAPI(cycles)
    scripted_call = api.call
    calls = Counter()
    now = [start]
    emails, webhooks = [], []

    # An unavailable endpoint never prevents the other endpoints from returning this cycle's values.
    def call(endpoint, **kwargs):
        calls[endpoint] += 1
        if endpoint == "ISteamUser.GetPlayerSummaries" and str(kwargs["steamids"]) != str(STEAM_ID):
            now[0] += friend_delay
        if endpoint in api.state:
            reply = api.state[endpoint]
            if isinstance(reply, Exception):
                raise reply
            return reply
        return scripted_call(endpoint, **kwargs)

    # Advance the scripted scenario only at a polling boundary.
    def advance(seconds):
        api.index += 1
        if api.index == len(cycles):
            raise StopScenario()
        now[0] += seconds

    # Capture actual channel choices and both email formats before external delivery.
    def email(_subject, body, body_html, *_args):
        emails.append((body, body_html))
        return 0

    # Preserve the event type so the tests can distinguish independent subscriptions.
    def webhook(_subject, body, notification_type, **_kwargs):
        webhooks.append((notification_type, body))
        return 0

    api.call = call
    monkeypatch.setattr(monitor, "steam_web_api_client", lambda: api)
    monkeypatch.setattr(monitor, "send_email", email)
    monkeypatch.setattr(monitor, "send_webhook", webhook)
    monkeypatch.setattr(monitor.time, "time", lambda: now[0])
    monkeypatch.setattr(monitor.time, "sleep", advance)
    with pytest.raises(StopScenario):
        monitor.steam_monitor_user(STEAM_ID, "", str(CSV_PATH))
    with CSV_PATH.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    return SimpleNamespace(rows=rows, emails=emails, webhooks=webhooks, calls=calls)


# Reuse the startup calls, compare before replacement and append to a populated legacy CSV exactly once.
def test_restart_reports_each_group_once_and_preserves_history(monkeypatch, capsys):
    first = run(monkeypatch, BEFORE, start=START - 600)
    assert not first.rows and not first.emails and not first.webhooks
    assert first.calls[LEVEL] == first.calls[BADGES] == first.calls[FRIENDS] == 1
    saved = json.loads(Path(f"steam_{STEAM_ID}_profile.json").read_text(encoding="utf-8"))
    assert saved["steamid"] == str(STEAM_ID)
    assert saved["friends"]["value"] == [FIRST]
    assert len(json.loads(Path(monitor.default_status_file(STEAM_ID)).read_text(encoding="utf-8"))) == 3
    assert not Path(monitor.default_games_file(STEAM_ID)).exists()

    header = ["Date", "Event", "OldValue", "NewValue", "Delta", "FriendSteamID", "FriendPersona", "FriendRealName"]
    with CSV_PATH.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerow(["old date", "name_change", "Older", "Before", "", "", "", ""])
    prefix = CSV_PATH.read_bytes()
    result = run(monkeypatch, AFTER, AFTER, friend_delay=90)
    assert CSV_PATH.read_bytes().startswith(prefix)
    assert capsys.readouterr().out.count("Timestamp:\t\t\t" + monitor.get_date_from_ts(START)) >= 3
    assert len(result.rows) == 1 + len(EVENTS)
    for row in result.rows[1:]:
        assert list(row) == header and None not in row.values()
        assert row["Date"] == str(datetime.fromtimestamp(START))
    events = {row["Event"]: row for row in result.rows[1:]}
    assert set(events) == EVENTS
    assert events["friends_count_change"]["Delta"] == "0"
    assert events["friend_added"]["FriendSteamID"] == SECOND
    assert events["friend_removed"]["FriendSteamID"] == FIRST
    assert events["friend_added"]["FriendPersona"] == f"Friend{SECOND}"
    assert events["name_change"]["OldValue"] == "Before"
    assert events["steam_level_change"]["Delta"] == "1"
    assert events["total_xp_change"]["Delta"] == "111"
    assert len(result.emails) == 3
    assert sorted(kind for kind, _ in result.webhooks) == sorted(GROUPS)
    for body, body_html in result.emails:
        assert not structural_diff(body, body_html)
        assert "exact change time is unknown" in body
        assert monitor.get_date_from_ts(START - 600) in body
        assert monitor.get_date_from_ts(START) in body
    unchanged = run(monkeypatch, AFTER, start=START + 600)
    assert unchanged.rows == result.rows and not unchanged.emails and not unchanged.webhooks


# Disable every channel except one subscription, leaving the full local record unchanged.
@pytest.mark.parametrize("group,marker", [("level_xp", "1222"), ("friends", SECOND), ("name", "Before"), (None, "")])
@pytest.mark.parametrize("channel", ["email", "webhook"])
def test_independent_subscriptions(monkeypatch, capsys, group, marker, channel):
    run(monkeypatch, BEFORE)
    for kind, (email, webhook) in GROUPS.items():
        monkeypatch.setattr(monitor, email, group == kind and channel == "email")
        monkeypatch.setattr(monitor, webhook, group == kind and channel == "webhook")
    result = run(monkeypatch, AFTER)
    assert sorted(row["Event"] for row in result.rows) == sorted(EVENTS)
    output = capsys.readouterr().out
    assert FIRST in output and SECOND in output and "exact change time is unknown" in output
    assert len(result.emails) == int(group is not None and channel == "email")
    assert [kind for kind, _ in result.webhooks] == ([group] if group and channel == "webhook" else [])
    for body, _ in result.emails:
        assert marker in body


# A private list, missing XP or an incomplete list is not evidence of zero XP or zero friends.
@pytest.mark.parametrize("unavailable", [RuntimeError("Private"), {}, {"friendslist": {}}, {"friendslist": {"friends": [{"steamid": SECOND}, {}]}}])
def test_partial_response_retains_other_fields_until_recovery(monkeypatch, unavailable):
    run(monkeypatch, BEFORE)
    partial = {**BEFORE, "level": 12, BADGES: {"response": {}}, FRIENDS: unavailable}
    result = run(monkeypatch, partial, partial)
    assert [row["Event"] for row in result.rows] == ["steam_level_change"]
    assert [kind for kind, _ in result.webhooks] == ["level_xp"]
    recovered = {**BEFORE, "level": 12, "xp": 0, "friends": ()}
    result = run(monkeypatch, partial, recovered, recovered, start=START + 600)
    assert sorted(row["Event"] for row in result.rows[1:]) == ["friend_removed", "friends_count_change", "total_xp_change"]
    assert all(row["Date"] == str(datetime.fromtimestamp(START + 660)) for row in result.rows[1:])
    assert sorted(kind for kind, _ in result.webhooks) == ["friends", "level_xp"]
    assert all("exact change time is unknown" in body for _, body in result.webhooks)


# XP and level share an alert setting but each comparison has its own last successful reading.
def test_level_outage_does_not_delay_xp_or_erase_the_saved_level(monkeypatch):
    run(monkeypatch, BEFORE, start=START - 600)
    partial = {**BEFORE, LEVEL: RuntimeError("Unavailable"), "xp": 1222}
    complete = {**BEFORE, "level": 12, "xp": 1222}
    result = run(monkeypatch, partial, complete, complete)
    assert [(row["Event"], row["OldValue"]) for row in result.rows] == [("total_xp_change", "1111"), ("steam_level_change", "11")]
    assert [kind for kind, _ in result.webhooks] == ["level_xp", "level_xp"]
    for _, body in result.webhooks:
        assert monitor.get_date_from_ts(START - 600) in body
        assert "exact change time is unknown" in body


# The existing games comparison still delivers separately when all profile groups change at startup.
def test_profile_and_games_reports_coexist(monkeypatch):
    monkeypatch.setattr(monitor, "GAMES_LIBRARY_CHECK", True)
    monkeypatch.setattr(monitor, "GAMES_LIBRARY_NOTIFICATION", True)
    monkeypatch.setattr(monitor, "WEBHOOK_GAMES_NOTIFICATION", True)
    run(monkeypatch, BEFORE)
    changed = {**AFTER, "owned": (570,)}
    result = run(monkeypatch, changed, changed)
    assert len(result.emails) == 4
    assert sorted(kind for kind, _ in result.webhooks) == ["friends", "games", "level_xp", "name"]
    assert [row["Event"] for row in result.rows].count("games_library_change") == 1
    games = json.loads(Path(monitor.default_games_file(STEAM_ID)).read_text(encoding="utf-8"))
    assert set(games) == {"game_count", "appids", "app_names"} and games["appids"] == [570]


# Failed startup requests leave their first success silent even if another field has already changed.
def test_opt_out_initializes_fields_independently_then_reports_normal_changes(monkeypatch, capsys):
    run(monkeypatch, BEFORE)
    monkeypatch.setattr(monitor, "REPORT_CHANGES_AFTER_RESTART", False)
    startup = {**AFTER, BADGES: RuntimeError("Unavailable"), FRIENDS: {}}
    later = cycle(personaname="Later", level=13, xp=1333, friends=(FIRST,))
    result = run(monkeypatch, startup, AFTER, later, later)
    assert sorted(row["Event"] for row in result.rows) == sorted(EVENTS)
    assert all(row["Date"] == str(datetime.fromtimestamp(START + 120)) for row in result.rows)
    assert {row["OldValue"] for row in result.rows} == {"After", "12", "1222", "1", ""}
    assert sorted(kind for kind, _ in result.webhooks) == sorted(GROUPS)
    assert len(result.emails) == 3
    assert "exact change time is unknown" not in capsys.readouterr().out
    assert all("exact change time is unknown" not in body for body, _ in result.emails)


# A missing name must not erase the saved one. The recovered name is sanitized before storage and display.
def test_missing_then_untrusted_display_name(monkeypatch):
    run(monkeypatch, BEFORE)
    missing = {**BEFORE, "personaname": None}
    renamed = {**BEFORE, "personaname": "\x1b[31m<New> 中文\r\n"}
    result = run(monkeypatch, missing, renamed, renamed, start=START + 600)
    row, = result.rows
    assert (row["Event"], row["OldValue"], row["NewValue"]) == ("name_change", "Before", "<New> 中文")
    body, body_html = result.emails[0]
    assert "exact change time is unknown" in body and "\x1b" not in body
    assert "&lt;New&gt;" in body_html and not structural_diff(body, body_html)
    saved = json.loads(Path(f"steam_{STEAM_ID}_profile.json").read_text(encoding="utf-8"))
    assert saved["persona_name"]["value"] == "<New> 中文"


# Optional output failures do not roll back observations or replay alerts on the following poll.
@pytest.mark.parametrize("output,count", [("write_profile_csv_entry", len(EVENTS)), ("send_notification_channels", 3)])
def test_output_failure_does_not_stall_any_field(monkeypatch, output, count):
    run(monkeypatch, BEFORE)
    attempts = []

    # Fail only the named output and leave the actual profile state writer in place.
    def fail(*_args, **_kwargs):
        attempts.append(True)
        raise OSError("Unavailable output")

    monkeypatch.setattr(monitor, output, fail)
    result = run(monkeypatch, AFTER, AFTER)
    assert len(attempts) == count
    if output == "write_profile_csv_entry":
        assert len(result.emails) == 3 and not result.rows
    else:
        assert sorted(row["Event"] for row in result.rows) == sorted(EVENTS) and not result.emails
    run(monkeypatch, AFTER, start=START + 600)
    assert len(attempts) == count


# Display names remain automatic when every optional check is off. Re-enabling resumes the old checks.
def test_disabled_checks_retain_their_baselines(monkeypatch):
    run(monkeypatch, BEFORE)
    with monkeypatch.context() as disabled:
        disabled.setattr(monitor, "STEAM_LEVEL_XP_CHECK", False)
        disabled.setattr(monitor, "FRIENDS_CHECK", False)
        disabled.setattr(monitor, "WEBHOOK_ENABLED", False)
        result = run(disabled, AFTER, AFTER)
    assert not result.calls[LEVEL] and not result.calls[BADGES] and not result.calls[FRIENDS]
    assert [row["Event"] for row in result.rows] == ["name_change"]
    assert len(result.emails) == 1 and not result.webhooks
    result = run(monkeypatch, AFTER, start=START + 600)
    assert sorted(kind for kind, _ in result.webhooks) == ["friends", "level_xp"]
    assert sorted(row["Event"] for row in result.rows) == sorted(EVENTS)


# A large same-count replacement keeps every individual row, even those omitted from both channels.
def test_large_friend_replacement_bounds_only_notifications(monkeypatch, capsys):
    old = [str(int(FIRST) + i) for i in range(8)]
    new = [str(int(FIRST) + i) for i in range(10, 18)]
    run(monkeypatch, cycle(friends=old))
    result = run(monkeypatch, cycle(friends=reversed(new)))
    output = capsys.readouterr().out
    assert len(result.emails) == len(result.webhooks) == 1
    body, body_html = result.emails[0]
    assert not structural_diff(body, body_html)
    assert len(result.rows) == 17
    for ids, event in [(old, "friend_removed"), (new, "friend_added")]:
        assert sorted(row["FriendSteamID"] for row in result.rows if row["Event"] == event) == ids
        assert all(sid in output for sid in ids)
        for text in (body, result.webhooks[0][1]):
            assert [sid for sid in ids if sid in text] == ids[:5]
            assert text.count("8 total, 3 omitted") == 2
