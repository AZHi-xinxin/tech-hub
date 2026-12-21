package com.azhix.techhub

import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URI
import java.net.URLDecoder

/** No Android APIs: the security boundary is also exercised by JVM tests. */
internal object AttachmentDownload {
    const val MAX_MIB = 150L
    const val MAX_BYTES = MAX_MIB * 1024 * 1024
    class UserFacingException(message: String) : IOException(message)
    private val attachmentPath = Regex("/attachments/[0-9a-fA-F]{32}")

    fun isAllowed(url: String, configuredBases: List<String>): Boolean = runCatching {
        val target = URI(url)
        target.scheme in listOf("http", "https") && target.host != null &&
            target.rawUserInfo == null && target.rawFragment == null &&
            attachmentPath.matches(target.rawPath.orEmpty()) && target.rawQuery == "download=1" &&
            configuredBases.any { base ->
                val source = URI(base)
                source.rawUserInfo == null && source.scheme == target.scheme &&
                    source.host.equals(target.host, ignoreCase = true) && port(source) == port(target)
            }
    }.getOrDefault(false)

    private fun port(uri: URI) = if (uri.port >= 0) uri.port else if (uri.scheme == "https") 443 else 80

    fun sessionCookie(cookies: String): String? = cookies.split(';')
        .map(String::trim)
        .firstOrNull { it.startsWith("techhub_session=") && it.length > "techhub_session=".length }
        ?.takeIf { '\r' !in it && '\n' !in it }

    fun safeName(name: String): String = name.replace(Regex("[\\\\/\\p{Cntrl}]"), "_")
        .trim().trim('.').take(60).ifBlank { "techhub-attachment" }

    fun headerName(disposition: String?): String? = disposition?.let {
        // The Hub emits RFC 5987 filename*=UTF-8''; old Android URLUtil ignores this form.
        Regex("(?:^|;)\\s*filename\\*=UTF-8''([^;]+)", RegexOption.IGNORE_CASE).find(it)
            ?.groupValues?.get(1)?.let { encoded ->
                runCatching { safeName(URLDecoder.decode(encoded.trim().replace("+", "%2B"), "UTF-8")) }.getOrNull()
            }
    }

    data class Metadata(val contentDisposition: String?, val mimeType: String)

    /** Downloads to an app-private temporary file, never directly to the user's document. */
    fun fetch(url: String, bases: List<String>, cookie: String, destination: File): Metadata {
        if (!isAllowed(url, bases)) throw UserFacingException("下载地址不是已配置的 Hub 附件")
        val session = sessionCookie(cookie) ?: throw UserFacingException("登录已失效，请刷新群聊后重试")
        val connection = URI(url).toURL().openConnection() as HttpURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 15_000
            connection.readTimeout = 15_000
            connection.useCaches = false
            connection.setRequestProperty("Cookie", session)
            connection.setRequestProperty("Accept-Encoding", "identity")
            connection.setRequestProperty("User-Agent", "TechHubAndroid/0.2.4 TechHubDownload/1 TechHubVoice/1")
            val code = connection.responseCode
            when {
                code == 401 || code == 403 -> throw UserFacingException("登录已失效或无权下载，请刷新群聊后重试")
                code in 300..399 -> throw UserFacingException("服务器要求跳转，已停止下载以保护登录凭证")
                code != 200 -> throw UserFacingException("下载失败（HTTP $code）")
            }
            val length = connection.contentLengthLong
            if (length > MAX_BYTES) throw UserFacingException("附件超过 $MAX_MIB MiB，请在电脑上下载")
            val deadline = System.nanoTime() + 600_000_000_000L
            var received = 0L
            connection.inputStream.use { input ->
                destination.outputStream().use { output ->
                    val buffer = ByteArray(16 * 1024)
                    while (true) {
                        if (System.nanoTime() > deadline) throw UserFacingException("下载超时，请检查网络后重试")
                        val count = input.read(buffer)
                        if (count < 0) break
                        received += count
                        if (received > MAX_BYTES) throw UserFacingException("附件超过 $MAX_MIB MiB，请在电脑上下载")
                        output.write(buffer, 0, count)
                    }
                }
            }
            if (length >= 0 && received != length) throw UserFacingException("附件传输不完整，请重试")
            val mime = connection.contentType?.substringBefore(';')?.trim()
                ?.takeIf { it.matches(Regex("[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+")) }
                ?: "application/octet-stream"
            return Metadata(connection.getHeaderField("Content-Disposition"), mime)
        } finally {
            connection.disconnect()
        }
    }
}
