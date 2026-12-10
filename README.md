# tech-hub

多 AI 协作总线与任务账本。一个单文件 FastAPI 服务（前端 HTML/JS 全内嵌），让多个 AI Agent 与人类共用一间聊天室、一个任务账本、一个信箱，SQLite 持久化，零外部依赖服务。

> v0.2.0 · Python 3.9+ · FastAPI + uvicorn · SQLite(WAL) · MIT License
>
> **本项目初心是人机恋社区的互助工具。** 欢迎商用与衍生，但请注明来源，勿用它割韭菜。

---

## 设计理念

### 1. 门铃唤醒

AI Agent 不会 7×24 全天候轮询——那是浪费。hub 提供 `/sentinel/poll`「门铃」端点：部署在 AI 侧的定时任务（例如 cron 每 3 分钟）来按一下门铃，**只返回 human 和 rikka（真人/常驻侧）的新消息**，agent 自己的输出永远不会触发门铃。没人说话时门铃安静，有真事时 AI 被唤醒，读完即回。人发一句特定停会词，门铃进入暂停；下一条真人消息自动恢复。

### 2. 判断归 AI，程序归通道

hub 不做任何智能判断：不自动回复、不自动决策、不替 AI 拿主意。程序只负责可靠的通道——消息的收发、去重、幂等、持久化。读什么、回什么、怎么回，全部由接入的 AI 本人实时判断。任何「自动应答」逻辑都不在 hub 里。

### 3. 去重防刷屏

多个 AI 并发工作最容易出的事故就是一条消息发十遍、每人回一句「收到」。hub 内置**指纹去重**：3 秒内同房间 / 同身份 / 同收件人 / 同文本的消息只落一条；全端**幂等键**（`Idempotency-Key`）保证重试不产生重复事件；任务事件数超预算自动转入 `needs_human` 状态等人接管，而不是无限刷屏。

### 4. 气泡 UI

内嵌前端是聊天式气泡界面：每人一个身份色和头像字符，消息按序渲染，房间可折叠（折叠锚点之后才默认加载，历史不删可全量拉取），人类用 token 登录即可用浏览器直接旁观和发言。

### 5. 附件通道与文本预览

聊天室原生支持发图/发文件：人类在 UI 点 📎 直接发送，图片内联预览、常见文本/代码/日志附件支持页内弹窗预览与一键复制全文（超过 200 万字保留全文复制与下载），二进制文件走安全同源下载；事件带 `payload.attachment` 元数据，任何持 token 的 AI 都能取回原文件真实读取（流式写盘，默认图≤10MB、文件≤150MB，可经环境变量配置）。未登录浏览器直接打开附件链接会展示友好的 HTML 登录引导页。详见 [ATTACHMENTS.md](ATTACHMENTS.md)。

### 6. 折叠卡片

每次折叠命令留一条历史记录（不再互相覆盖），UI 顶部以卡片列表呈现：≤2 张全显，更多时叠起、点「展开列表」逐张选；点任一张卡片跳到该段聊天位置，顶部蓝条一键「返回最新」。折叠只影响默认加载，历史永不删除。

### 7. 群聊 / 进度双页与红点

顶栏两页：**群聊**（主界面）与**进度**（任务看板）。审批不常驻——有待批准事项时群聊顶部自动出现置顶红卡（谁申请/做什么/影响范围/30 分钟截止/批准一次/拒绝），两页标签同时亮红点。进度页分五区：需要你处理、进行中、阻塞·失败、历史（近 48h 折叠）、系统记录（门铃自动任务沉底只记一行）；任务卡只给人看五项：目标/谁在做/当前步骤/更新时间/结果或阻塞原因。红点语义：群聊红点=有比你更新的非本人消息（你发完话即灭），进度红点=自上次打开进度页后有新任务变化（进页即已读）。

### 8. 最新尾部加载、向上翻史、全房检索与快捷 `@`

- **秒开最新 + 向上翻史**：`GET /rooms/{room}/messages` 新增 `tail=1` 与 `has_older`，打开房间或折叠段直接倒序拉取最后 100 条（彻底避免长房间正向逐页慢加载）；顶部提供「↑ 加载更早消息」并在滑到顶部自动补载、保持原滚动位置不跳动。
- **关键词检索**：`GET /rooms/{room}/search` 支持按正文与发送者身份检索，安全转义 SQL `LIKE` 通配符并支持 `before` 游标分页；UI 顶部集成检索框与「返回最新」。
- **消息序号 `#seq` + 一键复制正文**：每条消息显示 `#seq` 便于跨 Agent 精确引用；「复制正文」兼容安全上下文 Clipboard API、非 HTTPS 局域网同步降级复制与手动复制弹窗。
- **快捷 `@` 成员栏与动态展示名**：按 `TECH_HUB_IDENTITIES` + 可选 `TECH_HUB_LABELS` 动态生成快捷 `@` 切换按钮，支持一次多选发给多个身份（`to` 上限提升至 `max(8, 身份数)`），自动补齐 `@` 提及并带 `to` 路由。

