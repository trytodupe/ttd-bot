# 群图片为什么会被下载：2026-11-14 深入调查

调查对象是当前部署的 `nonebot-plugin-moellmchats@476df48`。核对了安装目录和源码仓库：`__init__.py`、`ImageCache.py`、`utils.py`、`moe_llm.py`、`group_access.py` 内容完全一致。

本文调查的是确定可复现的图片下载和缓存缺陷；它们不能替代对历史进程退出信号的取证。

## 为什么普通群图片也会下载

这来自 2026-04-24 引入的 `92d4035 feat(chat): cache recent images and forward long replies`，不是这次 osu 插件工作才引入的行为。

功能目的是支持后续对话引用群里已经发过的图片，例如“刚才那张图是什么”“参考上面的图改一下”。因此插件在普通消息阶段就保存图片，而不是等用户请求识图时再下载。

实际流程：

1. `__init__.py:108` 注册 `message_matcher`，条件是群消息且通过 `group_has_superuser`，优先级为 1。
2. 当前配置 `group_gate_mode=required`，使用本项目的 `src/plugins/group_superuser_gate/__init__.py`。它检查群成员中是否有配置的超级用户，不要求发送者本人是超级用户，也不要求消息 @ 机器人。
3. `utils.py:7` 的 `format_message` 将普通图片消息转换成 `[图片]` 文本占位符及 `source_url`。它也会提取引用消息中的图片。
4. `__init__.py:129` 的 `context_dict_func` 对这些图片调用 `cache_message_images`。此处没有聊天触发判断、模型视觉能力判断、下载开关或速率限制。
5. `cache_message_images` 为每次调用创建 aiohttp session，设置 60 秒总超时；`ImageCache.cache_images` 下载图片并保存索引。
6. 下载结束后，才把消息追加进群聊上下文。当前上下文最多保留 30 条。

`block=False` 的含义是允许事件继续传播，并不代表处理器在后台执行。已核对安装的 NoneBot `message.py:569` 之后的优先级循环：一个优先级的 task group 结束后才进入下一个优先级。因此这条消息的优先级 1 图片下载可以延迟后续优先级 99 的聊天处理；不同消息的下载可以同时积压，而同步 JSON 保存会占用共享事件循环。

## 下载到本地与发给模型是两个阶段

普通图片消息进入上述上下文处理器时，不会因此自动调用 LLM。

- 普通上下文提示词由 `prompt_templates.py` 序列化发送者与文字，不会自动上传上下文中全部图片。
- 真正触发聊天后，当前图片可以由 `moe_llm.py:1527` 的 `_prepare_images` 读取并编码上传；本地文件不存在时，它会回退到 URL 再次下载。
- 用户提及“刚才/最近/上面”等图片时，`_prefetch_recent_images_if_needed` 会预取本群最近缓存图片；模型也可以调用 `fetch_recent_images` 工具。
- 视觉能力判断出现在模型输入构建阶段，没有限制前面的普通消息缓存下载。

所以“没有 @ 机器人却发生图片下载”符合当前代码，但这是一个成本过高的预先缓存策略。

## 已复现的缺陷

复现脚本：`docs/investigations/probe_image_cache.py`。使用实际安装的图片缓存模块、实际格式化函数和提取的实际上下文处理函数；仅替换 HTTP、配置读取及数据目录。上下文处理器测试直接调用函数，未运行群门禁或完整事件分发，门禁及优先级行为另由源码核实。

| 场景 | 实际结果 |
| --- | --- |
| 普通纯图片，无 @ | 触发 HTTP 下载，随后追加上下文 |
| 同 URL 连续处理 2 次 | 下载 1 次，整个索引保存 2 次 |
| 40 个 URL 返回相同图片字节 | 下载 40 次，最终 1 条图片记录、40 条 URL 映射 |
| 删除这条图片记录 | 只删除最后保存的 1 条 URL 映射，留下 39 条失效映射 |
| 20 个相同 URL 并发到达 | 触发 20 次同时下载，保存整个索引 20 次 |
| 命中过期图片 | 先收进返回结果，再在清理阶段删除文件，返回一条文件已不存在的记录 |
| 同图被两个群引用，一个群触发过期清理 | 全局图片记录及文件被删除，另一个群仍留下悬空引用 |

