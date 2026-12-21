package com.azhix.techhub

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.net.InetAddress
import java.net.ServerSocket
import kotlin.concurrent.thread

class AttachmentDownloadTest {
    private val path = "/attachments/0123456789abcdef0123456789abcdef?download=1"
    private val bases = listOf("https://hub.example")

    @Test
    fun matchesOnlyConfiguredDownloads() {
        assertTrue(AttachmentDownload.isAllowed("https://HUB.example:443$path", bases))
        listOf("http://hub.example:443", "https://other.example", "https://u@hub.example",
            "https://hub.example:444").forEach {
            assertFalse(AttachmentDownload.isAllowed(it + path, bases))
        }
        assertFalse(AttachmentDownload.isAllowed(bases.first() + path + "&other=1", bases))
        assertFalse(AttachmentDownload.isAllowed(bases.first() + "/ui", bases))
    }

    @Test
    fun attachmentAndCookieParsing() {
        assertEquals("报告 +1.pdf", AttachmentDownload.headerName("attachment; filename*=UTF-8''%E6%8A%A5%E5%91%8A%20+1.pdf"))
        assertEquals("_file", AttachmentDownload.safeName("../file"))
        assertEquals(150 * 1024 * 1024L, AttachmentDownload.MAX_BYTES)
        assertNull(AttachmentDownload.sessionCookie("techhub_session="))
        assertNull(AttachmentDownload.sessionCookie("techhub_session=x\r\ny"))
        assertEquals("techhub_session=test", AttachmentDownload.sessionCookie("a=1; techhub_session=test; b=2"))
    }

    @Test
    fun streamsDownloadIntoSelectedTempFile() {
        ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { server ->
            val base = "http://127.0.0.1:${server.localPort}"
            var request = emptyList<String>()
            val worker = thread(isDaemon = true) {
                server.accept().use { socket ->
                    socket.soTimeout = 3000
                    request = socket.getInputStream().bufferedReader().lineSequence()
                        .takeWhile { it.isNotEmpty() }.toList()
                    socket.getOutputStream().write(
                        ("HTTP/1.1 200 OK\r\nContent-Length: 4\r\nContent-Type: application/pdf\r\n" +
                         "Connection: close\r\n\r\n%PDF").toByteArray())
                }
            }
            val tmp = File.createTempFile("test-file", ".tmp")
            try {
                val meta = AttachmentDownload.fetch(base + path, listOf(base), "other=1; techhub_session=test", tmp)
                worker.join(3000)
                assertEquals("application/pdf", meta.mimeType)
                assertEquals("%PDF", tmp.readText())
                assertTrue(request.first().startsWith("GET $path "))
                assertTrue(request.any { it.equals("Cookie: techhub_session=test", ignoreCase = true) })
            } finally {
                tmp.delete()
            }
        }
    }
}
