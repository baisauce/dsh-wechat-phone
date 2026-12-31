# patches

本目录放的是对第三方插件的小型本地补丁，不随插件上游发布。

## livingmemory-2.18.1-passive-idle.patch

配套 LivingMemory `2.18.1`：让空闲总结也扫描“最后一条是群员发言、机器人还没回复”的群会话，这样开启 `capture_all_group_messages` 后，非 @ 闲聊在群安静 30 分钟后也能自动写入长期记忆 / 更新成员档案。

在 AstrBot 的插件目录下应用（路径按你的 AstrBot 根目录调整）：

```powershell
cd "<AstrBot工作目录>\data\plugins\astrbot_plugin_livingmemory"
git apply "<本仓库>\patches\livingmemory-2.18.1-passive-idle.patch"
# 然后重启 AstrBot 或重载 LivingMemory 插件
```

补丁只修改三个文件：`core/event_handler_modules/idle_summary.py`、`core/event_handler_modules/memory_reflection.py`、`storage/conversation_store.py`。升级 LivingMemory 上游版本后需要重新对照应用。