关键机制：

- 下载前只按完整 `source_url` 查重；内容 SHA-256 在下载完成后才计算，因此不能避免不同 URL 对应同图时的网络开销。
- 没有保存“正在下载”的请求，同 URL 并发时都会看到未命中。
- 没有共享下载并发上限；响应使用 `response.read()` 全量读取，没有在这里实施大小上限。
- `_save()` 在事件循环中同步执行，命中缓存也会调用。
- 同图不同 URL 会不断向 `source_urls` 添加别名，但 `records[hash]` 只保留最后一个 `source_url`；`_delete_record()` 只知道删除这个最后的 URL，无法删除其余别名。
- 群和用户列表共享全局图片记录，删除没有引用计数或全局引用检查。
- 过期清理只在访问相关群/用户时发生，没有全局定时清扫。默认 20 条记录、3600 秒过期不等于全局索引有大小上限。

对历史突发流量，只能确认消息日志出现大量同文件名图片；日志截断了下载 URL，不能据此断言当时每条消息的完整 URL 都不同。上表的 URL 变化与并发重复下载是隔离复现出的代码缺陷。

## 生产索引与临时副本测量

读取了实际生产索引的快照，没有修改它。生产运行期间数量会略有变化。

最后一轮测量：

- 索引序列化大小：21,888,467 字节。
- 74,375 条 URL 映射中，72,075 条指向不存在的图片记录，约占 96.9%。
- 三次将原快照同步保存到临时目录：82.0、178.9、146.0 毫秒。
- 仅在临时副本中移除失效 URL 和失效群列表项后：849,436 字节。
- 三次保存该临时副本：10.0、3.4、3.5 毫秒。

这不是对历史磁盘写入量的精确测量，也不是生产清理结果。它证明大量无效引用放大了每条消息的固定保存成本。缓存命中仍全量保存，使同图刷屏也能持续产生这个成本。

## 与掉线的关系及修复方向

已确认历史图片突发、缓存缺陷、系统 I/O 等待增大及任务积压。尚未找到 00:20 左右进程退出的退出码、信号或 core，因此不能宣称这些缺陷已经证明进程死亡的直接机制。

建议修复顺序：

1. 清理失效索引并修复 URL 别名、跨群引用和过期清理的一致性；清理不能替代代码修复。
2. 合并正在进行的同图下载，限制全局并发、响应大小和排队长度；图片失败不应丢掉正常文字上下文。
3. 把索引持久化移出逐消息同步全量写入路径，改为合并写入或结构化存储。
4. 为普通群图片记忆增加明确开关/策略，例如只对真正需要的图片下载，其余保留短期引用；需要保留“刚才的图”能力时用有界后台队列预取。
5. 补充进程监督、自动重启和退出信息记录，缩短故障时间并保留下次根因证据。

本轮仅增加调查文档和隔离复现脚本，没有修改应用代码、生产缓存、依赖版本或服务配置。

## 复现命令及结果

```sh
.venv/bin/python docs/investigations/probe_image_cache.py
```

```text
REPRODUCED: ordinary image-only message, no @, triggers HTTP download and context append
REPRODUCED: same URL twice => 1 download, 2 full index saves (cache hit still writes)
REPRODUCED: identical image bytes at 40 URLs => 40 downloads, 1 file record, 40 URL aliases
REPRODUCED: deleting that record leaves 39 dangling URL aliases
REPRODUCED: 20 concurrent identical URLs => 20 simultaneous downloads, 20 full index saves
REPRODUCED: expired URL cache hit returns a record whose file is deleted during trimming
REPRODUCED: trimming one group deletes a shared image record and leaves another group dangling
MEASURED: current index 21888467 bytes; synchronous save ms: [82.0, 178.9, 146.0]
MEASURED: 72075/74375 URL aliases are dangling
MEASURED: temporary pruned copy 849436 bytes; synchronous save ms: [10.0, 3.4, 3.5]
All probes completed; production cache and configuration were read only.
```
