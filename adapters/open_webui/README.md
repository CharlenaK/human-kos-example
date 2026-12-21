# Open WebUI `v0.14.3` 零 Fork 薄接入套件

本目录提供面向 **Open WebUI `v0.14.3`** 的零源码修改（Zero-Fork）参考接入层，严格遵循 Phase 2 锁定结论（DEC-28 / G-05a=C / G-05b=1）：

- **0 行 Open WebUI 源码修改**：全部 L2 Adapter Contract、L3 DB III（`personal_bridge.sqlite`）与 2D WebGL 知识世界地图均由独立进程 `kos-engine` 托管；不修改也不重分发 Open WebUI 本体，不触发其 50 用户品牌限制条款。
- **旁路原生知识库、直连 L1**：不将 84,552 个 KOS 节点导入 Open WebUI 的 Chroma/向量库，避免存储翻倍与图谱边结构丢失。

## 兼容性（0.14.3 / 0.19.4 复测，2026-12-21）

| 组合 | 判定 | 说明 |
| :--- | :---: | :--- |
| Open WebUI `0.14.3` + Open Terminal `0.19.4` | 兼容 | 本次验证基线。 |
| Open WebUI `0.14.0`～`0.14.2` + Open Terminal `0.19.4` | 不兼容（OT 侧） | OT `0.19.3` 删除了旧的 Browser/Terminal/Desktop 工具，改用 `manage_browser` / `manage_terminal` / `manage_desktop`；OWUI 需 ≥ `0.14.1`，Git identity 等完整能力需 ≥ `0.14.2`。升级 OT 后还必须重启 OWUI 或重新保存机器设置，刷新机器 OpenAPI 缓存。 |
| 本适配器（Filter / Action / Event）vs OWUI `0.14.0`～`0.14.3` | 兼容 | 插件扩展位无签名级破坏；即使用旧 OWUI，插件本体也可用。`chat.all_deleted` 事件名修复见 `kos_chat_delete_sync.py` `0.2.0`。 |

部署注意（完整版本矩阵见 [`docs/OPEN_WEBUI_GUIDE.md`](../../docs/OPEN_WEBUI_GUIDE.md) §11）：

- **`webui.url` 必须与浏览器实际 origin 完全一致**（例如都用 `http://localhost:3000`）。OWUI `0.14.3` 的 WebSocket cookie 同源校验只比对 `webui.url`；不一致会触发 `io server disconnect` → 立即重连风暴 → `TypeError: Failed to fetch`、正文消失与机器抖动。
- OWUI `0.14.2+` 起机器的 `open_webui_access` 默认关闭（不建 `/tunnel`，`owui` CLI 与 Content Extraction 不可用）；需要时到「机器 → 设置」打开。
- OT `0.19.3+` 的 `manage_terminal` 不受 `user_shell_tools` 约束；旧的 `read_user_terminal` / `send_user_terminal_input` 与 `/api/terminals/user/{output,input}` 已删除，请改用 `manage_terminal` / `/api/terminals`。
- 超时对齐：OT `run_command` 与 OWUI tool-server HTTP 的默认等待均为 300 s；设 `OPEN_TERMINAL_EXECUTE_TIMEOUT=240`（或把 `AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER` 提到 >300）避免同一时刻互相取消。
- Browser tab 需要 Chrome/Chromium（OT `0.19.3` 已删除 Browser Proxy）；`features.browser=true` 且容器内 `/usr/bin/chromium` 已确认。

## 套件内容

