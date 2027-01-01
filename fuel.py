#!/usr/bin/env python3
"""fuel - show how much usage is left on the LLM agents installed on this machine.

HOW IT WORKS (read this first)
------------------------------
1. Each agent has a "collector" function below (claude, codex, antigravity, grok).
   A collector asks that agent's OWN command-line tool for its limits:

       Claude Code   claude -p /usage
       Codex         codex app-server   (message: account/rateLimits/read)
       Antigravity   agy usage --json
       Grok          grok usage --json
       Kilo          kilo profile --json

   A few tools are read from the provider's documented web API instead, using
   an API key YOU put in an environment variable (nothing is read from disk):

       OpenCode Go     OPENCODE_API_KEY     opencode.ai/inference/go/v1/usage
       Factory Droid   FACTORY_API_KEY      api.factory.ai/api/billing/limits
       OpenRouter      OPENROUTER_API_KEY   openrouter.ai/api/v1/key and /credits

   Because the agent's own tool does the logged-in request, this script never
   reads your login tokens for these.

2. Every collector returns the same shape, so the rest of the script does not
   care which agent the data came from:

       {"plan": "plus", "windows": [ {label, used, resets_at, reset_text}, ... ]}

   A "window" is one limit period, e.g. the 5-hour session or the week.

3. collect() runs all collectors at the same time, and render() draws the bars.

Only the tools listed in AGENTS are supported; there is no guessing. To add
another, see "HOW TO ADD A NEW TOOL" just above the AGENTS list.
"""
import argparse
import http.client
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

# zoneinfo understands timezone names such as "Asia/Calcutta" (Python 3.9+).
try:
    from zoneinfo import ZoneInfo
except ImportError:  # very old Python: fall back to the computer's own timezone
    ZoneInfo = None

__version__ = "0.1.5"

# Give up on an agent that has not answered after this many seconds.
TIMEOUT = 30

# Used to turn "Dec" into month number 12.
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def window(label, used, resets_at=None, reset_text=None):
    """Build one usage window in the common shape every collector returns.

    label       name shown on the left, e.g. "session" or "week"
    used        percent used so far (0-100); forced into that range just in case
    resets_at   when the window resets, as a timezone-aware datetime (or None)
    reset_text  the agent's original reset wording, shown if we could not parse it
    """
    used = max(0.0, min(100.0, float(used)))
    return {"label": label, "used": used, "resets_at": resets_at, "reset_text": reset_text}


def note(label, text):
    """A row with plain text instead of a bar, for things that are not a
    percentage (for example a credit balance in dollars)."""
    return {"label": label, "used": None, "text": text, "resets_at": None, "reset_text": None}


