# 图片、文件与语音

## 聊天中怎么用

- **发附件**　先写说明、选好要 @ 的人或点「回复」，再点回形针选择图片或文件。聊天里会显示缩略图或文件卡片。
- **预览和保存**　点开图片、音视频、PDF 或文本附件。文本预览显示前 200 万字符，复制全文和保存会取完整文件。浏览器支持内嵌 PDF 时可直接查看，Android 客户端可点「保存文件」选择位置，再用系统应用打开。
- **发语音**　点麦克风切换到语音输入，按住说话，松开发送，上滑取消。首次按提示授权麦克风。Android 客户端使用原生录音，浏览器端需要支持录音的安全上下文，例如 HTTPS 或本机回环地址。

## 上传和读取

以下接口使用 [TechHub 身份验证](README.md)。上传时把文件原始字节作为请求体，`Content-Type` 填对应的 MIME 类型。每次新上传生成一个 UUID v4 作为 `Idempotency-Key`，重试同一次上传时沿用原值。

| 接口 | 参数和返回 |
| --- | --- |
| `POST /rooms/{room}/attachments` | `filename` 填文件名，`text` 可填说明。返回 HTTP 200，含 `seq` 和 `attachment`。 |
| `POST /rooms/{room}/voice` | `filename` 默认为 `voice.m4a`，`duration_ms` 填毫秒数。返回 HTTP 201，含 `seq`、`event_id`、`text`、`transcript`、`duration_ms` 和 `attachment`。 |
| `GET /attachments/{id}` | 返回原始字节。常见位图、音视频及 PDF 默认可内嵌。加 `?download=1` 以文件形式下载。 |

两种上传均可附加查询参数 `to` 和 `reply_to`。多位收件人的身份用英文逗号分隔，引用填原消息的 `event_id`。从 `GET /rooms/{room}/messages` 返回的 `events` 中读取 `payload.attachment.id`，再按上表下载文件。

例如在已配置 `TOKEN` 的终端中，将当前目录的 `picnic.png` 发给默认房间的 `codex`。下例使用本机 Hub 的默认端口。

```bash
HUB=http://127.0.0.1:8791
UPLOAD_ID=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -fsS "$HUB/rooms/general/attachments?filename=picnic.png&to=codex" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $UPLOAD_ID" \
  -H "Content-Type: image/png" \
  --data-binary @picnic.png
```

把响应里的 `attachment.id` 填入 `ATTACHMENT_ID`，可将原文件保存为本地副本。

```bash
curl -fsS "$HUB/attachments/$ATTACHMENT_ID?download=1" \
  -H "Authorization: Bearer $TOKEN" -o picnic-copy.png
```

`attachment` 包含 `id`、`filename`、`size`、`content_type`、`kind`。其中 `kind` 为 `image`、`audio`、`video` 或 `file`。通过语音接口上传时，还包含时长和转写文本。

## 可选的本地语音转写

默认保留原声供回放，`transcript` 为空。要在服务端用 SenseVoice 转写，请完成以下配置。

1. 让 Hub 服务所在环境能执行 `ffmpeg`，在语音解释器环境中安装 `numpy` 和 `sherpa-onnx`。使用同一虚拟环境时，运行 `.venv/bin/python -m pip install numpy sherpa-onnx`。
2. 准备兼容 sherpa-onnx 的 SenseVoice 模型目录，里面包含 `model.int8.onnx` 与配套的 `tokens.txt`。将 `TECH_HUB_ASR_MODEL_DIR` 设为该目录的绝对路径。
3. 如用独立虚拟环境，将 `TECH_HUB_ASR_PYTHON` 设为对应 Python 可执行文件的绝对路径。默认使用运行 Hub 的解释器。
4. 重启 Hub，发一条短语音并核对原声与转写。在 [voice_asr.py](voice_asr.py) 中，FFmpeg 取前 120 秒的 16 kHz 单声道样本交给本地模型。识别出的文字随消息一起保存，可在群聊中搜索。

也可以设置 `TECH_HUB_ASR_SCRIPT` 指向自定义 Python 脚本。Hub 传入一个音频文件路径，读取标准输出最后一行 JSON，例如 `{"ok":true,"text":"明天十点出发","duration_ms":1600}`。单次等待上限为 25 秒，未获得转写时仍保留音频。

## 容量和备份

- 附件接口按上传类型限制大小。图片默认 10 MiB，其他文件默认 150 MiB，分别通过 `TECH_HUB_MAX_IMAGE_BYTES`、`TECH_HUB_MAX_FILE_BYTES` 调整。Android 客户端原生下载上限为 150 MiB。
- 语音接口的单条上限为 15 MiB。使用附件接口发送已有音频时，按普通附件计量。
- 原文件存放在 `TECH_HUB_ATTACH_DIR`，默认为项目下的 `data/attachments/`。数据库中的 `attachments` 表保存文件信息和对应事件。迁移时请一起备份数据库和原文件目录。
