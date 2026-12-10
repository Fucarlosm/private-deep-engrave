# 更新日志

## v0.1.6

### 安全修复

- **0.x 兼容模式下的跨用户记忆访问**：`legacy_shim.py` 的三个工具
  （`lookup` / `pin` / `forget`）统一通过 `_any_recaller()` 取「首个白名单作用域」，
  且未使用宿主注入的 `chat_stream` 校验调用者。当 `scope.allow_users` 配置多个
  私聊时，任何会话都能读取、修改或删除其他私聊的记忆。

  修复方式：
  - 新增 `_resolve_stream_scope(chat_stream)`，从 0.x `ChatStream` 的
    `platform` / `user_info.user_id` / `group_info` 取得可信身份，命中白名单私聊才放行；
  - 群聊、非白名单、缺字段、`chat_stream` 为 None 一律拒绝并返回明确原因；
  - **彻底移除** `_any_recaller()` 与所有 `next(iter(self._stores.values()))`
    回退逻辑，删除操作只作用于当前会话自己的库；
  - `engrave_forget` 同步增加永久记忆保护，与 1.x 行为一致。

### 验证

- 0.x 隔离用例 18 项全过：身份解析（白名单 A/B、非白名单、群聊、None）、
  查询隔离（A 只见 A、B 只见 B）、pin/forget 隔离（互不影响、拒绝越权）、
  回退逻辑已移除。

## v0.1.5

### 兼容性扩展

- **适配 MaiBot 1.0.0 起的全部版本**：`host_application` 由 `1.4.0~1.4.99` 放宽为
  `1.0.0~1.4.99`。经比对各版本源码，插件用到的两代 Hook 载荷已全部覆盖。
- **双代 Hook 载荷兼容**：MaiBot 1.0–1.1 的 `before_model_request` 传 `messages`
  （`{"role","content"}` 字典），1.2 起改为 `items`（Context Item 快照）。
  插件现在同时接受两者：有 `items` 按快照格式追加，否则退回 `messages` 追加
  system 文本消息，并各自返回对应的 `modified_kwargs` 键。
- **旧 SDK 防御式导入**：`HookHandler` / `HookMode` / `ToolParameterInfo` 改为
  分步探测。SDK 2.5.x（MaiBot 1.0）若缺少这些符号，插件退化为「工具与 WebUI 可用、
  不自动注入记忆」，而不是 import 失败导致整体崩溃。

### 修复

- **同一方法叠加两个 `@API` 装饰器**：`webui_clear_confirmed` 与
  `webui_storage_files` 曾被同时标注在 `api_storage_files` 上，后应用的装饰器
  覆盖前者，导致宿主报 `WebUI 页面 storage 引用了未注册的静态 API` 并使整个插件
  注册失败。现已拆分为各自独立的方法。

### 验证

- 三代宿主路径：items（1.2+）、messages（1.0–1.1）、legacy（0.x），共 17 项断言通过。
- 实测宿主加载：`已加载：作用域 qq:123456789，条目 47，嵌入 就绪，学习LLM 就绪`。

## v0.1.4

### 修复

- **备份失败仍会继续删除数据**：`store.py` 的 `_backup_sync()` 会捕获并忽略所有复制异常，
  `hard_delete()` / `clear_all()` 在它之后无条件删除内存条目并落盘。当备份目录不可写、
  磁盘空间不足或复制中断时，操作仍返回成功，但承诺的备份并不存在，记忆数据将不可恢复。
  现改为：
  - `_backup_sync()` 返回成功与否，新增 `_backup_or_raise()` 在失败时抛出 `BackupError`；
  - 删除与清空在备份失败时**直接中止**，不修改内存、不落盘；
  - 落盘失败时回滚内存状态并抛出 `StoreWriteError`，保证内存与磁盘一致；
  - 四个 WebUI 删除接口把异常如实转换为 `{"ok": false, "error": ...}` 返回。

### 测试

- 新增「备份失败」用例：把 `backup/` 变成普通文件使 `mkdir` 必然失败，
  验证 `hard_delete` / `clear_all` 均抛出 `BackupError`、条目数量不变、上层 API 返回失败。

## v0.1.3

### 修复

