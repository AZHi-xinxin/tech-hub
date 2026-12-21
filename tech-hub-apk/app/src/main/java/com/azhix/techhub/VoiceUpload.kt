package com.azhix.techhub

import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URI
import java.net.URLEncoder
import java.util.UUID

/** Pure-JVM security boundary for uploading recorded voice clips to the configured Hub. */
internal object VoiceUpload {
    const val MAX_BYTES = 15L * 1024 * 1024
    private val roomRe = Regex("^[A-Za-z0-9_-]{1,32}$")
    private val identRe = Regex("^[A-Za-z0-9_-]{1,32}$")
    private val replyRe = Regex("^[0-9a-fA-F-]{1,64}$")

    class UserFacingException(message: String) : IOException(message)

    private fun port(uri: URI) = if (uri.port >= 0) uri.port else if (uri.scheme == "https") 443 else 80

    private fun matches(target: URI, source: URI): Boolean =
        target.scheme in listOf("http", "https") && target.host != null &&
            source.scheme == target.scheme && source.host.equals(target.host, ignoreCase = true) &&
            port(source) == port(target) && target.rawUserInfo == null && source.rawUserInfo == null &&
            source.rawQuery == null && source.rawFragment == null

    fun isAllowedBase(baseUrl: String, configuredBases: List<String>): Boolean = runCatching {
        val target = URI(baseUrl.trimEnd('/'))
        target.rawQuery == null && target.rawFragment == null && configuredBases.any { raw ->
            val source = URI(raw.trimEnd('/'))
            matches(target, source) && target.rawPath == source.rawPath
        }
    }.getOrDefault(false)

    /** Resolve only the main Hub UI to its configured origin and path prefix. */
    fun uiBase(url: String, configuredBases: List<String>): String? = runCatching {
        val page = URI(url)
        configuredBases.firstOrNull { raw ->
            val source = URI(raw.trimEnd('/'))
            matches(page, source) && page.rawPath == source.rawPath + "/ui"
        }
    }.getOrNull()

    fun sanitizeRoom(room: String): String =
        room.trim().takeIf { roomRe.matches(it) } ?: throw UserFacingException("房间名无效")

    fun sanitizeToCsv(toCsv: String): String = toCsv.split(',')
        .map { it.trim() }
        .filter { identRe.matches(it) }
        .distinct()
        .take(8)
        .joinToString(",")

    fun sanitizeReplyTo(replyTo: String): String =
        replyTo.trim().takeIf { it.isNotEmpty() && replyRe.matches(it) }.orEmpty()

    fun buildEndpoint(
        baseUrl: String,
        room: String,
        filename: String,
        durationMs: Long,
        toCsv: String,
        replyTo: String,
    ): String {
        val safeRoom = sanitizeRoom(room)
        val safeName = AttachmentDownload.safeName(filename).ifBlank { "voice.m4a" }
        val dur = durationMs.coerceIn(0L, 120_000L)
        val sb = StringBuilder(baseUrl.trimEnd('/'))
            .append("/rooms/").append(safeRoom).append("/voice")
            .append("?filename=").append(URLEncoder.encode(safeName, "UTF-8"))
            .append("&duration_ms=").append(dur)
        val cleanTo = sanitizeToCsv(toCsv)
        if (cleanTo.isNotEmpty()) sb.append("&to=").append(URLEncoder.encode(cleanTo, "UTF-8"))
        val cleanReply = sanitizeReplyTo(replyTo)
        if (cleanReply.isNotEmpty()) sb.append("&reply_to=").append(URLEncoder.encode(cleanReply, "UTF-8"))
        return sb.toString()
    }

    /** Uploads an app-private recorded audio file with Cookie + CSRF + Idempotency-Key. */
    fun upload(
        baseUrl: String,
        configuredBases: List<String>,
        cookie: String,
        room: String,
        file: File,
        durationMs: Long,
        toCsv: String = "",
        replyTo: String = "",
    ): String {
        if (!isAllowedBase(baseUrl, configuredBases)) {
            throw UserFacingException("语音上传目标不是已配置的 Hub")
        }
        val session = AttachmentDownload.sessionCookie(cookie)
            ?: throw UserFacingException("登录已失效，请刷新群聊后重试")
        if (!file.isFile || file.length() <= 0L) {
            throw UserFacingException("录音文件为空，请重试")
        }
        if (file.length() > MAX_BYTES) {
            throw UserFacingException("语音超过 15 MiB 上限")
        }
        val endpoint = buildEndpoint(baseUrl, room, file.name, durationMs, toCsv, replyTo)
        val connection = URI(endpoint).toURL().openConnection() as HttpURLConnection
        try {
            connection.requestMethod = "POST"
            connection.instanceFollowRedirects = false
            connection.doOutput = true
            connection.connectTimeout = 15_000
            connection.readTimeout = 45_000
            connection.useCaches = false
            connection.setFixedLengthStreamingMode(file.length())
            connection.setRequestProperty("Cookie", session)
            connection.setRequestProperty("X-Requested-With", "XMLHttpRequest")
            connection.setRequestProperty("Idempotency-Key", UUID.randomUUID().toString())
            connection.setRequestProperty("Content-Type", "audio/mp4")
            connection.setRequestProperty("User-Agent", "TechHubAndroid/0.2.4 TechHubDownload/1 TechHubVoice/1")
            connection.outputStream.use { out ->
                file.inputStream().use { inp -> inp.copyTo(out) }
            }
            val code = connection.responseCode
            when {
                code == 401 || code == 403 -> throw UserFacingException("登录已失效，请刷新群聊后重试")
                code in 300..399 -> throw UserFacingException("服务器要求跳转，已停止发送以保护凭证")
                code !in 200..299 -> throw UserFacingException("发送失败（HTTP $code）")
            }
            return connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
                .ifBlank { "{\"ok\":true}" }
        } finally {
            connection.disconnect()
        }
    }
}