| 文件 | 角色 | 对接 Open WebUI `v0.14.3` 原生扩展位 |
| :--- | :--- | :--- |
| [`functions/kos_auto_attach_action.py`](<functions/kos_auto_attach_action.py>) | **主力零气泡入口**：一键侧车自主五维检索（混合检索 + 层级树下钻）并直接挂载 DB III，以紧凑 `StatusHistory` 状态条呈现，不污染上下文 | 管理员面板 → 函数（Action 按钮） |
| [`functions/kos_attach_filter.py`](<functions/kos_attach_filter.py>) | `/attach` 自主挂载（B1 折叠气泡 + 后续回合自动剥离历史）、`/attach-manual` + `/attach confirm` 手工备用、`/attach detach` 撤销挂载并清理投影、`/attach gc` 待清理对账 | 管理员面板 → 函数（Filter：`inlet`/`outlet` + `Valves`） |
| [`functions/kos_explore_action.py`](<functions/kos_explore_action.py>) | 一键沿边 2-hop 拓扑探索与 2D 地图跳转 | 管理员面板 → 函数（Action 按钮） |
| [`functions/kos_chat_delete_sync.py`](<functions/kos_chat_delete_sync.py>) | 订阅 `chat.deleted` / `chat.all_deleted`（并兼容旧别名 `chat.deleted_all`），把客户端删除同步进 DB III | 管理员面板 → 函数（**Event**：粘贴即注册，启用后全局生效，无需挂模型） |
| [`functions/kos_chat_title_sync.py`](<functions/kos_chat_title_sync.py>) | 订阅 `chat.updated`，把重命名／生成标题同步进 DB III（剥离 `✦ ` 徽章） | 管理员面板 → 函数（**Event**：同上，无需挂模型） |
| [`tools/kos_chat_title_sync_tool.py`](<tools/kos_chat_title_sync_tool.py>) | 周期对账用的 Tool：轻量标题索引 + 分批 `IN` 查询；按 DB III 全量锚点同步 KOS 标签，并清理仍带 KOS 标签的无账本会话投影 | 工作空间 → 工具（Tool `Human KOS Open WebUI Sync`），再被定时自动化调用 |
| [`mcp/mcp_server_config.json`](<mcp/mcp_server_config.json>) | MCP Tools + MCP Apps（`ui://kos-engine/map`）字段对照表 | 管理员面板 → 设置 → 扩展功能 → 外部工具服务器 |
| [`automations/serendipity_rrule.json`](<automations/serendipity_rrule.json>) | RRULE 定时受控漫游简报模板 | 自动化任务 |
| [`automations/title_sync_rrule.json`](<automations/title_sync_rrule.json>) | RRULE 定时标题＋投影对账模板（调用上面的 Tool） | 自动化任务（Code 型 `Human KOS Open WebUI Sync`） |

## 接入步骤（完整图文见 [`docs/OPEN_WEBUI_GUIDE.md`](../../docs/OPEN_WEBUI_GUIDE.md)）

1. **起 HTTP 服务**（只读 L1 + 独立 DB III）：

   ```bash
   cd kos_engine
   uv sync
   uv run kos-engine --core <路径>/human_kos_core.sqlite serve --port 8787
   ```

2. **起 MCP 服务**（默认端口 **8788**，不要用 8000——那是 Open Terminal 的默认端口）：

   ```bash
   uv run kos-engine mcp --transport streamable-http --port 8788 --api-origin http://127.0.0.1:8787
   ```

   Open WebUI 跑在 Docker 里时，再加 `--allow-host host.docker.internal:8788`，否则会收到 HTTP 421。

   > `serve` 与 `mcp` 是同一个 KOS 实例的两个角色：先启动的角色确定 L1 绑定，后启动的角色（上面的 `mcp` 命令没有传 `--core`）会自动加入；再启动一个 `serve` 或 `mcp` 会被拒绝。两者必须从同一个 checkout 启动，来自另一个 checkout 的角色会被拒绝。要切换核心库，先停止两个角色再启动，或在 `/map` 中重绑（运行中的 MCP 会自动跟随）。详见 [`kos_engine/README.md`](../../kos_engine/README.md) 的“Single Instance & Shared L1 Binding”。