def parse_iso(value):
    """'2026-11-21T15:00:00.000Z' -> datetime. Returns None if empty or not a date."""
    if not value or not isinstance(value, str):
        return None
    try:
        # Python 3.9 wants at most 6 decimal digits and "+00:00" instead of "Z".
        text = re.sub(r"(\.\d{6})\d+", r"\1", value.strip()).replace("Z", "+00:00")
        if re.search(r"\.\d{1,5}(?=[+-]|$)", text):          # pad ".000" to ".000000"
            text = re.sub(r"\.(\d{1,5})(?=[+-]|$)", lambda m: "." + m.group(1).ljust(6, "0"), text)
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects, so an API key can never be passed on to another site."""
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def api_key(name):
    """The API key the user put in environment variable `name`."""
    key = os.environ[name].strip()
    # A key is plain printable text. Anything else (a line break, a curly
    # quote from a bad paste) could not be sent anyway, so say so clearly.
    if not key.isascii() or not key.isprintable():
        raise RuntimeError("the API key in %s contains invalid characters" % name)
    return key


def http_json(url, key):
    """GET a JSON document from a provider's API, sending the API key as a
    Bearer token. Used by the collectors whose official docs give an HTTP
    endpoint. The key is only ever sent to the provider it belongs to.
    """
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "User-Agent": "fuel-cli",
    })
    try:
        with _opener.open(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Try to show the provider's own explanation, e.g. "subscription required".
        detail = ""
        try:
            body = json.loads(e.read().decode("utf-8"))
            err = body.get("error", body) if isinstance(body, dict) else {}
            detail = err.get("message", "") if isinstance(err, dict) else str(err)
        except Exception:
            pass
        if e.code == 401 and not detail:
            detail = "the API key was rejected"
        if 300 <= e.code < 400 and not detail:
            detail = "unexpected redirect, not followed"
        raise RuntimeError("HTTP %d%s" % (e.code, ": " + detail if detail else ""))
    except urllib.error.URLError as e:
        raise RuntimeError("could not reach %s (%s)" % (url.split("/")[2], e.reason))
    except ValueError:
        raise RuntimeError("the reply from %s was not JSON" % url.split("/")[2])


# =============================================================== Claude Code
# Claude prints plain text, so we have to pick the numbers out of sentences.

def parse_claude_reset(text, now=None):
    """Turn Claude's reset wording into a real date and time.

    Handles both forms Claude uses:
        "Dec 19 at 3:30pm (Asia/Calcutta)"   date + time
        "3:30pm (Asia/Calcutta)"             time only (means today or tomorrow)
    Returns None if the text does not look like either.
    """
    # The pattern, piece by piece:
    #   optional "Dec 19 at "      -> month name and day
    #   "3" or "3:30"              -> hour and optional minutes
    #   "am" / "pm"
    #   optional "(Asia/Calcutta)" -> timezone name
    m = re.search(
        r"(?:([A-Za-z]{3})[a-z]* (\d{1,2}),?(?: at)? )?(\d{1,2})(?::(\d{2}))?\s*(am|pm)(?:\s*\(([^)]+)\))?",
        text, re.I)
    if not m:
        return None
    mon, day, hour, minute, ampm, tzname = m.groups()

    # Use the timezone Claude named; if it is missing or unknown, use the local one.
    tz = None
    if tzname and ZoneInfo:
        try:
            tz = ZoneInfo(tzname)
        except Exception:
            tz = None
    if now is None:
        now = datetime.now(timezone.utc).astimezone(tz)  # tz None means local time
    elif tz:
        now = now.astimezone(tz)  # read the clock time in the zone Claude named

    # Convert 12-hour clock to 24-hour: 12am -> 0, 3pm -> 15, 12pm -> 12.
    hour = int(hour) % 12 + (12 if ampm.lower() == "pm" else 0)
    minute = int(minute or 0)

    if mon:
        if mon.lower() not in MONTHS:
            return None
        # Claude gives no year, so try last year, this year and next year and
        # keep whichever lands closest to now. That gets "Jan 2" seen in late
        # December right, and also "Dec 31" seen in early January.
        options = []
        for year in (now.year - 1, now.year, now.year + 1):
            try:
                options.append(now.replace(year=year, month=MONTHS.index(mon.lower()) + 1, day=int(day),
                                           hour=hour, minute=minute, second=0, microsecond=0))
            except ValueError:
                pass  # not a real date in that year (e.g. Feb 29) or a garbled time
        return min(options, key=lambda d: abs(d - now)) if options else None
    # Time only: it is today, unless that time has already passed.
    try:
        dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:
        return None
    if dt < now:
        dt += timedelta(days=1)
    return dt


def claude():
    """Run `claude -p /usage` and read lines such as:

        Current session: 12% used · 3h 4m of 5h · resets Dec 19 at 3:30pm (Asia/Calcutta)
    """
    out = subprocess.run(["claude", "-p", "/usage"], capture_output=True, text=True,
                         timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    text = out.stdout
    windows = []
    for line in text.splitlines():
        # Capture: (name after "Current"), (the percent), (the rest of the line).
        m = re.match(r"\s*Current (.+?):\s*(\d+(?:\.\d+)?)% used(.*)$", line)
        if not m:
            continue  # not a usage line (e.g. the "What's contributing" section)
        label, used, rest = m.groups()
        r = re.search(r"resets (.+)$", rest)
        reset_text = r.group(1).strip() if r else None
        windows.append(window(label, used, parse_claude_reset(reset_text) if reset_text else None,
                              reset_text))
    if not windows:
        # Nothing matched: show Claude's own last line (e.g. "not logged in") as the error.
        raise RuntimeError((out.stderr or text).strip().splitlines()[-1:] or ["no usage data returned"])
    plan = "subscription" if "subscription" in text.split("\n", 1)[0] else None
    return {"plan": plan, "windows": windows}


# ===================================================================== Codex
# Codex has no "usage" command. Instead we start `codex app-server`, a mode in
# which Codex accepts small JSON messages on its input and answers on its
# output (one JSON object per line). We send three messages, read the answer,
# then stop the process. This does not count against your limits.

def codex():
    p = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL)

    def send(obj):
        """Write one JSON message to Codex."""
        try:
            p.stdin.write((json.dumps(obj) + "\n").encode())
            p.stdin.flush()
        except (BrokenPipeError, OSError):
            raise RuntimeError("codex app-server exited early")

    result = None
    try:
        # Message 1: introduce ourselves. Codex must answer this before anything else.
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "fuel", "title": "fuel", "version": __version__}}})
        # We read Codex's output ourselves, as raw bytes, and cut it into lines.
        # (Python's readline() could swallow two lines at once and then wait
        # forever for a line it already had, or block past our time limit.)
        fd = p.stdout.fileno()
        pending = b""  # bytes received that do not yet end in a newline
        deadline = time.time() + TIMEOUT
        while result is None and time.time() < deadline:
            # Wait up to half a second for Codex to print something.
            ready, _, _ = select.select([fd], [], [], 0.5)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                if not pending:
                    break  # Codex exited
                chunk = b"\n"  # exited without ending its last line: read that line too
            pending += chunk
            while b"\n" in pending and result is None:
                line, pending = pending.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue  # not JSON, ignore
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == 1:
                    # Our introduction was accepted. Message 2 confirms it,
                    # message 3 asks the actual question.
                    send({"jsonrpc": "2.0", "method": "initialized"})
                    send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"})
                elif msg.get("id") == 2:
                    # The answer to our question (matched by id 2).
                    if "error" in msg:
                        raise RuntimeError(msg["error"].get("message", "rate limit read failed"))
                    result = msg["result"]
                # Any other message is Codex chatter we do not need.
    finally:
        # Always stop the background Codex process, even if something failed.
        p.kill()
        p.wait()
        for pipe in (p.stdin, p.stdout):
            try:
                pipe.close()
            except OSError:
                pass
    if result is None:
        raise RuntimeError("no response from codex app-server")

    # Codex can report several separate limits, keyed by id. Usually there is one ("codex").
    by_id = result.get("rateLimitsByLimitId") or {"codex": result["rateLimits"]}
    windows, plan = [], None
    for limit_id, rl in by_id.items():
        plan = plan or rl.get("planType")
        # Only prefix the rows with the limit's name when there is more than one limit.
        prefix = "" if len(by_id) == 1 else "%s " % (rl.get("limitName") or limit_id)
        # "primary" is the short window, "secondary" the long one.
        for key in ("primary", "secondary"):
            w = rl.get(key)
            if not w or w.get("usedPercent") is None:
                continue  # no such window, or no number in it: show nothing rather than guess
            mins = w.get("windowDurationMins")
            # 300 minutes = 5 hours = a session; 10080 minutes = 7 days = a week.
            name = {300: "session", 10080: "week"}.get(mins, "%s min" % mins if mins else key)
            resets = w.get("resetsAt")  # seconds since 1970 (a Unix timestamp)
            windows.append(window(prefix + name, w["usedPercent"],
                                  datetime.fromtimestamp(resets, timezone.utc) if resets else None))
    if not windows:
        raise RuntimeError("no rate limits in the reply")
    return {"plan": plan, "windows": windows}


# =============================================================== Antigravity
# `agy usage --json` returns groups of models; each group has "buckets"
# (usage windows) that report the fraction REMAINING, from 0.0 to 1.0.

def antigravity():
    out = subprocess.run(["agy", "usage", "--json"], capture_output=True, text=True,
                         timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    try:
        groups = json.loads(out.stdout)["command"]["data"]["groups"]
    except (ValueError, KeyError, TypeError):
        raise RuntimeError((out.stderr or out.stdout).strip()[:200] or "no usage data returned")
    windows = []
    for g in groups:
        for b in g.get("buckets", []):
            # Use the same short names as the other agents.
            if b.get("remaining_fraction") is None:
                continue  # no number in this bucket: show nothing rather than guess
            name = {"weekly": "week", "daily": "day", "session": "session", "5h": "session"}.get(
                b.get("window"), b.get("window") or b.get("name", "limit"))
            if len(groups) > 1:
                name = "%s (%s)" % (name, g.get("name", "?"))
            # Convert "fraction remaining" into "percent used";
            # "2026-12-20T06:11:44Z" -> datetime ("Z" means UTC).
            windows.append(window(name, 100 - 100 * float(b["remaining_fraction"]),
                                  parse_iso(b.get("reset_time"))))
    if not windows:
        raise RuntimeError("no usage buckets in the reply")
    return {"plan": None, "windows": windows}


# ====================================================================== Grok
# `grok usage --json` returns a single limit for the whole plan, for example:
#   {"status": "ok", "plan": "Pro", "period": "monthly",
#    "usedPercent": 0.65, "resetsAt": "2026-12-21T10:39:55Z"}
# Grok has no session or weekly window, only this one period.

def grok():
    out = subprocess.run(["grok", "usage", "--json"], capture_output=True, text=True,
                         timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    try:
        data = json.loads(out.stdout)
    except ValueError:
        raise RuntimeError((out.stderr or out.stdout).strip()[:200] or "no usage data returned")
    if data.get("status") != "ok" or "usedPercent" not in data:
        raise RuntimeError("grok reported status: %s" % data.get("status"))
    period = data.get("period") or "limit"
    name = {"monthly": "month", "weekly": "week", "daily": "day"}.get(period, period)
    return {"plan": data.get("plan"),
            "windows": [window(name, data["usedPercent"], parse_iso(data.get("resetsAt")))]}


# =============================================================== OpenCode Go
# Official docs: https://opencode.ai/docs/go/  (section "Usage")
#   curl https://opencode.ai/inference/go/v1/usage -H "Authorization: Bearer <token>"
# The key is your OpenCode Go API key, read from the OPENCODE_API_KEY variable.
# Documented reply, one "meter" per limit ("rolling" is the 5-hour limit):
#   {"usage": {"rolling": {"status": "ok", "percent": 30, "resetsAt": "2026-11-21T15:00:00.000Z"},
#              "weekly":  {...}, "monthly": {...}}}
# "percent" is how much of the limit is USED, a whole number from 0 to 100.

def opencode_go():
    data = http_json("https://opencode.ai/inference/go/v1/usage", api_key("OPENCODE_API_KEY"))
    meters = data.get("usage") or {}
    windows = []
    for field, label in (("rolling", "session"), ("weekly", "week"), ("monthly", "month")):
        m = meters.get(field)
        if isinstance(m, dict) and "percent" in m:
            windows.append(window(label, m["percent"], parse_iso(m.get("resetsAt"))))
    if not windows:
        raise RuntimeError("no usage meters in the reply")
    return {"plan": "Go", "windows": windows}


# ============================================================= Factory Droid
# Official docs: https://docs.factory.com/api-reference/organization.md
#   curl 'https://api.factory.ai/api/billing/limits' -H "Authorization: Bearer <Factory API key>"
# The key is read from FACTORY_API_KEY, the variable Factory's Droid Exec docs use.
# Documented reply: "limits" holds two pools, "standard" and "core" (Droid Core
# models). Each pool has "fiveHour", "weekly" and "monthly" windows with
#   usedPercent (0-100), windowEnd (date-time or null), and optionally unlimited: true.
# "limits" is only present for an organization on a paid plan with an active subscription.

def droid():
    data = http_json("https://api.factory.ai/api/billing/limits", api_key("FACTORY_API_KEY"))
    limits = data.get("limits")
    if not isinstance(limits, dict):
        raise RuntimeError("no limits returned (Factory only reports them for a paid plan "
                           "with an active subscription)")
    windows = []
    for pool, suffix in (("standard", ""), ("core", " (core)")):
        for field, label in (("fiveHour", "session"), ("weekly", "week"), ("monthly", "month")):
            w = (limits.get(pool) or {}).get(field)
            if not isinstance(w, dict):
                continue
            if w.get("unlimited"):
                windows.append(note(label + suffix, "unlimited"))
            elif w.get("usedPercent") is not None:
                windows.append(window(label + suffix, w["usedPercent"], parse_iso(w.get("windowEnd"))))
    if not windows:
        raise RuntimeError("no usage windows in the reply")
    return {"plan": None, "windows": windows}


# ================================================================ OpenRouter
# Official docs: https://openrouter.ai/docs/api-reference/api-keys/get-current-key
#                https://openrouter.ai/docs/api-reference/credits/get-credits
# The key is read from OPENROUTER_API_KEY, the variable OpenRouter's own examples use.
#   GET https://openrouter.ai/api/v1/key      -> {"data": {"limit": 100, "limit_remaining": 74.5,
#                                                 "limit_reset": "monthly", "usage": 25.5,
#                                                 "is_free_tier": false, ...}}
#       limit / limit_remaining are in USD and are null when the key has no spending limit.
#   GET https://openrouter.ai/api/v1/credits  -> {"data": {"total_credits": 100.5, "total_usage": 25.75}}
#       ("Total credits purchased" / "Total credits used". Organization accounts
#        need a management key for this one, so a failure here is not an error.)

def openrouter():
    key = api_key("OPENROUTER_API_KEY")
    info = http_json("https://openrouter.ai/api/v1/key", key).get("data") or {}
    windows = []
    limit, remaining = info.get("limit"), info.get("limit_remaining")
    if isinstance(limit, (int, float)) and limit > 0 and isinstance(remaining, (int, float)):
        # The key has a spending limit: show it as a bar.
        reset = info.get("limit_reset")  # a word such as "monthly", not a date
        windows.append(window("key limit", 100 * (limit - remaining) / limit,
                              reset_text="%s · $%.2f of $%.2f left" % (reset, remaining, limit) if reset
                              else None))
        if not reset:
            windows.append(note("key limit left", "$%.2f of $%.2f" % (remaining, limit)))
    elif isinstance(info.get("usage"), (int, float)):
        windows.append(note("key", "no spending limit · $%.2f used" % info["usage"]))
    try:
        credits = http_json("https://openrouter.ai/api/v1/credits", key).get("data") or {}
        total, used = credits.get("total_credits"), credits.get("total_usage")
        if isinstance(total, (int, float)) and isinstance(used, (int, float)):
            windows.append(note("credits", "%.2f left of %.2f purchased" % (total - used, total)))
    except RuntimeError:
        pass  # this key is not allowed to read the account's credits
    if not windows:
        raise RuntimeError("no limit or credit information in the reply")
    return {"plan": "free tier" if info.get("is_free_tier") else None, "windows": windows}


# ====================================================================== Kilo
# Official docs: https://kilo.ai/docs/code-with-ai/platforms/cli-reference
#   kilo profile --json     "show Kilo account profile" / "output profile as JSON"
# Kilo's own source code (Kilo-Org/kilocode, cli/cmd/profile.ts) shows the JSON is
#   {"name", "email", "team", "organizationId", "balance", "balanceScope"}
# where "balance" is a number of US dollars. Kilo has a credit balance, not a
# percentage limit, so this shows a text row instead of a bar.

def kilo():
    out = subprocess.run(["kilo", "profile", "--json"], capture_output=True, text=True,
                         timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    try:
        data = json.loads(out.stdout)
        balance = float(data["balance"])
    except (ValueError, KeyError, TypeError):
        # e.g. "Not signed in to Kilo. Run `kilo account login` to sign in."
        lines = (out.stderr or out.stdout).strip().splitlines()
        raise RuntimeError(lines[-1][:200] if lines else "no profile returned")
    scope = data.get("balanceScope")
    label = "balance (%s)" % scope if scope else "balance"
    return {"plan": data.get("team"), "windows": [note(label, "$%.2f" % balance)]}


# ============================================================ supported tools
# The list of supported tools. Each line is:
#   (short name for --agent, display name, what it needs, collector function)
# "What it needs" is either a command name ("claude") or, for tools read over
# their web API, "env:NAME" meaning an API key in that environment variable.
# A tool whose command or key is missing on this machine is skipped silently.
#
# HOW TO ADD A NEW TOOL
# ---------------------
# 1. Find out how the tool reports its usage (a subcommand, a JSON flag, ...).
# 2. Write a collector function above this list. It must return
#        {"plan": <plan name or None>, "windows": [window(...), ...]}
#    and should raise RuntimeError("reason") if the tool gives no usable answer.
#    For a tool with a JSON command it is usually this short:
#
#        def mytool():
#            out = subprocess.run(["mytool", "usage", "--json"], capture_output=True,
#                                 text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
#            data = json.loads(out.stdout)
#            return {"plan": data.get("plan"),
#                    "windows": [window("week", data["usedPercent"], parse_iso(data["resetsAt"]))]}
#
#    window(label, used, resets_at) takes PERCENT USED (0-100) and a
#    timezone-aware datetime (or None); parse_iso() turns a date string into one. See grok() for the simplest real example.
# 3. Add one line for it to AGENTS below. Nothing else needs to change.
AGENTS = [
    ("claude", "Claude Code", "claude", claude),
    ("codex", "Codex", "codex", codex),
    ("antigravity", "Antigravity", "agy", antigravity),
    ("grok", "Grok", "grok", grok),
    ("kilo", "Kilo", "kilo", kilo),
    ("opencode-go", "OpenCode Go", "env:OPENCODE_API_KEY", opencode_go),
    ("droid", "Factory Droid", "env:FACTORY_API_KEY", droid),
    ("openrouter", "OpenRouter", "env:OPENROUTER_API_KEY", openrouter),
]


def available(need):
    """Is this tool usable here? `need` is a command name or "env:VARIABLE"."""
    if need.startswith("env:"):
        return bool(os.environ.get(need[4:], "").strip())
    return bool(shutil.which(need))


def list_tools(color):
    """Text for --list: every supported tool and whether it is installed here."""
    def c(code, text):
        return "\033[%sm%s\033[0m" % (code, text) if color else text

    width = max(len(a[1]) for a in AGENTS)
    out = []
    for key, name, need, _fn in AGENTS:
        if need.startswith("env:"):
            mark = c("32", "key set      ") if available(need) else c("2", "no key       ")
            how = "needs %s" % need[4:]
        else:
            mark = c("32", "installed    ") if available(need) else c("2", "not installed")
            how = "needs the `%s` command" % need
        out.append("  %-*s  %s  %s" % (width, name, mark, c("2", "%s · fuel -a %s" % (how, key))))
    return "\n".join(out)


def collect_stream(selected):
    """Run the collectors (all of them, or only the `selected` short names)
    and hand back each agent's result THE MOMENT it is ready.

    They run at the same time in separate threads, so the total wait is the
    slowest agent rather than all of them added together. Because results are
    yielded one by one, fast agents can be printed while slow ones still run.
    """
    todo = [a for a in AGENTS if (not selected or a[0] in selected)]

    def run(agent):
        key, name, binary, fn = agent
        # Skip agents whose command (or API key) is not present on this machine.
        if not available(binary):
            return {"agent": key, "name": name, "error": "not installed", "missing": True}
        try:
            data = fn()
        except subprocess.TimeoutExpired:
            return {"agent": key, "name": name, "error": "timed out after %ds" % TIMEOUT}
        except Exception as e:
            # One agent failing must not hide the others: record the reason and carry on.
            if isinstance(e, (KeyError, IndexError, TypeError, AttributeError)):
                msg = "unexpected reply format (%s)" % repr(e)
            elif e.args and isinstance(e.args[0], list):
                msg = " ".join(e.args[0])
            else:
                msg = str(e) or repr(e)
            return {"agent": key, "name": name, "error": msg}
        data.update(agent=key, name=name)
        return data

    pool = ThreadPoolExecutor(max_workers=len(todo) or 1)
    try:
        futures = [pool.submit(run, a) for a in todo]
        for done in as_completed(futures):  # fastest agent first
            yield done.result()
    finally:
        # Do not wait here: when everything finished there is nothing to wait
        # for, and on Ctrl-C we want to leave at once, not after the slow agents.
        pool.shutdown(wait=False)


def collect(selected):
    """Wait for every agent, then return the results in the fixed AGENTS order.
    Used where we need everything at once (--json and --watch)."""
    order = [a[0] for a in AGENTS]
    return sorted(collect_stream(selected), key=lambda r: order.index(r["agent"]))


# ================================================================= rendering

def fmt_duration(delta):
    """A time span as short text: '2d 22h', '1h 53m' or '12m'."""
    secs = int(delta.total_seconds())
    if secs <= 0:
        return "now"
    d, rem = divmod(secs, 86400)   # 86400 seconds in a day
    h, rem = divmod(rem, 3600)     # 3600 seconds in an hour
    m = rem // 60
    if d:
        return "%dd %dh" % (d, h)
    if h:
        return "%dh %dm" % (h, m)
    return "%dm" % max(m, 1)


def fmt_clock(dt, now):
    """A reset time in YOUR timezone: '3:30pm' if today, else 'Tue 22 Dec 12:30pm'."""
    local = dt.astimezone()
    clock = local.strftime("%I:%M%p").lstrip("0").lower()
    if local.date() == now.astimezone().date():
        return clock
    return local.strftime("%a %d %b ") + clock


# Labels are padded to this width so the bars line up. It is fixed (rather than
# measured) because agents are printed one at a time, before we have seen them all.
LABEL_W = 17  # len("week (all models)")


def left_now(w, now):
    """(percent left, reset time) for a bar row, as of `now`. One rule shared
    by the terminal display and --json so the two can never disagree:
      - reset time passed within the last day -> the limit has refilled: 100% left
      - reset time further in the past        -> a stale or placeholder date: ignore it
    """
    left, resets = 100 - w["used"], w["resets_at"]
    if resets and resets <= now:
        if now - resets > timedelta(days=1):
            resets = None
        else:
            left = 100.0
    return left, resets


def clean(text):
    """Remove control characters from text that came from another program, so
    it cannot move the cursor or clear the screen."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(text))


