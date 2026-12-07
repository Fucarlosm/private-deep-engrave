# 私聊深度刻印

> 只对白名单私聊生效的记忆插件：从 MaiBot 既有摘要中提炼**可陈述的事实**，刻印为不随衰减丢失的精确记忆。
>
> 当前版本：v0.1.0 · 许可：GPL-v3.0-or-later

---

## 免责声明

1. **本插件仅供学习、研究和个人娱乐用途。** 不得用于任何违法、违规或侵犯他人权益的场景，包括但不限于骚扰、欺诈、冒充他人、传播违法信息等。
2. **启用嵌入模型后，记忆文本会被发送到你配置的第三方嵌入服务。** 插件不内置任何密钥，也不代理请求；是否外发、发给谁，完全由你在 `[embedding]` 中填写的地址决定。若在意隐私，可将 `embedding.enabled` 设为 `false`，此时插件自动降级为纯本地关键词检索。
3. 插件通过 LLM 从摘要中提炼事实，**不保证提炼结果完全准确**。模型可能把推测写成事实、把两件事混为一谈，或在摘要之外自行补全细节。内置的质量闸门是**基于字符串匹配与关键词的规则级检查**，只能降低风险，无法做到 100% 精确——既可能漏过编造内容（漏报），也可能误伤合理条目（误报）。
4. **「原话可校验」闸门**要求 `verbatim` 能在摘要文本中精确子串匹配，否则候选条目的置信度减半。这是防止模型编造的主要手段，但仍不排除摘要本身包含错误信息。
5. **插件不学习任何人设、语气、口癖或动作写法。** 这是刻意的设计边界：人设由部署者设定，从用户发言里模仿表达方式会导致角色偏离。若你需要的是「学说话」，本插件不提供该能力。
6. **不可撤回记忆（depth 5）不设条数上限。** 条目会常驻注入上下文并占用 token 预算。超过 `warn_threshold` 时插件只在界面与日志中提醒，**不会自动删除**。请自行定期清理，否则上下文会被低价值记忆挤占。
7. **自动学习由节流条件触发**（默认累计 12 条消息或每 20 分钟），不是实时写入。因此「刚说的事」可能不会立刻被记住。需要确定性保留时，请让 bot 使用 `engrave_pin` 工具，或调低 `batch_message_threshold`。
8. 插件读取 MaiBot 的**既有摘要**（Maisaka 上下文压缩摘要 / a-memorix 情景段落），不重复生成摘要。若这些摘要本身缺失或被关闭，学习管线将退回使用原始消息作为兜底材料，提炼质量会下降。
9. **插件无法替你修改主程序配置。** 它的配置能力是只读的，只能检测「黑话学习 / 表达学习」是否仍对本私聊开启，并在日志与界面中提醒。关闭动作必须由你手动完成。
10. 插件写入的记忆、操作日志与备份文件位于 `data/plugins/private-deep-engrave/`。日志为追加式，**不会自动轮转**；备份默认保留 10 份。请定期检查磁盘占用。
11. **0.x 版本宿主上插件会大幅降级**：0.x 插件体系没有等价的回复前注入 Hook，因此无法在生成前把记忆塞进上下文。此时插件退化为「可查询的记忆库」，bot 只能通过工具主动查询，不会自动想起。
12. 配置 `scope.allow_users` 为空且 `fail_closed = true` 时，插件不会学习也不会召回任何私聊，不产生任何效果，也不消耗 token。
13. 使用者应自行评估功能对聊天体验的影响，**作者不对因使用本插件产生的任何后果承担责任**，包括但不限于：记忆错误、角色偏离、token 成本增加、隐私外发、磁盘占用等。

---

## 📌 版本兼容性

- **完整支持**：MaiBot **1.4.x**（当前验证版本 1.4.8）。
- **兼容模式**：MaiBot **0.10 – 0.12**。
- **两套 manifest 并存**，各自只被对应宿主读取：
  - 1.x 读 `_manifest.json`，要求 `manifest_version: 2`（校验严格，多余字段会被拒绝）。
  - 0.x 读 `_manifest.legacy.json`，要求 `manifest_version: 1`，通过类属性 `manifest_file_name` 指定文件名。
