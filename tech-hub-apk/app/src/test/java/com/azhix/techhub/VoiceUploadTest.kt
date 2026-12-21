package com.azhix.techhub

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.net.InetAddress
import java.net.ServerSocket
import kotlin.concurrent.thread

class VoiceUploadTest {
    @Test
    fun baseAndRoomValidationEnforcesAllowlist() {
        val bases = listOf("http://home.example:8791", "http://away.example:8791")
        assertTrue(VoiceUpload.isAllowedBase("http://away.example:8791/", bases))
        assertFalse(VoiceUpload.isAllowedBase("http://evil.example:8791", bases))
        assertEquals("general", VoiceUpload.sanitizeRoom("general"))
        assertEquals("agent1,agent2", VoiceUpload.sanitizeToCsv(" agent1 , agent2, ../bad , agent1 "))
        assertEquals("11111111-2222-4333-8444-555555555555", VoiceUpload.sanitizeReplyTo("11111111-2222-4333-8444-555555555555"))
        assertEquals("", VoiceUpload.sanitizeReplyTo("../escape"))
    }

    @Test
    fun voiceGrantedOnlyForConfiguredHubPage() {
        val base = "https://hub.example"
        val allowed = listOf(base)
        assertEquals(base, VoiceUpload.uiBase("https://HUB.example:443/ui", allowed))
        assertEquals(base, VoiceUpload.uiBase("$base/ui?room=general#chat", allowed))
        listOf("http://hub.example:443/ui", "https://other.example/ui", "$base/attachments/abc",
            "$base/path/ui", "https://x@hub.example/ui", "$base:444/ui", "$base/ui/../ui").forEach {
            assertEquals(null, VoiceUpload.uiBase(it, allowed))
        }
        listOf("$base/path", "$base?url=any", "$base#ui", "https://x@hub.example", "http://hub.example:443").forEach {
            assertFalse(VoiceUpload.isAllowedBase(it, allowed))
        }
    }

    @Test
    fun uploadSendsCookieCsrfIdempotencyAndReturnsTranscript() {
        val server = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        var gotCookie = ""
        var gotCsrf = ""
        var gotIdem = ""
        var gotPathAndQuery = ""
        var gotBytes = ByteArray(0)
        val worker = thread(start = true) {
            server.accept().use { sock ->
                val ins = BufferedInputStream(sock.getInputStream())
                val headerBuf = ByteArrayOutputStream()
                var matched = 0
                while (matched < 4) {
                    val b = ins.read()
                    if (b < 0) break
                    headerBuf.write(b)
                    matched = when {
                        matched == 0 && b == '\r'.code -> 1
                        matched == 1 && b == '\n'.code -> 2
                        matched == 2 && b == '\r'.code -> 3
                        matched == 3 && b == '\n'.code -> 4
                        b == '\r'.code -> 1
                        else -> 0
                    }
                }
                val lines = headerBuf.toString(Charsets.ISO_8859_1.name()).split("\r\n")
                gotPathAndQuery = lines.firstOrNull()?.split(" ")?.getOrNull(1).orEmpty()
                val headers = mutableMapOf<String, String>()
                for (line in lines.drop(1)) {
                    val idx = line.indexOf(':')
                    if (idx > 0) {
                        headers[line.substring(0, idx).trim().lowercase()] = line.substring(idx + 1).trim()
                    }
                }
                gotCookie = headers["cookie"].orEmpty()
                gotCsrf = headers["x-requested-with"].orEmpty()
                gotIdem = headers["idempotency-key"].orEmpty()
                val contentLength = headers["content-length"]?.toIntOrNull() ?: 0
                val bodyBuf = ByteArray(contentLength)
                var read = 0
                while (read < contentLength) {
                    val n = ins.read(bodyBuf, read, contentLength - read)
                    if (n < 0) break
                    read += n
                }
                gotBytes = bodyBuf.copyOf(read)
                val body = """{"ok":true,"transcript":"测试语音"}""".toByteArray(Charsets.UTF_8)
                val respHead = (
                    "HTTP/1.1 201 Created\r\n" +
                        "Content-Type: application/json; charset=utf-8\r\n" +
                        "Content-Length: ${body.size}\r\n" +
                        "Connection: close\r\n\r\n"
                    ).toByteArray(Charsets.ISO_8859_1)
                sock.getOutputStream().use { out ->
                    out.write(respHead)
                    out.write(body)
                    out.flush()
                }
            }
        }
        val tmp = File.createTempFile("voice-test-", ".m4a")
        try {
            tmp.writeBytes(byteArrayOf(0, 1, 2, 3, 4, 5, 6, 7))
            val base = "http://127.0.0.1:${server.localPort}"
            val res = VoiceUpload.upload(
                baseUrl = base,
                configuredBases = listOf(base),
                cookie = "techhub_session=abc123; other=1",
                room = "general",
                file = tmp,
                durationMs = 2400L,
                toCsv = "agent1,agent2",
                replyTo = "11111111-2222-4333-8444-555555555555",
            )
            worker.join(3000)
            assertTrue(res.contains("测试语音"))
            assertEquals("techhub_session=abc123", gotCookie)
            assertEquals("XMLHttpRequest", gotCsrf)
            assertTrue(gotIdem.length >= 32)
            assertTrue(gotPathAndQuery.startsWith("/rooms/general/voice?"))
            assertTrue(gotPathAndQuery.contains("duration_ms=2400"))
            assertTrue(gotPathAndQuery.contains("to=agent1%2Cagent2"))
            assertEquals(8, gotBytes.size)
        } finally {
            tmp.delete()
            server.close()
        }
    }

    @Test
    fun rejectsUntrustedHostOrMissingCookie() {
        val tmp = File.createTempFile("voice-fail-", ".m4a")
        try {
            tmp.writeBytes(byteArrayOf(1, 2, 3))
            try {
                VoiceUpload.upload("http://evil.example:8791", listOf("http://127.0.0.1:8791"), "techhub_session=abc", "general", tmp, 1000)
                fail("expected exception")
            } catch (_: VoiceUpload.UserFacingException) {}
            try {
                VoiceUpload.upload("http://127.0.0.1:8791", listOf("http://127.0.0.1:8791"), "other=1", "general", tmp, 1000)
                fail("expected exception")
            } catch (_: VoiceUpload.UserFacingException) {}
        } finally {
            tmp.delete()
        }
    }
}