def render_agent(r, color, fill=1.0):
    """Turn ONE agent's result into its block of text (heading + bars).

    `fill` is only used by the animation: it runs from 0.0 to 1.0 and scales
    how much of each bar (and its percent number) is drawn, so the bars appear
    to grow. The default 1.0 draws the real, final values.
    """

    def c(code, s):
        """Wrap text in a terminal colour code (only when colour is on).
        Codes: 1 bold, 2 dim, 31 red, 32 green, 33 yellow."""
        return "\033[%sm%s\033[0m" % (code, s) if color else s

    now = datetime.now(timezone.utc)
    lines = []
    label_w = max([len(w["label"]) for w in r.get("windows", [])] + [LABEL_W])

    # Heading: agent name, then the plan if we know it.
    title = c("1", r["name"])
    if r.get("plan"):
        title += c("2", " · " + clean(r["plan"]))
    lines.append(title)

    if r.get("error"):
        lines.append("  " + c("31", "unavailable: " + clean(r["error"])))
        return "\n".join(lines)

    for w in r["windows"]:
        if w["used"] is None:
            # A text row (see note()): no bar, just the label and the words.
            lines.append("  %-*s  %s" % (label_w, clean(w["label"]), clean(w["text"])))
            continue
        left, resets = left_now(w, now)

        # Colour by how much is left: green > 50%, yellow > 20%, red otherwise.
        tone = "32" if left > 50 else ("33" if left > 20 else "31")
        # The bar is 20 blocks wide, so each block is worth 5%.
        drawn = left * fill  # what to draw right now (equals `left` unless animating)
        filled = int(round(drawn / 100 * 20))
        bar = c(tone, "█" * filled) + c("2", "░" * (20 - filled))
        row = "  %-*s  %s  %s" % (label_w, clean(w["label"]), bar, c(tone, "%3.0f%% left" % drawn))

        if resets:
            remaining = resets - now
            if remaining.total_seconds() <= 0:
                row += c("2", "   reset")
            else:
                row += c("2", "   resets in %s (%s)" % (fmt_duration(remaining), fmt_clock(resets, now)))
                # Daily pace: how much you can spend per day and still last
                # until the reset. Only meaningful when more than a day remains.
                days = remaining.total_seconds() / 86400
                if days > 1 and left > 0:
                    pace = left / days
                    row += c("2", " · ~%.0f%%/day" % pace if pace >= 1 else " · <1%/day")
        elif w.get("reset_text"):
            # We could not parse the time, so show the agent's own wording.
            row += c("2", "   resets " + clean(w["reset_text"]))
        lines.append(row)
    return "\n".join(lines)


