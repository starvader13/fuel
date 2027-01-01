"""Tests for fuel.py.

Run from the repository root with:

    python3 -B -m unittest discover -s tests -v

Nothing here talks to a real agent or to the network:
  - collectors that run a command are tested with fuel.subprocess.run patched
  - collectors that call a web API are tested with fuel.http_json patched
  - codex() really starts a child process, so a fake `codex` program (a tiny
    Python script written to a temporary folder) is put on PATH instead
API keys are fake values set with patch.dict; the real environment is not read.
"""
import contextlib
import http.client
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.dont_write_bytecode = True  # importing fuel must not leave a __pycache__ behind
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fuel  # noqa: E402  (must come after the sys.path line above)

UTC = timezone.utc
IST = timezone(timedelta(hours=5, minutes=30))  # a fixed offset, no tz database needed


def completed(stdout="", stderr="", returncode=0):
    """What subprocess.run() would have returned for a finished command."""
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def patch_run(stdout="", stderr="", returncode=0):
    """Replace fuel.subprocess.run with a fake that 'prints' the given text."""
    return mock.patch.object(fuel.subprocess, "run", return_value=completed(stdout, stderr, returncode))


def utc_now():
    return datetime.now(UTC)


def zone(name):
    """A real named timezone, or skip the test where the tz database is missing."""
    if fuel.ZoneInfo is None:
        raise unittest.SkipTest("zoneinfo is not available")
    try:
        return fuel.ZoneInfo(name)
    except Exception:
        raise unittest.SkipTest("timezone %s is not installed here" % name)


# ================================================================ small helpers

class WindowTests(unittest.TestCase):
    def test_window_shape(self):
        when = datetime(2026, 12, 19, tzinfo=UTC)
        self.assertEqual(fuel.window("week", 12, when, "soon"),
                         {"label": "week", "used": 12.0, "resets_at": when, "reset_text": "soon"})

    def test_window_forces_used_into_range(self):
        self.assertEqual(fuel.window("a", -5)["used"], 0.0)
        self.assertEqual(fuel.window("a", 250)["used"], 100.0)
        self.assertEqual(fuel.window("a", "42.5")["used"], 42.5)

    def test_note_is_a_text_row(self):
        self.assertEqual(fuel.note("credits", "$5.00"),
                         {"label": "credits", "used": None, "text": "$5.00",
                          "resets_at": None, "reset_text": None})


class ParseIsoTests(unittest.TestCase):
    def test_z_suffix(self):
        self.assertEqual(fuel.parse_iso("2026-12-20T06:11:44Z"),
                         datetime(2026, 12, 20, 6, 11, 44, tzinfo=UTC))

    def test_milliseconds(self):
        self.assertEqual(fuel.parse_iso("2026-11-21T15:00:00.000Z"),
                         datetime(2026, 11, 21, 15, 0, 0, tzinfo=UTC))
        self.assertEqual(fuel.parse_iso("2026-11-21T15:00:00.250Z"),
                         datetime(2026, 11, 21, 15, 0, 0, 250000, tzinfo=UTC))

    def test_one_decimal_digit(self):
        self.assertEqual(fuel.parse_iso("2026-11-21T15:00:00.5Z"),
                         datetime(2026, 11, 21, 15, 0, 0, 500000, tzinfo=UTC))

    def test_nanoseconds_are_cut_to_microseconds(self):
        self.assertEqual(fuel.parse_iso("2026-11-21T15:00:00.123456789Z"),
                         datetime(2026, 11, 21, 15, 0, 0, 123456, tzinfo=UTC))

    def test_explicit_offset_is_kept(self):
        got = fuel.parse_iso("2026-11-21T15:00:00.123+05:30")
        self.assertEqual(got, datetime(2026, 11, 21, 15, 0, 0, 123000, tzinfo=IST))
        self.assertEqual(got.utcoffset(), timedelta(hours=5, minutes=30))

    def test_no_offset_means_utc(self):
        got = fuel.parse_iso("2026-11-21T15:00:00")
        self.assertEqual(got, datetime(2026, 11, 21, 15, 0, 0, tzinfo=UTC))
        self.assertEqual(got.utcoffset(), timedelta(0))

    def test_surrounding_spaces_are_ignored(self):
        self.assertEqual(fuel.parse_iso("  2026-12-20T06:11:44Z\n"),
                         datetime(2026, 12, 20, 6, 11, 44, tzinfo=UTC))

    def test_junk_is_none(self):
        for junk in ("not a date", "Zebra", "2026-13-45T99:99:99Z", "tomorrow at noon", "12345"):
            self.assertIsNone(fuel.parse_iso(junk), junk)

    def test_none_empty_and_non_strings_are_none(self):
        for value in (None, "", 0, 1766000000, 12.5, ["2026-12-20T06:11:44Z"], {}):
            self.assertIsNone(fuel.parse_iso(value), repr(value))


class FormatTests(unittest.TestCase):
    def test_fmt_duration(self):
        self.assertEqual(fuel.fmt_duration(timedelta(days=2, hours=22, minutes=5)), "2d 22h")
        self.assertEqual(fuel.fmt_duration(timedelta(hours=1, minutes=53)), "1h 53m")
        self.assertEqual(fuel.fmt_duration(timedelta(minutes=12)), "12m")
        self.assertEqual(fuel.fmt_duration(timedelta(seconds=20)), "1m")
        self.assertEqual(fuel.fmt_duration(timedelta(0)), "now")
        self.assertEqual(fuel.fmt_duration(timedelta(seconds=-30)), "now")

    def test_fmt_clock_same_day_has_no_date(self):
        now = utc_now()
        self.assertRegex(fuel.fmt_clock(now, now), r"^\d{1,2}:\d{2}(am|pm)$")

    def test_fmt_clock_other_day_has_a_date(self):
        now = utc_now()
        self.assertRegex(fuel.fmt_clock(now + timedelta(days=3), now),
                         r"^\w{3} \d{2} \w{3} \d{1,2}:\d{2}(am|pm)$")

    def test_clean_removes_control_characters(self):
        self.assertEqual(fuel.clean("a\x1b[2Jb\tc\nd\x7fe\x9bf"), "a [2Jb c d e f")
        self.assertEqual(fuel.clean(12), "12")


# ================================================================== Claude Code

class ParseClaudeResetTests(unittest.TestCase):
    def test_date_and_time(self):
        now = datetime(2026, 12, 18, 9, 0, tzinfo=IST)
        self.assertEqual(fuel.parse_claude_reset("Dec 19 at 3:30pm (Asia/Calcutta)", now),
                         datetime(2026, 12, 19, 15, 30, tzinfo=IST))

    def test_date_and_time_without_minutes_or_timezone(self):
        now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("Dec 19 at 3pm", now),
                         datetime(2026, 12, 19, 15, 0, tzinfo=UTC))

    def test_full_month_name_and_comma(self):
        now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("December 19, 3:30pm", now),
                         datetime(2026, 12, 19, 15, 30, tzinfo=UTC))

    def test_time_only_later_today(self):
        now = datetime(2026, 6, 10, 10, 0, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("3:30pm", now),
                         datetime(2026, 6, 10, 15, 30, tzinfo=UTC))

    def test_time_only_already_passed_means_tomorrow(self):
        now = datetime(2026, 6, 10, 16, 0, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("3:30pm", now),
                         datetime(2026, 6, 11, 15, 30, tzinfo=UTC))

    def test_time_only_tomorrow_across_new_year(self):
        now = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("12:05am", now),
                         datetime(2027, 1, 1, 0, 5, tzinfo=UTC))

    def test_twelve_oclock(self):
        now = datetime(2026, 6, 10, 6, 0, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("12pm", now), datetime(2026, 6, 10, 12, 0, tzinfo=UTC))
        self.assertEqual(fuel.parse_claude_reset("12am", now), datetime(2026, 6, 11, 0, 0, tzinfo=UTC))
        self.assertEqual(fuel.parse_claude_reset("12:30AM", now), datetime(2026, 6, 11, 0, 30, tzinfo=UTC))

    def test_jan_2_seen_in_late_december_is_next_year(self):
        now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("Jan 2 at 9am", now),
                         datetime(2027, 1, 2, 9, 0, tzinfo=UTC))

    def test_dec_31_seen_on_jan_1_is_previous_year(self):
        now = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("Dec 31 at 11:30pm", now),
                         datetime(2026, 12, 31, 23, 30, tzinfo=UTC))

    def test_same_year_when_nothing_wraps(self):
        now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("Jun 14 at 8am", now),
                         datetime(2026, 6, 14, 8, 0, tzinfo=UTC))

    def test_garbled_date_is_none(self):
        now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
        self.assertIsNone(fuel.parse_claude_reset("Feb 31 at 3pm", now))   # no such day
        self.assertIsNone(fuel.parse_claude_reset("Xyz 12 at 3pm", now))   # no such month
        self.assertIsNone(fuel.parse_claude_reset("Dec 0 at 3pm", now))    # day zero

    def test_garbled_minute_is_none(self):
        now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
        self.assertIsNone(fuel.parse_claude_reset("3:99pm", now))
        self.assertIsNone(fuel.parse_claude_reset("Dec 19 at 3:75pm", now))

    def test_text_that_is_not_a_time_is_none(self):
        now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
        for text in ("", "soon", "in 3 hours", "15:30", "next week"):
            self.assertIsNone(fuel.parse_claude_reset(text, now), text)

    def test_unknown_timezone_with_now_given(self):
        now = datetime(2026, 6, 10, 10, 0, tzinfo=UTC)
        self.assertEqual(fuel.parse_claude_reset("3:30pm (Mars/Olympus_Mons)", now),
                         datetime(2026, 6, 10, 15, 30, tzinfo=UTC))

    def test_unknown_timezone_falls_back_to_local_time(self):
        before = utc_now()
        got = fuel.parse_claude_reset("3:30pm (Mars/Olympus_Mons)")
        self.assertIsNotNone(got)
        self.assertIsNotNone(got.tzinfo)            # still a timezone-aware time
        self.assertEqual((got.hour, got.minute, got.second), (15, 30, 0))
        self.assertGreaterEqual(got, before.replace(microsecond=0) - timedelta(seconds=1))
        # 25h rather than 24h: a daylight-saving change can lengthen the day.
        self.assertLessEqual(got - before, timedelta(hours=25))

    def test_named_timezone_is_used_when_now_is_not_given(self):
        tz = zone("Asia/Kolkata")
        before = utc_now()
        got = fuel.parse_claude_reset("3:30pm (Asia/Kolkata)")
        self.assertEqual(got.utcoffset(), timedelta(hours=5, minutes=30))
        self.assertEqual((got.hour, got.minute), (15, 30))
        self.assertGreater(got, before - timedelta(seconds=1))
        self.assertLessEqual(got - before, timedelta(hours=24))
        self.assertEqual(got.astimezone(tz).date(),
                         (got.astimezone(UTC) + timedelta(hours=5, minutes=30)).date())

    def test_named_timezone_is_used_when_now_is_in_another_zone(self):
        zone("Asia/Kolkata")
        now = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)   # 1:30pm in India
        self.assertEqual(fuel.parse_claude_reset("3:30pm (Asia/Kolkata)", now),
                         datetime(2026, 12, 19, 10, 0, tzinfo=UTC))