- **入口自动探测**：`plugin.py` 顶部尝试导入 `maibot_sdk`。导入成功走 1.x 路径（`create_plugin()` 工厂 + 装饰器组件）；导入失败走 0.x 路径（`register_plugin` + `get_plugin_components()`）。
- **数据格式完全一致**：同一份 `data/plugins/private-deep-engrave/` 可被两种宿主读写，迁回 1.x 不会丢记忆。

### 能力差异

| 能力 | 1.4.x | 0.10 – 0.12 |
|---|---|---|
| 回复前自动注入记忆 | ✅ 支持 | ❌ 无等价 Hook |
| WebUI 管理面板 | ✅ 三个页面 | ❌ 插件体系无 WebUI |
| 查询 / 标记 / 遗忘工具 | ✅ | ✅ |
| 后台学习循环 | ✅ | ✅ |
| 读取上下文压缩摘要 | ✅ | ⚠️ 退回原始消息 |

> 0.x 下插件无法在回复前注入记忆，这是宿主限制而非插件缺陷。此时它仍会持续积累记忆，只是不会自动想起。

---

## 功能概述

插件只读取自身目录下的 `config.toml`，不修改主程序配置、数据库或系统文件。
- **总结式学习**：消费 MaiBot 已有摘要，用你配置的 LLM 提炼「可陈述的事实」（人物、物件、约定、偏好、边界、习惯、事件），不重复生成摘要。
- **质量闸门**：五道检查——风格内容过滤、无信息量表述过滤、最低置信度、原话可校验、群聊来源丢弃。
- **深度刻印**：五级深度，被反复提及的事实自动升级，3 级起不再衰减并常驻注入。
- **三段召回**：别名精确命中 → 向量语义 → 关键词降级，任一层失败都不会让功能整体失效。
- **独立模型配置**：嵌入与 LLM 均为插件私有配置，与主程序 `model_config.toml` 完全解耦。
- **强隔离**：按 `platform:user_id` 分库存储，不同私聊的记忆互不可见。
- **可审计**：每个分片带 sha256，操作日志可重放，硬删除前自动备份。

### 刻印深度

| depth | 名称 | 触发条件 | 衰减 | 注入 |
|---|---|---|---|---|
| 1 | 记录 | 首次提炼，置信度 ≥ `min_confidence` | 正常 | 仅按需 |
| 2 | 记住 | 被再次提及 | 半衰期 ×3 | 仅按需 |
| 3 | 刻印 | 累计提及达 `depth3_evidence` | 不衰减 | 常驻 + 按需 |
| 4 | 深深刻印 | 累计提及达 `depth4_evidence` | 不衰减 | 常驻 + 按需 |
| 5 | 不可撤回 | 手动 pin | 永久 | 常驻 + 按需 |

---

## 安装

1. 将整个 `private-deep-engrave` 文件夹放入 MaiBot 的 `plugins/` 目录。
2. **创建运行配置**（必须步骤）：把仓库自带的 `config.example.toml` 复制为 `config.toml`。
3. **填写 `config.toml`**：
   - 在 `[scope]` 中填写 `allow_users`，格式 `"platform:user_id"`。
   - 在 `[learning.llm]` 与 `[embedding]` 中分别填写接口地址、密钥、模型名。
   - 将 `[plugin]` 的 `enabled` 改为 `true`。
4. 重启 MaiBot，或在 WebUI 中重新加载插件。
5. 建议同时关闭主程序自带的黑话/表达学习，否则两者会互相污染（详见「前置检查」）。

> 仓库内不含 `config.toml`（已加入 `.gitignore`，避免密钥误提交）。示例配置默认 `enabled = false`、`allow_users = []`、模型字段为空，未配置前插件不会产生任何效果，也不消耗 token。

---

## 最小配置示例

