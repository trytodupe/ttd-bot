# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

ttd-bot is a QQ chatbot built on [NoneBot2](https://v2.nonebot.dev/) with the OneBot V11 adapter. It connects to QQ via SnowLuma running in Docker on the same machine. The upstream repository has become private; use the public fork [JosephTian876/SnowLuma](https://github.com/JosephTian876/SnowLuma) for source and release lookup.

**Stack:** Python 3.12, uv, NoneBot2, PostgreSQL (in Docker), OpenRC

## Build & Run

```sh
# Install deps
uv sync

# Run dev (stop the service first: rc-service ttd-bot stop)
uv run python bot.py

# Run tests
uv run pytest

# Run pre-commit hooks
uv run pre-commit run --all-files
```

## Deployment

Single machine (this one). The bot runs as an **OpenRC service** (`rc-service ttd-bot start|stop|restart|status`). On restart it runs DB migrations (`nb orm upgrade`) automatically.

**Workflow:** make code changes → `rc-service ttd-bot restart`. Downtime is acceptable. Test manually by stopping the service and running `uv run python bot.py`.

**Logs:** application-managed active files in `data/logs/` (`bot.log`, raw `stdout.log` / `stderr.log`), with daily/size rotation. Gzip archives are stored in `/mnt/storage/ttd-bot/logs` and retained indefinitely: no age, size, or startup cleanup. Set `TTD_LOG_ARCHIVE_DIR` in `.env`; without it, archives stay alongside active logs. See `docs/logging.md`. `deploy/openrc/ttd-bot` is the service script source; install it to `/etc/init.d/ttd-bot` when changing service configuration. The pre-migration historical log is archived under `/mnt/storage/ttd-bot/logs/legacy/`.

PostgreSQL runs in Docker (`ttd-bot-postgres-1`), port 5432 exposed. The `.env` uses `@localhost:5432` (not Docker hostname).

SnowLuma is deployed separately in `/home/ttd/deploy/SnowLuma` and managed by `rc-service snowluma start|stop|restart|status`. Its Compose file reads `SNOWLUMA_IMAGE` from that directory's `.env`. As of 2026-11-09, the running image is `snowluma:v1.14.8-event-filter-qq3.2.28-48517-native-v1.11.4`, which includes local patches. When upgrading from the public fork, check those patches and QQ/native compatibility before replacing the image; changing the source reference alone does not upgrade the deployment.

CI is disabled (`.github/workflows/ci.yml.disabled`). Docker files kept as reference.

## Architecture

### Entry point

`bot.py` initializes NoneBot, registers the OneBot V11 adapter, loads plugins from `pyproject.toml` and `src/plugins/`.

### Plugins

- **Built-in plugins** (from `pyproject.toml` `[tool.nonebot.plugins]`): third-party NoneBot plugins from PyPI or git repos, listed under `[project].dependencies`
- **Local plugins** (`src/plugins/`): custom plugins loaded via `plugin_dirs = ["src/plugins"]`
- **Forked plugins**: some deps are pinned to `git+https://github.com/trytodupe/...` — edit those repos in `~/repositories/qqBot/<repo>`, push, update the hash in `pyproject.toml`, run `uv sync`

### ORM

`nonebot-plugin-orm` (SQLAlchemy + `asyncpg`) is the primary ORM. `src/db_tuning.py` ensures custom PostgreSQL B-Tree indexes exist on `nonebot_plugin_chatrecorder_messagerecord_v2` at startup and filters them out of `nonebot-plugin-orm`'s Alembic autogenerate checks. Retired pre-migration data and legacy dumps are archived under `/mnt/storage/ttd-bot/legacy-archive/`.

### Config

`.env` — production (not committed). `.env.example` — template. `clovers.toml` — clovers plugin config.

## Commands & Matchers

The bot is addressed as `ttd`, `Ttd`, or `TTD`. Config: `COMMAND_START=[""]`, `COMMAND_SEP=[" "]`, `NICKNAME=["ttd", ...]`.

**Rule for commands like "ttd abc":** register `on_command("abc", rule=to_me(), ...)`. Do NOT put `ttd` in the command name or aliases. Reference: `citation_counter` uses `CommandGroup("cite", rule=is_type(GroupMessageEvent) & to_me())`.

- Prefer `command_rule = is_type(GroupMessageEvent) & to_me()` for addressed group commands
- `block=False` unless the plugin truly owns the message
- For messages inspecting segment content, don't rely on `get_plaintext()` alone — check `Message` segments directly
- Group LLM/chat triggers that need precision should check for explicit `at` segments, not just `to_me()`

## Git

Part of `trytodupe` GitHub account. Remote: `https://github.com/trytodupe/ttd-bot.git`.
