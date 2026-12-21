# 把 Human KOS 接进 Open WebUI（零改源码图文指南）

> [!IMPORTANT]
> **兼容性（2026-12-21 复测基线）：Open WebUI `v0.14.3` + Open Terminal `v0.19.4`。** `webui.url` 必须与浏览器地址栏的 origin 完全一致（如都为 `http://localhost:3000`）；否则 0.14.3 的 WS cookie 同源校验会导致 `io server disconnect` 重连风暴、`TypeError: Failed to fetch`、正文消失与机器抖动。Open Terminal 0.19.4 要求 Open WebUI ≥ 0.14.2；升级 OT 后须重启 Open WebUI（或重新保存机器设置）以刷新机器 OpenAPI 缓存。完整矩阵与升级检查见 §11。

> 适用：Open WebUI `v0.14.3`（2026-12-21 复测）；`v0.14.0` ～ `0.14.3` 对本适配器兼容，`v0.13.4` / `v0.13.5` 亦兼容，见 `Maintenance_Backlog.md` §5.2 的复测结论；`kos-engine` 可以在本机跑，也可以在 Docker 里跑。
> 目标：装完之后，你在聊天框里输入 `/attach 某个话题`，就能拿到五个维度的知识锚点；点消息上的按钮，就能看 2D 知识地图。

---

## 0. 先认识四个词

| 词 | 一句话解释 |
| :--- | :--- |
| **kos-engine** | 本项目自带的小服务。它读你的知识库、记住你的映射、画出地图。它和 Open WebUI 是两个独立程序，靠 HTTP 说话。 |
| **MCP** | 一种「让 AI 客户端发现并使用外部工具」的通用插座。Open WebUI 通过它看到 `kos-engine` 提供的 11 个工具。 |
| **Filter（过滤器）** | 一条贴在聊天管道上的小插件。它在消息发给模型**之前**动刀，`/attach` 就是它实现的。 |
| **Valve（阀门）** | 插件面板里的可调参数，比如「kos-engine 的地址是多少」。 |

另外两个词会反复出现：

- **DB II / L1**：只读的知识库（`human_kos_core.sqlite` + 扩展包），程序永远不会写它。
- **DB III**：你自己的映射账本（`personal_bridge.sqlite`），只有它会写。

---

## 1. 准备两样东西

### 1.1 知识库文件