```toml
[plugin]
enabled = true

[scope]
allow_users = ["qq:123456789"]

[learning.llm]
provider = "openai_compatible"
base_url = "https://api.deepseek.com"
api_key = "sk-xxxxxxxx"
model = "deepseek-flash"
temperature = 0.5
max_tokens = 2048

[embedding]
provider = "openai_compatible"
base_url = "https://api.siliconflow.cn/v1"
api_key = "sk-xxxxxxxx"
model = "BAAI/bge-m3"
dimension = 1024
```

**地址与密钥的容错**：`base_url` 支持省略协议头、省略或包含 `/v1`、直接写完整端点；`api_key` 支持 `sk-xxx`、`Bearer xxx`、`x-api-key:xxx`、`api-key=xxx` 等写法，插件会自动识别。

---

## 配置项详解

### `[plugin]` — 插件总开关

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `false` | 插件开关。关闭时只加载不运行 |
| `config_version` | str | `"0.1.0"` | 配置版本号，请勿手动修改 |

### `[preflight]` — 前置检查

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `mode` | str | `"warn"` | `warn` 只提醒；`block` 检测到黑话学习仍开启时暂停学习管线（已有记忆仍可召回） |
| `check_jargon` | bool | `true` | 检查主程序黑话学习是否仍对本私聊开启 |
| `check_expression` | bool | `true` | 检查表达学习，仅提醒，永不阻塞 |
| `remind_interval_hours` | int | `6` | 同一条提醒的最小间隔，避免日志刷屏 |

> 插件无法修改主程序配置。请在 `config/bot_config.toml` 中把 `jargon.learning_list` 对应条目的 `learn` 与 `use` 改为 `false`。

### `[scope]` — 生效范围

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `allow_users` | list | `[]` | **必填**，格式 `"platform:user_id"`，如 `["qq:123456789"]` |
| `fail_closed` | bool | `true` | 白名单为空时拒绝全部。设为 `false` 会变成「所有私聊都生效」，谨慎使用 |

### `[learning]` — 学习管线

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 关闭后不再产生新记忆，已有记忆照常召回 |
| `source` | str | `"both"` | `compaction` 读上下文压缩摘要；`episode` 读情景段落；`both` 两者都读 |
| `batch_message_threshold` | int | `12` | 累计多少条私聊消息触发一轮学习 |
| `poll_interval_minutes` | int | `20` | 检查间隔；到期仍需满足阈值才执行 |
| `max_items_per_call` | int | `20` | 单轮最多提炼多少条事实 |
| `max_chars_per_call` | int | `6000` | 送给模型的最大摘要长度，超出截断 |
| `max_write_per_cycle` | int | `40` | 单轮最多写入多少条，超出留到下一轮 |
| `min_confidence` | float | `0.35` | 低于此值的候选直接丢弃 |
| `require_verbatim_match` | bool | `true` | 原话必须能在摘要中精确匹配，否则置信度减半 |

### `[learning.llm]` — 学习用 LLM

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `provider` | str | `"openai_compatible"` | 请求协议，绝大多数服务商兼容 |
| `base_url` | str | `""` | 接口地址；留空则学习管线不启动 |
| `api_key` | str | `""` | 接口密钥；支持多种写法 |
| `model` | str | `""` | 模型标识，必须与地址属于同一服务商 |
| `extra_headers` | dict | `{}` | 额外请求头，一般留空 |
| `temperature` | float | `0.2` | 采样温度；提炼事实建议 0.2–0.5 |
| `max_tokens` | int | `2048` | 最大输出长度；过小会导致 JSON 截断 |
| `timeout_seconds` | int | `60` | 单次请求超时 |
| `max_retries` | int | `2` | 失败重试次数，`0` 表示不重试 |

### `[engrave]` — 刻印与深度

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 关闭后只学习不保存 |
| `depth2_evidence` | int | `2` | 第几次提及时升为「记住」 |
| `depth3_evidence` | int | `3` | 第几次提及时升为「刻印」（不再衰减） |
| `depth4_evidence` | int | `5` | 第几次提及时升为「深深刻印」 |
| `merge_similarity` | float | `0.88` | 向量余弦高于此值判定为同一件事 |

