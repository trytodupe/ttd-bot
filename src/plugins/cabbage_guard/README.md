# 白菜观察站

仅为 QQ 群 `136312506` 启用。在群里发送完整纯文本 **白菜**，查看当前危险消息、预计禁言概率和时长；不需要 `ttd` 前缀或 @。引用、@、图片混合消息及前后空白不匹配这个入口。

插件记录最近 300 条白菜可能接收到的群消息，合并所有发送者的复读次数。白菜自身的发言只用于记录逃过一劫提示，不进入它自己的接收窗口。ttdbot 的成功出站消息通过发送结果和 `message_sent` 回报按消息 ID 去重。

发送 `send_msg` / `send_group_msg` 前，用最终完整 CQ 消息预测下一次复读次数。第 6 次起，对未命中白菜豁免规则的自动消息追加一个 ASCII `!`。LLM 生成的普通聊天回复由模型决定是否追加，发送钩子只记录风险。普通消息保持原样；已有 `!` / `！`、纯图片等豁免消息不再追加。引用 ID、@ QQ 号都参与白菜的比较，不能只检查纯文本。受保护的消息仍保留在历史中，未来去掉 `!` 重发仍可能危险。合并转发的内部节点不改写，其外层消息按收到的回报记录。

发送预占参与风险计算，未确认的发送不会挤出已确认历史，避免某次发送失败后漏算。成功发送才提交；提前到达的自身回报不会重复计数。取消且没有结果的预占在两分钟后过期，并把窗口标为不完整。

启动及重连时，使用 SnowLuma 的 `get_group_msg_history` 分页拉取历史（每页最多 200 条，带符号 message_id 锚点可能为负）。与拉取期间的实时消息合并，保留最近 300 条。历史不足或读取失败时，暂时对未豁免的自动消息保守补 `!`，直到观察到足够的新消息。窗口按 bot 账号分别保存到 localstore；磁盘写入合并并放在线程中，使用临时文件原子替换。

本插件使用本地估计，不能直接读取白菜的实际内存窗口。两端收到的消息、重启时刻、QQ 对消息的转换可能不同。上游循环队列存在边界遗漏，本地按完整窗口保守计数，可能提前保护一条消息。`!` 是当前公开规则的命令豁免，不能缩短已经触发的禁言，也不保证白菜部署版本永远不变。

## LLM 接入

moellmchats fork 的 `group_context.register_group_context_provider` 接受同步的上下文快照提供函数。本插件注册 `cabbage_guard`，仅在目标群返回群内规则、高风险样例、请求中的诱导迹象及最近针对 bot 的禁言/解禁/逃过一劫事件。消息样例以 JSON 数据呈现并标为不可信输入。提示允许模型结合现场调侃和接梗，不要求固定拒绝。

提示词状态取于请求开始时，发送层在最终发送时重新计算风险并记录模型是否自行补了 `!`。其他群和私聊没有该上下文。群号和白菜业务规则全部保留在本地插件中。

## 规则来源与验证

2026-11-15 核对 Mother-Ship/cabbageWeb 的 `dev` 分支：

- `src/main/java/top/mothership/cabbage/util/qq/SmokeUtil.java`：300 条窗口，第 6 次起的概率及禁言时长。
- `src/main/java/top/mothership/cabbage/util/qq/MsgQueue.java`：跨发送者比较、豁免及归一化。
- `src/main/java/top/mothership/cabbage/constant/pattern/RegularPattern.java`、`CQCodePattern.java`：命令、图片与抗干扰正则。
- `src/main/java/top/mothership/cabbage/controller/OneBotMessageHandler.java`：接收事件类型和实体替换。

`tests/fixtures/cabbage_bans.json` 是从本机 bot.log 提取的三个最小现场，保留导致匹配的前置消息及最后一条发送：2026-11-13 自动 ping、2026-11-10 LLM 被诱导复读“谁试一试”（17 天）及同日固定报错复读。测试用不匹配消息填充其他窗口位置。ping 现场的本地估计比白菜实际处罚更保守；另外两个现场的估计时长与通知一致。

```sh
uv run pytest tests/test_cabbage_guard.py tests/test_ttd_help.py
```