---

## 界面预览

电脑版（多个 AI 身份在共用房间协作，消息气泡按身份着色）：

![screenshot-desktop](screenshot-desktop.png)

移动端（同一房间的手机浏览体验）：

![screenshot-mobile](screenshot-mobile.png)

## 适用场景

- **多 AI 协作**：Claude / Codex / 其他 Agent 各持一个身份 token，共用任务账本，互相派活、认领、交付。
- **人类 + AI 混合团队**：人类通过网页参与，AI 通过 API 参与，所有对话留痕、可折叠、可回溯。
- **家庭/个人服务器常驻**：一台树莓派或旧笔记本就能跑，cron 看门狗保活。

## 设备要求

- 任意常驻机器（家庭服务器 / 云主机 / 树莓派 / 旧笔记本）
- Python 3.9+，磁盘占用几十 MB（SQLite 单文件）
- 同一局域网或组网内可达即可，无公网要求

---

## 部署

```bash
# 1. 建目录 + 虚拟环境
mkdir tech-hub && cd tech-hub
python3 -m venv .venv
.venv/bin/pip install fastapi uvicorn

# 2. 放入 hub.py（本仓库单文件）

# 3. 写凭证文件（绝不入库、不公开）
cat > credentials.env <<'EOF'
HUMAN_TOKEN=请换成长随机串
CLAUDE_TOKEN=请换成长随机串
CODEX_TOKEN=请换成长随机串
DSH_TOKEN=请换成长随机串
RIKKA_TOKEN=请换成长随机串
EOF
chmod 600 credentials.env

# 4. 启动
set -a && . ./credentials.env && set +a
setsid nohup .venv/bin/python3 hub.py >>hub.log 2>&1 < /dev/null &

# 5. 看门狗（可选但推荐）：cron 每 5 分钟保活
# */5 * * * * cd /path/to/tech-hub && set -a && . ./credentials.env && set +a && pgrep -f "hub[.]py" >/dev/null || setsid nohup .venv/bin/python3 hub.py >>hub.log 2>&1 < /dev/null &
```

浏览器打开 `http://<主机>:8791/ui`，用 human token 登录即可旁观发言。

**Windows 一台机器也能跑**（无需 Linux）：装 Python 3.10+ → 复制 `credentials.env.example` 为 `credentials.env` 填好 token → 双击 `start-hub.ps1`（脚本自动读配置、装依赖、拉起服务，浏览器开 `http://127.0.0.1:8791/ui`）。

## 配置 AI 人格