CLAUDE_USAGE = """\
You are using your subscription
Current session: 12% used · 3h 4m of 5h · resets Dec 19 at 3:30pm (Asia/Calcutta)
Current week (all models): 40.5% used · resets Dec 22 at 12:30pm (Asia/Calcutta)
Current week (Sonnet only): 3% used

What's contributing to your limits usage?
  - 62% of your usage came from subagents
  - 90% used in long sessions, 10% in short ones
  Most used model: opus (71% of tokens)
"""


class ClaudeCollectorTests(unittest.TestCase):
    def test_documented_lines(self):
        with patch_run(CLAUDE_USAGE) as run:
            got = fuel.claude()
        self.assertEqual(got["plan"], "subscription")
        self.assertEqual([w["label"] for w in got["windows"]],
                         ["session", "week (all models)", "week (Sonnet only)"])
        self.assertEqual([w["used"] for w in got["windows"]], [12.0, 40.5, 3.0])
        self.assertEqual(got["windows"][0]["reset_text"], "Dec 19 at 3:30pm (Asia/Calcutta)")
        self.assertEqual(got["windows"][1]["reset_text"], "Dec 22 at 12:30pm (Asia/Calcutta)")

        # The year is guessed from today's date, so only check the parts the text states.
        first = got["windows"][0]["resets_at"]
        self.assertIsNotNone(first.tzinfo)
        self.assertEqual((first.month, first.day, first.hour, first.minute), (12, 19, 15, 30))
        second = got["windows"][1]["resets_at"]
        self.assertEqual((second.month, second.day, second.hour, second.minute), (12, 22, 12, 30))

        # A usage line with no reset wording has no reset at all.
        self.assertIsNone(got["windows"][2]["resets_at"])
        self.assertIsNone(got["windows"][2]["reset_text"])

        # The command that was run, and that it cannot wait for keyboard input.
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["claude", "-p", "/usage"])
        self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(kwargs.get("timeout"), fuel.TIMEOUT)

    def test_non_usage_section_is_ignored(self):
        with patch_run(CLAUDE_USAGE):
            labels = [w["label"] for w in fuel.claude()["windows"]]
        self.assertEqual(len(labels), 3)
        self.assertEqual(labels, ["session", "week (all models)", "week (Sonnet only)"])

    def test_plan_is_unknown_without_the_subscription_line(self):
        with patch_run("Usage\nCurrent session: 5% used · resets 3:30pm (Asia/Calcutta)\n"):
            got = fuel.claude()
        self.assertIsNone(got["plan"])
        self.assertEqual(got["windows"][0]["used"], 5.0)
        self.assertEqual(got["windows"][0]["reset_text"], "3:30pm (Asia/Calcutta)")
        self.assertEqual(got["windows"][0]["resets_at"].hour, 15)

    def test_unparseable_reset_keeps_the_original_wording(self):
        with patch_run("Current session: 5% used · resets whenever it likes\n"):
            w = fuel.claude()["windows"][0]
        self.assertIsNone(w["resets_at"])
        self.assertEqual(w["reset_text"], "whenever it likes")

    def test_no_data_error_shows_claudes_last_line(self):
        with patch_run("Welcome\nNot logged in · Please run /login\n"):
            with self.assertRaises(RuntimeError) as caught:
                fuel.claude()
        self.assertEqual(caught.exception.args[0], ["Not logged in · Please run /login"])

    def test_no_data_error_prefers_stderr(self):
        with patch_run("something on stdout\n", stderr="warning\nError: network down\n", returncode=1):
            with self.assertRaises(RuntimeError) as caught:
                fuel.claude()
        self.assertEqual(caught.exception.args[0], ["Error: network down"])

    def test_no_output_at_all(self):
        with patch_run(""):
            with self.assertRaises(RuntimeError) as caught:
                fuel.claude()
        self.assertEqual(caught.exception.args[0], ["no usage data returned"])


# ======================================================================== Codex

# The fake `codex app-server`. It speaks just enough of the real protocol (one
# JSON object per line) and misbehaves on request, chosen by FAKE_CODEX_MODE.
FAKE_CODEX = r'''
import json, os, sys

mode = os.environ.get("FAKE_CODEX_MODE", "normal")
log = os.environ.get("FAKE_CODEX_LOG")
result = json.loads(os.environ.get("FAKE_CODEX_RESULT", "{}"))
out = sys.stdout.fileno()


def record(obj):
    if log:
        with open(log, "a") as f:
            f.write(json.dumps(obj) + "\n")


def line(obj):
    return (json.dumps(obj) + "\n").encode()


def get():
    text = sys.stdin.readline()
    if not text:
        sys.exit(0)  # fuel went away
    msg = json.loads(text)
    record(msg)
    return msg


def stay_alive():
    sys.stdin.read()  # like the real server: run until killed (or fuel goes away)
    sys.exit(0)


record({"argv": sys.argv[1:]})
get()  # the "initialize" message
if mode == "silent":
    sys.exit(0)  # leave without saying a word
if mode == "same_write":
    # A log line, a notification and the answer, all in ONE write.
    os.write(out, b"codex is starting, this line is not JSON\n" +
             line({"jsonrpc": "2.0", "method": "server/hello", "params": {}}) +
             line({"jsonrpc": "2.0", "id": 1, "result": {"userAgent": "fake"}}))
else:
    os.write(out, line({"jsonrpc": "2.0", "id": 1, "result": {"userAgent": "fake"}}))

while get().get("id") != 2:
    pass  # skip "initialized"; stop at the question

if mode == "error":
    os.write(out, line({"jsonrpc": "2.0", "id": 2,
                        "error": {"code": -32600, "message": "not logged in to codex"}}))
elif mode == "hang":
    os.write(out, b'{"jsonrpc": "2.0", "id": 2, "result": {"rateLimits"')  # no newline, ever
elif mode == "same_write":
    os.write(out, line({"jsonrpc": "2.0", "method": "account/rateLimits/updated", "params": {}}) +
             line([1, 2, 3]) +
             line({"jsonrpc": "2.0", "id": 2, "result": result}))
else:
    os.write(out, line({"jsonrpc": "2.0", "id": 2, "result": result}))
stay_alive()
'''


def codex_result(primary_mins=300, secondary_mins=10080, session_reset=None, week_reset=None):
    """The reply to account/rateLimits/read, in the shape Codex really sends."""
    limits = {
        "limitId": "codex", "limitName": None, "planType": "plus",
        "primary": {"usedPercent": 12, "windowDurationMins": primary_mins, "resetsAt": session_reset},
        "secondary": {"usedPercent": 40, "windowDurationMins": secondary_mins, "resetsAt": week_reset},
        "credits": {"hasCredits": False, "unlimited": False, "balance": None},
    }
    return {"rateLimits": limits, "rateLimitsByLimitId": {"codex": limits}}


class CodexCollectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        script = os.path.join(cls.tmp.name, "fake_codex.py")
        with open(script, "w") as f:
            f.write(FAKE_CODEX)
        # `codex` itself is a two-line shell wrapper, so it works whatever the
        # path of the Python running the tests looks like.
        exe = os.path.join(cls.tmp.name, "codex")
        with open(exe, "w") as f:
            f.write('#!/bin/sh\nexec "%s" -B "%s" "$@"\n' % (sys.executable, script))
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_codex(self, mode="normal", result=None):
        """Call fuel.codex() with only the fake `codex` reachable. Returns
        (what codex() returned, the messages the fake received)."""
        fd, log = tempfile.mkstemp(dir=self.tmp.name, suffix=".log")
        os.close(fd)
        env = {
            # Only the temp folder: a real codex elsewhere on the machine cannot be picked up.
            "PATH": self.tmp.name,
            "FAKE_CODEX_MODE": mode,
            "FAKE_CODEX_LOG": log,
            "FAKE_CODEX_RESULT": json.dumps(result if result is not None else codex_result()),
        }
        self.received = []
        started = []  # every process codex() starts
        real_popen = subprocess.Popen

        def recording_popen(*args, **kwargs):
            started.append(real_popen(*args, **kwargs))
            return started[-1]

        try:
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(fuel.subprocess, "Popen", side_effect=recording_popen):
                return fuel.codex()
        finally:
            self.assertEqual(len(started), 1)
            child = started[0]
            self.assertEqual(child.args, ["codex", "app-server"])
            # Whatever happened, codex() must have stopped the child and waited for it.
            self.assertIsNotNone(child.returncode, "codex() left its child process running")
            # codex() leaves its two pipes for the garbage collector; close them
            # here so the test run is not littered with ResourceWarnings.
            child.stdin.close()
            child.stdout.close()
            with open(log) as f:
                self.received = [json.loads(text) for text in f if text.strip()]

    def test_normal_reply(self):
        session_reset = int(time.time()) + 2 * 3600
        week_reset = int(time.time()) + 3 * 86400
        got = self.run_codex(result=codex_result(session_reset=session_reset, week_reset=week_reset))
        self.assertEqual(got["plan"], "plus")
        self.assertEqual([w["label"] for w in got["windows"]], ["session", "week"])
        self.assertEqual([w["used"] for w in got["windows"]], [12.0, 40.0])
        self.assertEqual(got["windows"][0]["resets_at"], datetime.fromtimestamp(session_reset, UTC))
        self.assertEqual(got["windows"][1]["resets_at"], datetime.fromtimestamp(week_reset, UTC))
        self.assertEqual(got["windows"][0]["resets_at"].utcoffset(), timedelta(0))

    def test_conversation_with_codex(self):
        self.run_codex()
        self.assertEqual(self.received[0], {"argv": ["app-server"]})
        self.assertEqual([m.get("method") for m in self.received[1:]],
                         ["initialize", "initialized", "account/rateLimits/read"])
        self.assertEqual([m.get("id") for m in self.received[1:]], [1, None, 2])
        self.assertEqual(self.received[1]["params"]["clientInfo"]["name"], "fuel")
        self.assertEqual(self.received[1]["params"]["clientInfo"]["version"], fuel.__version__)

    def test_reply_sent_in_the_same_write_as_another_message(self):
        started = time.time()
        got = self.run_codex("same_write")
        self.assertEqual([(w["label"], w["used"]) for w in got["windows"]],
                         [("session", 12.0), ("week", 40.0)])
        # It must be read straight away, not after waiting out the time limit.
        self.assertLess(time.time() - started, 10)

    def test_null_window_duration(self):
        got = self.run_codex(result=codex_result(primary_mins=None, secondary_mins=None))
        self.assertEqual([w["label"] for w in got["windows"]], ["primary", "secondary"])
        self.assertEqual([w["used"] for w in got["windows"]], [12.0, 40.0])
        self.assertEqual([w["resets_at"] for w in got["windows"]], [None, None])

    def test_unusual_window_duration_is_shown_in_minutes(self):
        got = self.run_codex(result=codex_result(primary_mins=60))
        self.assertEqual([w["label"] for w in got["windows"]], ["60 min", "week"])

    def test_window_without_a_number_is_left_out(self):
        result = codex_result()
        result["rateLimits"]["primary"]["usedPercent"] = None
        result["rateLimits"]["secondary"] = None
        result["rateLimitsByLimitId"] = {"codex": result["rateLimits"]}
        with self.assertRaises(RuntimeError) as caught:
            self.run_codex(result=result)
        self.assertEqual(str(caught.exception), "no rate limits in the reply")

    def test_old_reply_without_rate_limits_by_id(self):
        result = codex_result()
        del result["rateLimitsByLimitId"]
        got = self.run_codex(result=result)
        self.assertEqual(got["plan"], "plus")
        self.assertEqual([w["label"] for w in got["windows"]], ["session", "week"])

    def test_several_limits_are_prefixed_with_their_name(self):
        main = codex_result()["rateLimits"]
        other = {"limitId": "codex_other", "limitName": "GPT-5-Codex-Mini", "planType": "plus",
                 "primary": {"usedPercent": 7, "windowDurationMins": 300, "resetsAt": None},
                 "secondary": None}
        got = self.run_codex(result={"rateLimits": main,
                                     "rateLimitsByLimitId": {"codex": main, "codex_other": other}})
        self.assertEqual([w["label"] for w in got["windows"]],
                         ["codex session", "codex week", "GPT-5-Codex-Mini session"])
        self.assertEqual([w["used"] for w in got["windows"]], [12.0, 40.0, 7.0])

    def test_error_reply(self):
        with self.assertRaises(RuntimeError) as caught:
            self.run_codex("error")
        self.assertEqual(str(caught.exception), "not logged in to codex")

    def test_child_that_exits_silently(self):
        started = time.time()
        with self.assertRaises(RuntimeError) as caught:
            self.run_codex("silent")
        self.assertEqual(str(caught.exception), "no response from codex app-server")
        self.assertLess(time.time() - started, 10)  # noticed the exit, did not wait 30s

    def test_child_that_hangs_mid_line(self):
        started = time.time()
        with mock.patch.object(fuel, "TIMEOUT", 1):
            with self.assertRaises(RuntimeError) as caught:
                self.run_codex("hang")
        took = time.time() - started
        self.assertEqual(str(caught.exception), "no response from codex app-server")
        self.assertGreaterEqual(took, 0.9)  # it did wait for the time limit...
        self.assertLess(took, 8)            # ...and then gave up instead of blocking
        # The question was asked; only the answer never finished.
        self.assertEqual(self.received[-1].get("method"), "account/rateLimits/read")


