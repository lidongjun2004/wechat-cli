# wechat-cli

Fast, zero-intrusion, **read-only** CLI for searching, inspecting, and parsing local decrypted WeChat 4.x SQLite databases. Built for both daily human terminal use (checking bills, searching chats, reading Moments) and AI Agent automation via clean `--json` output.

## Key Features

- **Strictly read-only**: Opens SQLite databases via `mode=ro&immutable=1` (falling back to `mode=ro` + `PRAGMA query_only=ON` when an active WAL exists). Never writes to, locks, or modifies WeChat databases.
- **Full WeChat 4.x decoding**: Transparently decompresses WCDB zstd (`WCDB_CT=4`) message BLOBs and expands rich messages (link cards, mini-programs, files with sizes, quote replies, transfers, red packets, locations, merge-forwarded threads, and cached voice-to-text transcripts).
- **Structured WeChat Pay & Biz cards**: Extracts merchants, amounts, currencies, payment methods, directions (expense/income/refund/summary), and totals from `gh_3dfda90e39d6` and service-account `mmreader/template_detail` cards.
- **Moments, Solitaires & Friend Requests**: Reads `SnsTimeLine` (text, external links, POI locations, Finder cards), `SnsMessage_tmp3` interactions (likes/comments), group check-in `Solitaire_*` tables, and `FMessageTable` binary protobuf records.
- **Offline Voice Decoding & Transcription**: Detects and extracts `#!OPUS_RAW_V1`, standard Ogg Opus, and `#!SILK_V3` blobs from `media_*.db`, decodes Opus directly via `libopus` (`ctypes`) to 16 kHz mono WAV, and transcribes offline with local `whisper.cpp` (`whisper-cli`).
- **Local Privacy Boundaries**: Configure `excluded_chats` (completely hidden/blocked) and `todo_only_chats` (annotated with boundary notices) in `~/.config/wechat-cli/config.json` (`0600`).

## Compatibility & License Note

`wechat-cli` is an independent **MIT-licensed** read-only SQLite parser and CLI. It does **not** perform database decryption or memory key extraction; it reads already-decrypted WeChat 4.x SQLite directories produced by external tools.

By default it auto-discovers `~/.local/share/wechat-mcp/decrypted` (standard nested layout: `message/message_*.db`, `message/biz_message_*.db`, `message/media_*.db`, `contact/contact.db`, `session/session.db`, `sns/sns.db`, `solitaire/solitaire.db`, `general/general.db`), or any custom path via `--db-dir`, `WECHAT_CLI_DB_DIR`, or `config.json`.

## Installation

Requires Python 3.10+.

```bash
# Using uv (recommended)
uv tool install git+https://github.com/lidongjun2004/wechat-cli.git

# Or local editable install
git clone https://github.com/lidongjun2004/wechat-cli.git
cd wechat-cli
uv pip install -e ".[dev]"

# Optional: enable SILK v3 voice decoding
uv pip install -e ".[silk]"
```

For offline Opus voice decoding and transcription on macOS:

```bash
brew install opus whisper-cpp
```

Place a `ggml-*.bin` Whisper model in `~/.config/wechat-cli/models/`, `~/.local/share/wechat-cli/models/`, `~/.local/share/wechat-mcp/models/`, or point `WECHAT_CLI_WHISPER_MODEL` to it.

## Privacy Configuration

Initialize a `0600` config file:

```bash
wechat-cli doctor --init-config
```

Edit `~/.config/wechat-cli/config.json`:

```json
{
  "db_dir": "~/.local/share/wechat-mcp/decrypted",
  "excluded_chats": [
    "example_excluded_id"
  ],
  "todo_only_chats": [
    "example_todo_only_id"
  ]
}
```

- `excluded_chats`: Completely filtered out of `chats`, `messages`, `search`, `moments`, `solitaires`, and `voice`. Direct access exits with status code `2`.
- `todo_only_chats`: Included with `"privacy_boundary": "todo_only"` and a clear notice reminding humans and AI Agents to extract action items only.

## Usage

Every subcommand supports `--json`, `--db-dir <path>`, and `--config <path>`.

```bash
# 1. Environment & shard integrity check
wechat-cli doctor
wechat-cli doctor --json

# 2. List recent chats / filter unread groups
wechat-cli chats --limit 20
wechat-cli chats --type group --unread-only --json

# 3. Read messages with rich content expansion
wechat-cli messages "Study Group" --since 7d --limit 50
wechat-cli messages "Alice" --since 2026-12-01 --until 2026-12-26 --json

# 4. Cross-shard search (message_*.db + biz_message_*.db, including zstd rows)
wechat-cli search "invoice" --since 30d
wechat-cli search "slides" --chat "Study Group" --no-biz --json

# 5. Structured WeChat Pay bills & summaries
wechat-cli pay --since 2026-12-01 --until 2026-12-31
wechat-cli pay --merchant "Cafe" --direction expense --json

# 6. Service / official account template cards & articles
wechat-cli biz --since 7d --exclude-pay --json
wechat-cli biz --account "Cloud Billing" --query "到期"

# 7. Moments timeline & likes/comments interactions
wechat-cli moments --limit 15
wechat-cli moments --interactions --unread-only --json

# 8. Group solitaires & friend requests
wechat-cli solitaires --limit 10
wechat-cli friend-requests --direction incoming --json

# 9. Voice list, WAV extraction, and offline whisper.cpp transcription
wechat-cli voice list --limit 10
wechat-cli voice extract 1234567890 -o ./clip.wav
wechat-cli voice transcribe 1234567890 --language zh --json
```

## AI Agent Integration Example

Designed for zero-friction shell pipelines (such as automated morning/noon/evening briefings):

```bash
# Daily unread chats + recent bills + unread Moments interactions
wechat-cli chats --unread-only --json
wechat-cli pay --since yesterday --json
wechat-cli moments --interactions --unread-only --json
```

## Development

```bash
uv run pytest
uv run ruff check src tests
```

## License

[MIT](./LICENSE)
