# claude-project

CLI for managing [Claude.ai](https://claude.ai) Projects from the terminal — list projects, upload knowledge files, update instructions, chat within project scope, and export all your conversations with their artifacts. Built for both human use and agent/script automation.

## Install

```bash
# Clone and install
cd ~/claude-project
pipx install -e ".[browser]"

# Install browser for auto-login (one-time)
playwright install chromium
```

The `[browser]` extra includes Playwright for the browser login flow. If you only plan to authenticate with `--cookie`, you can skip it:

```bash
pipx install -e .
```

## Quick Start

```bash
# Login (opens browser, captures session automatically)
claude-project auth login

# List your projects
claude-project projects list

# Get project details
claude-project projects get <project-uuid>

# Upload a knowledge doc
claude-project docs add <project-uuid> --file ./notes.md

# Chat within a project
claude-project chat send <project-uuid> "Summarize the project knowledge"

# Interactive chat
claude-project chat send <project-uuid> -i
```

## Authentication

### Browser login (default)

```bash
claude-project auth login
```

Opens a dedicated Chrome window at `claude.ai/login` using its own profile under `~/.config/claude-project/chrome-profile` (separate from your everyday Chrome). Log in there once; the CLI captures the `sessionKey` automatically and the profile persists, so future logins reuse the session and Cloudflare clearance and usually complete without re-prompting.

The dedicated profile uses your installed Chrome (falling back to Playwright's bundled Chromium) with browser-automation flags stripped, so it isn't caught in Cloudflare's "Verifying you are human" loop. It does **not** read your main Chrome profile. To reuse an existing browser session instead, use `--cookie`.

### Manual cookie

```bash
claude-project auth login --cookie <sessionKey>
```

Copy `sessionKey` from Chrome DevTools → Application → Cookies → `claude.ai`. Useful for headless servers or CI.

### Session management

```bash
claude-project auth status             # Validate the session live (authenticated / expired / not authenticated)
claude-project auth status --offline   # Just check for stored credentials, no network call
claude-project auth logout             # Clear stored credentials
```

`auth status` makes a live API call by default, so it distinguishes a working session from an `expired` one (both `expired` and `not authenticated` exit `2`). Use `--offline` for a fast, network-free check that credentials are merely stored.

Credentials are stored at `~/.config/claude-project/config.json` with `0600` permissions.

## Commands

### Projects

```bash
claude-project projects list [--limit N]   # returns all projects by default; --limit caps and warns if it truncates
claude-project projects get <uuid>
claude-project projects create --name "My Project" [--description "..."] [--private]
claude-project projects update <uuid> [--name "..."] [--description "..."] \
    [--instructions "..."] [--instructions-file ./prompt.md] [--star | --unstar]
claude-project projects delete <uuid> [--confirm]
```

### Knowledge Docs

```bash
claude-project docs list <project-uuid>
claude-project docs get <project-uuid> <doc-uuid>
claude-project docs get <project-uuid> <doc-uuid> --content  # raw content to stdout
claude-project docs add <project-uuid> --file ./document.md
claude-project docs add <project-uuid> --name "notes.txt" --content "inline text"
cat file.md | claude-project docs add <project-uuid> --name "piped.md"
claude-project docs rm <project-uuid> <doc-uuid>
```

### Chat

```bash
# One-shot (creates ephemeral conversation, streams response, cleans up)
claude-project chat send <project-uuid> "Your question here"

# Pipe from stdin
echo "Summarize everything" | claude-project chat send <project-uuid>

# Interactive REPL (/exit to quit)
claude-project chat send <project-uuid> -i

# Choose model
claude-project chat send <project-uuid> "question" --model claude-sonnet-4-6
```

### Conversations

These commands cover every conversation, inside a project or not, in all organizations of your account.

```bash
claude-project conversations list                      # all conversations
claude-project conversations list --no-project         # only those outside any project
claude-project conversations get <uuid> --markdown     # one conversation, to stdout
claude-project conversations export                    # everything, to ./claude-export
claude-project conversations export -o ~/backup --project <project-uuid>
```

`list` and `export` accept `--org <uuid>`, `--project <uuid>` or `--no-project`, and `--limit N`.

`export` writes one folder per conversation:

```
claude-export/
  manifest.json
  <organization>/<project or _no-project>/<date>-<title>-<id>/
    conversation.json        # full data from the API, all branches
    conversation.md          # readable transcript of the active branch
    artifacts/
      report.md              # final version
      versions/report.v1.md  # every version
```

Run it again on the same folder to fetch only new or updated conversations, or to resume after an interruption. `--force` exports everything again. Nothing is ever deleted from the folder, even if a conversation is deleted online.

Limits:

- Files that Claude made by running code can be downloaded only while claude.ai keeps them. The summary lists those that are missing.
- Your own binary uploads (images, PDFs) and artifacts that are not part of a conversation are not exported.
- This uses the internal claude.ai API, which is undocumented and can change. Anthropic's terms may restrict automated access. The official alternative is the data export in the claude.ai settings.

The export contains your private conversations in plain text. Store it accordingly.

## JSON Mode

Every command supports `--json` / `-j` for structured output:

```bash
# Pipe project list to jq
claude-project projects list --json | jq '.[].name'

# Get a project's instructions
claude-project projects get <uuid> --json | jq -r '.prompt_template'

# Chat and capture response
claude-project chat send <uuid> "question" --json | jq -r '.response'
```

In JSON mode:
- Structured JSON goes to **stdout** (pipeable)
- Rich formatting goes to **stderr** (non-interfering)
- Errors are JSON too: `{"error": "message", "code": 5}`

## Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Success |
| `1` | Other error, or some conversations failed to export |
| `2` | Auth error (not logged in, expired session) |
| `3` | Not found |
| `4` | Rate limited |
| `5` | API error |

## Using with Scripts and Agents

The CLI is designed to be automation-friendly:

```bash
# Check auth before proceeding
claude-project auth status --json 2>/dev/null | jq -e '.status == "authenticated"' || \
    claude-project auth login --cookie "$SESSION_KEY"

# Upload all markdown files in a directory
for f in docs/*.md; do
    claude-project docs add <project-uuid> --file "$f" --json
done

# Non-interactive delete (--confirm required when stdin is not a tty)
claude-project projects delete <uuid> --confirm --json

# Pipe content from another command
pbpaste | claude-project docs add <project-uuid> --name "clipboard.md"
```

## Development

```bash
uv run --extra dev pytest
```

## Requirements

- Python 3.10+
- A [Claude.ai](https://claude.ai) account (Pro or Team plan)
- Google Chrome for `auth login` without `--cookie` (falls back to Playwright's bundled Chromium if Chrome isn't installed)
