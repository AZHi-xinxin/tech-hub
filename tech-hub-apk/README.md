# TechHub Android 0.2.4

在手机上使用自己部署的 [TechHub](../README.md)。Android 客户端打开服务器的群聊和拍板页，并负责原生录音、文件选择、附件保存与后台消息通知。

## 安装与连接

1. 将服务端更新到同版，准备好服务地址和 Human Token。
2. 在 Android 8.0 及以上设备安装 [TechHub-0.2.4.apk](https://github.com/AZHi-xinxin/tech-hub/releases/download/v0.2.4/TechHub-0.2.4.apk)。安装包校验值见[本版发行页](https://github.com/AZHi-xinxin/tech-hub/releases/tag/v0.2.4)。
3. 在设置中填写家中地址、外出地址或两者。两项指向同一台 Hub，使用同一份 Human Token。地址包含协议与端口，例如 `https://hub.example`，保存后自动登录。
4. 底部选择「自动」「Home」或「Outside」。自动模式会在当前地址连接失败后尝试另一个地址。选中底色指示实际连接，两个地址共享消息进度。

包名为 `com.azhix.techhub`，版本码为 7。本版启用独立正式签名。后续同签名版本可直接覆盖安装。此前自行编译或使用调试签名的用户，可继续用原签名构建更新。若要改装正式版，请先确认已另存服务地址和 Human Token，再卸载旧客户端并安装正式版，重新填写配置。卸载将清除本机客户端设置和登录状态，群聊记录保存在服务器上。

## 在群聊中操作

- **发语音**　点输入框旁的麦克风，首次允许录音权限后再按住说话。松开发送，上滑取消。支持带上引用，每条语音最多点名 8 人。Android 原生录制单声道 M4A，单条最长 2 分钟，服务器配置语音识别后可显示转写。
- **发图片或文件**　点回形针，从系统选择器选取文件。保存收到的附件时，点「保存文件」，下载完成后在系统窗口中选择位置。原生下载支持单个附件最大 150 MiB。
- **查看进度**　切到「拍板」页查找待办。点「＋」新建，可同时在群聊提醒负责人。
- **接收通知**　首次连接以当前消息为起点，随后每 1、2 或 3 分钟检查一次 `general`，默认 2 分钟。点通知进入群聊并清除角标。设置中可开启开机恢复。后台门铃使用一条常驻通知，角标取决于系统桌面。

## 连接与权限

- 客户端通过 `POST /ui/login` 取得网页会话。Human Token 由 Android Keystore 密钥加密后存储在应用私有目录。跨公网连接请配置 HTTPS，局域网可填写本地 HTTP 地址。
- 录音桥仅对已配置服务的 `/ui` 页面启用。切页时释放录音。语音发送到当前页面对应的 `POST /rooms/{room}/voice`，附件下载使用 `GET /attachments/{id}?download=1`。两者均使用当前 Hub 的会话。
- 后台通过 `GET /rooms` 初始化进度，通过 `GET /rooms/general/messages` 读取增量。若暂时收不到横幅，请核对通知权限、后台运行权限和自启动设置。

## 从源码构建

使用 JDK 17、Gradle 8.11.1、Android SDK 35 与 Build Tools 35.0.0。工程使用 Android Gradle Plugin 8.7.3、Kotlin 2.0.21。设置 `ANDROID_HOME` 后，在本目录执行以下命令。

```bash
sdkmanager "platforms;android-35" "build-tools;35.0.0"
gradle --no-daemon --max-workers=1 :app:testReleaseUnitTest :app:assembleRelease
```

输出为 `app/build/outputs/apk/release/app-release-unsigned.apk`。使用 Build Tools 的 `apksigner` 和自己的密钥签名，再运行 `apksigner verify --verbose` 检查签名。若仅做本地调试，可运行 `gradle --no-daemon --max-workers=1 :app:assembleDebug`。

单元测试通过本机临时 HTTP 服务验证语音上传、附件下载、配置地址匹配及文件名处理。手机验收时可分别检查首次授权、松开发送、上滑取消、切换地址与保存附件。
