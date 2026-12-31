# fuel

See how much quota is left on your LLM coding agents, in one command.

```
$ fuel
Claude Code · Max
  session            ███████████████░░░░░   76% left   resets in 3h 4m (3:30pm)
  week (all models)  ████████████████░░░░   84% left   resets in 2d 21h (Mon 22 Dec 12:30pm) · ~29%/day

Codex · plus
  session            ████████████████████  100% left   resets in 4h 59m (11:52pm)
  week               ███████████████████░   97% left   resets in 6d 4h (Wed 06 Jan 11:19pm) · ~16%/day
```

## Install

Needs Python 3.9 or newer. No other dependencies.

```sh
curl -fsSL https://raw.githubusercontent.com/starvader13/fuel/main/install.sh | sh
```

This downloads one script to `~/.local/bin/fuel`. Run it again to update.

Or with `uv` or `pipx`:

```sh
uv tool install git+https://github.com/starvader13/fuel
pipx install git+https://github.com/starvader13/fuel
```

## Supported tools

| Tool | How it is read | What you need |
|---|---|---|
| Claude Code | `claude -p /usage` | the `claude` command, signed in |
| Codex | `codex app-server` | the `codex` command, signed in |
| Antigravity | `agy usage --json` | the `agy` command, signed in |
| Grok | `grok usage --json` | the `grok` command, signed in |
| Kilo | `kilo profile --json` | the `kilo` command, signed in |
| OpenCode Go | `opencode.ai/inference/go/v1/usage` | `OPENCODE_API_KEY` |
| Factory Droid | `api.factory.ai/api/billing/limits` | `FACTORY_API_KEY` |
| OpenRouter | `openrouter.ai/api/v1/key` and `/credits` | `OPENROUTER_API_KEY` |

Tools that are not installed, or whose key is not set, are skipped.

`fuel` never reads login tokens from disk or the keychain. It asks each
tool's own command, or uses an API key you put in an environment variable,
which is sent only to that provider.

## Usage

```sh
fuel                  # every tool it can find
fuel -a claude,codex  # only these
fuel --list           # what is supported and what each tool needs
fuel --watch 60       # refresh every 60 seconds
fuel --json           # machine-readable output
fuel --no-anim        # plain output
```

None of these tools has a daily limit, so `~N%/day` is a pace figure: what
is left divided by the days until the reset.

## Claude skill

`skills/fuel/SKILL.md` teaches Claude Code to check your quota with `fuel`
when you ask things like "how much Codex do I have left?". To install it:

```sh
mkdir -p ~/.claude/skills/fuel
curl -fsSL https://raw.githubusercontent.com/starvader13/fuel/main/skills/fuel/SKILL.md -o ~/.claude/skills/fuel/SKILL.md
```

## Adding a tool

Each tool is one function in `fuel.py` plus one line in the `AGENTS` list.
See "HOW TO ADD A NEW TOOL" in the file.

## License

MIT