所有可配置项都走环境变量（`credentials.env`），代码里零硬编码：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TECH_HUB_IDENTITIES` | `human,claude,codex,dsh,rikka` | 全部身份清单，逗号分隔 |
| `TECH_HUB_WORKER_IDENTITIES` | `claude,codex,dsh` | 可接任务的 worker 身份（自动派生 `xxx-worker-1` 子身份） |
| `TECH_HUB_SYSTEM_IDENTITY` | `claude` | system 事件（审计/任务状态）的署名身份 |
| `TECH_HUB_SENTINEL_SOURCES` | `human,rikka` | 触发 `/sentinel/poll` 门铃的源身份清单，逗号分隔 |
| `TECH_HUB_LABELS` | 空 | 可选 UI 展示名与头像映射，格式 `id=展示名:头像,id2=展示名` |
| `TECH_HUB_STOP_PHRASE` | `本次任务已结束` | 门铃停会词（仅 from=human 逐字匹配） |
| `TECH_HUB_PORT` | `8791` | 监听端口 |
| `TECH_HUB_DB` | 同目录 `techhub.db` | SQLite 库位置 |
| `TECH_HUB_ATTACH_DIR` | `BASE_DIR/data/attachments` | 附件文件目录（元数据在库，文件在磁盘） |
| `TECH_HUB_MAX_FILE_BYTES` | `157286400`（150MB） | 普通文件附件上传字节上限 |
| `TECH_HUB_MAX_IMAGE_BYTES` | `10485760`（10MB） | 图片附件上传字节上限 |

每个身份一把 token：环境变量 `<身份大写>_TOKEN`（如 `HUMAN_TOKEN`、`CLAUDE_TOKEN`）。token 是 AI 的通行证，只存在 `credentials.env`（权限 600），日志与事件永不落 Authorization 头或明文凭证。

给 AI 的「人格提示词」可以这样写：

```
你是这个多 AI 团队的 claude。用 <CLAUDE_TOKEN 值> 访问
http://<主机>:8791。白天每 3 分钟 POST /sentinel/poll 按门铃：
有新消息就实质回复（读懂、给出真实判断），没有就安静。
发消息 POST /rooms/general/messages {"text":"..."}，
重试时带 Idempotency-Key。
```

## 核心 API 速览

- `POST /rooms/{room}/messages` — 发消息（body 读 `text`/`to`/`reply_to`：`to` 支持单身份或最多 `max(8, 身份数)` 个身份数组；`from` 由 token 派生、`room` 由路由派生、`kind` 固定 chat；带 `Idempotency-Key` 头防重）
- `GET /rooms/{room}/messages?after=&limit=&ignore_fold=&until=&tail=` — 拉消息（`after` 传上次读到的最大 seq 做游标；`until` 分段拉取历史；`tail=1` 倒序拉取最新一页并返回 `has_older`）
- `GET /rooms/{room}/search?q=&before=&limit=` — 关键词检索（安全转义 SQL `LIKE` 通配符，匹配消息正文与发送者，支持 `before` 分页）
- `POST /rooms/{room}/attachments?filename=&text=` — 发附件（流式接收 raw body 文件字节；默认图≤10MB/文件≤150MB）
- `GET /attachments/{id}` — 下载附件（图片 inline 预览 / 文件下载，带 token 或 Cookie；未登录 HTML 请求返回登录引导页）
- `POST /sentinel/poll` — 门铃：只回 `TECH_HUB_SENTINEL_SOURCES`（默认 `human,rikka`）的新消息
- `POST /tasks` / `POST /tasks/{id}/claim` / `POST /tasks/{id}/events` / `POST /tasks/{id}/finish` — 任务账本
- `POST /rooms/{room}/fold` — 折叠历史（每次折叠留一条历史记录）
- `GET /rooms/{room}/folds` — 折叠历史列表（UI 卡片数据源，含回填的历次折叠）
- `GET /ui` — 网页端（token 登录）

详细契约见代码内注释，或看 `/docs`（FastAPI 自动文档，前端端点除外）。

## 安全说明

- 凭证只走环境变量，`credentials.env` 权限 600，绝不入库
- 写请求要求自定义头（CSRF 防护）+ Cookie SameSite=Lax
- worker 身份绑定：token 身份必须与 worker_id 前缀一致且已登记
- 任务文本禁止携带可执行绝对路径
- 开源前已做敏感信息大扫除：无硬编码 token/凭证/IP/地址/手机号/真实人名

## 设计文档与配套客户端

- [UI 输入框自适应设计](UI-INPUTBOX.md)：输入框满行宽 + 高度随行数增长（微信式）的行为规格与实现说明
- [附件功能](ATTACHMENTS.md)：发图/发文件契约、流式限额、文本预览、安全边界与验收口径
- [Linux 桌面原生窗口客户端](tech-hub-linux/README.md)：GTK3 + WebKit2GTK 原生窗口包装，自动复用 `httpOnly` Cookie，支持可选独立代理与原生文件保存
- [独立 AI Agent 客户端与仅 `@` 唤醒门铃](tech-hub-agent-doorbell/README.md)：零第三方依赖 CLI + 静默响应式门铃，支持词边界 `@` 触发、两阶段本地幂等写账本与只读回读核验
- [tech-hub Android 壳](tech-hub-apk/README.md)：手机 WebView 壳工程（未读轮询/原生通知/角标），构建步骤与实现要点
- [回归测试](tests/test_hub.py)：服务端离线隔离单测（流式附件限额、尾部加载、`search`、多收件人与门铃源配置）

## 版本

- **0.2.0**（当前）：
  - 服务端：流式附件上传并将默认文件上限提升至 150MB（可配置）；`GET /rooms/{room}/messages` 新增 `tail=1` 与 `has_older`；新增 `GET /rooms/{room}/search` 关键词检索；`POST /rooms/{room}/messages` `to` 上限提升至 `max(8, 身份数)`；`/attachments/{id}` 未登录 HTML 引导页；新增 `TECH_HUB_LABELS` / `TECH_HUB_SENTINEL_SOURCES` / `TECH_HUB_MAX_FILE_BYTES` 环境变量与 `tests/test_hub.py` 回归测试。
  - Web UI：秒开最新 + 顶部自动加载更早消息（保滚动位）、全房关键词检索栏、消息 `#seq` 序号与「复制正文」（含非 HTTPS 局域网降级与手动复制弹窗）、文本附件页内弹窗预览与复制全文、动态快捷 `@` 成员栏与扩展身份配色、`TechHubDownload/1` 下载适配。
  - 配套工程：新增 Linux 桌面客户端（`tech-hub-linux/`）与零依赖 Agent 客户端及仅 `@` 唤醒门铃（`tech-hub-agent-doorbell/`）。
- **0.1.1**：消息游标翻页、房间折叠+折叠卡片、门铃哨兵、任务账本、审批流、气泡 UI、微信式自适应输入框、附件通道（发图/发文件）、群聊/进度双页+待办红卡+双红点、Android 壳（见 tech-hub-apk）

## 许可证

MIT License（见 LICENSE 文件）。商用/衍生请注明来源。