# ================================================================== Antigravity

def agy_reply(groups):
    return json.dumps({"command": {"name": "usage", "data": {"groups": groups}}})


class AntigravityCollectorTests(unittest.TestCase):
    def test_single_group(self):
        groups = [{"name": "Gemini", "buckets": [
            {"window": "weekly", "remaining_fraction": 0.75, "reset_time": "2026-12-20T06:11:44Z"},
            {"window": "daily", "remaining_fraction": 1.0, "reset_time": "2026-12-19T00:00:00Z"},
            {"window": "session", "remaining_fraction": 0, "reset_time": None},
        ]}]
        with patch_run(agy_reply(groups)) as run:
            got = fuel.antigravity()
        self.assertIsNone(got["plan"])
        self.assertEqual([w["label"] for w in got["windows"]], ["week", "day", "session"])
        self.assertEqual([w["used"] for w in got["windows"]], [25.0, 0.0, 100.0])
        self.assertEqual(got["windows"][0]["resets_at"], datetime(2026, 12, 20, 6, 11, 44, tzinfo=UTC))
        self.assertIsNone(got["windows"][2]["resets_at"])
        self.assertEqual(run.call_args[0][0], ["agy", "usage", "--json"])
        self.assertEqual(run.call_args[1].get("stdin"), subprocess.DEVNULL)

    def test_multiple_groups_are_named(self):
        groups = [
            {"name": "Gemini Pro", "buckets": [{"window": "weekly", "remaining_fraction": 0.5}]},
            {"name": "Claude", "buckets": [{"window": "weekly", "remaining_fraction": 0.9}]},
            {"buckets": [{"window": "daily", "remaining_fraction": 0.2}]},
        ]
        with patch_run(agy_reply(groups)):
            got = fuel.antigravity()
        self.assertEqual([w["label"] for w in got["windows"]],
                         ["week (Gemini Pro)", "week (Claude)", "day (?)"])
        self.assertEqual([round(w["used"], 6) for w in got["windows"]], [50.0, 10.0, 80.0])

    def test_5h_window_is_called_session(self):
        groups = [{"name": "g", "buckets": [
            {"window": "5h", "remaining_fraction": 0.4, "reset_time": "2026-12-20T06:11:44Z"}]}]
        with patch_run(agy_reply(groups)):
            got = fuel.antigravity()
        self.assertEqual(got["windows"][0]["label"], "session")
        self.assertAlmostEqual(got["windows"][0]["used"], 60.0)

    def test_unknown_window_keeps_its_own_name(self):
        groups = [{"name": "g", "buckets": [
            {"window": "monthly", "remaining_fraction": 0.4},
            {"name": "Requests", "remaining_fraction": 0.4},
            {"remaining_fraction": 0.4},
        ]}]
        with patch_run(agy_reply(groups)):
            got = fuel.antigravity()
        self.assertEqual([w["label"] for w in got["windows"]], ["monthly", "Requests", "limit"])

    def test_bucket_missing_remaining_fraction_is_left_out(self):
        groups = [{"name": "g", "buckets": [
            {"window": "weekly", "reset_time": "2026-12-20T06:11:44Z"},
            {"window": "daily", "remaining_fraction": None},
            {"window": "5h", "remaining_fraction": 0.5},
        ]}]
        with patch_run(agy_reply(groups)):
            got = fuel.antigravity()
        self.assertEqual([(w["label"], w["used"]) for w in got["windows"]], [("session", 50.0)])

    def test_nothing_but_missing_fractions_is_an_error(self):
        groups = [{"name": "g", "buckets": [{"window": "weekly"}]}, {"name": "h"}]
        with patch_run(agy_reply(groups)):
            with self.assertRaises(RuntimeError) as caught:
                fuel.antigravity()
        self.assertEqual(str(caught.exception), "no usage buckets in the reply")

    def test_bad_json(self):
        with patch_run("Error: not signed in\n"):
            with self.assertRaises(RuntimeError) as caught:
                fuel.antigravity()
        self.assertEqual(str(caught.exception), "Error: not signed in")

    def test_bad_json_prefers_stderr_and_is_kept_short(self):
        with patch_run("{half", stderr="x" * 500, returncode=1):
            with self.assertRaises(RuntimeError) as caught:
                fuel.antigravity()
        self.assertEqual(str(caught.exception), "x" * 200)

    def test_json_of_the_wrong_shape(self):
        for text in ('{"command": {}}', "[]", "null", ""):
            with patch_run(text):
                with self.assertRaises(RuntimeError, msg=text) as caught:
                    fuel.antigravity()
            self.assertEqual(str(caught.exception), text or "no usage data returned")


# ========================================================================= Grok

class GrokCollectorTests(unittest.TestCase):
    def test_ok(self):
        reply = {"status": "ok", "plan": "Pro", "period": "monthly",
                 "usedPercent": 0.65, "resetsAt": "2026-12-21T10:39:55Z"}
        with patch_run(json.dumps(reply)) as run:
            got = fuel.grok()
        self.assertEqual(got["plan"], "Pro")
        self.assertEqual(len(got["windows"]), 1)
        self.assertEqual(got["windows"][0]["label"], "month")
        self.assertEqual(got["windows"][0]["used"], 0.65)
        self.assertEqual(got["windows"][0]["resets_at"], datetime(2026, 12, 21, 10, 39, 55, tzinfo=UTC))
        self.assertEqual(run.call_args[0][0], ["grok", "usage", "--json"])

    def test_period_names(self):
        for period, label in (("weekly", "week"), ("daily", "day"), ("yearly", "yearly"),
                              (None, "limit")):
            with patch_run(json.dumps({"status": "ok", "period": period, "usedPercent": 10})):
                got = fuel.grok()
            self.assertEqual(got["windows"][0]["label"], label)
            self.assertIsNone(got["plan"])
            self.assertIsNone(got["windows"][0]["resets_at"])

    def test_status_not_ok(self):
        with patch_run(json.dumps({"status": "unauthenticated", "usedPercent": 3})):
            with self.assertRaises(RuntimeError) as caught:
                fuel.grok()
        self.assertEqual(str(caught.exception), "grok reported status: unauthenticated")

    def test_ok_without_a_number_is_an_error(self):
        with patch_run(json.dumps({"status": "ok", "plan": "Pro"})):
            with self.assertRaises(RuntimeError):
                fuel.grok()

    def test_bad_json(self):
        with patch_run("Please run `grok login` first\n"):
            with self.assertRaises(RuntimeError) as caught:
                fuel.grok()
        self.assertEqual(str(caught.exception), "Please run `grok login` first")

    def test_no_output(self):
        with patch_run(""):
            with self.assertRaises(RuntimeError) as caught:
                fuel.grok()
        self.assertEqual(str(caught.exception), "no usage data returned")


# ================================================================== OpenCode Go

class OpencodeGoCollectorTests(unittest.TestCase):
    def call(self, reply):
        with mock.patch.dict(os.environ, {"OPENCODE_API_KEY": "  fake-opencode-key \n"}), \
                mock.patch.object(fuel, "http_json", return_value=reply) as http:
            self.http = http
            return fuel.opencode_go()

    def test_documented_reply(self):
        got = self.call({"usage": {
            "rolling": {"status": "ok", "percent": 30, "resetsAt": "2026-11-21T15:00:00.000Z"},
            "weekly": {"status": "ok", "percent": 55, "resetsAt": "2026-11-23T00:00:00.000Z"},
            "monthly": {"status": "ok", "percent": 0, "resetsAt": "2026-12-01T00:00:00.000Z"},
        }})
        self.assertEqual(got["plan"], "Go")
        self.assertEqual([w["label"] for w in got["windows"]], ["session", "week", "month"])
        self.assertEqual([w["used"] for w in got["windows"]], [30.0, 55.0, 0.0])
        self.assertEqual(got["windows"][0]["resets_at"], datetime(2026, 11, 21, 15, 0, tzinfo=UTC))
        # The key from the environment (trimmed) went to OpenCode and nowhere else.
        self.http.assert_called_once_with("https://opencode.ai/inference/go/v1/usage",
                                          "fake-opencode-key")

    def test_missing_meters_are_left_out(self):
        got = self.call({"usage": {"weekly": {"percent": 80}, "monthly": None,
                                   "rolling": {"status": "ok"}}})
        self.assertEqual([(w["label"], w["used"], w["resets_at"]) for w in got["windows"]],
                         [("week", 80.0, None)])

    def test_no_meters_is_an_error(self):
        for reply in ({}, {"usage": None}, {"usage": {}}, {"usage": {"rolling": {}}}):
            with self.assertRaises(RuntimeError, msg=reply) as caught:
                self.call(reply)
            self.assertEqual(str(caught.exception), "no usage meters in the reply")


# ================================================================ Factory Droid