def none_found(selected=None):
    """The message shown when there is nothing to display, saying what is missing."""
    if not selected:
        return "No supported tools found. Run `fuel --list` to see what is looked for."
    lines = []
    for key, name, need, _fn in AGENTS:
        if key in selected:
            lines.append("%s: %s" % (name, "set the %s environment variable to your API key" % need[4:]
                                     if need.startswith("env:") else "the `%s` command is not installed" % need))
    return "\n".join(lines)


def render(results, color):
    """All agents as one piece of text, with a blank line between them."""
    shown = [r for r in results if not r.get("missing")]
    return "\n\n".join(render_agent(r, color) for r in shown) or none_found()


def print_stream(selected, color):
    """Print each agent as soon as it answers, instead of waiting for all of them.

    In a terminal, a dim "waiting for ..." line shows which agents are still
    running. It is erased each time another agent finishes, and is not written
    at all when the output goes to a file or another program.
    """
    tty = sys.stdout.isatty()
    # Agents we are still waiting for: {short name: display name}.
    waiting = {a[0]: a[1] for a in AGENTS if (not selected or a[0] in selected) and available(a[2])}
    printed = 0  # how many agent blocks are on screen so far

    # Layout rule: every block ends with a newline, so between prints the cursor
    # rests at the start of the empty line just below the last block.

    def show_waiting():
        if not (tty and waiting):
            return
        text = "waiting for %s..." % ", ".join(waiting.values())
        # Keep it to one line: a wrapped line could not be erased cleanly.
        width = shutil.get_terminal_size().columns - 1
        if len(text) > width:
            text = text[:max(width - 3, 0)] + "..."
        # After the first block, drop down one line so a blank line stays above.
        sys.stdout.write(("\n" if printed else "") + ("\033[2m%s\033[0m" % text if color else text))
        sys.stdout.flush()

    def hide_waiting():
        if not (tty and waiting):
            return
        # "\r\033[K" = jump to the start of the line and clear it.
        # "\033[A" = move back up the one line show_waiting() dropped down.
        sys.stdout.write("\r\033[K" + ("\033[A" if printed else ""))

    show_waiting()
    for r in collect_stream(selected):
        hide_waiting()
        waiting.pop(r["agent"], None)
        if not r.get("missing"):
            # A leading newline leaves one blank line between blocks.
            sys.stdout.write(("\n" if printed else "") + render_agent(r, color) + "\n")
            sys.stdout.flush()  # push it out now, do not wait for the others
            printed += 1
        show_waiting()
    if not printed:
        print(none_found(selected))


