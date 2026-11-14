# ttd-bot offline incident — 2026-11-14

Investigation performed on 2026-11-14. All times below are UTC+08:00.

Follow-up investigation: [why ordinary images are downloaded and reproducible cache defects](2026-11-14-image-cache.md), with an isolated executable probe in `probe_image_cache.py`.

## Findings and confidence

The bot process stopped during an image-message burst at approximately 00:20:02–00:20:09. The exact process exit mechanism is **not established**: no exit code, terminating signal, or core dump was available. Image-cache pressure is a supported explanation for the preceding stalls, not a demonstrated explanation for process death.

The prolonged outage has a confirmed operational cause: `/etc/init.d/ttd-bot` launches Python with `start-stop-daemon --background --make-pidfile`. It has no process supervisor or respawn configuration. OpenRC subsequently reported `crashed`; the process remained absent until manually restarted.

## Timeline

- 00:10:00–00:20:02: bot log contains 703 group messages, including 578 image messages. Of the image messages, 554 are from group 832777797. The busiest logged second contains 56 image messages. These are counts of log timestamps, not measurements of original QQ send rate; batching during stalls is possible.
- 00:19:41: final logged group-message events include repeated image filenames from the same group.
- 00:19:42: APScheduler reports a check skipped because its previous invocation is still running.
- 00:20:02: additional scheduler warnings and 45 matcher failures appear. The final exception is a handled image-download `TimeoutError` in `nonebot_plugin_moellmchats`.
- 00:20:02.722: SnowLuma logs two `StreamTransportClosedError: stream client disconnected` action failures.
- 00:20:04.359: SnowLuma reports `read ECONNRESET` for the bot WebSocket.
- 00:20:09.360: SnowLuma reports `connect ECONNREFUSED` on port 8901. Subsequent retries continue to fail.
- 18:11: initial investigation finds OpenRC state `crashed` and no bot listener.
- 18:12:04–18:12:10: `sudo -n rc-service ttd-bot restart` runs migrations and starts Python.
- 18:12:17: both services log successful WebSocket connection; incoming messages resume.

SnowLuma raw Docker JSON timestamps are UTC, while its human-readable log prefix is UTC+08:00. For example, `2026-11-13T16:20:02.722617218Z` corresponds to November 14 at 00:20:02 locally.

## Image-cache pressure

Installed dependency: `nonebot-plugin-moellmchats`, pinned to `476df48` in `pyproject.toml`.

Relevant installed source:

- `.venv/lib/python3.12/site-packages/nonebot_plugin_moellmchats/__init__.py:108`: eligible group messages enter the context matcher; images are cached before context is appended.
- `__init__.py:120`: each cache invocation creates its own aiohttp session with a 60-second total timeout.
- `ImageCache.py:120`: uncached URLs initiate downloads, without a shared concurrency bound in this method.
- `ImageCache.py:123`: image responses are read into memory in full.
- `ImageCache.py:43`: `_save()` synchronously rewrites the full index with indented JSON.
- `ImageCache.py:155`: each completed `cache_images()` invocation saves the full index, including invocations using an existing image record.

At investigation time, `image_cache_index.json` was approximately 21 MB and contained 260 records, 3,638 group entries, and 74,399 source-URL entries. These are post-restart measurements; the exact index size at failure is unavailable. The large source-URL map warrants a separate cleanup investigation.

Historical sysstat data (`/var/log/sa/sa14`) shows the 00:10–00:20 interval had 19.49% average CPU I/O wait, versus 0.71% in the preceding interval. Disk writes rose from 4,166.82 to 21,917.71 blocks/s. At the 00:20 sample, approximately 4.58 GiB of memory remained available and swap was 51.11% used. These host-wide, ten-minute samples support I/O pressure but cannot attribute all writes to the bot or rule out a short resource spike.

## Checks against alternative causes

- Current and rotated kernel logs and `dmesg` contained no OOM-kill or segmentation-fault evidence matching this incident.
- System and authentication logs contained no recorded service stop or sudo kill at the outage time. Same-user signals would not necessarily be logged, so external termination remains possible.
- Local plugin search found no explicit process-exit or process-kill path explaining the event.
- There is no normal Uvicorn shutdown sequence after the last matcher error.
- SnowLuma and PostgreSQL were still running when the incident was examined.

## Isolated timeout probe

A temporary stdin script imported the installed `nonebot.message._run_matcher`, supplied a minimal matcher whose `run()` raises `asyncio.TimeoutError`, then executed a second matcher and asserted that it ran.

Result:

```text
PASS: actual NoneBot matcher dispatcher catches TimeoutError and continues processing
```

This verifies exception containment at the dispatcher boundary. It does not reproduce the historical process death, concurrent image workload, or cache pressure. No production load replay was attempted, and no regression test claiming to reproduce process death was added.

## Recommended next work

1. Add OpenRC supervision with bounded respawn and persistent exit-status/signal logging, then validate it using an isolated service before deploying.
2. Bound image-download concurrency and response sizes, deduplicate downloads already in progress, and avoid rewriting the entire index for every message.
3. Investigate and prune stale source-URL mappings; move cache persistence away from large synchronous JSON rewrites in event handlers.
4. Enable Python fault diagnostics and preserve process-exit evidence so a recurrence can be attributed precisely. Fault diagnostics alone cannot explain SIGKILL.

This investigation changed no application code or service configuration. The only repository addition is this report. The bot remained started with an established SnowLuma connection at the final operational check.