class DroidCollectorTests(unittest.TestCase):
    def call(self, reply):
        with mock.patch.dict(os.environ, {"FACTORY_API_KEY": "fake-factory-key"}), \
                mock.patch.object(fuel, "http_json", return_value=reply) as http:
            self.http = http
            return fuel.droid()

    def test_standard_and_core_pools(self):
        got = self.call({"limits": {
            "standard": {
                "fiveHour": {"usedPercent": 10, "windowEnd": "2026-12-19T15:00:00Z"},
                "weekly": {"usedPercent": 20.5, "windowEnd": "2026-12-22T00:00:00.000Z"},
                "monthly": {"usedPercent": 30, "windowEnd": None},
            },
            "core": {
                "fiveHour": {"usedPercent": 1, "windowEnd": "2026-12-19T15:00:00Z"},
                "weekly": {"usedPercent": 2, "windowEnd": None},
                "monthly": {"usedPercent": 3, "windowEnd": None},
            },
        }})
        self.assertIsNone(got["plan"])
        self.assertEqual([w["label"] for w in got["windows"]],
                         ["session", "week", "month",
                          "session (core)", "week (core)", "month (core)"])
        self.assertEqual([w["used"] for w in got["windows"]], [10.0, 20.5, 30.0, 1.0, 2.0, 3.0])
        self.assertEqual(got["windows"][0]["resets_at"], datetime(2026, 12, 19, 15, 0, tzinfo=UTC))
        self.assertEqual(got["windows"][1]["resets_at"], datetime(2026, 12, 22, tzinfo=UTC))
        self.assertIsNone(got["windows"][2]["resets_at"])
        self.http.assert_called_once_with("https://api.factory.ai/api/billing/limits",
                                          "fake-factory-key")

    def test_unlimited_is_a_text_row(self):
        got = self.call({"limits": {
            "standard": {
                "fiveHour": {"usedPercent": 0, "windowEnd": None, "unlimited": True},
                "weekly": {"usedPercent": 40, "windowEnd": None, "unlimited": False},
            },
            "core": {"monthly": {"unlimited": True}},
        }})
        self.assertEqual(got["windows"][0], fuel.note("session", "unlimited"))
        self.assertEqual((got["windows"][1]["label"], got["windows"][1]["used"]), ("week", 40.0))
        self.assertEqual(got["windows"][2], fuel.note("month (core)", "unlimited"))
        self.assertEqual(len(got["windows"]), 3)

    def test_no_limits(self):
        for reply in ({}, {"limits": None}, {"limits": []}):
            with self.assertRaises(RuntimeError, msg=reply) as caught:
                self.call(reply)
            self.assertIn("no limits returned", str(caught.exception))
            self.assertIn("paid plan", str(caught.exception))

    def test_limits_with_nothing_usable(self):
        for limits in ({}, {"standard": None, "core": {}},
                       {"standard": {"weekly": {"usedPercent": None}, "monthly": "n/a"}}):
            with self.assertRaises(RuntimeError, msg=limits) as caught:
                self.call({"limits": limits})
            self.assertEqual(str(caught.exception), "no usage windows in the reply")


# =================================================================== OpenRouter

class OpenRouterCollectorTests(unittest.TestCase):
    KEY_URL = "https://openrouter.ai/api/v1/key"
    CREDITS_URL = "https://openrouter.ai/api/v1/credits"

    def call(self, key_reply, credits_reply):
        """credits_reply may be an exception, to make that request fail."""
        def fake_http(url, key):
            self.calls.append((url, key))
            reply = {self.KEY_URL: key_reply, self.CREDITS_URL: credits_reply}[url]
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.calls = []
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake-openrouter-key"}), \
                mock.patch.object(fuel, "http_json", side_effect=fake_http):
            return fuel.openrouter()

    def test_key_with_limit_and_reset_word(self):
        got = self.call(
            {"data": {"limit": 100, "limit_remaining": 74.5, "limit_reset": "monthly",
                      "usage": 25.5, "is_free_tier": False}},
            {"data": {"total_credits": 100.5, "total_usage": 25.75}})
        self.assertIsNone(got["plan"])
        self.assertEqual(len(got["windows"]), 2)
        bar, credits = got["windows"]
        self.assertEqual(bar["label"], "key limit")
        self.assertAlmostEqual(bar["used"], 25.5)
        self.assertIsNone(bar["resets_at"])
        self.assertEqual(bar["reset_text"], "monthly · $74.50 of $100.00 left")
        self.assertEqual(credits, fuel.note("credits", "74.75 left of 100.50 purchased"))
        self.assertEqual(self.calls, [(self.KEY_URL, "fake-openrouter-key"),
                                      (self.CREDITS_URL, "fake-openrouter-key")])

    def test_key_with_limit_but_no_reset_word(self):
        got = self.call({"data": {"limit": 20, "limit_remaining": 5, "limit_reset": None, "usage": 15}},
                        {"data": {}})
        self.assertEqual([w["label"] for w in got["windows"]], ["key limit", "key limit left"])
        self.assertAlmostEqual(got["windows"][0]["used"], 75.0)
        self.assertIsNone(got["windows"][0]["reset_text"])
        self.assertEqual(got["windows"][1], fuel.note("key limit left", "$5.00 of $20.00"))

    def test_key_with_no_limit(self):
        got = self.call(
            {"data": {"limit": None, "limit_remaining": None, "limit_reset": None,
                      "usage": 25.5, "is_free_tier": True}},
            {"data": {"total_credits": 10, "total_usage": 2.5}})
        self.assertEqual(got["plan"], "free tier")
        self.assertEqual(got["windows"], [
            fuel.note("key", "no spending limit · $25.50 used"),
            fuel.note("credits", "7.50 left of 10.00 purchased"),
        ])

    def test_credits_failure_is_tolerated(self):
        got = self.call(
            {"data": {"limit": 100, "limit_remaining": 74.5, "limit_reset": "monthly", "usage": 25.5}},
            RuntimeError("HTTP 403: a management key is required"))
        self.assertEqual([w["label"] for w in got["windows"]], ["key limit"])
        self.assertEqual(len(self.calls), 2)  # it did try

    def test_key_failure_is_not_tolerated(self):
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake-openrouter-key"}), \
                mock.patch.object(fuel, "http_json", side_effect=RuntimeError("HTTP 401: bad key")):
            with self.assertRaises(RuntimeError) as caught:
                fuel.openrouter()
        self.assertEqual(str(caught.exception), "HTTP 401: bad key")

    def test_nothing_usable_is_an_error(self):
        with self.assertRaises(RuntimeError) as caught:
            self.call({"data": {}}, RuntimeError("HTTP 403"))
        self.assertEqual(str(caught.exception), "no limit or credit information in the reply")


# ========================================================================= Kilo

class KiloCollectorTests(unittest.TestCase):
    def test_profile_with_team_and_scope(self):
        reply = {"name": "Test User", "email": "user@example.com", "team": "Acme",
                 "organizationId": "org_123", "balance": 12.3456, "balanceScope": "organization"}
        with patch_run(json.dumps(reply)) as run:
            got = fuel.kilo()
        self.assertEqual(got, {"plan": "Acme",
                               "windows": [fuel.note("balance (organization)", "$12.35")]})
        self.assertEqual(run.call_args[0][0], ["kilo", "profile", "--json"])

    def test_personal_profile(self):
        reply = {"name": "Test User", "email": "user@example.com", "team": None,
                 "organizationId": None, "balance": 0, "balanceScope": None}
        with patch_run(json.dumps(reply)):
            got = fuel.kilo()
        self.assertEqual(got, {"plan": None, "windows": [fuel.note("balance", "$0.00")]})

    def test_not_signed_in(self):
        with patch_run("", stderr="warning: something\nNot signed in to Kilo. "
                                  "Run `kilo account login` to sign in.\n", returncode=1):
            with self.assertRaises(RuntimeError) as caught:
                fuel.kilo()
        self.assertEqual(str(caught.exception),
                         "Not signed in to Kilo. Run `kilo account login` to sign in.")

    def test_profile_without_a_balance(self):
        with patch_run(json.dumps({"name": "Test User"})):
            with self.assertRaises(RuntimeError):
                fuel.kilo()

    def test_no_output(self):
        with patch_run(""):
            with self.assertRaises(RuntimeError) as caught:
                fuel.kilo()
        self.assertEqual(str(caught.exception), "no profile returned")


# ==================================================================== http_json

class FakeResponse:
    """Stands in for the object urllib hands back from open()."""
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def http_error(code, body):
    return urllib.error.HTTPError("https://opencode.ai/x", code, "error", {}, io.BytesIO(body))


class HttpJsonTests(unittest.TestCase):
    URL = "https://opencode.ai/inference/go/v1/usage"

    def test_success_and_headers(self):
        with mock.patch.object(fuel._opener, "open", return_value=FakeResponse(b'{"ok": true}')) as op:
            self.assertEqual(fuel.http_json(self.URL, "fake-key"), {"ok": True})
        request = op.call_args[0][0]
        self.assertEqual(request.full_url, self.URL)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer fake-key")
        self.assertEqual(op.call_args[1].get("timeout"), fuel.TIMEOUT)

    def test_http_error_shows_the_providers_message(self):
        error = http_error(403, b'{"error": {"message": "subscription required"}}')
        with mock.patch.object(fuel._opener, "open", side_effect=error):
            with self.assertRaises(RuntimeError) as caught:
                fuel.http_json(self.URL, "fake-key")
        self.assertEqual(str(caught.exception), "HTTP 403: subscription required")

    def test_http_401_without_details(self):
        with mock.patch.object(fuel._opener, "open", side_effect=http_error(401, b"")):
            with self.assertRaises(RuntimeError) as caught:
                fuel.http_json(self.URL, "fake-key")
        self.assertEqual(str(caught.exception), "HTTP 401: the API key was rejected")

    def test_http_error_with_unreadable_body(self):
        with mock.patch.object(fuel._opener, "open", side_effect=http_error(500, b"<html>oops</html>")):
            with self.assertRaises(RuntimeError) as caught:
                fuel.http_json(self.URL, "fake-key")
        self.assertEqual(str(caught.exception), "HTTP 500")

    def test_unreachable(self):
        with mock.patch.object(fuel._opener, "open", side_effect=urllib.error.URLError("no route")):
            with self.assertRaises(RuntimeError) as caught:
                fuel.http_json(self.URL, "fake-key")
        self.assertEqual(str(caught.exception), "could not reach opencode.ai (no route)")

    def test_reply_that_is_not_json(self):
        with mock.patch.object(fuel._opener, "open", return_value=FakeResponse(b"<html>hello</html>")):
            with self.assertRaises(RuntimeError) as caught:
                fuel.http_json(self.URL, "fake-key")
        self.assertEqual(str(caught.exception), "the reply from opencode.ai was not JSON")

    def test_redirects_are_refused(self):
        self.assertIsNone(fuel._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://x"))

    def test_api_key_is_trimmed(self):
        with mock.patch.dict(os.environ, {"FUEL_TEST_KEY": "  abc123\n"}):
            self.assertEqual(fuel.api_key("FUEL_TEST_KEY"), "abc123")


# ===================================================================== left_now

class LeftNowTests(unittest.TestCase):
    NOW = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)

    def test_future_reset(self):
        resets = self.NOW + timedelta(hours=3)
        self.assertEqual(fuel.left_now(fuel.window("session", 30, resets), self.NOW), (70.0, resets))

    def test_no_reset_time(self):
        self.assertEqual(fuel.left_now(fuel.window("session", 30), self.NOW), (70.0, None))

    def test_reset_passed_seconds_ago_means_refilled(self):
        resets = self.NOW - timedelta(seconds=5)
        self.assertEqual(fuel.left_now(fuel.window("session", 95, resets), self.NOW), (100.0, resets))

    def test_reset_exactly_now_means_refilled(self):
        self.assertEqual(fuel.left_now(fuel.window("session", 95, self.NOW), self.NOW),
                         (100.0, self.NOW))

    def test_reset_most_of_a_day_ago_still_means_refilled(self):
        resets = self.NOW - timedelta(hours=23, minutes=59)
        self.assertEqual(fuel.left_now(fuel.window("week", 95, resets), self.NOW), (100.0, resets))

    def test_reset_more_than_a_day_ago_is_ignored(self):
        resets = self.NOW - timedelta(days=1, seconds=1)
        self.assertEqual(fuel.left_now(fuel.window("week", 95, resets), self.NOW), (5.0, None))

    def test_reset_in_1970_is_ignored(self):
        epoch = datetime.fromtimestamp(0, UTC)
        self.assertEqual(fuel.left_now(fuel.window("week", 40, epoch), self.NOW), (60.0, None))

    def test_works_across_timezones(self):
        resets = (self.NOW - timedelta(seconds=5)).astimezone(IST)
        self.assertEqual(fuel.left_now(fuel.window("session", 95, resets), self.NOW)[0], 100.0)


