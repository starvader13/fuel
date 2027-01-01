---
name: fuel
description: Check how much usage is left on the user's LLM coding agents (Claude Code, Codex, Antigravity, Grok, Kilo, OpenCode Go, Factory Droid, OpenRouter) using the `fuel` command. Use when the user asks how much usage, quota, limit, credits or balance they have left, when a limit resets, whether they are about to run out, or which agent has the most room for a task.
---

# fuel

`fuel` reports how much usage is left on every supported LLM agent on this
machine: percent left per window (session, week, month), when each window
resets, and dollar balances where a tool has no percentage limit.

## Running it

Always use the JSON output; the default output is animated and meant for people.

```sh
fuel --json                  # every tool that is set up
fuel --json -a claude,codex  # only some (keys: claude, codex, antigravity, grok, kilo, opencode-go, droid, openrouter)
fuel --list                  # what is supported and what each tool needs
```

A run usually takes about 10 seconds because some agents answer slowly,
and can take up to 30 if one of them hangs. The exit code is 0 even when a
tool fails, so check each entry for `error`.

If `fuel` is not installed, tell the user and offer to install it:

```sh
curl -fsSL https://raw.githubusercontent.com/starvader13/fuel/main/install.sh | sh
```

To update it, when the user asks: `fuel --update`.
To remove it, only when the user asks: `fuel --uninstall --yes`. This deletes
the command and this skill.

## Reading the output

`fuel --json` prints a list with one entry per tool:

```json
[
  {
    "agent": "codex",
    "name": "Codex",
    "plan": "plus",
    "windows": [
      {"label": "session", "used_percent": 0.0, "left_percent": 100.0, "resets_at": "2027-01-01T00:03:24+05:30"},
      {"label": "week", "used_percent": 3.0, "left_percent": 97.0, "resets_at": "2027-01-06T23:19:43+05:30"}
    ]
  }
]
```

- `left_percent` is what remains in that window; `resets_at` is when it refills.
- A window with `text` instead of percentages is a plain fact, such as a
  dollar balance or "unlimited".
- An entry with `error` instead of `windows` means that tool could not be
  read (usually not signed in). Report the error; do not guess a number.
- Tools that are not installed, or whose API key is not set, are absent.
  `fuel --list` shows why.

## Answering

- Lead with what the user asked about, in plain words: percent left and time
  until reset ("Codex: 97% of the week left, resets Wednesday 11:19pm").
- Flag anything under 20% left.
- None of these tools has a daily limit. If the user asks about "today",
  give the pace: percent left divided by days until the reset.
- When asked which agent to use, prefer the one with the most room in its
  tightest window.

## Limits

- `fuel` only reads; it cannot raise limits or buy credits.
- It never reads login tokens. OpenCode Go, Factory Droid and OpenRouter
  need `OPENCODE_API_KEY`, `FACTORY_API_KEY` or `OPENROUTER_API_KEY` set by
  the user. Do not go looking for those keys on disk.