3. **在 Open WebUI 加连接**：管理员面板 → 设置 → 扩展功能 → 外部工具服务器 → 添加连接 → 类型选 **MCP 流式 HTTP**，认证方式选 **无身份验证**。URL 用 `http://127.0.0.1:8788/mcp`（Docker 部署用 `http://host.docker.internal:8788/mcp`）。

4. **导入五个 Function**：管理员面板 → 函数 → 创建 → 粘贴（或「从链接导入」）五个 `.py` 文件（`kos_auto_attach_action.py`、`kos_attach_filter.py`、`kos_explore_action.py`、`kos_chat_delete_sync.py`、`kos_chat_title_sync.py`），并打开「已启用」。其中 `kos_chat_delete_sync.py` 与 `kos_chat_title_sync.py` 是 **Event** 型：粘贴后自动识别，启用即对所有用户生效，不需要挂到模型上。

   **周期 Open WebUI 对账（可选但推荐）**：在工作空间 → 工具创建 `adapters/open_webui/tools/kos_chat_title_sync_tool.py`（启用后显示名 `Human KOS Open WebUI Sync`），记下它的 Tool id；再按 [`automations/title_sync_rrule.json`](<automations/title_sync_rrule.json>) 创建一个 **Code 型**定时自动化。模板已按 Open WebUI v0.14.3 的 `AutomationForm` 嵌套为 `data.triggers[0].rrule` 与 `data.action.code`：把触发器 RRULE 设为模板的 `data.triggers[0].rrule`，把 Code 设为 `data.action.code`，并替换其中的 `<KOS_TITLE_SYNC_TOOL_ID>`（Tool id）与 `<YOUR_MODEL_ID>`（任一可用模型，代码不会调用模型）。不要填写旧的顶层 `rrule`/`action` 或 `tool_ids`；工具审批由 Open WebUI 保存代码时写入 `data.action.tools`。该 Code 每 10 分钟依次调用 `sync_chat_titles` 与 `sync_owui_projections`：前者按「轻量标题索引 → 分批 `IN` 查询 → 只回写差异」同步标题；后者按 DB III 的全量锚点同步 Open WebUI KOS 标签，并清理仍带 KOS 标签、但 DB III 已无记录的孤儿投影与状态轨迹（立即用 `/attach detach` 也可以）。标题事件漏收、第三方直接改 ORM，或者从 `/map` 删除后遗留投影，都会在下一轮补齐。

5. **把它们挂到模型上**：工作空间 → 模型 → 创建 → 基础模型选你常用的那个，然后在同一个页面里选上 **工具** = `Human KOS Engine`、**筛选** = `/attach Filter`、**操作** = `Auto-Attach Action` + `Topological Explore Action`，保存。之后选这个模型聊天即可。

6. **改 Valve**：点函数右侧 **配置项**（字段要先点「默认」变「自定义」才可编辑），把 `kos_api_url` 改成 Open WebUI 能访问到的地址（Docker 部署用 `http://host.docker.internal:8787`），并把 `public_map_base` 设为 `http://127.0.0.1:8787`（浏览器侧地址）。

> 想在内嵌地图里看到扩展包，记得把 `human_kos_ext/` 放在核心库同级；地图 HUD 的「按需挂载」会自动列出全部扩展包。

## 日常使用示例

