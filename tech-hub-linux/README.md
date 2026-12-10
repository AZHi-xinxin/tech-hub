# tech-hub-linux — Linux 桌面原生窗口客户端

基于 **GTK3 + WebKit2GTK 4.1** 的轻量原生桌面客户端，直接包装 TechHub 原版 `/ui` 页面：

- 自动通过 `human.token` 换取 `httpOnly` 登录 Cookie 并复用会话（关闭重开无需反复输入 Token）。
- 支持直连或通过环境变量指定独立 HTTP 代理（如 userspace Tailscale 代理），不读取也不回退到全局环境代理。
- 严格校验凭据与会话目录权限（`0600` / `0700`、拒绝符号链接与异常跳转）。
- 原生文件选择器支持附件上传与附件下载，外链交由系统默认浏览器打开。

## 依赖（Ubuntu / Debian）

```bash
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1 gir1.2-soup-3.0
```

## 快速启动

1. 保存人类 Token（权限必须为 `0600`）：

```bash
mkdir -p ~/.tech-hub/secrets && chmod 700 ~/.tech-hub/secrets
printf '%s\n' 'your_human_token' > ~/.tech-hub/secrets/human.token
chmod 600 ~/.tech-hub/secrets/human.token
```

2. 运行窗口：

```bash
TECH_HUB_URL="http://<hub-host>:8791" \
  python3 tech-hub-linux/techhub.py
```

如需经独立代理（如本机 Tailscale HTTP 代理）访问：

```bash
TECH_HUB_URL="http://<hub-host>:8791" \
TECH_HUB_PROXY="127.0.0.1:10550" \
  python3 tech-hub-linux/techhub.py
```

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TECH_HUB_URL` | `http://127.0.0.1:8791` | TechHub 服务地址 |
| `TECH_HUB_PROXY` | 空（直连） | 可选独立 HTTP 代理 `host:port` |
| `TECH_HUB_TOKEN_FILE` | `~/.tech-hub/secrets/human.token` | 人类 Token 文件路径（必须 `0600`） |
| `TECH_HUB_TITLE` | `TechHub 群聊` | 窗口标题 |
| `TECH_HUB_STATE_DIR` | `~/.local/share/techhub-desktop` | Cookie 与 WebKit 数据目录 |
| `TECH_HUB_CACHE_DIR` | `~/.cache/techhub-desktop` | WebKit 缓存目录 |

## 离线单测

```bash
python3 -B -m unittest tech-hub-linux/test_session.py -v
```