# ----------------------------------------------------------------- animation
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"   # shown one character at a time to look like it is spinning
FRAME_SECS = 0.06          # time between redraws (about 16 per second)
FILL_SECS = 0.7            # how long a bar takes to grow to its real value


def print_animated(selected, color):
    """The live display used in a terminal.

    Every agent is listed straight away, in a fixed order, with a spinner while
    we wait for it. When an agent answers, its bars grow from empty to their
    real value. This works by redrawing the whole block of lines many times a
    second: move the cursor back up to the first line, then rewrite every line.
    """
    todo = [a for a in AGENTS if (not selected or a[0] in selected) and available(a[2])]
    if not todo:
        print(none_found(selected))
        return

    arrived = {}  # short name -> (result, time it arrived); filled in by the worker below

    def worker():
        # Runs in the background so the main loop below is free to keep drawing.
        for r in collect_stream(selected):
            arrived[r["agent"]] = (r, time.time())

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    start = time.time()

    def c(code, text):
        return "\033[%sm%s\033[0m" % (code, text) if color else text

    def frame(now):
        """Build the lines for one moment in time. Returns (lines, all_done)."""
        lines, all_done = [], True
        for key, name, _binary, _fn in todo:
            if key in arrived:
                r, t0 = arrived[key]
                progress = min(1.0, (now - t0) / FILL_SECS)
                # "Ease out": fast at first, slowing down as the bar nears its value.
                fill = 1 - (1 - progress) ** 3
                if progress < 1:
                    all_done = False
                block = render_agent(r, color, fill)
            else:
                all_done = False
                spin = SPINNER[int(now * 12) % len(SPINNER)]
                block = "%s  %s" % (c("1", name), c("2", "%s checking... %ds" % (spin, now - start)))
            lines += block.split("\n") + [""]  # blank line between agents
        return lines[:-1], all_done

    out = sys.stdout
    height = 0  # how many lines the previous frame used

    def draw(lines):
        nonlocal height
        if height:
            out.write("\033[%dA" % height)      # cursor back up to the first line
        for line in lines:
            out.write("\r\033[K" + line + "\n")  # clear the old line, write the new one
        out.write("\033[J")                      # clear anything left over underneath
        out.flush()
        height = len(lines)

    # "\033[?25l" hides the cursor so it does not flicker; "\033[?7l" stops long
    # lines wrapping in a narrow window (wrapping would break the line counting).
    out.write("\033[?25l\033[?7l")
    too_tall = False
    try:
        while True:
            lines, all_done = frame(time.time())
            if not too_tall and len(lines) >= shutil.get_terminal_size().lines:
                # The picture no longer fits on the screen, so it cannot be
                # redrawn in place. Swap it for one quiet line and print the
                # finished result once at the end.
                too_tall = True
                draw([c("2", "checking...")])
            if not too_tall:
                draw(lines)
            if all_done and not t.is_alive():
                break
            time.sleep(FRAME_SECS)
    except KeyboardInterrupt:
        out.write("\033[?7h\033[?25h")
        out.flush()
        os._exit(130)  # leave at once; do not wait for the slow agents to finish
    finally:
        out.write("\033[?7h\033[?25h")  # always give the cursor and wrapping back
        out.flush()
    # One last redraw with wrapping back on, so nothing stays cut off.
    draw(frame(time.time() + FILL_SECS)[0])