- **推荐（零气泡、不污染上下文）**：点击任意模型回复下方的 **Human KOS Auto-Attach Action** 按钮 → 侧车复用 Open WebUI 当前模型与 `kos-engine`（5 维混合初筛 + 分类目录骨架 + 树形下钻/子树递归检索）自主判别并直接挂载 DB III（`binding_source=auto_attach`），仅在消息上方显示紧凑单行 `StatusHistory` 状态条（可点开看检索轨迹）与 Toast 提示，**零新增对话气泡、不进入后续 LLM 上下文**；对同一条消息重复点击时，新一轮会先清掉上一轮的轨迹再写入，不会层层叠加（`BUG-17`）；
- **五维锚点自动投射原生彩色 Tags（`FEAT-20`）**：Action 与 Filter（自主 `/attach` 与 `/attach confirm`）均内置 Valve `sync_owui_tags=True`，挂载成功后自动把五维锚点单向投射为 Open WebUI 原生多对多彩色标签（`域·` 蓝 / `活·` 绿 / `法·` 青 / `物·` 琥珀 / `姿·` 紫），保留你手工打的非 KOS 标签并实时推送 `chat:tags`；支持 `Ctrl+K` 输入多组 `tag:` 做布尔交集检索，或在文件夹 `Board` 视图按 `Tags` 分列重叠展示。另有可选 Valve `mark_attached_badge_in_title=False`，开启后在已挂载会话标题前幂等追加 `✦ `。
- **每次 auto-attach 替换全部旧锚点（`BUG-24`）**：Action 或 `/attach` 每次自动挂载提交时，都用本次验证的 DB III 锚点**替换**该会话此前的全部锚点（含手工 `/attach confirm` 的）；只有 `/attach confirm` 自身仍是增量追加。Open WebUI 标签按 DB III 的完整锚点集投影，因此不会再次出现「账本 16 个、标签 8 个」的累积不一致。
- **命令式自主挂载**：对话内直接输入 `/attach`（或 `/attach 聚焦主题`）→ Filter 在 `inlet` 侧车完成自主检索与挂载，`outlet` 输出紧凑的 B1 折叠块（`<details>`）；后续所有正常对话回合 `inlet` 自动从 `messages[]` 剥离历史 `/attach*` 问答对，保证主会话上下文零污染；
- **手工精细覆写（备用）**：输入 `/attach-manual 知识图谱与认知科学` 查看隔离五维候选，再输入 `/attach confirm DOMAIN:oa:T10001 PROCESS:ccs:10010147` 写入 DB III（`binding_source=user_attach`）；
- 点消息工具栏的 **Human KOS Topological Explore Action** → 沿边 2-hop 展开，并在消息里追加「沿边拓扑探索摘要」；
- 让模型调用 MCP 工具 `kos_open_map` → 在 Open WebUI 并行 Tab / MCP App 沙箱 iframe 中渲染交互式 2D 知识世界地图（面板会先完成 MCP Apps 握手，宿主不再显示「App did not initialize」；点击节点可回调 `openwebui.sendMessage()` 发起新探索）。

> MCP 工具面（13 个只读工具，含新增的 `kos_get_taxonomy_atlas` / `kos_list_children` / `kos_search_subtree`）里**仍不暴露**任意会话写工具 `kos_attach_session`：自主挂载统一经由适配器注入权威 `(source_client, external_session_id)` 并经 L1 校验后写入 DB III，既实现零摩擦自动挂载，又彻底防止 `BUG-09` 的双写问题；所有挂载记录均可在 `/map` 工作台审计与撤销。

## 重新生成（Regenerate）与编辑后 Send 行为

Open WebUI 有两种会让模型重新生成回复的操作，但消息树形态不同：

- **重新生成**：保留同一条 user message，为它追加新的 assistant 兄弟消息（`src/lib/components/chat/Chat.svelte:5918`）。
- **编辑用户消息后点击 Send**：不覆盖旧消息，而是在被编辑消息的同一父节点下创建**新的 user message**，旧 user message 及后续分支保留（`Messages.svelte:364-396`、`UserMessage.svelte:125-131`、`UserMessage.svelte:367-375`）。新回复的 assistant 兄弟序号仍是 1，所以仅看回复序号无法识别这次分支变化。

KOS 的挂载是**会话级**的，因此两种操作都不需要重新挂载；但每条 assistant 消息的 `StatusHistory` 是消息级字段，Open WebUI 不会把旧消息上的状态复制到新消息。

适配器做了以下处理：

