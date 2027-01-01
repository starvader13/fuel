# fuel

See how much usage is left on your LLM coding agents, in one command.

[Website](https://starvader13.github.io/fuel/) · [Releases](https://github.com/starvader13/fuel/releases)

![fuel showing the usage left on four agents](assets/demo.gif)

## Install

Needs Python 3.9 or newer. No other dependencies.

```sh
curl -fsSL https://raw.githubusercontent.com/starvader13/fuel/main/install.sh | sh
```

This downloads one script to `~/.local/bin/fuel`.
Set `FUEL_INSTALL_DIR` to install somewhere else. Works on macOS and Linux.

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

`skills/fuel/SKILL.md` teaches Claude Code to check your usage with `fuel`
when you ask things like "how much Codex do I have left?". To install it:

```sh
mkdir -p ~/.claude/skills/fuel
curl -fsSL https://raw.githubusercontent.com/starvader13/fuel/main/skills/fuel/SKILL.md -o ~/.claude/skills/fuel/SKILL.md
```

## Update

```sh
fuel --update
```

When a newer version is out, `fuel` says so under its output. To find out, it
asks GitHub for the latest release number each time it shows your usage in a
terminal (not with `--json`). If GitHub does not answer quickly, it skips that.
Set `FUEL_NO_UPDATE_CHECK=1` to turn that off.

## Uninstall

```sh
fuel --uninstall
```

This removes the `fuel` command and the Claude skill, if you added it. It
shows what will be deleted and asks first; add `--yes` to skip the question.
It works for the install script, `uv` and `pipx`. If you set API keys for
`fuel` in your shell profile, remove those lines yourself.

## Adding a tool

Each tool is one function in `fuel.py` plus one line in the `AGENTS` list.
See "HOW TO ADD A NEW TOOL" in the file.

## License

MIT