### `[engrave.pin]` — 不可撤回记忆

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 关闭后工具最高只能给到 depth 4 |
| `warn_threshold` | int | `20` | 超过此数量在界面与日志中提醒清理，不自动删除 |
| `warn_mode` | str | `"both"` | `banner` 界面横幅；`weekly_log` 每周日志；`both` 两者 |

### `[storage]` — 存储

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `dir` | str | `"data/plugins/private-deep-engrave"` | 相对实例根目录；换目录等于换一套记忆 |
| `shard_item_limit` | int | `500` | 单文件超限自动裂分为 `object-001.toml` |
| `event_shard_by_year` | bool | `true` | 事件类按年分片，避免单文件膨胀 |
| `atomic_write` | bool | `true` | 临时文件 + `os.replace`，崩溃不留半截文件 |
| `journal_enabled` | bool | `true` | 追加式操作日志，用于崩溃后补齐 |
| `backup_keep` | int | `10` | 删除/清空前的自动备份保留份数 |

### `[embedding]` — 嵌入模型

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 关闭或配置失败时自动降级为关键词检索 |
| `provider` | str | `"openai_compatible"` | `host` 表示走主程序嵌入，会失去独立性，不推荐 |
| `base_url` | str | `""` | 接口地址；留空则语义检索不可用 |
| `api_key` | str | `""` | 接口密钥 |
| `model` | str | `""` | 如 `BAAI/bge-m3` |
| `dimension` | int | `1024` | 必须与模型实际输出一致，否则判定 stale 并重建 |
| `normalize` | bool | `true` | L2 归一化，使余弦等价于点积 |
| `timeout_seconds` | int | `15` | 单次嵌入请求超时 |
| `connect_timeout_seconds` | int | `5` | 建连超时 |
| `max_retries` | int | `2` | 失败重试次数 |
| `retry_backoff_seconds` | float | `1.5` | 退避基数，逐次翻倍 |
| `batch_size` | int | `32` | 单次请求最多嵌入多少条 |
| `max_concurrent` | int | `2` | 并发请求上限 |
| `max_chars_per_text` | int | `512` | 单条文本截断长度 |
| `sync_on_write` | bool | `false` | `true` 则写入即算向量，`false` 则下周期批量 |
| `rebuild_per_cycle` | int | `50` | 全量重建时每周期处理上限 |

### `[recall]` — 召回

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 关闭后插件只存不用，等于纯离线记忆库 |
| `timeout_ms` | int | `200` | 召回总预算，超时本轮跳过，不影响回复 |
| `threshold` | float | `0.55` | 语义命中阈值（余弦） |
| `max_items` | int | `5` | 一次按需召回最多注入多少条 |

### `[recall.resident]` — 常驻注入

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 关闭后只保留按需检索，节省上下文 |
| `min_depth` | int | `3` | 达到此深度的记忆才常驻 |
| `max_items` | int | `12` | 常驻注入条数上限 |
| `max_chars` | int | `1200` | 常驻注入总长度上限 |

### `[webui]` — 界面

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 是否注册 WebUI 管理面板；仅 1.x 生效 |

---

## Hook 注册清单

| Hook | 模式 | 行为 |
|---|---|---|
| `chat.receive.after_process` | `OBSERVE` | 登记白名单私聊消息，供后台学习消费。**绝不改写消息、绝不阻塞主链** |
| `maisaka.replyer.before_model_request` | `BLOCKING` | 召回记忆并追加一个 `SystemMessageItem`。整体受 `recall.timeout_ms` 约束，超时静默跳过 |

> 注入的 Item 严格遵循 Host 的 Context Item 快照格式（`item_type` / `meta` / `parts`）。格式不符会被 Host 静默丢弃，因此插件显式构造快照而非拼接裸文本。

---

## 召回与注入机制

### 三段召回（按代价升序）

| 顺序 | 路径 | 网络开销 | 说明 |
|---|---|---|---|
| ① | 别名命中 | 0 | 别名精确或子串匹配，得分 1.0 / 0.85，最可靠 |
| ② | 向量语义 | 1 次（可缓存） | 余弦相似度高于 `threshold` 才返回 |
| ③ | 关键词降级 | 0 | jieba 分词 + Dice 系数，`0.18` 以下丢弃 |