1. **继承会话级挂载摘要（`BUG-20` / `BUG-21`）**：重新生成时，Filter `inlet` 发现当前 assistant 是同一 user message 的非首个 sibling（`regeneration_index > 1`）且 DB III 仍有挂载，会追加一条「Human KOS 会话已挂载（…，重新生成继承）」状态。编辑用户消息后 Send 时，Filter 从宿主消息树识别出当前 user message 是同一父节点下的 user-message sibling，追加「（…，编辑后继承）」。两种情况都不会重新执行挂载；DB III 会话记录、KOS 标签和可选标题徽章保持不动。
2. **KOS 命令回合幂等仅适用于重新生成（`BUG-19`）**：普通重新生成复用同一 user message，Filter 会再次看到 `/attach*` 命令，因此适配器在 user message 的 `meta.kos_command_receipt`（以及进程内缓存）中保存首次执行的命令与确定性结果，并在同一 `(chat_id, user_message_id)` 再次进入 `inlet` 时沿用旧结果。编辑后 Send 会创建新的 user message：命令文本被编辑时按新命令执行，这是有意的分支行为，不视为重放。
3. **新分支上点击 Auto-Attach Action 会重置旧挂载（`FEAT-23` / `BUG-21`）**：若会话已有 DB III 记录，且被点击 assistant 的回复序号或所在分支与记录不一致，Action 会先删除旧 DB III 记录（连带回收独占激活）、撤下本会话的 KOS 标签与标题徽章、清除该会话所有消息上的 KOS 状态轨迹，然后按当前分支重新挂载一次。DB III 每条会话在 `metadata.regeneration_index` 记录 1-based assistant-sibling 序号，在 `metadata.assistant_message_id` 记录产生本次挂载的 assistant 消息 id；Action 沿宿主消息树检查该 anchor 是否仍在当前分支的祖先链上，因此编辑用户消息产生的 user-message 分支同样会触发重置。旧记录没有 `assistant_message_id` 时，以「当前 user message 是否有非内部 sibling」作为补判依据。

> 当前仍按「挂在整条会话上」处理：无论在哪个 turn 点击 Action，DB III 记录都归属于该会话。把挂载粒度从会话改为 turn／sibling 的讨论作为破坏性变更登记在维护台账（`FEAT-24`），尚未实现。

## 标题同步与 DB III 的一致性

Open WebUI 的会话标题是唯一来源；DB III 只保存**去掉开头 `✦ ` 徽章后的规范标题**。

- **首次挂载**：Action/Filter 写入 DB III 前先读宿主标题并剥离 `✦ `；之后函数给宿主标题加徽章不会改变 DB III 标题。
- **实时同步**：`kos_chat_title_sync.py`（Event，`0.2.0`）订阅 `chat.updated`，手工重命名、生成标题等经 Open WebUI 更新路由的改动会立即回写 DB III；处理器会重新读取当前标题，不信任事件里的旧值。
- **0.14.3 的非标题 `chat.updated` 降噪**：文件夹状态／优先级与标签改色事件只带 `folder_id` / `folder_status` / `folder_priority` / `tag`，不含标题；`0.2.0` 直接跳过，不重读宿主标题也不发 `title-sync`。
- **周期兜底**：Open WebUI 服务端自动标题生成、第三方函数直接调用 `Chats.update_chat_title_by_id`／直接改库等路径不发 `chat.updated`；`kos_chat_title_sync_tool.py` 通过定时自动化执行两件事：
  - `sync_chat_titles`：按「轻量标题索引 → 分批 `IN` 查询标题 → 只回写差异」对齐 DB III 标题；
  - `sync_owui_projections`：按 DB III 的全量锚点重算 KOS 标签，清理仍带 KOS 标签、但 DB III 已无会话的孤儿标签与状态轨迹，并保留非 KOS 标签。即使事件漏收、第三方直接改库，或从 `/map` 删除记录，下一轮也会对齐。