# ================================================================= render_agent

GREEN, YELLOW, RED, BOLD, DIM = "\033[32m", "\033[33m", "\033[31m", "\033[1m", "\033[2m"
FULL, EMPTY = "█", "░"


def agent(*windows, **extra):
    r = {"agent": "test", "name": "Test Agent", "plan": None, "windows": list(windows)}
    r.update(extra)
    return r


def strip_colour(text):
    return re.sub(r"\033\[[0-9;]*m", "", text)


class RenderAgentTests(unittest.TestCase):
    def tones(self, used):
        """Which of the three bar colours appear for a window with `used` percent used."""
        text = fuel.render_agent(agent(fuel.window("session", used)), True)
        return [name for name, code in (("green", GREEN), ("yellow", YELLOW), ("red", RED))
                if code in text]

    def test_colour_thresholds(self):
        # green when MORE than 50% is left, yellow when more than 20%, else red
        self.assertEqual(self.tones(0), ["green"])
        self.assertEqual(self.tones(49), ["green"])
        self.assertEqual(self.tones(50), ["yellow"])
        self.assertEqual(self.tones(79), ["yellow"])
        self.assertEqual(self.tones(80), ["red"])
        self.assertEqual(self.tones(100), ["red"])

    def test_colour_wraps_the_bar_and_the_number(self):
        text = fuel.render_agent(agent(fuel.window("session", 25)), True)
        self.assertIn(GREEN + FULL * 15 + "\033[0m", text)
        self.assertIn(DIM + EMPTY * 5 + "\033[0m", text)
        self.assertIn(GREEN + " 75% left\033[0m", text)
        self.assertTrue(text.startswith(BOLD + "Test Agent\033[0m"))

    def test_no_colour_means_no_escape_codes(self):
        text = fuel.render_agent(agent(fuel.window("session", 25), plan="Pro"), False)
        self.assertNotIn("\033", text)
        self.assertEqual(text.split("\n")[0], "Test Agent · Pro")

    def test_coloured_and_plain_say_the_same_thing(self):
        r = agent(fuel.window("session", 25), fuel.note("credits", "$5"), plan="Pro")
        self.assertEqual(strip_colour(fuel.render_agent(r, True)), fuel.render_agent(r, False))

    def test_bar_is_twenty_blocks(self):
        for used, filled in ((0, 20), (25, 15), (50, 10), (90, 2), (100, 0)):
            row = fuel.render_agent(agent(fuel.window("session", used)), False).split("\n")[1]
            self.assertIn("  " + FULL * filled + EMPTY * (20 - filled) + "  ", row, used)
            self.assertEqual(row.count(FULL) + row.count(EMPTY), 20)
            self.assertIn("%3d%% left" % (100 - used), row)

    def test_fill_half_draws_half(self):
        row = fuel.render_agent(agent(fuel.window("session", 0)), False, fill=0.5).split("\n")[1]
        self.assertIn(FULL * 10 + EMPTY * 10, row)
        self.assertIn(" 50% left", row)
        row = fuel.render_agent(agent(fuel.window("session", 20)), False, fill=0.5).split("\n")[1]
        self.assertIn(FULL * 8 + EMPTY * 12, row)
        self.assertIn(" 40% left", row)

    def test_fill_zero_draws_nothing_and_keeps_the_real_colour(self):
        text = fuel.render_agent(agent(fuel.window("session", 0)), True, fill=0.0)
        self.assertNotIn(FULL, text)
        self.assertIn(EMPTY * 20, text)
        self.assertIn("  0% left", text)
        self.assertIn(GREEN, text)  # colour follows the real value, not the animation

    def test_text_rows(self):
        text = fuel.render_agent(agent(fuel.note("balance", "$12.35"),
                                       fuel.note("credits", "7.50 left of 10.00 purchased")), False)
        rows = text.split("\n")
        self.assertEqual(rows[1], "  %-17s  $12.35" % "balance")
        self.assertEqual(rows[2], "  %-17s  7.50 left of 10.00 purchased" % "credits")
        self.assertNotIn(FULL, text)
        self.assertNotIn(EMPTY, text)

    def test_labels_line_up(self):
        r = agent(fuel.window("week", 10), fuel.window("a label longer than usual", 10),
                  fuel.note("credits", "$5"))
        rows = fuel.render_agent(r, False).split("\n")[1:]
        self.assertEqual(len({row.index(FULL) for row in rows[:2]}), 1)
        self.assertEqual(rows[2].index("$5"), rows[0].index(FULL))

    def test_error_row(self):
        r = {"agent": "test", "name": "Test Agent", "error": "not logged in"}
        self.assertEqual(fuel.render_agent(r, False), "Test Agent\n  unavailable: not logged in")
        coloured = fuel.render_agent(r, True)
        self.assertIn(RED + "unavailable: not logged in\033[0m", coloured)
        self.assertEqual(len(coloured.split("\n")), 2)

    def test_control_characters_are_stripped(self):
        nasty = "\x1b[2J\x1b[H\x07\r\x9b"
        r = agent(fuel.window("ses" + nasty + "sion", 10, reset_text="soon" + nasty),
                  fuel.note("bal" + nasty, "$5" + nasty), plan="Pro" + nasty)
        text = fuel.render_agent(r, False)
        self.assertIsNone(re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", text), repr(text))
        self.assertEqual(len(text.split("\n")), 3)  # no smuggled line breaks either
        self.assertIn("resets soon", text)

        error = fuel.render_agent({"agent": "t", "name": "Test Agent", "error": "bad" + nasty + "\nline"},
                                  False)
        self.assertIsNone(re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", error), repr(error))
        self.assertEqual(len(error.split("\n")), 2)

    def test_with_colour_the_only_escapes_are_fuels_own(self):
        r = agent(fuel.window("x\x1b[31m", 10, reset_text="\x1b[2Jsoon"), plan="\x1b]0;title\x07")
        text = fuel.render_agent(r, True)
        self.assertEqual(re.sub(r"\033\[(0|1|2|31|32|33)m", "", text).count("\033"), 0)

    def test_future_reset_is_shown(self):
        resets = utc_now() + timedelta(hours=2, minutes=30)
        row = fuel.render_agent(agent(fuel.window("session", 10, resets)), False).split("\n")[1]
        self.assertRegex(row, r" 90% left   resets in 2h (29|30)m \(.*\d{1,2}:\d{2}(am|pm)\)$")
        self.assertNotIn("/day", row)  # under a day left: no daily pace

    def test_pace_per_day(self):
        resets = utc_now() + timedelta(days=7, minutes=30)
        row = fuel.render_agent(agent(fuel.window("week", 30, resets)), False).split("\n")[1]
        self.assertRegex(row, r" 70% left   resets in 7d 0h \(.+\) · ~10%/day$")

    def test_pace_under_one_percent_per_day(self):
        resets = utc_now() + timedelta(days=10, minutes=30)
        row = fuel.render_agent(agent(fuel.window("month", 95, resets)), False).split("\n")[1]
        self.assertTrue(row.endswith(" · <1%/day"), row)
        self.assertNotIn("~", row)

    def test_no_pace_when_nothing_is_left(self):
        resets = utc_now() + timedelta(days=3, minutes=30)
        row = fuel.render_agent(agent(fuel.window("week", 100, resets)), False).split("\n")[1]
        self.assertIn("resets in 3d 0h", row)
        self.assertNotIn("/day", row)

    def test_just_passed_reset_shows_full_and_reset(self):
        resets = utc_now() - timedelta(seconds=5)
        row = fuel.render_agent(agent(fuel.window("session", 80, resets)), True).split("\n")[1]
        self.assertIn("100% left", row)
        self.assertIn(FULL * 20, row)
        self.assertIn(GREEN, row)
        self.assertTrue(strip_colour(row).endswith("   reset"), row)

    def test_stale_reset_is_not_shown(self):
        row = fuel.render_agent(agent(fuel.window("week", 80, datetime.fromtimestamp(0, UTC))),
                                False).split("\n")[1]
        self.assertTrue(row.endswith(" 20% left"), row)

    def test_unparsed_reset_wording_is_shown(self):
        row = fuel.render_agent(agent(fuel.window("key limit", 25.5,
                                                  reset_text="monthly · $74.50 of $100.00 left")),
                                False).split("\n")[1]
        self.assertTrue(row.endswith(" 74% left   resets monthly · $74.50 of $100.00 left")
                        or row.endswith(" 75% left   resets monthly · $74.50 of $100.00 left"), row)

    def test_render_joins_agents_and_hides_missing_ones(self):
        results = [agent(fuel.window("session", 10), name="One"),
                   {"agent": "x", "name": "Hidden", "error": "not installed", "missing": True},
                   {"agent": "y", "name": "Two", "error": "boom"}]
        self.assertEqual(fuel.render(results, False),
                         "One\n  %-17s  %s   90%% left\n\nTwo\n  unavailable: boom"
                         % ("session", FULL * 18 + EMPTY * 2))

    def test_render_with_nothing_to_show(self):
        missing = [{"agent": "x", "name": "Hidden", "error": "not installed", "missing": True}]
        self.assertIn("No supported tools found", fuel.render(missing, False))
        self.assertIn("No supported tools found", fuel.render([], False))


# ====================================================================== to_json

class ToJsonTests(unittest.TestCase):
    def test_shape(self):
        resets = utc_now().replace(microsecond=0) + timedelta(hours=2)
        results = [
            agent(fuel.window("session", 12.34, resets), fuel.window("week", 40),
                  fuel.note("credits", "$5.00"), agent="alpha", name="Alpha", plan="Pro"),
            {"agent": "beta", "name": "Beta", "error": "not logged in"},
            {"agent": "gamma", "name": "Gamma", "error": "not installed", "missing": True},
        ]
        data = json.loads(fuel.to_json(results))
        self.assertEqual([item["agent"] for item in data], ["alpha", "beta"])  # missing ones are left out
        alpha, beta = data
        self.assertEqual((alpha["name"], alpha["plan"]), ("Alpha", "Pro"))
        self.assertNotIn("error", alpha)
        session, week, credits = alpha["windows"]
        self.assertEqual((session["label"], session["used_percent"], session["left_percent"]),
                         ("session", 12.3, 87.7))
        # Written in local time; whatever the zone, it is the same moment.
        self.assertEqual(datetime.fromisoformat(session["resets_at"]), resets)
        self.assertIsNotNone(datetime.fromisoformat(session["resets_at"]).tzinfo)
        self.assertEqual(week, {"label": "week", "used_percent": 40.0, "left_percent": 60.0,
                                "resets_at": None})
        self.assertEqual(credits, {"label": "credits", "text": "$5.00"})
        self.assertEqual(beta, {"agent": "beta", "name": "Beta", "plan": None, "error": "not logged in"})

    def test_agrees_with_render_agent_for_a_just_passed_reset(self):
        resets = utc_now().replace(microsecond=0) - timedelta(seconds=5)
        r = agent(fuel.window("session", 80, resets))
        w = json.loads(fuel.to_json([r]))[0]["windows"][0]
        row = fuel.render_agent(r, False).split("\n")[1]

        # Both say the limit has refilled...
        self.assertEqual((w["used_percent"], w["left_percent"]), (0.0, 100.0))
        self.assertIn("%3.0f%% left" % w["left_percent"], row)
        self.assertIn(FULL * 20, row)
        # ...and both still know when the reset was.
        self.assertEqual(datetime.fromisoformat(w["resets_at"]), resets)
        self.assertTrue(row.endswith("   reset"), row)

    def test_agrees_with_render_agent_for_a_stale_reset(self):
        r = agent(fuel.window("week", 80, datetime.fromtimestamp(0, UTC)))
        w = json.loads(fuel.to_json([r]))[0]["windows"][0]
        row = fuel.render_agent(r, False).split("\n")[1]
        self.assertEqual((w["used_percent"], w["left_percent"], w["resets_at"]), (80.0, 20.0, None))
        self.assertTrue(row.endswith("%3.0f%% left" % w["left_percent"]), row)

    def test_agrees_with_render_agent_for_a_future_reset(self):
        r = agent(fuel.window("week", 37, utc_now() + timedelta(days=2)))
        w = json.loads(fuel.to_json([r]))[0]["windows"][0]
        row = fuel.render_agent(r, False).split("\n")[1]
        self.assertEqual((w["used_percent"], w["left_percent"]), (37.0, 63.0))
        self.assertIn(" 63% left   resets in ", row)

    def test_empty(self):
        self.assertEqual(json.loads(fuel.to_json([])), [])


# ================================================ available / collect / streams

class AvailableTests(unittest.TestCase):
    def test_command_found(self):
        with mock.patch.object(fuel.shutil, "which", return_value="/usr/local/bin/claude") as which:
            self.assertIs(fuel.available("claude"), True)
        which.assert_called_once_with("claude")

    def test_command_not_found(self):
        with mock.patch.object(fuel.shutil, "which", return_value=None):
            self.assertIs(fuel.available("definitely-not-a-command"), False)

    def test_command_found_on_a_real_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "fuel-test-tool")
            with open(exe, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(exe, 0o755)
            with mock.patch.dict(os.environ, {"PATH": tmp}):
                self.assertIs(fuel.available("fuel-test-tool"), True)
                self.assertIs(fuel.available("fuel-test-other-tool"), False)

    def test_env_key_set(self):
        with mock.patch.dict(os.environ, {"FUEL_TEST_KEY": "abc"}):
            self.assertIs(fuel.available("env:FUEL_TEST_KEY"), True)

    def test_env_key_blank_or_missing(self):
        with mock.patch.dict(os.environ, {"FUEL_TEST_KEY": "   "}):
            self.assertIs(fuel.available("env:FUEL_TEST_KEY"), False)
            del os.environ["FUEL_TEST_KEY"]
            self.assertIs(fuel.available("env:FUEL_TEST_KEY"), False)

    def test_env_need_never_looks_for_a_command(self):
        with mock.patch.dict(os.environ, {"FUEL_TEST_KEY": "abc"}), \
                mock.patch.object(fuel.shutil, "which") as which:
            fuel.available("env:FUEL_TEST_KEY")
        which.assert_not_called()


def ok(used):
    """A collector that succeeds with one window."""
    return lambda: {"plan": "Pro", "windows": [fuel.window("session", used)]}


def failing(exc):
    def collector():
        raise exc
    return collector


class FakeAgentsCase(unittest.TestCase):
    """Base for tests that swap fuel.AGENTS for harmless fakes. Every fake
    needs an "env:" key, so no real command is ever looked up or started."""
    ENV = {}

    def use_agents(self, agents, env=None):
        patcher = mock.patch.object(fuel, "AGENTS", agents)
        patcher.start()
        self.addCleanup(patcher.stop)
        env_patcher = mock.patch.dict(os.environ, env or {})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        for _key, _name, need, _fn in agents:
            if need.startswith("env:") and need[4:] not in (env or {}):
                os.environ.pop(need[4:], None)  # put back by env_patcher


class CollectTests(FakeAgentsCase):
    def test_results_come_back_in_agents_order(self):
        release = threading.Event()

        def slow():
            release.wait(10)
            return {"plan": None, "windows": [fuel.window("week", 1)]}

        def fast():
            release.set()  # the slow one may only finish after this one ran
            return {"plan": None, "windows": [fuel.window("week", 2)]}

        self.use_agents([("slow", "Slow", "env:FUEL_T_A", slow),
                         ("mid", "Mid", "env:FUEL_T_B", ok(50)),
                         ("fast", "Fast", "env:FUEL_T_C", fast)],
                        {"FUEL_T_A": "x", "FUEL_T_B": "x", "FUEL_T_C": "x"})
        got = fuel.collect(set())
        self.assertEqual([r["agent"] for r in got], ["slow", "mid", "fast"])
        self.assertEqual([r["name"] for r in got], ["Slow", "Mid", "Fast"])
        self.assertEqual(got[1]["plan"], "Pro")
        self.assertEqual(got[1]["windows"][0]["used"], 50.0)

    def test_stream_yields_the_fastest_first(self):
        release = threading.Event()

        def slow():
            release.wait(10)
            return {"plan": None, "windows": [fuel.window("week", 1)]}

        self.use_agents([("slow", "Slow", "env:FUEL_T_A", slow),
                         ("fast", "Fast", "env:FUEL_T_B", ok(2))],
                        {"FUEL_T_A": "x", "FUEL_T_B": "x"})
        stream = fuel.collect_stream(set())
        first = next(stream)          # arrives while "slow" is still running
        self.assertEqual(first["agent"], "fast")
        release.set()
        rest = list(stream)
        self.assertEqual([r["agent"] for r in rest], ["slow"])
        self.assertEqual(rest[0]["windows"][0]["used"], 1.0)

    def test_selected_limits_what_runs(self):
        never = mock.Mock(side_effect=AssertionError("must not be called"))
        self.use_agents([("a", "A", "env:FUEL_T_A", ok(1)),
                         ("b", "B", "env:FUEL_T_B", never),
                         ("c", "C", "env:FUEL_T_C", ok(3))],
                        {"FUEL_T_A": "x", "FUEL_T_B": "x", "FUEL_T_C": "x"})
        got = fuel.collect({"c", "a"})
        self.assertEqual([r["agent"] for r in got], ["a", "c"])
        never.assert_not_called()

    def test_missing_agent_is_marked_and_not_run(self):
        never = mock.Mock(side_effect=AssertionError("must not be called"))
        self.use_agents([("a", "A", "env:FUEL_T_A", ok(1)),
                         ("b", "B", "env:FUEL_T_B", never)],
                        {"FUEL_T_A": "x"})
        got = fuel.collect(set())
        self.assertEqual(got[1], {"agent": "b", "name": "B", "error": "not installed", "missing": True})
        self.assertNotIn("missing", got[0])
        never.assert_not_called()

    def test_missing_command_is_marked(self):
        never = mock.Mock(side_effect=AssertionError("must not be called"))
        self.use_agents([("a", "A", "fuel-test-no-such-command", never)])
        with mock.patch.object(fuel.shutil, "which", return_value=None):
            got = fuel.collect(set())
        self.assertEqual(got, [{"agent": "a", "name": "A", "error": "not installed", "missing": True}])

    def test_errors_are_captured_and_do_not_hide_the_others(self):
        agents = [
            ("good", "Good", "env:FUEL_T_KEY", ok(10)),
            ("runtime", "Runtime", "env:FUEL_T_KEY", failing(RuntimeError("not logged in"))),
            ("listy", "Listy", "env:FUEL_T_KEY", failing(RuntimeError(["Not logged in", "run /login"]))),
            ("timeout", "Timeout", "env:FUEL_T_KEY",
             failing(subprocess.TimeoutExpired(cmd=["x"], timeout=30))),
            ("keyerr", "KeyErr", "env:FUEL_T_KEY", failing(KeyError("rateLimits"))),
            ("typeerr", "TypeErr", "env:FUEL_T_KEY", failing(TypeError("float() argument"))),
            ("silent", "Silent", "env:FUEL_T_KEY", failing(ValueError())),
            ("oserr", "OsErr", "env:FUEL_T_KEY", failing(FileNotFoundError(2, "No such file"))),
            ("last", "Last", "env:FUEL_T_KEY", ok(20)),
        ]
        self.use_agents(agents, {"FUEL_T_KEY": "x"})
        got = fuel.collect(set())
        self.assertEqual([r["agent"] for r in got], [a[0] for a in agents])
        by = {r["agent"]: r for r in got}

        self.assertNotIn("error", by["good"])
        self.assertNotIn("error", by["last"])
        self.assertEqual(by["last"]["windows"][0]["used"], 20.0)

        self.assertEqual(by["runtime"]["error"], "not logged in")
        self.assertEqual(by["listy"]["error"], "Not logged in run /login")
        self.assertEqual(by["timeout"]["error"], "timed out after %ds" % fuel.TIMEOUT)
        self.assertEqual(by["keyerr"]["error"], "unexpected reply format (KeyError('rateLimits'))")
        self.assertTrue(by["typeerr"]["error"].startswith("unexpected reply format (TypeError("))
        self.assertEqual(by["silent"]["error"], "ValueError()")  # never an empty message
        self.assertIn("No such file", by["oserr"]["error"])
        for r in got:
            self.assertNotIn("missing", r)
            self.assertEqual(r["name"], dict((a[0], a[1]) for a in agents)[r["agent"]])

    def test_claude_no_data_error_reads_well_through_collect(self):
        self.use_agents([("claude", "Claude Code", "env:FUEL_T_KEY", fuel.claude)], {"FUEL_T_KEY": "x"})
        with patch_run("Not logged in · Please run /login\n"):
            got = fuel.collect(set())
        self.assertEqual(got[0]["error"], "Not logged in · Please run /login")

    def test_nothing_selected_matches(self):
        self.use_agents([("a", "A", "env:FUEL_T_A", ok(1))], {"FUEL_T_A": "x"})
        self.assertEqual(fuel.collect({"zzz"}), [])
        self.assertEqual(list(fuel.collect_stream({"zzz"})), [])


class RealAgentsTableTests(unittest.TestCase):
    """Sanity checks of the real AGENTS list (nothing is run)."""

    def test_table_is_well_formed(self):
        keys = [a[0] for a in fuel.AGENTS]
        self.assertEqual(len(keys), len(set(keys)))
        for key, name, need, fn in fuel.AGENTS:
            self.assertEqual(key, key.lower())
            self.assertNotIn(",", key)
            self.assertTrue(name and need)
            self.assertTrue(callable(fn), key)

    def test_every_collector_is_listed(self):
        listed = {a[3] for a in fuel.AGENTS}
        for fn in (fuel.claude, fuel.codex, fuel.antigravity, fuel.grok, fuel.kilo,
                   fuel.opencode_go, fuel.droid, fuel.openrouter):
            self.assertIn(fn, listed)

    def test_api_agents_need_the_key_they_read(self):
        needs = {a[0]: a[2] for a in fuel.AGENTS}
        self.assertEqual(needs["opencode-go"], "env:OPENCODE_API_KEY")
        self.assertEqual(needs["droid"], "env:FACTORY_API_KEY")
        self.assertEqual(needs["openrouter"], "env:OPENROUTER_API_KEY")


# ========================================================================= main

class FakeTerminal(io.StringIO):
    """A stdout that claims to be a real terminal."""
    def isatty(self):
        return True


class MainTests(FakeAgentsCase):
    def setUp(self):
        # No test may ask GitHub for the real latest version.
        p = mock.patch.object(fuel, "latest_version", return_value=fuel.__version__)
        self.latest_version = p.start()
        self.addCleanup(p.stop)
        self.use_agents(
            [("alpha", "Alpha", "env:FUEL_T_ALPHA", ok(25)),
             ("beta", "Beta", "env:FUEL_T_BETA", failing(RuntimeError("not logged in"))),
             ("gamma", "Gamma", "env:FUEL_T_GAMMA", failing(AssertionError("must not be called"))),
             ("delta", "Delta Tool", "fuel-test-delta-command",
              failing(AssertionError("must not be called")))],
            {"FUEL_T_ALPHA": "x", "FUEL_T_BETA": "x"})
        which = mock.patch.object(fuel.shutil, "which", return_value=None)
        which.start()
        self.addCleanup(which.stop)

    def run_main(self, *argv, stdout=None):
        """Run fuel.main() as if started with these arguments; returns (stdout, stderr)."""
        out, err = stdout or io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["fuel"] + list(argv)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            fuel.main()
        return out.getvalue(), err.getvalue()

    def test_list(self):
        out, _ = self.run_main("--list")
        rows = out.rstrip("\n").split("\n")
        self.assertEqual(len(rows), 4)
        self.assertRegex(rows[0], r"^  Alpha +key set +needs FUEL_T_ALPHA · fuel -a alpha$")
        self.assertRegex(rows[1], r"^  Beta +key set +needs FUEL_T_BETA · fuel -a beta$")
        self.assertRegex(rows[2], r"^  Gamma +no key +needs FUEL_T_GAMMA · fuel -a gamma$")
        self.assertRegex(rows[3], r"^  Delta Tool +not installed +needs the `fuel-test-delta-command` "
                                  r"command · fuel -a delta$")
        self.assertNotIn("\033", out)
        # The status column starts at the same place on every row.
        self.assertEqual(len({re.search(r"key set|no key|not installed", r).start() for r in rows}), 1)

    def test_list_shows_an_installed_command(self):
        with mock.patch.object(fuel.shutil, "which", return_value="/opt/bin/fuel-test-delta-command"):
            out, _ = self.run_main("-l")
        self.assertRegex(out.rstrip("\n").split("\n")[3], r"^  Delta Tool +installed +needs the ")
        self.assertNotIn("not installed", out)

    def test_list_runs_no_collector(self):
        never = mock.Mock(side_effect=AssertionError("must not be called"))
        with mock.patch.object(fuel, "AGENTS", [("a", "A", "env:FUEL_T_ALPHA", never)]):
            self.run_main("--list")
        never.assert_not_called()

    def test_json(self):
        out, _ = self.run_main("--json")
        data = json.loads(out)
        self.assertEqual([item["agent"] for item in data], ["alpha", "beta"])  # missing ones left out
        self.assertEqual(data[0], {"agent": "alpha", "name": "Alpha", "plan": "Pro", "windows": [
            {"label": "session", "used_percent": 25.0, "left_percent": 75.0, "resets_at": None}]})
        self.assertEqual(data[1], {"agent": "beta", "name": "Beta", "plan": None,
                                   "error": "not logged in"})

    def test_json_with_one_agent_selected(self):
        out, _ = self.run_main("--json", "-a", "alpha")
        self.assertEqual([item["agent"] for item in json.loads(out)], ["alpha"])

    def test_agents_can_be_repeated_or_comma_separated(self):
        for argv in (["-a", "beta,alpha"], ["-a", "beta", "-a", "alpha"], ["--agent", " Beta , ALPHA ,"]):
            out, _ = self.run_main("--json", *argv)
            self.assertEqual([item["agent"] for item in json.loads(out)], ["alpha", "beta"], argv)

    def test_json_when_nothing_is_installed(self):
        out, _ = self.run_main("--json", "-a", "gamma")
        self.assertEqual(json.loads(out), [])

    def test_unknown_agent(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main("-a", "alpha,nosuchagent")
        self.assertEqual(caught.exception.code, 2)

    def test_unknown_agent_message(self):
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["fuel", "-a", "zeta", "-a", "nosuch"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit):
                fuel.main()
        self.assertIn("unknown agent: nosuch, zeta", err.getvalue())

    def test_version(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["fuel", "--version"]), contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as caught:
                fuel.main()
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), "fuel " + fuel.__version__)

    def test_plain_output_when_stdout_is_not_a_tty(self):
        out, _ = self.run_main()
        self.assertNotIn("\033", out)          # no colour, no cursor movement
        self.assertNotIn("\r", out)
        self.assertNotIn("waiting for", out)   # the progress line is for terminals only
        self.assertNotIn("Gamma", out)         # not installed: skipped silently
        self.assertNotIn("Delta", out)
        self.assertTrue(out.endswith("\n"))
        blocks = sorted(out.strip("\n").split("\n\n"))  # agents print in the order they finish
        self.assertEqual(blocks, [
            "Alpha · Pro\n  %-17s  %s   75%% left" % ("session", FULL * 15 + EMPTY * 5),
            "Beta\n  unavailable: not logged in",
        ])

    def test_plain_output_for_one_agent(self):
        out, _ = self.run_main("-a", "alpha", "--no-anim")
        self.assertEqual(out, "Alpha · Pro\n  %-17s  %s   75%% left\n" % ("session", FULL * 15 + EMPTY * 5))

    def test_plain_output_when_the_selected_agent_is_missing(self):
        out, _ = self.run_main("-a", "gamma,delta")
        self.assertEqual(out, "Gamma: set the FUEL_T_GAMMA environment variable to your API key\n"
                              "Delta Tool: the `fuel-test-delta-command` command is not installed\n")

    def test_plain_output_when_nothing_at_all_is_installed(self):
        with mock.patch.dict(os.environ):
            del os.environ["FUEL_T_ALPHA"]
            del os.environ["FUEL_T_BETA"]
            out, _ = self.run_main()
        self.assertEqual(out, "No supported tools found. Run `fuel --list` to see what is looked for.\n")

    def test_terminal_without_animation_shows_and_clears_the_waiting_line(self):
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            out, _ = self.run_main("-a", "alpha", "--no-anim", stdout=FakeTerminal())
        self.assertTrue(out.startswith("waiting for Alpha..."), repr(out[:40]))
        self.assertIn("\r\033[K", out)  # the waiting line is wiped before the result
        self.assertTrue(out.endswith("Alpha · Pro\n  %-17s  %s   75%% left\n"
                                     % ("session", FULL * 15 + EMPTY * 5)), repr(out))

    def test_colour_is_used_on_a_terminal(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("NO_COLOR", None)
            out, _ = self.run_main("-a", "alpha", "--no-anim", stdout=FakeTerminal())
            self.assertIn(GREEN, out)
            plain, _ = self.run_main("-a", "alpha", "--no-anim", "--no-color", stdout=FakeTerminal())
            self.assertNotIn(GREEN, plain)
            os.environ["NO_COLOR"] = "1"
            plain, _ = self.run_main("-a", "alpha", "--no-anim", stdout=FakeTerminal())
            self.assertNotIn(GREEN, plain)

    def test_animated_output_on_a_tall_terminal(self):
        size = os.terminal_size((80, 50))
        with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}), \
                mock.patch.object(fuel.shutil, "get_terminal_size", return_value=size), \
                mock.patch.object(fuel, "FILL_SECS", 0.02), \
                mock.patch.object(fuel, "FRAME_SECS", 0.005):
            out, _ = self.run_main("--no-color", stdout=FakeTerminal())
        self.assertTrue(out.startswith("\033[?25l\033[?7l"))          # cursor hidden first...
        self.assertIn("\033[?7h\033[?25h", out)                       # ...and given back
        final = out[out.rindex("\033[?25h"):]                         # the last full redraw
        self.assertIn("Alpha · Pro", final)
        self.assertIn(FULL * 15 + EMPTY * 5 + "   75% left", final)
        self.assertIn("unavailable: not logged in", final)
        self.assertLess(final.index("Alpha"), final.index("Beta"))    # fixed AGENTS order
        self.assertNotIn("Gamma", out)

    def test_short_terminal_falls_back_to_plain_output(self):
        size = os.terminal_size((80, 5))
        with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}), \
                mock.patch.object(fuel.shutil, "get_terminal_size", return_value=size):
            out, _ = self.run_main("--no-color", stdout=FakeTerminal())
        self.assertNotIn("\033[?25l", out)
        self.assertIn("Alpha · Pro", out)
        self.assertIn("unavailable: not logged in", out)

    def test_new_version_is_announced_on_a_terminal_only(self):
        self.latest_version.return_value = "999.0"
        line = "fuel 999.0 is available (you have %s). Run: fuel --update" % fuel.__version__
        # Running from this repository it cannot update itself, so it gives the address instead.
        self.assertTrue(fuel.UpdateCheck().message().endswith(fuel.RELEASES))
        with mock.patch.object(fuel, "installed_by_script", return_value=True), mock.patch.dict(os.environ):
            os.environ.pop("FUEL_NO_UPDATE_CHECK", None)
            out, _ = self.run_main("--no-anim", stdout=FakeTerminal())
            self.assertTrue(out.endswith("\n\n" + line + "\n"))
            self.latest_version.reset_mock()
            for argv, stdout in (([], None), (["--json"], FakeTerminal()), (["--list"], FakeTerminal())):
                self.assertNotIn(line, self.run_main(*argv, stdout=stdout)[0])
            os.environ["FUEL_NO_UPDATE_CHECK"] = "1"
            self.assertNotIn(line, self.run_main("--no-anim", stdout=FakeTerminal())[0])
            self.latest_version.assert_not_called()

    def test_no_announcement_when_current_older_or_offline(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("FUEL_NO_UPDATE_CHECK", None)
            for answer in (fuel.__version__, "0.0.1", OSError("offline")):
                with self.subTest(answer=answer):
                    self.latest_version.side_effect = [answer]
                    out, _ = self.run_main("--no-anim", stdout=FakeTerminal())
                    self.assertNotIn("--update", out)


class LatestVersionTests(unittest.TestCase):
    def ask(self, location):
        error = urllib.error.HTTPError("u", 302, "Found", {"Location": location} if location else {}, io.BytesIO())
        with mock.patch.object(fuel._opener, "open", side_effect=error):
            return fuel.latest_version()

    def test_reads_the_version_from_the_redirect(self):
        self.assertEqual(self.ask(fuel.RELEASES + "/tag/v0.1.10"), "0.1.10")

    def test_anything_else_is_an_error(self):
        for location in (None, fuel.RELEASES, "https://github.com/login"):
            with self.subTest(location=location), self.assertRaises(RuntimeError):
                self.ask(location)

    def test_versions_compare_as_numbers(self):
        self.assertGreater(fuel.version_tuple("v0.1.10"), fuel.version_tuple("0.1.9"))


SKILL_TEXT = "curl https://raw.githubusercontent.com/starvader13/fuel/main/install.sh"


class InstalledCopyCase(unittest.TestCase):
    """Everything happens in a temporary home folder; nothing real is deleted."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.script = os.path.join(self.home, "bin", "fuel")
        self.folder = os.path.join(self.home, ".claude", "skills", "fuel")
        self.skill = os.path.join(self.folder, "SKILL.md")
        self.write(self.script, "the program")
        for p in (mock.patch.dict(os.environ, {"HOME": self.home, "PATH": os.path.dirname(self.script)}),
                  mock.patch.object(fuel, "__file__", self.script),
                  mock.patch.object(fuel.sys, "prefix", self.home)):
            p.start()
            self.addCleanup(p.stop)

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o755)

    def in_tool_folder(self, name, marker):
        """Pretend fuel runs from a private environment made by uv or pipx."""
        prefix = os.path.join(self.home, "tools", name)
        module = os.path.join(prefix, "lib", "fuel.py")
        self.write(module, "")
        self.write(os.path.join(prefix, marker), "")
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(fuel, "__file__", module))
        stack.enter_context(mock.patch.object(fuel.sys, "prefix", prefix))
        return stack

    def run_fuel(self, *argv, answer=None):
        """Run `fuel ...`; answer=None means there is no terminal to ask on."""
        out, err = io.StringIO(), io.StringIO()
        stdin = mock.Mock(**{"isatty.return_value": answer is not None})
        with mock.patch.object(sys, "argv", ["fuel", *argv]), \
                mock.patch.object(sys, "stdin", stdin), \
                mock.patch("builtins.input", return_value=answer), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as stop:
            fuel.main()
        return stop.exception.code, out.getvalue(), err.getvalue()


class UninstallTests(InstalledCopyCase):
    def run_uninstall(self, *argv, answer=None):
        return self.run_fuel("--uninstall", *argv, answer=answer)

    def test_removes_command_and_skill(self):
        self.write(self.skill, SKILL_TEXT)
        code, out, _ = self.run_uninstall(answer="y")
        self.assertEqual(code, 0)
        self.assertIn(self.script, out)
        self.assertIn(self.skill, out)
        self.assertFalse(os.path.exists(self.script))
        self.assertFalse(os.path.exists(self.folder))
        self.assertTrue(os.path.isdir(os.path.dirname(self.folder)))

    def test_anything_but_yes_removes_nothing(self):
        for answer in ("", "n", "what", None):
            with self.subTest(answer=answer):
                code, _, _ = self.run_uninstall(answer=answer)
                self.assertEqual(code, 1)
                self.assertTrue(os.path.exists(self.script))

    def test_yes_flag_works_without_a_terminal(self):
        self.assertEqual(self.run_uninstall("--yes")[0], 0)
        self.assertFalse(os.path.exists(self.script))

    def test_links_are_removed_but_not_what_they_point_to(self):
        source = os.path.join(self.home, "repo", "fuel.py")
        skill_source = os.path.join(self.home, "repo", "skill", "SKILL.md")
        self.write(source, "source")
        self.write(skill_source, SKILL_TEXT)
        os.remove(self.script)
        os.symlink(source, self.script)
        os.makedirs(os.path.dirname(self.folder))
        os.symlink(os.path.dirname(skill_source), self.folder)
        self.assertEqual(self.run_uninstall("-y")[0], 0)
        self.assertFalse(os.path.lexists(self.script))
        self.assertFalse(os.path.lexists(self.folder))
        self.assertTrue(os.path.exists(source))
        self.assertTrue(os.path.exists(skill_source))

    def test_keeps_other_files_and_unrelated_skills(self):
        self.write(self.skill, "my own skill, see github.com/starvader13/fuel")
        self.run_uninstall("-y")
        self.assertTrue(os.path.exists(self.skill))
        self.write(self.script, "again")
        self.write(self.skill, SKILL_TEXT)
        notes = os.path.join(self.folder, "notes.md")
        self.write(notes, "mine")
        self.run_uninstall("-y")
        self.assertFalse(os.path.exists(self.skill))
        self.assertTrue(os.path.exists(notes))

    def test_source_copy_is_never_deleted(self):
        source = os.path.join(self.home, "fuel.py")
        self.write(source, "source")
        with mock.patch.object(fuel, "__file__", source):
            code, _, err = self.run_uninstall("-y")
        self.assertEqual(code, 1)
        self.assertIn("nothing was removed", err)
        self.assertTrue(os.path.exists(source))

    def test_uv_and_pipx_do_their_own_removal(self):
        self.write(self.skill, SKILL_TEXT)
        for status in (2, 0):
            for name, marker, command in (
                    ("fuel-cli", "uv-receipt.toml", ["uv", "tool", "uninstall", "fuel-cli"]),
                    ("fuel-cli-x", "pipx_metadata.json", ["pipx", "uninstall", "fuel-cli-x"])):
                with self.subTest(marker=marker, status=status), self.in_tool_folder(name, marker), \
                        patch_run(returncode=status) as run:
                    code, _, _ = self.run_uninstall("-y")
                    run.assert_called_once_with(command)
                    self.assertEqual(code, 1 if status else 0)
                    if status:  # a failure leaves everything in place
                        self.assertTrue(os.path.exists(self.skill))
        self.assertFalse(os.path.exists(self.skill))
        self.assertTrue(os.path.exists(self.script))  # never deleted directly

    def test_temporary_pipx_run_copy_touches_nothing(self):
        self.write(self.skill, SKILL_TEXT)
        for action in ("--uninstall", "--update"):
            with self.subTest(action=action), patch_run() as run, \
                    self.in_tool_folder("f1e2653c5daf9ea", "pipx_metadata.json"):
                self.assertEqual(self.run_fuel(action, "-y")[0], 1)
                run.assert_not_called()
        self.assertTrue(os.path.exists(self.skill))

    def test_script_run_by_another_tools_python_is_not_mistaken_for_it(self):
        with self.in_tool_folder("fuel-cli", "uv-receipt.toml"), \
                mock.patch.object(fuel, "__file__", self.script), patch_run() as run:
            self.assertEqual(self.run_uninstall("-y")[0], 0)
            run.assert_not_called()
        self.assertFalse(os.path.exists(self.script))

    def test_real_run_through_a_link_deletes_only_the_link(self):
        """Nothing faked: relies on Python keeping the link's path in __file__."""
        source = os.path.join(self.home, "repo", "fuel")
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fuel.py")) as f:
            self.write(source, f.read())
        os.remove(self.script)
        os.symlink(source, self.script)
        done = subprocess.run([sys.executable, self.script, "--uninstall", "-y"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(os.path.lexists(self.script))
        self.assertTrue(os.path.exists(source))

    def test_failure_is_reported(self):
        with mock.patch.object(fuel.os, "remove", side_effect=PermissionError("denied")):
            code, out, err = self.run_uninstall("-y")
        self.assertEqual(code, 1)
        self.assertIn("denied", err)
        self.assertNotIn("fuel is removed", out)


NEW = b"#!/usr/bin/env python3\nprint('fuel 999.0')\n"


class UpdateTests(InstalledCopyCase):
    def run_update(self, latest="999.0", download=NEW):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = download
        with mock.patch.object(fuel, "latest_version", side_effect=[latest]), \
                mock.patch.object(fuel.urllib.request, "urlopen", return_value=response) as self.urlopen:
            return self.run_fuel("--update")

    def installed(self):
        self.assertEqual(os.listdir(os.path.dirname(self.script)), ["fuel"])  # no leftovers
        with open(self.script) as f:
            return f.read()

    def test_replaces_the_script(self):
        code, out, _ = self.run_update()
        self.assertEqual(code, 0)
        self.assertIn("to 999.0", out)
        self.assertEqual(self.installed(), NEW.decode())
        self.assertTrue(os.access(self.script, os.X_OK))

    def test_already_up_to_date(self):
        code, out, _ = self.run_update(latest=fuel.__version__)
        self.assertEqual(code, 0)
        self.assertIn("already the latest", out)
        self.urlopen.assert_not_called()

    def test_problems_leave_the_old_version_in_place(self):
        for kwargs in ({"latest": OSError("offline")}, {"download": b""}, {"download": b"<html>"},
                       {"download": NEW.replace(b"999", b"1")}, {"download": NEW[NEW.index(b"print"):]},
                       {"download": NEW + b"raise SystemExit(1)"}, {"download": NEW + b"import sys; sys.stdout.buffer.write(b'\\xff')"}):
            with self.subTest(**kwargs):
                code, _, err = self.run_update(**kwargs)
                self.assertEqual(code, 1)
                self.assertIn("still installed", err)
                self.assertEqual(self.installed(), "the program")

    def test_a_link_to_a_clone_is_not_overwritten(self):
        source = os.path.join(self.home, "repo", "fuel.py")
        self.write(source, "source")
        os.remove(self.script)
        os.symlink(source, self.script)
        code, _, err = self.run_update()
        self.assertEqual(code, 1)
        self.assertIn("not updated", err)
        self.assertTrue(os.path.islink(self.script))
        self.assertEqual(self.installed(), "source")

    def test_download_cut_off_partway(self):
        error = http.client.IncompleteRead(b"#!")
        with mock.patch.object(fuel, "latest_version", return_value="999.0"), \
                mock.patch.object(fuel.urllib.request, "urlopen", side_effect=error):
            code, _, err = self.run_fuel("--update")
        self.assertEqual(code, 1)
        self.assertIn("still installed", err)
        self.assertEqual(self.installed(), "the program")

    def test_uv_and_pipx_do_their_own_update(self):
        for name, marker, command in (
                ("fuel-cli", "uv-receipt.toml", ["uv", "tool", "upgrade", "fuel-cli"]),
                ("fuel-cli", "pipx_metadata.json", ["pipx", "upgrade", "fuel-cli"])):
            with self.subTest(marker=marker), self.in_tool_folder(name, marker), patch_run() as run:
                self.assertEqual(self.run_update()[0], 0)
                run.assert_called_once_with(command)
            os.remove(os.path.join(self.home, "tools", name, marker))


if __name__ == "__main__":
    unittest.main()