def to_json(results):
    """The same data as structured JSON, for use by other programs (--json)."""
    now = datetime.now(timezone.utc)
    out = []
    for r in results:
        if r.get("missing"):
            continue
        item = {"agent": r["agent"], "name": r["name"], "plan": r.get("plan")}
        if r.get("error"):
            item["error"] = r["error"]
        else:
            item["windows"] = []
            for w in r["windows"]:
                if w["used"] is None:
                    item["windows"].append({"label": w["label"], "text": w["text"]})
                    continue
                left, resets = left_now(w, now)  # same rule as the terminal display
                item["windows"].append({
                    "label": w["label"],
                    "used_percent": round(100 - left, 1),
                    "left_percent": round(left, 1),
                    "resets_at": resets.astimezone().isoformat() if resets else None,
                })
        out.append(item)
    return json.dumps(out, indent=2)


# ------------------------------------------------------- update and uninstall
RELEASES = "https://github.com/starvader13/fuel/releases"


def version_tuple(text):
    """"v0.1.10" -> (0, 1, 10), so that 0.1.10 counts as newer than 0.1.9."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", text.strip())
    return tuple(int(n) for n in m.group(1).split(".")) if m else None


def latest_version(timeout=5):
    """The newest released version, e.g. "0.1.4". Raises if it cannot be found out.

    GitHub answers /releases/latest with a redirect to /releases/tag/v0.1.4, so
    the address it points to is all we need. Nothing about the user is sent.
    """
    req = urllib.request.Request(RELEASES + "/latest", method="HEAD", headers={"User-Agent": "fuel-cli"})
    try:
        with _opener.open(req, timeout=timeout):
            target = ""  # no redirect: not the answer we expect
    except urllib.error.HTTPError as e:
        target = e.headers.get("Location") or ""
        e.close()
    tag = target.rsplit("/", 1)[-1]
    if not version_tuple(tag):
        raise RuntimeError("could not find the latest version on GitHub")
    return tag.lstrip("v")


class UpdateCheck:
    """Looks for a newer release in the background while the agents are asked."""

    def __init__(self):
        self.latest = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            self.latest = latest_version()
        except Exception:
            pass  # offline, or GitHub is down: never bother the user about it

    def message(self):
        """One line to show the user, or "" when there is nothing to say."""
        self.thread.join(1)  # normally long finished by now
        if self.latest and version_tuple(self.latest) > version_tuple(__version__):
            # A clone or a pip install cannot update itself, so do not suggest it.
            can_update = installed_by_script() or manager_command("upgrade")
            return "fuel %s is available (you have %s). %s" % (
                self.latest, __version__, "Run: fuel --update" if can_update else RELEASES)
        return ""


def update():
    """Replace fuel with the newest release. Returns the exit code."""
    command = manager_command("upgrade")
    if command:
        try:
            return 1 if subprocess.run(command).returncode else 0
        except OSError as e:
            print("Could not run `%s`: %s" % (" ".join(command), e), file=sys.stderr)
            return 1

    script = os.path.abspath(__file__)
    if not installed_by_script():
        # A clone of the repository, uvx, or plain pip: not ours to overwrite.
        print("This copy of fuel was not put here by the installer, uv or pipx, so it was not updated.\n"
              "It is at %s\n"
              "Update it the way you got it, for example with git pull." % os.path.realpath(script),
              file=sys.stderr)
        return 1

    tmp = None
    try:
        latest = latest_version(TIMEOUT)
        if version_tuple(latest) <= version_tuple(__version__):
            print("fuel %s is already the latest version." % __version__)
            return 0
        req = urllib.request.Request("%s/download/v%s/fuel.py" % (RELEASES, latest),
                                     headers={"User-Agent": "fuel-cli"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read()
        # Write next to the old file, then swap: fuel is never left half-written.
        fd, tmp = tempfile.mkstemp(prefix=".fuel.", dir=os.path.dirname(script))
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        # Make sure what arrived is the real script, not an empty or error page.
        check = subprocess.run([sys.executable, tmp, "--version"], capture_output=True, text=True, timeout=TIMEOUT)
        if check.returncode or not data.startswith(b"#!") or check.stdout.strip() != "fuel " + latest:
            raise RuntimeError("the download does not look like fuel " + latest)
        os.chmod(tmp, 0o755)
        os.replace(tmp, script)
        tmp = None
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, http.client.HTTPException) as e:
        print("Could not update, so fuel %s is still installed: %s" % (__version__, e), file=sys.stderr)
        return 1
    finally:
        if tmp:
            os.remove(tmp)
    print("Updated fuel from %s to %s." % (__version__, latest))
    return 0


def manager_command(action):
    """The uv or pipx command that does `action` to this copy, or None if neither installed it.

    Both put each tool in its own folder, named after the tool, with a marker
    file inside. Checking the name too leaves out the temporary copies made by
    `pipx run`, which have the marker but must not touch the installed one.
    """
    folder = os.path.realpath(sys.prefix)
    name = os.path.basename(folder)  # "fuel-cli", or "fuel-cli-x" with pipx --suffix=-x
    if not name.startswith("fuel-cli") or not os.path.realpath(__file__).startswith(folder + os.sep):
        return None
    if os.path.exists(os.path.join(folder, "uv-receipt.toml")):
        return ["uv", "tool", action, name]
    if os.path.exists(os.path.join(folder, "pipx_metadata.json")):
        return ["pipx", action, name]
    return None


def installed_by_script():
    """True if this looks like the single file install.sh puts in place."""
    script = os.path.abspath(__file__)
    return os.path.basename(script) == "fuel" and not os.path.islink(script)


def find_skill():
    """The path to delete for fuel's Claude skill, or None if it is not installed.

    A skill that merely shares the name is left alone. If the folder is a link
    (say, into a clone of the repository), the link itself is what gets deleted.
    """
    folder = os.path.join(os.path.expanduser("~"), ".claude", "skills", "fuel")
    path = os.path.join(folder, "SKILL.md")
    try:
        with open(path, encoding="utf-8") as f:
            if "starvader13/fuel/main/install.sh" not in f.read():
                return None
    except (OSError, ValueError):
        return None
    return folder if os.path.islink(folder) else path


def uninstall(yes=False):
    """Remove the fuel command and its Claude skill. Returns the exit code."""
    remover = manager_command("uninstall")
    # Not resolved on purpose: if the command is a link, only the link is deleted.
    script = os.path.abspath(__file__)
    if not remover and os.path.basename(script) != "fuel":
        # Run as `python3 fuel.py`, through uvx, or installed with plain pip.
        print("This copy of fuel was not put here by the installer, uv or pipx, so nothing was removed.\n"
              "It is at %s\n"
              "If you installed it with pip, run: pip uninstall fuel-cli" % script, file=sys.stderr)
        return 1

    skill = find_skill()
    print("This will remove:")
    print("  " + ("the fuel command (%s)" % " ".join(remover) if remover else script))
    if skill:
        print("  " + skill)
    sys.stdout.flush()  # before uv or pipx prints anything of its own
    if not yes:
        if not sys.stdin.isatty():
            print("Nothing was removed. Add --yes to confirm.", file=sys.stderr)
            return 1
        try:
            answer = input("Continue? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing was removed.")
            return 1

    try:
        if remover:
            if subprocess.run(remover).returncode:
                raise OSError("`%s` failed" % " ".join(remover))
        else:
            os.remove(script)
    except OSError as e:
        print("Could not remove fuel, so nothing was removed: %s" % e, file=sys.stderr)
        return 1
    try:
        if skill:
            os.remove(skill)
            folder = os.path.dirname(skill)
            if os.path.basename(folder) == "fuel" and not os.listdir(folder):
                os.rmdir(folder)  # only when nothing else was kept in it
    except OSError as e:
        print("The fuel command is removed, but the Claude skill is not. Delete it yourself: %s" % e, file=sys.stderr)
        return 1

    print("fuel is removed.")
    other = shutil.which("fuel")
    if other:
        print("Another copy is still installed at %s" % other)
    return 0


def main():
    """Read the command-line flags, then print once, as JSON, or on repeat."""
    ap = argparse.ArgumentParser(prog="fuel", description="Show how much usage is left on your LLM agents.")
    ap.add_argument("-a", "--agent", action="append", metavar="NAME",
                    help="only this agent (%s); repeat or comma-separate" % ", ".join(a[0] for a in AGENTS))
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("-w", "--watch", type=int, metavar="SECS", help="refresh every SECS seconds")
    ap.add_argument("-V", "--version", action="version", version="fuel " + __version__)
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--no-anim", action="store_true", help="plain output, no spinner or growing bars")
    ap.add_argument("-l", "--list", action="store_true",
                    help="list the supported tools and whether each is installed")
    manage = ap.add_mutually_exclusive_group()
    manage.add_argument("--update", action="store_true", help="update fuel to the latest version")
    manage.add_argument("--uninstall", action="store_true", help="remove fuel and its Claude skill from this machine")
    ap.add_argument("-y", "--yes", action="store_true", help="with --uninstall: do not ask first")
    args = ap.parse_args()

    if args.update:
        sys.exit(update())
    if args.uninstall:
        sys.exit(uninstall(args.yes))

    # Accept both "-a claude -a codex" and "-a claude,codex".
    selected = {n.strip().lower() for a in (args.agent or []) for n in a.split(",") if n.strip()}
    unknown = selected - {a[0] for a in AGENTS}
    if unknown:
        ap.error("unknown agent: %s" % ", ".join(sorted(unknown)))

    # Colour only when printing to a real terminal (not into a file or a pipe),
    # and never if the user asked for none.
    color = sys.stdout.isatty() and not args.no_color and "NO_COLOR" not in os.environ

    if args.list:
        print(list_tools(color))  # instant: only checks which commands exist
        return
    if args.json:
        print(to_json(collect(selected)))
        return
    # Tell people about a new version, but only people: not scripts reading the output.
    check = None
    if sys.stdout.isatty() and "FUEL_NO_UPDATE_CHECK" not in os.environ:
        check = UpdateCheck()

    if not args.watch:
        # Animate only in a real terminal that is tall enough to hold every agent
        # we will show (about 5 lines each); otherwise fall back to plain
        # line-by-line output.
        rows = shutil.get_terminal_size().lines
        shown = [a for a in AGENTS if (not selected or a[0] in selected) and available(a[2])]
        tall_enough = rows > 5 * len(shown) + 1
        if sys.stdout.isatty() and not args.no_anim and os.environ.get("TERM") != "dumb" and tall_enough:
            print_animated(selected, color)
        else:
            print_stream(selected, color)  # each agent appears as soon as it is ready
        message = check.message() if check else ""
        if message:
            print("\n" + message)
        return

    # --watch: clear the screen and redraw every N seconds until Ctrl-C
    # (which is handled in cli() below).
    while True:
        text = render(collect(selected), color)
        message = check.message() if check else ""
        if message:
            text += "\n\n" + message
        # "\033[2J\033[H" clears the screen and moves the cursor to the top-left.
        sys.stdout.write("\033[2J\033[H" + text + "\n\n" +
                         datetime.now().strftime("updated %H:%M:%S") + " · ctrl-c to quit\n")
        sys.stdout.flush()
        time.sleep(max(args.watch, 5))  # never refresh more often than every 5s


def cli():
    """Entry point for the installed `fuel` command."""
    try:
        main()
    except BrokenPipeError:
        # The reader went away early (e.g. `fuel | head -3`). Exit quietly
        # instead of printing an error; point stdout at nowhere so Python's
        # final flush does not complain either.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        os._exit(0)  # at once: do not wait for agents nobody is listening to
    except KeyboardInterrupt:
        # Ctrl-C: leave at once, without an error report and without waiting
        # for the slow agents to finish.
        if sys.stdout.isatty():
            sys.stdout.write("\n")
            sys.stdout.flush()
        os._exit(130)


if __name__ == "__main__":
    cli()
