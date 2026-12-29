> ⚠️ **Archived / 已迁移**：本仓库已合并入统一 Monorepo [**lidongjun2004/ldj-cli**](https://github.com/lidongjun2004/ldj-cli)（子目录 [`wechat-cli/`](https://github.com/lidongjun2004/ldj-cli/tree/main/wechat-cli)），后续维护、Bug 修复与新版本均在 `ldj-cli` 中进行。

# wechat-cli

Fast, zero-intrusion, **read-only** CLI and independent **SQLCipher 4 incremental decryptor** for local WeChat 4.x SQLite databases. Built for both daily human terminal use (checking bills, searching chats, reading Moments/favorites, exporting media) and AI Agent automation via clean `--json` output.

## Key Features

- **Independent MIT incremental sync (`sync` & `keys`)**: Reads existing SQLCipher 4 keys (`keys.json`, `0600`), snapshots encrypted WeChat databases via macOS APFS `clonefile` (zero-copy CoW — never locks or mutates WeChat storage), decrypts only changed DBs / WAL frames atomically into `~/.local/share/wechat-cli/decrypted`, and supports `--sync` on any query command or `--watch` / `launchd` background sync.
- **Strictly read-only query engine**: Opens decrypted SQLite files via `mode=ro&immutable=1` (falling back to `mode=ro` + `PRAGMA query_only=ON`).
- **Fast FTS5 shadow search + multi-word AND**: Queries WeChat's `message_fts.db` shadow tables (`message_fts_v4_*_content`) in parallel with `biz_message_*.db` (including WCDB zstd compressed cards), supporting space-separated multi-keyword AND matching with zero early-stop truncation.
- **Full WeChat 4.x rich message expansion**: Transparently decompresses WCDB zstd (`WCDB_CT=4`) BLOBs and expands link cards, mini-programs, files with sizes, quote replies, transfers, red packets, locations, merge-forwarded threads, group solitaires, share cards, and cached voice transcripts.
- **Zero-manual 3-source personal ledger (`ledger`)**: Merges WeChat Pay vouchers, bank official-account alerts (`biz_message_*.db`), and macOS Messages bank SMS alerts (`~/Library/Messages/chat.db`, supporting Ventura+ `attributedBody` decoding with graceful degradation), performs 3-source deduplication (±180s + exact amount + card), auto-pairs cross-card same-amount self-transfers (±30 min) and credit card repayments as `transfer`, offsets full/partial refunds at category & item level (30-day lookback), tracks per-card balances, and exports JSON/CSV.
- **Structured WeChat Pay & Biz cards**: Extracts merchants, amounts, currencies, payment methods, directions (`expense`/`income`/`refund`/`summary`/`notice`), and totals from `gh_3dfda90e39d6` and service-account `mmreader/template_detail` cards.
- **Daily & AI briefing essentials**:
  - `unread`: Single-command unread chat aggregator with recent expanded messages + privacy notices.
  - `context`: Surrounding messages around any `--server-id`, `--local-id`, or `--timestamp` anchor.
  - `favorites`: Search and filter saved notes, links, files, and locations from `favorite.db`.
  - `media`: Search indexed files/images via `hardlink.db` and decrypt WeChat 4.x V4 `.dat` (`070856320807` AES+XOR) or legacy XOR images.
  - `moments`, `solitaires`, `friend-requests`: Full social & check-in coverage.
- **Offline Voice Decoding & Transcription**: Decodes `#!OPUS_RAW_V1`, standard Ogg Opus (via `ctypes` `libopus`), and `#!SILK_V3` (via `pilk`) to 16 kHz mono WAV, with offline `whisper.cpp` transcription and batched cache lookup.
- **Strict Local Privacy Boundaries**: Configure `excluded_chats` (blocked across every subcommand, exit code `2`) and `todo_only_chats` (annotated with boundary notices) in `~/.config/wechat-cli/config.json` (`0600`).

## Compatibility & License Note

`wechat-cli` is an independent **MIT-licensed** tool. It does **not** perform runtime debugger memory injection; `wechat-cli keys import` imports an existing local `keys.json` (with `0600` permissions), and `wechat-cli sync` performs standard SQLCipher 4 page/WAL decryption using `cryptography`.

## Installation

Requires Python 3.10+.

```bash
# Recommended: install globally with SILK v3 support via uv
uv tool install --with pilk git+https://github.com/lidongjun2004/wechat-cli.git

# Or local editable install
git clone https://github.com/lidongjun2004/wechat-cli.git
cd wechat-cli
uv tool install --editable --with pilk .
```

For offline Opus voice decoding and transcription on macOS:

```bash
brew install opus whisper-cpp
```

Place a `ggml-*.bin` Whisper model in `~/.config/wechat-cli/models/`, `~/.local/share/wechat-cli/models/`, or set `WECHAT_CLI_WHISPER_MODEL`.

## Initial Setup & Incremental Sync

```bash
# 1. Initialize 0600 privacy config
wechat-cli doctor --init-config

# 2. Import and verify your local keys.json (0600)
wechat-cli keys import ~/.config/wechat-mcp/keys.json
wechat-cli keys verify

# 3. Run incremental CoW decrypt sync into ~/.local/share/wechat-cli/decrypted
wechat-cli sync
wechat-cli doctor
```

To keep decrypted databases automatically fresh in the background, run `wechat-cli sync --watch --interval 30` or add a macOS `launchd` user agent (`~/Library/LaunchAgents/com.lidongjun.wechat-cli-sync.plist`) invoking `wechat-cli sync` every 60 seconds. You can also pass `--sync` to any query command (e.g., `wechat-cli --sync unread --json`) to refresh on demand.

## Privacy Configuration

Edit `~/.config/wechat-cli/config.json` (`chmod 600`):

```json
{
  "db_dir": "~/.local/share/wechat-cli/decrypted",
  "excluded_chats": [
    "example_excluded_id"
  ],
  "todo_only_chats": [
    "example_todo_only_id"
  ]
}
```

- `excluded_chats`: Hidden and blocked across `chats`, `unread`, `messages`, `context`, `search`, `biz`, `moments`, `solitaires`, `friend-requests`, `favorites`, `media`, and `voice` (direct access exits with status code `2`).
- `todo_only_chats`: Annotated with `"privacy_boundary": "todo_only"` and a notice instructing humans and AI Agents to extract action items only.

## Usage

Every subcommand supports `--json`, `--sync`, `--db-dir <path>`, and `--config <path>`.

```bash
# Environment, keys & sync
wechat-cli doctor
wechat-cli keys verify
wechat-cli sync --json

# Chats, unread aggregation, messages & anchor context
wechat-cli chats --limit 20
wechat-cli unread --messages-per-chat 5 --json
wechat-cli messages "Study Group" --since 7d --limit 50
wechat-cli context "Study Group" --server-id 1234567890 --before 10 --after 10

# Fast FTS5 + biz multi-word AND search
wechat-cli search "invoice pdf" --since 30d
wechat-cli search "slides" --chat "Study Group" --no-biz --json

# Zero-manual personal ledger (summary, itemized list, CSV, categories & 0600 rules)
wechat-cli ledger summary --since this-month
wechat-cli ledger summary --since 2027-01 --json
wechat-cli ledger list --since 30d --type expense --csv ./expenses.csv
wechat-cli ledger categories
wechat-cli ledger rules init

# WeChat Pay bills & service account cards
wechat-cli pay --since 2026-12-01 --until 2026-12-31
wechat-cli pay --merchant "Cafe" --direction expense --json
wechat-cli biz --since 7d --exclude-pay --json

# Moments, solitaires, friend requests & favorites
wechat-cli moments --limit 15
wechat-cli moments --interactions --unread-only --json
wechat-cli solitaires --limit 10
wechat-cli friend-requests --direction incoming --json
wechat-cli favorites -q "paper" --type link --json

# Indexed files/images & V4 .dat image decryption
wechat-cli media files -q "slides" --ext pdf --json
wechat-cli media images --limit 20
wechat-cli media export 10 -o ./decoded.jpg

# Voice list, WAV extraction (OPUS_RAW_V1 + SILK_V3), and offline whisper.cpp transcription
wechat-cli voice list --limit 10
wechat-cli voice extract 1234567890 -o ./clip.wav
wechat-cli voice transcribe 1234567890 --language zh --json
```

## AI Agent Integration Example (Daily Briefings)

```bash
# Refresh changed WAL frames once, then read structured JSON
wechat-cli sync --json
wechat-cli unread --messages-per-chat 5 --json
wechat-cli ledger summary --since this-month --json
wechat-cli pay --since yesterday --json
wechat-cli biz --since 24h --exclude-pay --json
wechat-cli moments --interactions --unread-only --json
```

## Development

```bash
uv run --extra dev pytest -v
uv run --extra dev ruff check src tests
```

## License

[MIT](./LICENSE)