- **为什么 DB III 只保留规范标题**：`✦ ` 是 Open WebUI 的展示徽章；一旦被后续 upsert 或标题同步读回，就会污染 `/map` 的「已记录会话」。引擎在 upsert 与标题同步入口也会对 `source_client=open_webui` 再做一次防御性剥离。
- **历史数据**：schema 1.2.0 迁移在首次启动时会清理旧的 `✦ ` 前缀标题；之后任何标题改动都会同时更新 `title_synced_at`。标题同步只改 `title` 与 `title_synced_at`，不改变 `updated_at`、正文哈希或锚点。

---

## 删除会话与 DB III 的一致性

删除 Open WebUI 里的会话**不会**自动删除 DB III 中已挂载的五维锚点——DB III 是独立账本，锚点的价值也高于其出处会话。下列入口用来保持两边一致：

1. **自动打标记**：`kos_chat_delete_sync.py` 订阅 `chat.deleted`。默认 Valve `on_chat_deleted = mark_dangling`，只把对应会话标记为「源会话已删除」，不删数据；改为 `purge` 则立即删除对应记录。
2. **对话内对账**：`/attach gc` 列出所有待清理会话（含会话标题、锚点数、标记时间），确认后输入 `/attach gc confirm all` 或 `/attach gc confirm <session_uid> …` 才真正删除。该指令由 Filter 确定性处理，不经过 LLM。若事件没送达（见下方「漏收事件」），先输入 `/attach gc scan`：Filter 直接读 Open WebUI 的会话列表，与 DB III 做差集，**只标记、不删除**，标记后再走 `gc` 清单确认。
3. **控制台逐条删除（仅删 DB III）**：<http://127.0.0.1:8787/map> → 映射工作台 → 已记录会话，每条右侧「删除」按钮；首次点击进入「确认删除」待命态并提示影响面，再次点击才执行。它不会直接清理 Open WebUI 的 KOS 标签与状态；需要立即清投影请用 `/attach detach`，否则由周期对账最迟约 10 分钟补清（见下条）。
4. **撤销挂载并清理投影（`BUG-18`）**：在对话里输入 `/attach detach` → 删除该会话的 DB III 记录，并撤回 Open WebUI 侧的投影：移除本会话上的 `域·/活·/法·/物·/姿·` 标签（**只解除本会话的关联**；同名标签若仍被其他会话使用，标签本身保留），把该消息上的 KOS 状态轨迹整段换成一条「已撤销该会话的 KOS 挂载（回收 N 条映射）」，并去掉可选的 `✦ ` 标题徽章。`/attach gc confirm …` 删除的会话同样会清理投影。
5. **控制台删除后的清理**：`/map` 工作台与 HTTP API 的删除发生在 Open WebUI 之外（拿不到宿主令牌），**只删 DB III，不等同于 `/attach detach`**；投影不会在同一秒消失。可以用三条路径补清：
   - 立即：在该会话里输入 `/attach detach`，即使 DB III 已无记录也会只清理投影；
   - 该会话下一次普通对话时 Filter `inlet` 自愈，或运行 `/attach gc scan`；
   - 最迟约 10 分钟：周期自动化调用 `sync_owui_projections`，发现「有 KOS 标签、DB III 无该会话」后清理。

   自愈只在引擎明确返回「账本中无该会话」时执行，引擎不可达则原样保留。若遇到「`/map` 删除后 Open WebUI 标签/状态还在」，先确认不是把它当成 `/attach detach` 用了，再看周期自动化是否启用。

> 删除 Open WebUI 会话时，该会话的 **KOS 标签与消息轨迹会随对话一起消失**：`delete_chat_by_id*` 在删除前调用 `delete_resource_tags('chat', …)`，只解绑该会话；同名标签若仍被其他会话使用，标签实体保留给那些会话。DB III 里的记录不会随之删除，而是按下条被标记为「源会话已删除」，需要 `/attach gc confirm …` 或控制台确认才真正清理。

### `/attach gc` 为什么是「确定性回合」