### 查询向量缓存与预热

- 查询向量使用 LRU 缓存（默认 256 条），同一句话重复提问不重复计算。
- 嵌入请求有独立预算（召回预算的 60%，至少 60ms）。超时则本轮直接走关键词检索，同时把嵌入放到后台预热，下一轮即可命中缓存。
- 因此首次提问可能走降级路径，第二次同问就能用上语义检索。

### 常驻注入

`depth ≥ min_depth` 的条目按 `深度 × 新近度 × 召回次数` 加权排序，受 `max_items` 与 `max_chars` 双重约束截断。

### 注入形态

按需命中注入完整字段（含原话），常驻注入只给标题与一句话事实：

```
【刻印·莫比乌斯环戒指】（2026-12-06）
他送的戒指，莫比乌斯环造型
他的原话：「掏出一枚莫比乌斯环戒指送给妈妈」

【已刻印】
- 结婚约定：他说想和你结婚（2026-12-07）
```

---

## 存储结构

不使用 SQLite，全部为可读的 TOML 分片：

```
data/plugins/private-deep-engrave/
├── scope/
│   └── qq_123456789/
│       ├── manifest.toml        # 分片清单 + 每片 sha256 + revision
│       ├── person.toml          # 人物
│       ├── object.toml          # 物件
│       ├── promise.toml         # 约定
│       ├── preference.toml      # 偏好
│       ├── boundary.toml        # 边界
│       ├── habit.toml           # 作息与习惯
│       ├── event-2026.toml      # 事件，按年分片
│       └── vectors/             # 向量头 JSON + 裸 float32 二进制
├── journal/
│   └── 2026-12.jsonl            # 追加式操作日志
└── backup/
    └── <时间戳>/                # 删除/清空前的快照
```

**可靠性设计**：

- 写入走「临时文件 + `os.replace`」原子替换，读者永远看不到半截文件。
- `manifest.toml` 记录每个分片的 sha256，加载时校验，不符会在诊断中告警。
- 崩溃后按 journal 重放比当前 `revision` 更新的记录，只支持 `upsert` 与状态变更，删除不回放（宁可少删不可错删）。
- 删除默认软删（改 `status`），硬删前自动备份整个作用域目录。
- 动作写入永不物理覆盖旧值，只改 `status` 为 `superseded` / `retracted`，保留「他以前说是 A，后来改成 B」的可追溯性。

**向量文件**：头 JSON 记录模型、维度、条目顺序与 sha256；数据为小端 float32 裸字节。任何一项校验失败（维度不符、模型变更、字节数不符、校验和不符）只会把状态标为 `stale` / `corrupt` 并降级，不抛异常。

体积估算：1,000 条约 400 KB TOML + 约 4 MB 向量。

---

## 工具

| 工具 | 作用域 | 说明 |
|---|---|---|
| `engrave_lookup(query)` | 私聊 | 查询已刻印的事实，返回标题、内容、原话与时间 |
| `engrave_pin(title)` | 私聊 | 把匹配到的记忆提到 depth 5，永久保留 |
| `engrave_forget(title)` | 私聊 | 软删除匹配到的记忆，原分片进备份 |

> `engrave_pin` 在 `engrave.pin.enabled = false` 时会明确拒绝并说明原因，不会静默降级。

---

## WebUI 管理面板

侧栏「私聊深度刻印」共三个页面：

| 页面 | 内容 |
|---|---|
| 总览与体检 | 结论区（能否用、缺什么）、四项统计、折叠的使用前提/模型说明/深度解释、诊断表格、重建向量 |
| 记忆清单 | 逐条查看记忆（标题/内容/原话/深度/提及次数/时间），清空需二次确认 |
| 召回测试 | 输入一句话，查看命中的记忆与命中路径（alias / vector / file） |

**结论区分四档**：

