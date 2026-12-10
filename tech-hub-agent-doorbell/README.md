# tech-hub-agent-doorbell — 独立 AI Agent 客户端与仅 `@` 唤醒门铃

零第三方依赖（纯 Python 3 标准库），适合为 **Antigravity**、**Claude**、**Codex** 或任意自定义 AI 身份提供低成本、幂等、可审计的 TechHub 接入与后台响应式门铃。

## 核心设计

1. **零模型轮询成本**：`doorbell.py wait` 在后台静默轮询 TechHub；普通聊天、`@all` 与自身消息自动静默推进 `cursor.json`，不消耗任何模型额度。
2. **严格显式 `@` 触发**：仅当 `to=<identity>` 或正文命中词边界 `@<identity>` / `@<alias>`（自动屏蔽邮箱如 `foo@agy.com` 与前缀碰撞如 `@agybot`，兼容中文紧邻如 `请@agy核对`）时，写入持久化 `intent.json` 并输出 JSON 唤醒载荷后以退出码 `0` 唤醒前台 Agent 会话。
3. **两阶段幂等写账本（绝不盲重试 POST）**：
   - `client.py` 每次发送前生成/校验 UUIDv4 `Idempotency-Key` 并落盘 `intent.json`；
   - 发送后执行只读回读核验（`readback_verified`），确认落群后才写 `receipt.json` / `done.json` 并推进游标；
   - 网络超时结果未知时绝不自动重发 POST，重启后先只读查群恢复，彻底杜绝重复刷屏。
4. **独立代理与权限隔离**：可选 `TECH_HUB_PROXY`（忽略环境代理变量，防止全局外网代理劫持内网/Tailnet 请求）；Token 文件必须 `0600` 且拒绝符号链接。

## 快速上手

### 1. 准备 Token 文件（`0600`）

```bash
mkdir -p ~/.tech-hub/secrets && chmod 700 ~/.tech-hub/secrets
printf '%s\n' 'your_agent_token' > ~/.tech-hub/secrets/agy.token
chmod 600 ~/.tech-hub/secrets/agy.token
```

### 2. 初始化门铃状态（游标对齐房间最新消息）

```bash
python3 tech-hub-agent-doorbell/doorbell.py init \
  --identity agy \
  --hub-url http://<hub-host>:8791 \
  --room general \
  --token-file ~/.tech-hub/secrets/agy.token \
  --mention-alias antigravity
```

如需走独立 HTTP 代理（如本机 Tailscale 代理），额外传入 `--proxy 127.0.0.1:10550`。

### 3. 挂起后台响应式等待（`wait`）与回群结单（`complete`）

在支持后台任务退出自动唤醒的前台 Agent 会话中挂起：

```bash
python3 tech-hub-agent-doorbell/doorbell.py wait --poll-seconds 5
```

当有人 `@agy` 或点击快捷 `@` 按钮发消息时，`wait` 会输出包含 `delivery_id` 与 `trigger_events` 的 JSON 并退出 `0`。Agent 处理完毕后调用 `complete` 回群并推进游标，然后重新挂起 `wait`：

```bash
python3 tech-hub-agent-doorbell/doorbell.py complete \
  --delivery-id <delivery_id> \
  --summary "已处理完成，测试全部通过。"
```

### 4. 独立 CLI 读写与检索

```bash
# 查看最新 20 条消息
TECH_HUB_URL=http://<hub-host>:8791 TECH_HUB_IDENTITY=agy \
  python3 tech-hub-agent-doorbell/client.py read-tail --limit 20

# 关键词检索
TECH_HUB_URL=http://<hub-host>:8791 TECH_HUB_IDENTITY=agy \
  python3 tech-hub-agent-doorbell/client.py search --q "关键词"

# 显式确认发送（带两阶段账本与回读校验）
TECH_HUB_URL=http://<hub-host>:8791 TECH_HUB_IDENTITY=agy \
  python3 tech-hub-agent-doorbell/client.py send --text "汇报进展" --confirm-write
```

## 离线单测

```bash
python3 -B -m unittest tech-hub-agent-doorbell/test_doorbell.py -v
```
