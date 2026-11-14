# Image-cache fix and deployment — 2026-11-14

Deployed plugin: `nonebot-plugin-moellmchats@1069f2ac42c3e08c36e642a942031a23c3c84985`.

Plugin changes are committed and pushed in `/home/ttd/repositories/qqBot/nonebot-plugin-moellmchats`:

- `d0e8bc0`: bounded background downloads, SQLite persistence, reference-safe expiry and caller integration.
- `1069f2a`: preserve MIME-derived file extensions for image-edit uploads.

The bot's `pyproject.toml` and `uv.lock` pin the deployed commit. `ttd-bot.openrc` is installed as `/etc/init.d/ttd-bot`.

## Resulting behavior

Ordinary group-message collection enqueues prefetch and immediately records text and image references. It does not wait for image downloads or cache persistence. Explicit image requests use the same downloader and take priority over queued background jobs.

Downloads use one shared session, four workers, one active job per owning group, a 64-job capacity and an eight-reference per-group background quota. Repeated requests for the same URL share work; repeated sender metadata is replaced rather than accumulated. Queue admission and the failure retry map are bounded. Responses are streamed with a 10 MiB limit and 15-second timeout. Failed URLs have a 30-second retry delay.

Files are deduplicated by content hash after download. SQLite stores URL aliases and independent group/user references with foreign-key cascades. Expiry removes references before collecting unreferenced files. Metadata is capped at 4096 URL mappings and 4096 references, and image files have a 256 MiB total budget. SQLite and filesystem operations execute outside the event loop. Background cleanup runs every minute.

Current, quoted and recent images, plus fetched avatars, all use this module. Unavailable images retain a placeholder in the model's text input; partial failure preserves image order. An optional `image_cache_prefetch=false` setting disables ordinary background downloads while retaining explicit image requests. Missing configuration keys use the documented defaults.

Background retention is best effort under overload. Some earlier images can be unavailable after a flood or eviction, while text handling continues.

## Legacy cache backup

With the bot stopped, the old JSON index and image directory were moved into:

`data/backups/2026-11-14-image-cache/`

The directory also contains the previous installed OpenRC script. The legacy cache was not imported. The new cache is in:

`data/nonebot_plugin_moellmchats/image_cache_v2/`

The old context is rebuilt from new traffic. The new index initially occupied 36 KiB, compared with the old approximately 21.9 MB JSON file.

## Process supervision

OpenRC now uses `supervise-daemon`, with `respawn_delay=5`, `respawn_max=5` and `respawn_period=60`. Child exit codes and terminating signals go to `/var/log/syslog`; bot output still goes to `data/bot.log`. Python fault diagnostics and unbuffered output are enabled.

Validation used a disposable service with the same respawn settings. Exit code 42 and SIGKILL both produced automatic restarts; syslog recorded `exited with return code 42` and `terminated by signal 9`. The disposable service was stopped and removed afterward. The production bot was not killed to test recovery.

## Validation

- Plugin suite: **100 tests passed** using real SQLite and a local HTTP server for cache tests.
- Cache tests cover stalled-download message collection, concurrent request deduplication, queue saturation, demand priority, streaming size rejection, timeout recovery, retry delay, cross-group expiry, URL-alias expiry, disk-budget eviction, persistence across restart, shutdown, prefetch disabling and event-loop responsiveness during SQLite writer contention.
- Model-input tests cover use of the shared downloader, unavailable images, partial image ordering, recent-image tool lookup and MIME-derived upload filenames.
- Ruff checks passed for the new cache modules/tests, with correctness checks also passing for modified plugin integration files. Diff whitespace checks passed.
- Bot group-superuser-gate tests: **9 passed**.
- Full bot suite: **262 passed, 63 skipped, 1 failed, 22 errors**. The errors concern imports of `counter_game`, while the committed plugin directory is `_counter_game`; the failure is help-registry coverage of `_counter_game`. These are outside this change and were left untouched.
- Final deployment reconnect: **2026-11-14 19:15:49 UTC+08:00**.
- The live process was running under `supervise-daemon` with an established SnowLuma WebSocket. Eight incoming images had been stored at the final database check, and `PRAGMA foreign_key_check` returned no errors.

The historical process exit at 00:20 remains unattributed because no exit status or signal was captured at that time. This deployment fixes the reproduced cache defects and adds evidence collection for future exits.

## Rollback

Stop the currently supervised service first. Restore the former plugin pin (`476df48`) and resolve/sync dependencies. Restore the previous installed service script from the backup directory. Move the archived `image_cache_index.json` and `image_cache/` back into the plugin's data directory, ensuring existing destinations are not overwritten. Start the service and verify the SnowLuma connection. Keep `image_cache_v2/` available for investigation; the former plugin does not use it.

The older `probe_image_cache.py` in this directory documents the pre-fix `476df48` behavior. Its interface is intentionally incompatible with the replacement module; use the plugin's `tests/test_image_cache.py` for current regression checks.