`/attach gc` 在 `inlet` 里执行，早于模型。实测（DeepSeek-V4.1-Flash + 真 Docker 版 OWUI 0.13.4；2026-12-07 在 0.13.5、2026-12-09 在 0.14.0 上复测通过）表明：**任何提示词都无法让模型承认一个它没有亲手执行的动作**——它会再读一次 `bridge_stats`，看到的是操作后的数字，于是宣布「计数没变，什么也没删」，与插件的可见输出直接冲突；即使把工具全部剥离，它仍以「我无法核实」为由拒认。

因此这两条路径被拆成确定性链路：

- `inlet` 剥掉本轮的 `tool_ids` / `tools` / `tool_servers`，模型没有可自证的入口；
- 插件输出用 `message` 事件直接写进对话（前缀「Human KOS 插件输出（非模型生成）」）；
- `outlet` 用插件自己的输出重建该回合的 `content` **与** `output`，模型的话术不再进入可见气泡（0.13.x 渲染的是结构化 `output`，只改 `content` 不够）。

### 批量删除（`chat.all_deleted`）的边界

Open WebUI 定义并分发的名字是 `chat.all_deleted`（`chat.deleted_all` 只是 `LEGACY_EVENT_NAMES` 中的旧别名，事件函数收到的 `__event_name__` 不会是它）。`chat.all_deleted` 只带 `subject.id`（用户 id），**没有会话 id**，因此：

- `on_chat_deleted_all = purge`：把该 Client 贡献的全部 DB III 会话当作孤儿，标记后删除（实测可用，含此前遗留的 dangling 记录）；
- `on_chat_deleted_all = mark_dangling`（默认）：**什么都不做**——无法精确定位要标记哪几条，宁可不动账本；
- Valve 是整体覆盖式写入：通过 `POST /api/v1/functions/id/<id>/valves/update` 只发一个键会清掉其余键，必须发送完整的 Valve 字典。

`kos_chat_delete_sync.py` `0.2.0` 同时接受 `chat.all_deleted` 与旧别名 `chat.deleted_all` 作为 `__event_name__`，但生产上 Open WebUI 只发前者。升级插件后请重新粘贴该 Function 的源码并确认 `version: 0.2.0`；否则 `on_chat_deleted_all=purge` 在 0.14.0–0.14.3 上都不会命中。

> 事件是「删除后」通知且失败只写日志，因此 kos-engine 停机期间漏收的事件需要靠 `/attach gc scan` 或 `POST /v1/bridge/sessions/reconcile` 补齐。实测确认：停机期间删掉的会话不会自动变成 `dangling`；`scan` 用当前会话 id 做差集后标记，随后 `/attach gc` 就能列出并清理。`scan` 只标记不删除，且读不到会话列表时（例如宿主内部接口不可用）会明确报错并保持账本不动。

### 临时会话的 TTL（`unlisted_session_ttl_days`）

Open WebUI 的临时会话（v0.13.5+ 的 `temporary:`、旧版的 `local:`；v0.14.0 新增「保存临时会话」后旧 `temporary:` ID 仍保留至 TTL 到期）不会出现在 `Chats.get_chat_list_by_user_id()` 里，因此对账时必须按「存活」处理，否则在临时会话里做的每一次 `/attach` 都会被误判成「源会话已删除」（见 `BUG-10`）。代价是这类记录永远不会被差集判删，所以给了它们一条独立的期限：

- Filter Valve `unlisted_session_ttl_days`（默认 `30`）：超过该天数没有再次 `/attach` 的临时会话，下一次 `/attach gc scan` 会把它**标记**为待清理；
- 标记仍然只标记——随后照常 `/attach gc` 查看、`/attach gc confirm …` 删除；
- 若被标记的临时会话之后又发生过 `/attach`（说明它仍活着），下一次 `scan` 会**撤回标记**；此后按当时的年龄重新判定；
- 设为 `0` 则关闭该检查，临时会话永久保留（差集仍不判删）；
- 触发时机是 `/attach gc scan`（或直接 `POST /v1/bridge/sessions/expire-unlisted`），不跑后台定时任务。