去 [Human KOS Releases](https://github.com/CharlenaK/human-kos/releases/latest) 下载：

1. **必装**：`human_kos_core.sqlite`（约 238 MB，8.4 万个概念）。
2. **选装**：`human_kos_ext/` 目录里的扩展包（`unesco`、`lcsh`、`aat`、`cn_rel` …）。

放成下面这样，程序就会自动认出来（扩展包必须和核心库**在同一个文件夹**，且文件夹名就叫 `human_kos_ext`）：

```text
my-kos-data/
├── human_kos_core.sqlite
└── human_kos_ext/
    ├── unesco.sqlite
    ├── lcsh.sqlite
    └── ...
```

> 只放核心库也能用，只是「按需挂载」那一行会是空的。想用扩展包，就把它们放进去，或者启动时用 `--ext-dir` 指过去。

### 1.2 一个能跑 Python 的环境

只需要装一次 [`uv`](https://docs.astral.sh/uv/)：

- **Windows（PowerShell）**：`irm https://astral.sh/uv/install.ps1 | iex`
- **macOS / Linux**：`curl -LsSf https://astral.sh/uv/install.sh | sh`

然后拿到本项目代码，装依赖：

```bash
git clone https://github.com/CharlenaK/human-kos-example.git
cd human-kos-example/kos_engine
uv sync
```

---

## 2. 启动 kos-engine（一个窗口，先别关）

### 2.1 先想清楚一件事：谁在访问它？

`kos-engine` 会被**两个不同的角色**访问，地址可能不一样：

| 谁 | 用来干什么 | 常见地址 |
| :--- | :--- | :--- |
| **Open WebUI 自己** | 调 `/attach`、调工具、取视口数据 | 同机：`127.0.0.1`；Open WebUI 在 Docker 里：`host.docker.internal` |
| **你的浏览器** | 打开 2D 地图 | 永远是 `127.0.0.1`（地图在你自己电脑的浏览器里跑） |

记住这个区别，后面所有「连不上」的问题几乎都出在这里。

### 2.2 起服务

```bash
cd human_kos_example/kos_engine

# 同机部署（Open WebUI 直接跑在你这台电脑上，不在 Docker 里）
uv run kos-engine --core /path/to/my-kos-data/human_kos_core.sqlite serve --port 8787
```

如果 Open WebUI 跑在 **Docker** 里，用下面这条（多一个 `--host 0.0.0.0`，让容器能连进来）：

```bash
uv run kos-engine --core /path/to/my-kos-data/human_kos_core.sqlite serve --host 0.0.0.0 --port 8787
```

> **同一个实例的两个角色。** 本节启动的 `serve` 和 §3.1 的 `mcp` 共用同一份 L1 绑定；同一台机器只允许一个 `serve` 和一个 `mcp`，且两个角色必须从同一个 checkout 启动（绑定记录位于该 checkout 的 `.kos_local/runtime`）。先启动的角色决定核心库（按 CLI > 环境变量 > `.kos_local/engine_settings.json` > 默认值），后启动的角色会自动加入。后启动的角色若显式传入不同的 `--core`／`--ext-dir` 等，会直接报冲突退出，而不是悄悄打开另一个库。来自另一个 checkout 的角色会被拒绝。要换核心库，先停止两个角色再用新路径启动，或在 `/map` 中重绑（运行中的 MCP 会自动跟随）。

看到 `Uvicorn running on http://...:8787` 就成了。验证：

- 浏览器打开 <http://127.0.0.1:8787/health>，应返回一段 `{"status":"ok", ...}` 的 JSON；
- 浏览器打开 <http://127.0.0.1:8787/map>，应看到 2D 知识地图。

> 地图页 HUD 上的「按需挂载」会列出你 `human_kos_ext/` 里的全部扩展包，点一下即挂载、再点一下卸载。挂载状态由引擎的 `/v1/meta` 决定：HUD 下方的「CC BY-SA」行常驻显示当前已挂载的 ShareAlike 扩展包（每个包一条列表项），卸载后会即时更新为剩余集合或「无」。
>
> 包名一律写成「【中文全称（英文缩写）】」，例如【联合国教科文组织叙词表（UNESCO）】、【概念网行动关系（ConceptNet）】。`aat`／`cn_rel` 这类包 id 只是存储键，界面上不会再出现；鼠标悬停在挂载按钮上仍能看到 id，方便排错。
>
> 挂载会同时改变**检索、溯源、1 跳邻居**与**地图图层**：视口与 Voronoi 分区取「核心库 ＋ 全部已挂载标准扩展包」的并集，因此挂载后地图上会多出该包的节点与包内边（状态栏会追加「含扩展包 N」），扩展包的分区以虚线轮廓叠加、不覆盖核心分区的底色。卸载后图层回到核心库。`cn_rel` 是别名桥接包，只有 `cn_relations`／`cn_alias` 没有 `kos_nodes`，所以它只影响检索、不产生地图点。
>
> 连线的稠密度按「单个节点最多画 32 条」来定：像「联合国教科文组织叙词表」（585 条）、`oac:ROOT`（10,000 条）、`glotto:ROOT`（73 条）这样的词表锚点，连线其实是「这个词属于这个词表」，而这件事分区底色和挂载栏已经说过了，画出来只会糊成一片星芒。超过上限的节点**保留为地图上的点**、只收掉它的连线，状态栏会写「折叠枢纽 N」；点开节点详情仍能看它的邻居。放大到某一支内部时，同一个节点视野里只剩几个邻居，连线会重新出现——收不收是按当前视口算的，不是把这批节点拉黑。

---

## 3. 把 MCP 服务接进 Open WebUI

### 3.1 再开一个窗口，启动 MCP 服务

```bash
cd human_kos_example/kos_engine

# 同机部署
uv run kos-engine mcp --transport streamable-http --port 8788 --api-origin http://127.0.0.1:8787
```

Open WebUI 在 **Docker** 里时，加一个「允许的主机名」（否则 Open WebUI 会被 421 挡住）：

```bash
uv run kos-engine mcp --transport streamable-http --port 8788 ^
  --allow-host host.docker.internal:8788 ^
  --api-origin http://127.0.0.1:8787
```

（上面用 `^` 把一行拆成多行，那是 **cmd** 的写法；用 **PowerShell** 的话换成反引号 `` ` ``，用 **macOS / Linux** 的话换成 `\`。嫌麻烦就整条写在一行里。）

三个参数的含义：

- `--port 8788`：MCP 服务的端口。**不要用 8000**，那是 Open Terminal 的默认端口，会打架。
- `--allow-host host.docker.internal:8788`：告诉服务「来自 Docker 的这个主机名是合法的」。
- `--api-origin http://127.0.0.1:8787`：地图在 iframe 里要取数据时用的地址——这里要填**浏览器**能访问到的地址。

> 这里不传 `--core` 是故意的：未显式指定时，MCP 角色会加入同一工作区已有的 KOS 实例并沿用其核心库。如果你先启动的是 MCP（§2.2 尚未启动），它会用普通优先级确定绑定，随后启动的 `serve` 会自动加入；两边都显式指定了不同路径时会被拒绝。请从同一个 checkout 启动两者，来自另一个 checkout 的 `serve` 或 `mcp` 会被拒绝。不要为了「换个库试试」而再起一个 `serve`——同一实例的两个角色必须指向同一份 `human_kos_core.sqlite`。

### 3.2 在 Open WebUI 里加连接

1. 右上角头像 → **管理员面板** → **设置** → 左侧「工具」分组下的 **扩展功能**；
2. 找到「外部工具服务器」，点 **添加连接**；
3. 按下面填写：

| 字段 | 填什么 |
| :--- | :--- |
| 类型 | 点一下按钮，切到 **MCP 流式 HTTP** |
| 名称 | `Human KOS Engine`（随便起） |
| URL | 同机：`http://127.0.0.1:8788/mcp`；Docker：`http://host.docker.internal:8788/mcp` |
| 认证方式 | **无身份验证** |

4. 点 **验证连接**。看到「连接成功」再点 **保存**。

> 如果验证失败：先看第 8 节排错表。最常见的两个原因是「URL 少了 `/mcp`」和「服务端没加 `--allow-host`」。

### 3.3 建一个「带工具」的模型

连接建好只代表「Open WebUI 认识这个服务了」，模型还不会自动获得这些工具。补一步：

1. 打开 **工作空间 → 模型 → 创建**；
2. 名字填 `KOS (MCP)`（随便起）；**基础模型（来自）** 选你平时用的那个模型；
3. 往下滚动，在 **工具** 里选 `Human KOS Engine`；
4. 点 **保存并创建**。

第 4 步装完聊天插件后，回到这个模型把 **筛选 / 操作** 也选上（见 4.2），三样就齐了。

---

## 4. 装五个插件（Filter + 两个 Action + 两个 Event）

### 4.1 装在哪

Open WebUI 的函数不在「工作空间」里，而在 **管理员面板 → 函数**。

点右上角 **创建** 旁边的下拉箭头 → **从链接导入**，把下面五个文件的原始链接贴进去（也可以直接 **创建** 后把文件内容整段粘进代码框）：

- `adapters/open_webui/functions/kos_auto_attach_action.py`（**主力零气泡自主挂载 Action**）
- `adapters/open_webui/functions/kos_attach_filter.py`（`/attach` 自主挂载、`/attach-manual` 备用、`/attach detach` 撤销挂载、`/attach gc` 与上下文剥离 Filter）
- `adapters/open_webui/functions/kos_explore_action.py`（沿边拓扑探索 Action）
- `adapters/open_webui/functions/kos_chat_delete_sync.py`（删除同步 Event）
- `adapters/open_webui/functions/kos_chat_title_sync.py`（会话标题同步 Event）

保存后，列表里会出现五条：

- `Human KOS Auto-Attach Action`（标签 `ACTION`）
- `Human KOS Five-Facet /attach Filter`（标签 `FILTER`）
- `Human KOS Topological Explore Action`（标签 `ACTION`）
- `Human KOS DB III Chat Delete Sync`（标签 `EVENT`）
- `Human KOS Chat Title Sync`（标签 `EVENT`）

### 4.2 启用，并挂到模型上

1. 每条函数右侧都有一个 **「已启用」** 开关，打开它；
2. 回到 **工作空间 → 模型**，点开第 3.3 步建的 `KOS (MCP)`，往下滚动：
   - **筛选** → 选 `Human KOS Five-Facet /attach Filter`
   - **操作** → 同时选 `Human KOS Auto-Attach Action` 与 `Human KOS Topological Explore Action`
3. 保存。

> 三步缺一不可：开关决定「函数能不能跑」，模型里的「工具 / 筛选 / 操作」决定「哪个模型用它」。
> 这一版 Open WebUI 的函数页没有「全局」开关，挂到模型上是唯一的图形化做法。
>
> **例外（Event 型）**：`Chat Delete Sync` 与 `Chat Title Sync` 是事件函数，由上游事件总线按「所有已启用的 Event 函数」直接分发，**不需要也不应该挂到模型上**；只要开关打开，对所有会话删除与标题更新都生效。

### 4.3 改 Valve（关键一步）

点函数右侧的 **配置项**：

- 每个字段默认只显示一个 **默认** 按钮，点它变成 **自定义**，才会出现输入框；
- 把 **Kos Api Url** 改成 Open WebUI 能访问到的地址：
  - 同机部署：`http://127.0.0.1:8787`
  - Open WebUI 在 Docker 里：`http://host.docker.internal:8787`
- **Public Map Base** 留空即可（同机部署）；Docker 部署时填 `http://127.0.0.1:8787`，这样聊天里出现的地图链接才是你浏览器能点开的。

保存后，有两种挂载方式（均复用 Open WebUI 当前模型，**无需额外 API Key**，且均不污染后续对话上下文）：

1. **推荐：一键零气泡自主挂载（Action）**  
   正常对话后，直接点击助手回复下方的 **Human KOS Auto-Attach Action** 按钮。侧车自动完成「五维混合初筛 + 分类目录骨架 + 树形下钻/子树递归检索」并直接写入 DB III（`binding_source=auto_attach`）；界面只在消息上方显示一行紧凑的折叠状态条（点击可展开完整轨迹）并弹出 Toast，**不产生任何多余气泡，也不进入后续 LLM 上下文**。对同一条消息重复点击该按钮时，新一轮会先覆盖上一轮的状态轨迹（而不是在其后继续追加），因此反复挂载只会留下最近一次的过程（`BUG-17`）。每次 auto-attach 提交还会用本次验证的锚点**替换该会话的全部旧锚点**（包括手工 `/attach confirm` 添加的；后者自身仍是追加语义），不会再累加历史自动批次（`BUG-24`）。
   - **原生彩色标签同步（`sync_owui_tags = True`）**：挂载成功后，Action 与 Filter（自主 `/attach` 与 `/attach confirm`）会自动把五维锚点单向投射为 Open WebUI 原生多对多标签（`域·` 蓝 / `活·` 绿 / `法·` 青 / `物·` 琥珀 / `姿·` 紫，保留你手工打的非 KOS 标签）。此后在 `Ctrl+K` 搜索框输入多组 `tag:` 即可做多维布尔交集检索，在分组 `Chats → Board` 视图也可按 `Tags` 分列重叠查看。如需在侧边栏一眼识别已挂载会话，可将可选 Valve `mark_attached_badge_in_title` 设为 `True`（幂等加前缀 `✦ `）。

2. **命令式自主挂载（Filter）与手工备用**  
   也可以在聊天框输入：

```text
/attach
```

   Filter 会在后台侧车自主检索并直接落库，回复折叠为一行可展开的 `<details>` 摘要；且在后续所有正常对话回合中，`inlet` 会自动把历史 `/attach*` 问答对从模型上下文中剥离。  
   如需手工逐项挑选锚点，输入备用命令：

```text
/attach-manual 知识图谱与认知科学
/attach confirm DOMAIN:oa:T11148 PROCESS:ccs:10010147.10010178.10010187
```

> 无论自主挂载还是手工确认，写入都由适配器注入权威 `(source_client, external_session_id)` 并经 L1 存在性与分面校验，写库只发生一次；所有挂载记录均可随时在 `/map` 工作台审计或撤销。

### 4.3.1 重新生成（Regenerate）、编辑后 Send 与会话挂载

Open WebUI 有两种会触发模型重新生成回复的操作，但消息树形态不同：

- **重新生成**：为同一条 user message 新建 assistant 兄弟消息，旧回复保留、`currentId` 指向新回复、同一 user message 的 `childrenIds` 递增。
- **编辑用户消息后点击 Send**：在同一父节点下新建 **user message**（旧 user message 与后续分支保留），新回复的 assistant 兄弟序号仍是 1；这是与重新生成不同的 user-message 分支，不是覆写旧消息。

会话级状态（DB III 记录、KOS 标签、可选标题徽章）不会因为这两种操作而消失，但 **`StatusHistory` 是消息级字段**，旧消息上的挂载摘要不会自动复制到新消息。Open WebUI 也没有请求级的 edit 标志，适配器只能从宿主消息树判断当前 user message 是否为 user-message sibling。

适配器的处理：

- **普通回复重新生成**：新兄弟消息会显示一条「Human KOS 会话已挂载（…，重新生成继承）」状态；不会重新执行挂载。
- **编辑用户消息后 Send**：Filter 识别出 user-message 分支后，在新回复上显示「Human KOS 会话已挂载（…，编辑后继承）」；不会重新执行挂载。定时器／子代理写入的内部消息会被排除，不会把普通回合误判为编辑分支（`BUG-21`）。
- **`/attach*` 命令回合重新生成**：Filter 会复用该 user message 首次执行时保存的确定性结果（`meta.kos_command_receipt`），不会再次执行 `/attach`、`/attach confirm`、`/attach detach` 或 `/attach gc` 的写操作（`BUG-19`）。
- **编辑 `/attach*` 命令后 Send**：新 user message 没有旧 receipt，命令按编辑后的文本作为新命令执行；只有重新生成同一 user message 才会复用 receipt。
- **在重新生成或编辑后 Send 产生的新回复上点击 Auto-Attach Action**：若会话已有挂载，适配器会先删除旧 DB III 记录、移除 KOS 标签与标题徽章、清除该会话所有消息上的 KOS 状态，然后按当前分支重新挂载一次（`FEAT-23` / `BUG-21`）。DB III 每条会话在 `metadata.regeneration_index` 记录本次挂载对应的 assistant-sibling 序号：1 = 首个回复，2 = 第一个重新生成 sibling，依此类推；在 `metadata.assistant_message_id` 记录产生本次挂载的 assistant 消息 id。Action 通过后者判断旧挂载是否仍在当前分支的祖先链上；旧记录没有该字段时，以当前 user message 是否存在非内部 sibling 补判。没有 sibling 概念的客户端两个字段默认 `null`（不适用）。

> 目前挂载仍属于整条会话，而不是某个 turn／sibling；改为 turn 级挂载是后续讨论中的破坏性变更，尚未实现。

### 4.3.2 标题同步与周期对账（`BUG-23` / `FEAT-27`）

Open WebUI 会话标题是唯一来源，DB III 只保存去掉开头 `✦ ` 徽章后的规范标题。首次挂载时 Action/Filter 会先剥离徽章再写入；之后：

1. **实时同步**：`Human KOS Chat Title Sync`（Event）监听 `chat.updated`。手工重命名、点击重命名右侧的生成按钮等经 Open WebUI 更新路由的改动会立即写回 DB III；处理器重新读取当前标题，不会写入事件里的旧标题。
2. **周期对账**：在工作空间 → 工具创建 `adapters/open_webui/tools/kos_chat_title_sync_tool.py`（启用后显示名 `Human KOS Open WebUI Sync`），记下 Tool id；新建 **自动化任务 → Code 型**，按 `adapters/open_webui/automations/title_sync_rrule.json` 的嵌套模板填写：触发器 RRULE 用 `data.triggers[0].rrule`，Code 用 `data.action.code`，并替换 `<KOS_TITLE_SYNC_TOOL_ID>`（Tool id）与 `<YOUR_MODEL_ID>`（任一可用模型，代码不会调用模型）。模板是 Open WebUI v0.14.0 的 `AutomationForm` 形态（`data.triggers` + `data.action`）；不要添加旧的顶层 `rrule`/`action` 或 `tool_ids`，保存时 Open WebUI 会自动把代码里 `call_tool` 的 Tool 写入服务端拥有的 `data.action.tools`。这段 Code 每 10 分钟依次调用 `sync_chat_titles`（轻量 `(id,title)` 索引 + 分批 `IN` 查询，只回写标题差异）与 `sync_owui_projections`（按 DB III 全量锚点同步 KOS 标签并清理孤儿投影，见 4.3.3）。事件漏收、服务端自动生成标题、第三方工具直接改 ORM／数据库都能在这一轮补齐。
3. **首次挂载与函数改标题**：函数给宿主标题加 `✦ ` 徽章不会改变 DB III 的规范标题；若函数改了非徽章标题，走同一条规范化同步。
4. **历史记录**：DB III schema `1.2.0` 首次启动时自动清理旧的 `✦ ` 前缀；标题变更同时更新 `title_synced_at`，不改变 `updated_at`、正文哈希或锚点。

### 4.3.3 重复 auto-attach 的锚点替换与投影对账（`BUG-24` / `FEAT-28`）

- **替换而非累积**：Action 或 `/attach` 每次自动挂载提交时，引擎以本次验证通过的锚点替换该会话的**全部**旧 DB III 锚点（包括手工 `/attach confirm` 增加的）；只有 `/attach confirm` 本身仍是增量追加。重挂后 DB III 锚点数、Open WebUI 标签数与本次状态条中的锚点数一致，不再叠加历史自动批次。
- **标签投影**：每次挂载完成后，适配器按 DB III 的完整锚点集重投影 `域·/活·/法·/物·/姿·` 原生标签，保留非 KOS 标签。
- **周期投影对账**：每 10 分钟的自动化还会调用 `sync_owui_projections`：对 DB III 中仍存在的会话，按完整 mappings 校正 KOS 标签（缺的补上、多的移除）；对仍带 KOS 标签、但没有 DB III 记录的会话，移除其 KOS 标签，把 KOS StatusHistory 折叠成一条「已撤销该会话的 KOS 挂载」，并去掉 `✦ ` 标题徽章。它不改 DB III 锚点，也不改非 KOS 标签。
- **与 `/attach detach` 的区别**：`/attach detach` 会立即删除 DB III 记录并清理投影；`/map` 的「删除」只删 DB III，不会立即修改 Open WebUI。若误用 `/map` 删除，最迟约 10 分钟由周期对账补清，也可以在该会话输入 `/attach detach` 立即清投影（即使 DB III 已无记录）。

### 4.4 用 Action 按钮看地图

任意一条模型回复的工具栏里，会多出一个 **Human KOS Topological Explore Action** 按钮。点它会：

1. 用这条回复的内容找 3 个种子概念；
2. 沿真实图谱边走 2 跳；
3. 在消息里追加一段「沿边拓扑探索摘要」，并给出地图链接。

> 小提醒：目前这版 Open WebUI 里，追加的内容有时要等你重新打开这条对话才显示；按钮点击后会先出现一行状态「沿边拓扑探索完成：N 节点 / M 条边」，以它为准。

### 4.5 删了会话之后，DB III 怎么办

DB III 是独立账本，删 Open WebUI 里的会话**不会**自动带走已挂好的五维锚点。四个入口用来保持一致：

1. **自动标记（推荐，默认）**：启用 `Chat Delete Sync` 后，删除会话会把它在 DB III 里标记为「源会话已删除」。数据还在，随时可以复核。把它的 `on_chat_deleted` Valve 改成 `purge` 则改为立即删除。

   > 对话本身被删掉时，它的 **KOS 标签与消息轨迹会一起消失**（Open WebUI 在删除前解绑该会话的标签；同名标签若仍被其他会话使用则保留），DB III 里的记录只是被标记、不会被连带删除。
2. **对话内对账**：输入

   ```text
   /attach gc
   ```

   会列出所有待清理会话（标题、锚点数、标记时间），**此时不会删任何东西**。确认后输入：

   ```text
   /attach gc confirm all
   ```

   或逐条：

   ```text
   /attach gc confirm sess_xxxxxxxxxxxxxxxx
   ```

   这条指令由 Filter 直接处理，不经过模型。**整轮的可见结论也只来自插件**：`inlet` 会剥掉当轮的工具，`outlet` 会用插件的输出覆盖模型的话术——实测中模型会拿着「操作之后」的计数宣布「什么都没删」，与插件输出冲突，所以不给它插话的机会。

3. **控制台逐条删（仅删 DB III）**：打开 <http://127.0.0.1:8787/map> → **映射工作台** → **已记录会话**，每条右侧有「删除」。第一次点击只是进入「确认删除」待命态并提示会影响几个锚点，再点一次才真正删除。**它不等同于 `/attach detach`**：只删 DB III，不会立即移除 Open WebUI 的 KOS 标签或 StatusHistory；需要立即清投影用 `/attach detach`，否则由周期对账最迟约 10 分钟补清。
4. **在对话里撤销挂载**：输入

   ```text
   /attach detach
   ```

   会删除该会话的 DB III 记录，并把 Open WebUI 侧的投影一起撤回：移除本会话上的 `域·/活·/法·/物·/姿·` 标签（只解除本会话的关联；同名标签若仍被其他会话使用则保留，不会连累别的会话），把该消息上的 KOS 状态轨迹整段换成一条「已撤销该会话的 KOS 挂载（回收 N 条映射）」，并去掉可选的 `✦ ` 标题徽章。`/attach gc confirm …` 删掉的会话也会做同样的清理。

> 事件是「删除之后」的通知，且 kos-engine 没启动时会被静默丢弃。所以停机期间删掉的会话，先输入 `/attach gc scan` 对账：Filter 直接读本用户的会话列表，与 DB III 里 `source_client=open_webui` 的记录做差集，**只标记、不删除**；标记后再用 `/attach gc` 查看、`/attach gc confirm …` 清理。读不到会话列表时它会明确报错并保持账本不动。

> **临时会话有单独的期限**。Open WebUI 的临时会话（`temporary:`，旧版 `local:`）不会出现在会话列表里，所以对账时按「存活」处理——否则在临时会话里做的每次 `/attach` 都会被误判成源会话已删除。代价是这类记录不会因差集而被判删，因此由 Filter Valve `unlisted_session_ttl_days`（默认 `30` 天）兜底：超过该天数没再 `/attach` 的临时会话，下一次 `/attach gc scan` 会把它**标记**为待清理（同样只标记、不删除），之后照常 `/attach gc` 查看、`/attach gc confirm …` 回收；若它在被标记之后又发生过 `/attach`，下一次 `scan` 会撤回标记（它仍活着），按当时的年龄重新判定。设为 `0` 表示关闭这条检查、临时会话永久保留。该检查只在 `/attach gc scan` 时执行，不跑后台定时任务。

> 设置页的「删除所有对话记录」只会在 `on_chat_deleted_all = purge` 时同步 DB III；默认的 `mark_dangling` 对该事件是空操作，因为事件不带会话 id，无法精确定位。该事件在 Open WebUI 里的名字是 `chat.all_deleted`（`chat.deleted_all` 只是 webhook 用的旧别名，事件函数收不到它）；`kos_chat_delete_sync.py` `0.2.0` 已改为监听前者并兼容旧别名。

> **在 `/map` 控制台删除后的清理**：控制台与 HTTP API 的删除发生在 Open WebUI 之外（拿不到它的登录令牌），所以**只删 DB III，不会在同一秒清理 Open WebUI 投影**。有三条补清路径：① 在该会话输入 `/attach detach`，即使 DB III 已无记录也会只清理投影；② 该会话**下一次普通对话**时 Filter 自愈，或运行 `/attach gc scan`；③ 每 10 分钟的周期自动化调用 `sync_owui_projections`，发现「有 KOS 标签、账本里却没有这条会话」后移除标签、把 KOS 状态轨迹折叠成一条撤销说明，并去掉标题徽章。周期对账只在引擎明确返回「无该会话」且会话列表未饱和时执行，引擎不可达则原样保留，避免误删。

---

## 5. 让模型在对话里直接开地图（MCP App）

选中带工具的模型，然后说一句：

```text
请调用 kos_open_map 打开知识地图
```

首次调用会弹出「允许 / 拒绝」的确认框（Open WebUI 默认每次工具调用都要你点同意），点 **允许** 即可。之后对话里会出现一个内嵌的 2D 地图面板：

- 面板里可以拖拽、缩放、切 LoD、打开节点详情；
- 节点详情底部的「沿边展开 (2-hop)」是个开关：展开后按钮变成「取消展开 (2-hop)」，再点一次就把高亮撤掉；在详情里换一个节点，上一轮展开会自动撤掉，地图上不会叠着好几层高亮。
- 点「在对话中探索」会把选中节点发回对话，开一段新的追问。

面板打开时会先与 Open WebUI 完成一次 MCP Apps 握手（`ui/initialize` → `ui/notifications/initialized`）：宿主收到 `initialized` 才认为这个面板已经起来，所以面板上方不会再出现「App did not initialize」那行字；面板的亮/暗主题也跟随 Open WebUI 当前主题，不需要手动切。

> 如果面板里显示「视口拉取失败」，说明 `--api-origin` 填的地址你的浏览器打不开，或者用了旧版本（旧版本的沙箱策略会拦掉取数请求）。确认 `--api-origin` 是 `http://127.0.0.1:8787`，并更新到最新代码。

---

## 6. 定时简报（可选）

Open WebUI 的 **自动化任务** 支持按 RRULE 周期跑一条提示词。本仓库给了模板 `adapters/open_webui/automations/serendipity_rrule.json`：

1. 打开 **自动化任务** → **创建**；
2. 标题随便起；提示词把模板里的 `prompt` 整段粘进去；
3. 定时选「每周」，或选「自定义」直接填 `FREQ=WEEKLY;BYDAY=MO,TH;BYHOUR=9;BYMINUTE=0`；
4. **模型** 选第 3.3 步里那个挂了工具的模型（例如 `KOS (MCP)`）；
5. 保存。

> `Prompt` 型自动化弹窗里没有「选工具」这一项，工具是跟着模型走的——所以第 3.3 步不能跳。Open WebUI `v0.14.0+` 还新增了 `Code` 型可编程自动化（`data` 形态已重构为 `{triggers, action}`），允许用 Python 先调用已批准工具检查变化，仅在有新信号时再触发模型总结。
>
> 标题与投影的周期对账也用同一个自动化机制，模板是 `adapters/open_webui/automations/title_sync_rrule.json`，动作类型为 `code`：它只调用 `kos_chat_title_sync_tool.py` 的 `sync_chat_titles` 与 `sync_owui_projections`，不产生模型对话、不调用模型。该模板已按 v0.14.0 的 `AutomationForm` 嵌套（`data.triggers` + `data.action`），而不是旧的顶层 `rrule`/`action` 形态。

---

## 7. 四个地址，一次记清

| 场景 | Open WebUI 填的地址 | 浏览器打开的地址 |
| :--- | :--- | :--- |
| 全部在你这台电脑上 | `http://127.0.0.1:8787` | `http://127.0.0.1:8787/map` |
| Open WebUI 在 Docker 里 | `http://host.docker.internal:8787` | `http://127.0.0.1:8787/map` |
| MCP 服务（同机） | `http://127.0.0.1:8788/mcp` | — |
| MCP 服务（Docker） | `http://host.docker.internal:8788/mcp` | — |

一句话：**Open WebUI 用「容器能看见的名字」，浏览器用 `127.0.0.1`。**

---

## 8. 排错表

| 你看到的 | 多半是因为 | 怎么办 |
| :--- | :--- | :--- |
| 验证连接失败，日志里是 `421 Misdirected Request` | MCP 服务不认 `host.docker.internal` 这个主机名 | 启动时加 `--allow-host host.docker.internal:8788` |
| `/map`「已记录会话」的标题没有随 Open WebUI 重命名更新 | `Chat Title Sync` Event 未启用／事件漏收，或该路径不发 `chat.updated`（服务端自动标题、第三方直接改 ORM／数据库） | 启用 Event；在工作空间手动运行 `Human KOS Open WebUI Sync` Tool 的 `sync_chat_titles`，或检查定时自动化与 `kos_api_url` |
| 在 `/map` 删了记录，但 Open WebUI 上的 KOS 标签和 StatusHistory 还在 | `/map` 删除只删 DB III，不等同于 `/attach detach`；当前会话下一次对话或周期对账还没跑到 | 立即清理用 `/attach detach`（即使 DB III 已无记录）；或等待 ≤10 分钟的周期投影对账，确认自动化 `Human KOS Open WebUI Sync` 启用且 Tool 的 `sync_owui_projections` 可调用 |
| DB III 的锚点数多于 Open WebUI 的标签数 | `BUG-24`：旧版本重复 auto-attach 会累积批次，或只投影了最近一批 | 已修复：新 auto-attach 提交替换会话全部旧锚点，标签按全量映射投影；若仍有旧批次，重新跑一次 auto-attach 会按本次结果替换全部旧锚点 |
| 启动时报「已有 kos-engine serve 进程在运行」（或 `mcp`） | 同一台机器已有一个同角色进程；同一实例只允许一个 `serve` 和一个 `mcp` | 先停止现有的 `serve`／`mcp` 再启动；不要用不同 `--host`／`--port` 强行再起一个实例 |
| 启动时报「当前实例已绑定 core_path=…，本命令显式指定了…」 | 后启动的角色显式传了与当前实例不同的 `--core`／`--ext-dir` | 改用与现有实例相同的参数；或先停止两个角色，再用新路径启动 |
| 启动 MCP 时报 `[Errno 10048] ... 8000` | 8000 被 Open Terminal 占了 | 加 `--port 8788` |
| 聊天里报 `All connection attempts failed` | Open WebUI 连不到 `kos_api_url` | Docker 部署把 Valve 改成 `http://host.docker.internal:8787`；同机部署确认 8787 在跑 |
| 输入 `/attach` 没反应 | 函数没启用，或模型里没挂「筛选」 | 见 4.2 |
| 地图面板空白、提示「视口拉取失败」 | `--api-origin` 不是浏览器能访问的地址 | 改成 `http://127.0.0.1:8787` |
| 地图 HUD 里「按需挂载」是空的 | 没放扩展包，或没放在核心库同级的 `human_kos_ext/` | 见 1.1 |
| 模型说「没有找到这个工具」 | 模型没挂工具服务器 | 见 3.3 |
| 面板上方出现「App did not initialize」 | 单文件产物里还没有 MCP Apps 握手（旧 bundle） | 用最新代码重新 `pnpm run build`，再重启 `kos-engine serve` 并刷新页面 |
| 点探索按钮后只看到一行状态、没看到卡片 | 这版 Open WebUI 的已知表现 | 重新打开这条对话即可看到完整卡片 |
| 控制台点「删除」没反应 | 第一次点击只进入「确认删除」待命态 | 再点一次同一按钮 |
| 删除或 `/attach gc` 报 404 / 405 | kos-engine 还是旧进程，没有新路由 | 用最新代码重启 `kos-engine serve` |
| 删了会话，DB III 里还在 | Event 函数未启用，或当时 kos-engine 没在跑 | 启用 `Chat Delete Sync`；历史记录用 `/attach gc` 补 |
| `/attach gc` 里出现很久以前临时会话的记录 | 临时会话不会进会话列表，超过 `unlisted_session_ttl_days`（默认 30 天）由 TTL 兜底标记 | 这不是误报；数据仍在，只有 `/attach gc confirm …` 才会删除。不需要这条检查就把 Valve 设为 `0` |
| 「分组」页的分组方式设为「标签」并切到「对话」后，刚挂载或撤销的 KOS 标签没有即时出现在标签分组里 | Open WebUI 的分组页只在 `chat:list` 时重新拉取分组标签，不处理标签同步发出的 `chat:tags`；`chat:tags` 只刷新当前会话与全局标签 | 标签本身已经写入，挂载没有失败。缓解：刷新页面，或切到其他分组再回来；也可在分组内对任一对话增删一次标签并保存，触发标签重拉。下一次 `chat:list`（如对话完成）或实时连接重连后也会自愈 |

---

## 9. 安全与边界（三句话）

1. **L1 只读**：`kos-engine` 用只读方式打开核心库与扩展包，不会、也不能修改它们。
2. **DB III 独立**：你的会话映射写在 `.kos_local/personal_bridge.sqlite`（可用 `--bridge-db` 改路径），不进仓库、不上传。
3. **许可要保留**：`CC BY-SA`（如 `unesco`、`cn_rel`、`dila`）的节点被用在对外产物里时，应保留署名并以相同方式共享；地图 HUD 的「CC BY-SA」行常驻列出当前已挂载的这些扩展包。

---

## 10. Open WebUI 升级与回滚注意（数据库迁移）

Open WebUI 跨版本升级时会执行 Alembic 数据库迁移，**不能只靠「删容器、换旧镜像、挂原数据卷」直接回滚**：

- **`v0.13.4 → v0.13.5`**：迁移 `5e7a2c9d4b13` 将历史消息迁入 `chat_message` 表并清空 `chat.chat` 中的 `history` JSON。直接换回 `v0.13.4` 镜像会看到空会话。
- **`v0.13.5 → v0.14.0`**：一次执行 9 个迁移（终点 `3b7e1c9a5f20`），其中 `3b7e1c9a5f20_hash_api_keys.py` 对 API Key 做不可逆单向哈希（`downgrade()` 为空操作），`68fed817af47_automation_triggers_and_actions.py` 降级时会删除 `code` 型自动化。
- **`v0.14.0 → v0.14.3`**：又新增 6 个迁移——`7d2f4b9c1e60`（resource_pin）、`99c4f364b9c2`（note_link / note_history）、`a8c3e5f2d917`（nonce）、`b475faffe76a`（archive_users）、`c4a9e2f71b36`（canvas）、`e3b7a1c95d24`（artifact），当前 head 为 `a8c3e5f2d917`。同时浏览器登录改为 HTTP-only cookie 会话（不再把 JWT 写进 `localStorage`；升级后旧标签页需要重新登录）。

因此升级前**必须先备份整个 `open-webui` 数据卷**，需要回退时按以下两条路径之一操作：

1. **路径 A（推荐，适用所有跨版本回滚，包括 `0.14.3 → 0.14.0`、`0.14.0 → 0.13.5` 与 `0.13.5 → 0.13.4`）——还原升级前的数据卷备份**：
   ```bash
   # 1) 升级前先打卷备份（示例命令）
   docker run --rm -v open-webui:/data -v "<backup_dir>:/backup" alpine \
     tar czf /backup/open-webui-data-YYYYMMDD.tar.gz -C /data .

   # 2) 回滚时先停删新容器、清空并还原卷，再用旧镜像启动
   docker stop open-webui && docker rm open-webui
   docker run --rm -v open-webui:/data -v "<backup_dir>:/backup" alpine \
     sh -c "rm -rf /data/* && tar xzf /backup/open-webui-data-YYYYMMDD.tar.gz -C /data"
   docker run -d --name open-webui ... ghcr.io/open-webui/open-webui:<rollback-tag>
   ```
2. **路径 B（仅适用未启用 API Key 且无 `code` 型自动化，且未跨 `0.14.1+` 的迁移重新用过新版数据；需把消息回填到 `chat.chat` 的场景）——显式执行 Alembic 降级后再换旧镜像**：
   ```bash
   # 仍在当前高版本容器内执行（或对 webui.db 副本先行验证）：
   docker exec -w /app/backend/open_webui open-webui \
     alembic -c /app/backend/open_webui/alembic.ini downgrade 9f6c2a8d1b43
   ```
   降级到 `9f6c2a8d1b43` 会把 `chat_message` 中的消息回填到 `chat.chat.history`（`v0.13.4` 可读），但**无法还原已被 `3b7e1c9a5f20` 哈希过的 API Key**，且会移除 `v0.14.0` 的 `code` 型自动化；它也不会自动跨过 `0.14.1`～`0.14.3` 新增的 6 个迁移。若部署依赖 API Key 或 `code` 型自动化，或在 0.14.1+ 之后写过新版数据，请始终使用路径 A。

---

## 11. 兼容性与升级检查（2026-12-21：Open WebUI 0.14.3 / Open Terminal 0.19.4）

### 11.1 版本矩阵

| Open WebUI | Open Terminal | 本适配器 | 判定与说明 |
| :--- | :--- | :--- | :--- |
| `0.14.3` | `0.19.4` | `v0.1.0` 起（含本轮 `0.2.0`） | **兼容**（本次验证基线）：0.14.0→0.14.3 的插件扩展位（`utils/plugin.py`／`utils/actions.py`／`utils/valves.py`／`models/tags.py`／`utils/chat_id.py`）零 diff；`Event`／`Filter`／`Action` 钩子、`generate_chat_completion()`、`messages[]` 回写与 `chat.updated`／`chat.deleted` 语义未变。 |
| `0.14.1`～`0.14.2` | `0.19.4` | 兼容 | `manage_*` 工具自 0.14.1 起支持，Git identity 等完整能力需 0.14.2。 |
| `0.14.0` | `0.19.4` | 适配器可用，但机器接入不兼容 | OWUI 0.14.0 不认识 `manage_browser`／`manage_terminal`／`manage_desktop`；旧 OpenAPI 缓存还会调用已删的 `read_user_terminal` 等名称并得到 Not Found。 |
| `0.14.0`～`0.14.3` | ≤ `0.19.2` | 兼容（旧工具名） | 旧版 OT 返回 8 个旧工具名，不适用于 0.19.4 的本文步骤。 |

本轮「上游已 cover、可删除的自研」= **0 项**：DB III、标签投影、StatusHistory、标题同步、删除对账、`/attach` 与 MCP Apps 地图均未被 0.14.3 新功能替代，全部保留。

插件修复：`kos_chat_delete_sync.py` 原先监听的 `chat.deleted_all` 只在 `LEGACY_EVENT_NAMES` 中，事件分发实际传 `__event_name__ = chat.all_deleted`，因此 `on_chat_deleted_all=purge` 从不生效（0.14.0 起既有缺陷）。`0.2.0` 改为 `chat.all_deleted` 并兼容旧别名，已补契约测试；部署后请把新源码重新粘贴到管理员面板 → 函数。`kos_chat_title_sync.py` `0.2.0` 同时忽略 0.14.3 新增的、`data` 仅含 `folder_id`／`folder_status`／`folder_priority`／`tag` 的无标题 `chat.updated`（不重读标题、不 `title-sync`）。

### 11.2 升级检查清单（0.14.3 / 0.19.4）

1. **版本门槛（P0）**：`GET /api/version` → `0.14.3`；OT 容器内 `pip show open-terminal` → `0.19.4`。OWUI ≥ 0.14.2；OWUI 0.14.0 不得配 OT 0.19.4。
2. **刷新机器 OpenAPI 缓存（P0）**：升级 OT 后**重启 Open WebUI**（或机器 → 保存设置）。确认 `GET http://<host>:8000/openapi.json` 的 operationId 为 17 个，含且仅含 `manage_terminal`／`manage_browser`／`manage_desktop`，不再有 `read_user_terminal`／`send_user_terminal_input` 等旧名；`GET /api/config` 的 `features.search_sort` 为 `true`。重启后的 OWUI 日志应出现 `Initialized 1 terminal server(s)`。
3. **`open_webui_access`（P0）**：0.14.2 起默认 `false`（缺少该键同样是 `false`）：`/tunnel` 不建立、`owui` CLI 与 Content Extraction 不可用。本部署**保留关闭（最小权限）**并在机器设置里显式写入 `open_webui_access=false`；若需要上述能力，到「机器 → 设置」打开后重启/重连。
4. **终端工具语义（P1）**：OT 0.19.3 起 `user_shell_tools: auto`／`always` 只匹配已删除的旧名，**不再限制** `manage_terminal`；`manage_terminal` 在普通聊天的工具面可用。需要约束就到模型预设的 `toolIds`／机器访问授权里管理；自动化／内部消息由上游自动排除。旧值 `auto` 保留并标注为失效。
5. **超时对齐（P1）**：OT `run_command` 默认等 300 s，OWUI `AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER` 缺省回落 `AIOHTTP_CLIENT_TIMEOUT=300`，同值会彼此撞线。在 OT 用户配置 `/home/user/.config/open-terminal/config.toml` 写入 `execute_timeout = 240`（等价 env `OPEN_TERMINAL_EXECUTE_TIMEOUT=240`）并重启；或把 OWUI `AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER` 提到 >300（如 420）。修改后用 ≥ 290 s 的命令确认先收到 `status: "running"` 而不是 HTTP 超时。
6. **浏览器依赖（P1）**：0.19.3 删除 Browser Proxy；Browser tab 需 Chrome/Chromium。`features.browser=true` 且容器内 `/usr/bin/chromium` 存在。
7. **旧客户端调用（P1）**：本仓无 `read_user_terminal`／`send_user_terminal_input`／`/api/terminals/user/output|input` 的调用；若有自写脚本，改用 `manage_terminal` 或带 bearer 的 `/api/terminals` 与 WS（`X-Session-Id`）。OWUI 残留的 `filter_user_terminal_tools()` 是无害 dead path。
8. **文档与元数据（P2）**：适配器 README、函数 frontmatter 与本指南的适用版本位均为 `v0.14.3`（`v0.14.0+` 的引入说明保留）。
9. **功能验收（建议）**：`/api/config` 的 terminal／browser／desktop／git／events／search_sort 为 true；`/map` 的 MCP Apps 握手、`/attach`／`/attach gc scan`／`/attach detach`、Action 按钮、`Ctrl+K tag:` 与 10 分钟 Code 自动化在 0.14.3 上正常；`chat.all_deleted` 的 `purge` 路径有契约测试。

### 11.3 0.14.3 的认证变化：`webui.url` 必须与浏览器 origin 一致

`0.14.3` 的 WebSocket 握手用 cookie 认证时会调用 `utils/sessions.py::socket_token()` → `same_origin()`；无 `Sec-Fetch-Site` 头的 WS 请求只把 Origin 与 **`webui.url`** 比对。若 `webui.url` 是 `http://<lan-ip>:3000` 而浏览器打开 `http://localhost:3000`，socket 会被服务端立即断开，前端在 `io server disconnect` 分支又立刻 `_socket.connect()`（绕过 socket.io 1–5 s 退避），约每秒 17 次 connect + 每次 connect 重拉整套数据 → 约 10 秒耗尽 Chrome 资源 → 全部 fetch 抛 `TypeError: Failed to fetch`：

- 症状：会话正文十几秒后消失、`Layout changes not saved. TypeError: Failed to fetch`、机器在「General」与「不可用的机器」间抖动、输入框「此机器已离线或未与您共享」；点别的会话或 F5 后重复。
- 修复：把 `webui.url` 改成**你实际访问的 origin**（本机为 `http://localhost:3000`），`docker restart open-webui`；一个实例的 WS cookie 同源校验只认这一个 origin。
- 不要通过 `localStorage.token` 取 JWT：0.14.3 是 HTTP-only cookie 会话；脚本／验收改用 API key 或重新登录。
- 这是 0.14.3 的认证取舍（0.14.0 没有 `utils/sessions.py`）；上游尚未修，本文先以配置规避。

### 11.4 升级回滚差异

0.14.1～0.14.3 新增 6 个迁移，当前 head `a8c3e5f2d917`；旧的 `alembic downgrade 9f6c2a8d1b43` 只到 v0.13.4 且不能跨过这些迁移。**跨 0.14.1+ 的回滚一律走 §10 的路径 A：还原升级前的整个 `open-webui` 数据卷备份**；cookie 会话升级后也需重新登录。