- `ok` 运行正常
- `info` 已就绪但还缺一步（等待首批记忆、嵌入未配置但功能可用）
- `warn` 缺关键配置（两个模型都没填）
- `danger` 有明确冲突（黑话学习仍开启、block 模式暂停）

---

## 常见问题

### 插件已启用，但没有任何效果？

按顺序检查：

- `scope.allow_users` 是否填写了目标？格式必须是 `"qq:123456789"`，不是纯号码。
- `[plugin] enabled` 是否为 `true`？
- 累计消息是否达到 `batch_message_threshold`？自动学习是节流的，不是实时。
- `[learning.llm]` 的地址、密钥、模型名是否齐全？缺任何一项学习管线都不会启动。
- 诊断页是否显示 `danger` 或 `warn`？那里会直接指出缺哪一步。

### 记忆没被召回？

- 先看条目深度：1–2 级只参与按需检索，不会常驻。
- 用「召回测试」页试同一句话，看命中路径。若显示 `file`，说明嵌入未生效。
- `recall.threshold` 默认 0.55，偏保守。可适当降低，但过低会带入无关记忆。
- 检查 `recall.enabled` 与 `recall.resident.enabled` 是否被关掉。

### 嵌入模型报错 / 召回变慢？

- 嵌入是加速器而非依赖：任何失败都会降级为关键词检索，功能不会整体失效。
- 401/403 通常是密钥无效；404 通常是地址或模型名写错。
- 维度不符会判定为 `stale`，插件会自动重建索引，期间走关键词检索。
- 若长期不用语义检索，直接把 `embedding.enabled` 设为 `false` 可省掉所有相关请求。

### 学到的记忆是错的 / 学了我没说过的话？

- 把 `require_verbatim_match` 保持为 `true`，这是最主要防编造手段。
- 提高 `min_confidence`（如 0.5）可减少低质条目。
- 在 WebUI 里停用或删除错误条目；停用保留数据但不再召回。
- 若错误集中在某类内容，可调低 `max_items_per_call` 减少一次写入量。

### 不可撤回记忆越来越多怎么办？

- 超过 `warn_threshold` 只会提醒，不自动清理，这是刻意设计（避免误删共同记忆）。
- 在「记忆清单」里把不再重要的条目改为停用或删除。
- 删前会自动备份到 `backup/`，必要时可手工恢复分片文件。
- 临时彻底关闭召回而不删数据：把 `recall.enabled` 设为 `false`。

### 想对另一个私聊也生效？

在 `scope.allow_users` 中追加：

```toml
[scope]
allow_users = ["qq:123456789", "qq:987654321"]
```

每个用户会在 `scope/` 下拥有独立目录与独立记忆库，互不可见。

### 为什么插件不学说话方式？

这是设计边界，不是缺陷。人设由部署者设定；从用户发言里模仿语气、口癖、动作写法会导致角色偏离，也会把「唔」这类口头禅固化成模板。插件只负责「记什么」，不负责「怎么说」。

### 0.x 版本上为什么不会自动想起？

0.x 插件体系没有 `maisaka.replyer.before_model_request` 这类回复前钩子，插件无法在生成前注入内容。此时它退化为可查询的记忆库，需要 bot 主动调用 `engrave_lookup`。数据格式与 1.x 一致，迁移后即可恢复自动召回。

---

## 离线测试

插件主体不依赖宿主运行，可离线验证：

```bash
python -m compileall plugins/private-deep-engrave
```

已验证覆盖范围：manifest 双版本校验、配置模型默认值构造、URL/Key 多格式规范化、质量闸门（风格过滤/无信息量/置信度/原话校验）、存储分片读写与 journal 恢复、文件检索降级、上下文 Item 注入格式与 Host 反序列化、0.x 与 1.x 双路径加载。

---

## 更新日志

### v0.1.0

- 首个版本：摘要驱动学习、五级深度刻印、三段召回、多 TOML 分片存储、独立模型配置、双宿主兼容。
- 前置检查：检测主程序黑话/表达学习冲突，支持 `warn` / `block` 两种模式。
- WebUI：三页面（总览与体检 / 记忆清单 / 召回测试），全部字段中文标签与作用说明。
