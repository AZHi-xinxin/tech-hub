# 看电脑 · 可选的 GNOME 主屏只读查看器

手机和电脑连入同一 Tailscale 专网后，用本人账号打开 TechHub，点群聊成员左边的显示器。画面约每秒更新一次。双击或双指放大，拖动查看局部，支持横竖屏切换和复位，最高放大 10 倍。手势只作用于手机画面。查看范围是整个主屏，包括其上的通知。

点「关闭并停止」、退出登录或切到后台时结束查看。电脑锁屏、空闲 12 秒或单次达到 5 分钟也会结束。每次只接受一个查看会话。

## 组件和环境

默认关闭。按以下步骤在两台设备上分别配置。两端都从本目录执行命令。

- **电脑端**使用 Ubuntu 26.04、GNOME 50 图形会话和用户级 systemd。需要已解锁的桌面、GNOME 密钥环和可用的 Bubblewrap 独立网络空间。用桌面共享关闭且未设置 RDP 登录信息的专用桌面账户。已有 RDP 配置的账户会保留原设置并停止本次启动。
- **Hub 端**使用 Linux、Python 3、OpenSSL 和单进程 TechHub。手机通过专网 IPv4 直连 Hub，用网页的 human 会话登录。Hub 检查同源请求及会话，并用双向 TLS 向电脑请求画面。
- **专网**只允许本人的设备连接 Hub 端口，只允许 Hub 连接电脑的 TCP 17443。在电脑端配置专网原始 TCP 转发，将专网 IPv4 的 17443 转至本机 127.0.0.1:17443，保留端到端 TLS。使用已支持回环转发的用户态 Tailscale 时可沿用已有转发。RDP 和 Xvfb 只在隔离网络内运行。

## 第一次配置

1. 电脑端安装依赖和服务文件，用当前登录桌面的普通用户运行配置脚本。将 `DESKTOP_IP` 设为电脑自己的 Tailscale IPv4。示例用 `tailscale ip -4` 获取，使用专用套接字时按本机设置查询。

   ```sh
   sudo apt install openssl bubblewrap gnome-remote-desktop python3-gi gir1.2-secret-1 python3-pil xauth xvfb freerdp-x11
   DESKTOP_IP="$(tailscale ip -4)"
   python3 -B setup_view.py desktop "$DESKTOP_IP"
   install -d -m 700 "$HOME/.local/share/techhub-desktop"
   install -d "$HOME/.config/systemd/user"
   install -m 600 desktop_service.py view_session.py "$HOME/.local/share/techhub-desktop/"
   install -m 600 techhub-desktop-view.service techhub-desktop-view.socket "$HOME/.config/systemd/user/"
   ```

2. Hub 端用运行 TechHub 的账户配置。这里的 `DESKTOP_IP` 仍是上一步的**电脑端**地址。

   ```sh
   read -r DESKTOP_IP
   python3 -B setup_view.py hub "$DESKTOP_IP"
   ```

3. 两端各自新建 `~/.config/techhub-desktop/`。通过已验证身份的通道，交换以下两个公钥证书，在接收方保存到同一相对目录。核对两端 `sha256sum` 的输出。私钥只保留在生成它的设备，目录权限为 700，文件权限为 600。

   | 方向 | 文件 |
   | --- | --- |
   | 电脑 → Hub | `server.crt` |
   | Hub → 电脑 | `client.crt` |

   脚本只在新目录中运行。证书有效期 730 天。更换电脑专网地址或更新证书时，先停用两端功能，分别将原目录移至受限备份位置，再重新配置并交换公钥证书。

4. 电脑端启用用户套接字。收到已认证的首帧请求时才启动临时查看会话。

   ```sh
   systemctl --user daemon-reload
   systemctl --user enable --now techhub-desktop-view.socket
   ```

5. 将 `TECH_HUB_DESKTOP_HUB_IP` 设为 **Hub 自己**的 Tailscale IPv4，写入 Hub 的服务环境，按原方式重启单进程 Hub。使用默认端口 8791 或 `TECH_HUB_PORT`。在手机中使用这个专网地址打开 `/ui`。

## 检查与停用

- 如果显示请从个人专网打开，确认访问的是 Hub 的专网 IPv4 和配置端口，使用本人登录会话直连。
- 如果连接中断，先核对两端证书、电脑端专网转发与 GNOME 登录状态。在电脑端用 `systemctl --user status techhub-desktop-view.socket` 查看监听状态。
- 停用时移除 Hub 服务环境中的 `TECH_HUB_DESKTOP_HUB_IP` 并重启 Hub，在电脑端关闭专网转发，再执行以下命令。

  ```sh
  systemctl --user disable --now techhub-desktop-view.socket
  systemctl --user stop techhub-desktop-view.service
  ```

在装有 FastAPI、Uvicorn、httpx 和 OpenSSL 的环境中，从本目录执行 `python3 -B -m unittest discover -s tests -v` 运行隔离测试。用临时数据库、测试证书、本地 socketpair 和合成画面验证会话、超时、锁屏与转发。