- **身份解析调用了未声明的能力**：`engrave_core/identity.py` 使用
  `chat.get_all_streams`，但 manifest 只声明了 `chat.get_private_streams`。
  宿主按声明能力发放权限令牌，未声明的调用会被 `E_CAPABILITY_DENIED` 拒绝，
  异常被吞掉后身份解析永久失败，导致注入与三个工具全部拒绝执行。
  现改用已声明的 `chat.get_private_streams`，该接口本身只返回私聊流，
  在数据源层面即完成会话类型过滤。
- **能力声明收敛**：manifest 由 6 项精简为实际使用的 2 项
  （`chat.get_private_streams`、`config.get`）。原声明中的
  `config.get_all`、`message.get_recent`、`message.build_readable`、
  `maisaka.context.append` 从未被调用，属于多余授权。

### 测试改进

- 新增「按 manifest 授权」的测试替身：未声明能力调用会抛错，
  与宿主 `AuthorizationManager` 行为一致。此前的替身暴露任意方法，
  因而漏检了本问题。

## v0.1.2

### 修复

- **多白名单场景下学习功能完全失效**：`on_load` 在作用域多于一个时会把 `self._store`
  置空，而学习循环把它当作提前返回条件，导致多个私聊的消息累积到阈值后既不调用 LLM
  也不写入任何记忆。现已移除学习循环对单用户 `self._store` 的依赖，改为按每个
  `scope_key` 从 `_stores` / `_writers` 取对应作用域独立学习。
- **WebUI 多作用域适配**：所有管理接口不再依赖单用户 `self._store`，改为
  `_ui_store()` 按作用域选择目标库；状态页额外输出 `scopes` 列表，多库场景下
  管理面板依然可用。

### 说明

- 单作用域行为不变，`self._store` 仍作为唯一库时的快捷方式保留。
- 多作用域下召回与工具调用本就按会话身份精确取库，本次只修正了学习与 UI 两处遗漏。

## v0.1.1

### 安全修复（重要）

- **召回注入强制校验作用域**：不再依据 session_id 前缀猜测，改为回查宿主会话注册表，确认 `platform` / `user_id` / `chat_type`；群聊、非白名单、无法解析的会话一律不注入。
- **工具调用强制校验身份**：`engrave_lookup` / `engrave_pin` / `engrave_forget` 只接受宿主注入的 `stream_id`，并用注册表中的身份判定；模型参数里的 `user_id` 不再被信任。
- **压缩摘要按作用域精确读取**：只读取 `{platform}_private_{user_id}` 目录下的摘要，不再全局取最新文件，避免把其他私聊或群聊的内容当作当前用户的事实来源。

### 新增

- **存储文件页**：列出每个 TOML 分片的条目数与大小，可读取原文、可整片删除（删除前自动备份）。
- **永久记忆页**：集中列出 depth 5 记忆，永久删除必须二次输入条目 ID 确认。
- **统合写入**：每累计 `consolidate_every`（默认 10）批才调用一次 LLM 并落盘，token 消耗与磁盘写入次数同步降至约 1/10。状态页可看到当前累积进度。

### 变更

- `engrave_forget` 不再能删除永久记忆（depth 5），需在 WebUI 的永久记忆页确认删除。
- 新增条目字段 `was_pinned`，用于区分「手动 pin」与「仅为 depth 5」，便于取消 pin 后保留原深度。

---

## v0.1.0

首个公开版本。

### 功能

- **总结式学习**：消费 MaiBot 既有摘要（Maisaka 上下文压缩 / a-memorix 情景段落），用插件独立配置的 LLM 提炼可陈述的事实，不重复生成摘要。
- **五级刻印深度**：记录 → 记住 → 刻印 → 深深刻印 → 不可撤回；3 级起不再衰减并常驻注入。
- **三段召回**：别名精确命中 → 向量语义 → 关键词降级，任一层失败都不会让功能整体失效。
- **质量闸门**：风格内容过滤、无信息量表述过滤、最低置信度、原话可校验、群聊来源丢弃。
- **多配置分片存储**：按类型与年份拆分 TOML，原子写入，journal 崩溃恢复，删除前自动备份。
- **前置合规检查**：检测主程序黑话/表达学习是否仍对本私聊开启，支持 `warn` / `block` 两种模式。
- **WebUI**：总览与体检、记忆清单、召回测试三页面，全部字段中文标签与作用说明。

### 兼容性

- MaiBot 1.4.x 完整支持（Hook 注入 + WebUI）。
- MaiBot 0.10 – 0.12 兼容模式：通过 `_manifest.legacy.json` 与 `register_plugin` 入口加载；因宿主无回复前注入 Hook，退化为可查询的记忆库。
