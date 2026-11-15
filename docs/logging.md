# 日志管理

日志由应用的 `src/logging_config.py` 管理。活动日志写到 `data/logs/`，生产环境的 gzip 归档写到 `/mnt/storage/ttd-bot/logs/`。

| 活动文件 | 内容 | 轮转条件 |
| --- | --- | --- |
| `bot.log` | NoneBot、Loguru 及由框架转发的标准 logging 日志 | 每天首次写入，或达到 100 MiB |
| `stdout.log` | 插件直接写到 stdout 的内容 | 每天首次写入，或达到 10 MiB |
| `stderr.log` | 原始 stderr、未捕获异常、faulthandler 等 | 每天首次写入，或达到 10 MiB |

**归档永久保留，不按时间、容量或数量自动清理；启动时也不会删除归档。** 活动文件轮转后，应用直接向归档目录写入 gzip 临时文件，完成后才发布正式归档并移除本地轮转文件。归档文件名带日期和时间；遇到同名文件时生成新名字，保留已有归档。压缩失败时保留本地源文件。

`bot.log` 使用 NoneBot 的 `LOG_LEVEL`，默认 INFO。直接输出的两条流不进行等级过滤。文本包含完整日期、毫秒、时区、等级和来源；异常保留 traceback，但关闭 Loguru 的局部变量诊断。DEBUG 可能包含完整配置和消息内容，只在需要排障时临时启用。

## 配置

在 `.env` 或服务的环境变量中配置，环境变量优先；修改后重启服务。

```dotenv
LOG_LEVEL=INFO
TTD_LOG_DIR=data/logs
TTD_LOG_ARCHIVE_DIR=/mnt/storage/ttd-bot/logs
TTD_LOG_ROTATION_MB=100
TTD_LOG_CONSOLE=true
```

`TTD_LOG_ARCHIVE_DIR` 必须是运行用户可写的目录。未设置时，归档与活动日志放在同一目录。原来的 `TTD_LOG_RETENTION_DAYS` 和 `TTD_LOG_ARCHIVE_MB` 已移除，不再触发清理。

`TTD_LOG_CONSOLE` 控制 NoneBot/Loguru 的终端输出。开发时默认开启；生产 OpenRC 脚本强制设为 false，避免同一条运行日志再进入 stdout 日志。stdout/stderr 的切分大小固定为表中的数值。

## OpenRC

仓库中的 `deploy/openrc/ttd-bot` 是生产服务脚本副本：

```sh
sudo install -m 755 deploy/openrc/ttd-bot /etc/init.d/ttd-bot
sudo rc-service ttd-bot restart
```

OpenRC 将 stdout 和 stderr 分别通过管道交给 `python -m src.logging_config stdout|stderr`。这两个小进程各自管理一个日志文件，覆盖插件的 `print()`、依赖库输出和原生崩溃信息。正常运行日志由 bot 进程独立写入；每个文件只有一个写入者。

手动运行 `uv run python bot.py` 时，正常日志会同时写到文件和终端；原始 stdout/stderr 直接显示在终端。不要与生产服务同时运行同一实例。

## 查询

```sh
# 实时查看运行日志
 tail -F data/logs/bot.log

# 搜索当前日志（限制输出条数）
rg -n -m 30 -F '关键词' data/logs/bot.log

# 按归档文件名缩小到某一天，再解压搜索
zgrep -n -F '关键词' /mnt/storage/ttd-bot/logs/bot.2026-11-15*.log.gz

# 查看原始崩溃或依赖库输出
 tail -n 100 data/logs/stderr.log
```

迁移前的历史 `data/bot.log` 压缩迁移至 `/mnt/storage/ttd-bot/logs/legacy/bot.log.gz`，同样永久保留。
