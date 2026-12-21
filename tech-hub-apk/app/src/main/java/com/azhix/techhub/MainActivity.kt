package com.azhix.techhub

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.media.MediaRecorder
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.view.View
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.ArrayAdapter
import android.widget.CheckBox
import android.widget.EditText
import android.widget.ImageButton
import android.widget.ProgressBar
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import java.io.File
import java.net.URI
import java.util.UUID
import kotlin.concurrent.thread

class MainActivity : Activity() {
    private lateinit var webView: WebView
    private lateinit var statusText: TextView
    private lateinit var pageProgress: ProgressBar
    private lateinit var autoAddressTab: TextView
    private lateinit var homeAddressTab: TextView
    private lateinit var awayAddressTab: TextView
    private var fileChooserCallback: ValueCallback<Array<Uri>>? = null
    @Volatile private var failoverInProgress = false
    @Volatile private var authGeneration = 0L
    private data class VoicePage(val base: String, val id: String = UUID.randomUUID().toString())
    @Volatile private var voicePage: VoicePage? = null
    private data class PendingDownload(val file: File, val name: String, val mime: String)
    private var pendingDownload: PendingDownload? = null
    private var downloadBusy = false

    private val voiceLock = Any()
    private var voiceRecorder: MediaRecorder? = null
    private var voiceFile: File? = null
    private var voiceStartElapsedMs: Long = 0L

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        webView = findViewById(R.id.webView)
        statusText = findViewById(R.id.statusText)
        pageProgress = findViewById(R.id.pageProgress)
        autoAddressTab = findViewById(R.id.autoAddressTab)
        homeAddressTab = findViewById(R.id.homeAddressTab)
        awayAddressTab = findViewById(R.id.awayAddressTab)
        configureWebView()
        savedInstanceState?.getString("download_cache")?.let { basename ->
            if (basename.matches(Regex("techhub-download-[0-9]+\\.tmp"))) {
                val file = File(cacheDir, basename)
                if (file.isFile && file.length() <= AttachmentDownload.MAX_BYTES) {
                    pendingDownload = PendingDownload(
                        file,
                        AttachmentDownload.safeName(savedInstanceState.getString("download_name").orEmpty()),
                        savedInstanceState.getString("download_mime") ?: "application/octet-stream",
                    )
                    downloadBusy = true
                }
            }
        }

        autoAddressTab.setOnClickListener { selectAddressMode(AddressMode.AUTO) }
        homeAddressTab.setOnClickListener { selectAddressMode(AddressMode.HOME) }
        awayAddressTab.setOnClickListener { selectAddressMode(AddressMode.AWAY) }
        renderAddressTabs()

        findViewById<ImageButton>(R.id.reloadButton).setOnClickListener {
            if (HubConfig.isReady(this)) authenticateAndLoad(force = false)
            else showSettingsDialog(required = true)
        }
        findViewById<ImageButton>(R.id.settingsButton).setOnClickListener {
            showSettingsDialog(required = false)
        }

        NotificationHelper.ensureChannels(this)
        requestNotificationPermissionIfNeeded()
        if (HubConfig.isReady(this)) {
            UnreadPollingService.start(this)
            authenticateAndLoad(force = false)
        } else {
            statusText.setText(R.string.status_waiting)
            showSettingsDialog(required = true)
        }
    }

    override fun onResume() {
        super.onResume()
        NotificationHelper.clearUnread(this)
    }

    override fun onPause() {
        releaseVoiceRecorder(deleteFile = true)
        super.onPause()
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (intent?.getBooleanExtra(EXTRA_OPEN_CHAT, false) == true && HubConfig.isReady(this)) {
            authenticateAndLoad(force = false)
        }
        NotificationHelper.clearUnread(this)
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (webView.canGoBack()) webView.goBack() else super.onBackPressed()
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == REQUEST_SAVE_ATTACHMENT) {
            val pending = pendingDownload
            pendingDownload = null
            val destination = data?.data
            if (resultCode != RESULT_OK || destination == null || pending == null) {
                pending?.file?.delete()
                downloadBusy = false
                Toast.makeText(this, "已取消保存附件", Toast.LENGTH_SHORT).show()
                return
            }
            if (destination.scheme != "content") {
                pending.file.delete()
                downloadBusy = false
                Toast.makeText(this, "文件保存位置无效，请重新选择", Toast.LENGTH_LONG).show()
                return
            }
            thread(name = "techhub-save-attachment") {
                val message = try {
                    contentResolver.openOutputStream(destination, "w")?.use { output ->
                        pending.file.inputStream().use { input -> input.copyTo(output) }
                    } ?: throw java.io.IOException("无法打开保存位置")
                    "附件已保存：${pending.name}"
                } catch (_: Exception) {
                    "保存失败，请检查空间或重新选择位置；所选位置可能留有未完成文件"
                } finally {
                    pending.file.delete()
                }
                runOnUiThread {
                    downloadBusy = false
                    Toast.makeText(applicationContext, message, Toast.LENGTH_LONG).show()
                }
            }
            return
        }
        if (requestCode == REQUEST_FILE_CHOOSER) {
            val result = if (resultCode == RESULT_OK) {
                WebChromeClient.FileChooserParams.parseResult(resultCode, data)
            } else {
                null
            }
            fileChooserCallback?.onReceiveValue(result)
            fileChooserCallback = null
            return
        }
        super.onActivityResult(requestCode, resultCode, data)
    }

    override fun onDestroy() {
        releaseVoiceRecorder(deleteFile = true)
        fileChooserCallback?.onReceiveValue(null)
        fileChooserCallback = null
        if (!isChangingConfigurations) pendingDownload?.file?.delete()
        super.onDestroy()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        pendingDownload?.let {
            outState.putString("download_cache", it.file.name)
            outState.putString("download_name", it.name)
            outState.putString("download_mime", it.mime)
        }
        super.onSaveInstanceState(outState)
    }

    private fun configureWebView() {
        CookieManager.getInstance().setAcceptCookie(true)
        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            mediaPlaybackRequiresUserGesture = false
            mixedContentMode = android.webkit.WebSettings.MIXED_CONTENT_NEVER_ALLOW
            userAgentString = "$userAgentString TechHubAndroid/0.2.4 TechHubDownload/1 TechHubVoice/1"
        }
        WebView.setWebContentsDebuggingEnabled(false)
        webView.addJavascriptInterface(VoiceBridge(), "TechHubRecorder")
        webView.setDownloadListener { url, _, _, _, _ -> beginAttachmentDownload(url) }
        webView.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView?, newProgress: Int) {
                pageProgress.progress = newProgress
                pageProgress.visibility = if (newProgress in 1..99) View.VISIBLE else View.GONE
            }

            override fun onShowFileChooser(
                webView: WebView?,
                callback: ValueCallback<Array<Uri>>?,
                fileChooserParams: WebChromeClient.FileChooserParams?,
            ): Boolean {
                callback ?: return false
                fileChooserCallback?.onReceiveValue(null)
                fileChooserCallback = callback

                val pickerIntent = runCatching {
                    fileChooserParams?.createIntent()
                }.getOrNull() ?: Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type = "*/*"
                }

                return try {
                    startActivityForResult(
                        Intent.createChooser(pickerIntent, "选择图片或文件"),
                        REQUEST_FILE_CHOOSER,
                    )
                    true
                } catch (_: ActivityNotFoundException) {
                    fileChooserCallback?.onReceiveValue(null)
                    fileChooserCallback = null
                    Toast.makeText(this@MainActivity, "手机上没有可用的文件选择器", Toast.LENGTH_LONG).show()
                    false
                }
            }
        }
        webView.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                voicePage = null
                releaseVoiceRecorder(deleteFile = true)
                statusText.setText(R.string.status_connecting)
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                if (url == null || view?.url != url) return
                val base = VoiceUpload.uiBase(url, HubConfig.candidateUrls(this@MainActivity)) ?: return
                if (voicePage?.base != base) installVoiceBridge(base, url)
                val mode = when (HubConfig.addressMode(this@MainActivity)) {
                    AddressMode.AUTO -> "自动"
                    AddressMode.HOME -> "固定"
                    AddressMode.AWAY -> "固定"
                }
                statusText.text = "已连接 · ${HubConfig.profileLabel(this@MainActivity)} · $mode"
                renderAddressTabs()
            }

            override fun onReceivedError(view: WebView?, request: WebResourceRequest?, error: WebResourceError?) {
                if (request?.isForMainFrame != true) return
                voicePage = null
                releaseVoiceRecorder(deleteFile = true)
                statusText.setText(R.string.status_offline)
                if (HubConfig.addressMode(this@MainActivity) == AddressMode.AUTO && !failoverInProgress) {
                    authenticateAndLoad(force = true)
                }
            }

            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return false
                if (request.isForMainFrame && AttachmentDownload.isAllowed(uri.toString(), configuredHubBases())) {
                    beginAttachmentDownload(uri.toString())
                    return true
                }
                if (isHubUrl(uri)) return false
                if (!request.isForMainFrame || !request.hasGesture() || uri.scheme !in listOf("https", "http")) return true
                return runCatching {
                    startActivity(Intent(Intent.ACTION_VIEW, uri))
                    true
                }.getOrDefault(true)
            }
        }
    }

    // Android exposes a JavascriptInterface to every frame. Give only the verified
    // top-level /ui document a fresh capability, invalidated at each navigation.
    private fun installVoiceBridge(base: String, url: String) {
        val page = VoicePage(base)
        voicePage = page
        webView.evaluateJavascript("""
            (() => {
                if (window !== window.top || location.href !== ${JSONObject.quote(url)}) return;
                const id = "${page.id}", bridge = window.TechHubRecorder;
                window.TechHubVoice = Object.freeze({
                    isAvailable: () => bridge.isAvailable(id),
                    start: () => bridge.start(id),
                    cancel: () => bridge.cancel(id),
                    stopAndSend: (room, to, reply) => bridge.stopAndSend(id, room, to, reply)
                });
            })();
        """.trimIndent(), null)
    }

    private fun approvedPage(id: String): VoicePage? =
        voicePage?.takeIf { it.id == id && it.base in HubConfig.candidateUrls(this) }

    private fun releaseVoiceRecorder(deleteFile: Boolean) {
        synchronized(voiceLock) {
            val rec = voiceRecorder
            voiceRecorder = null
            if (rec != null) {
                runCatching { rec.stop() }
                runCatching { rec.reset() }
                runCatching { rec.release() }
            }
            if (deleteFile) {
                voiceFile?.delete()
                voiceFile = null
            }
        }
    }

    private fun emitVoiceResultToJs(id: String, jsonStr: String) {
        runOnUiThread {
            if (isFinishing || isDestroyed || approvedPage(id) == null) return@runOnUiThread
            val quoted = JSONObject.quote(jsonStr)
            webView.evaluateJavascript("window.__onTechHubVoiceDone && window.__onTechHubVoiceDone($quoted);", null)
        }
    }

    private inner class VoiceBridge {
        @JavascriptInterface
        fun isAvailable(id: String): Boolean = approvedPage(id) != null

        @JavascriptInterface
        fun start(id: String): String {
            if (approvedPage(id) == null) return "forbidden"
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                runOnUiThread {
                    if (approvedPage(id) == null) return@runOnUiThread
                    requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQUEST_RECORD_AUDIO)
                }
                return "permission_requested"
            }
            synchronized(voiceLock) {
                if (approvedPage(id) == null) return "forbidden"
                releaseVoiceRecorder(deleteFile = true)
                return try {
                    val out = File.createTempFile("techhub-voice-", ".m4a", cacheDir)
                    val rec = if (Build.VERSION.SDK_INT >= 31) MediaRecorder(this@MainActivity) else @Suppress("DEPRECATION") MediaRecorder()
                    voiceRecorder = rec
                    voiceFile = out
                    rec.setAudioSource(MediaRecorder.AudioSource.MIC)
                    rec.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
                    rec.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
                    rec.setAudioChannels(1)
                    rec.setAudioSamplingRate(16_000)
                    rec.setAudioEncodingBitRate(32_000)
                    rec.setMaxDuration(120_000)
                    rec.setOutputFile(out.absolutePath)
                    rec.prepare()
                    rec.start()
                    voiceStartElapsedMs = SystemClock.elapsedRealtime()
                    "ok"
                } catch (_: Exception) {
                    releaseVoiceRecorder(deleteFile = true)
                    "recorder_error"
                }
            }
        }

        @JavascriptInterface
        fun cancel(id: String): String {
            if (approvedPage(id) == null) return "forbidden"
            releaseVoiceRecorder(deleteFile = true)
            return "cancelled"
        }

        @JavascriptInterface
        fun stopAndSend(id: String, room: String, toCsv: String, replyTo: String) {
            val page = approvedPage(id) ?: return
            val recorded: File?
            val durationMs: Long
            synchronized(voiceLock) {
                if (approvedPage(id) == null) return
                val rec = voiceRecorder
                voiceRecorder = null
                recorded = voiceFile
                voiceFile = null
                durationMs = (SystemClock.elapsedRealtime() - voiceStartElapsedMs).coerceAtLeast(0L)
                if (rec != null) {
                    runCatching { rec.stop() }
                    runCatching { rec.reset() }
                    runCatching { rec.release() }
                }
            }
            if (recorded == null || !recorded.isFile || recorded.length() <= 0L || durationMs < 400L) {
                recorded?.delete()
                emitVoiceResultToJs(id, JSONObject(mapOf("ok" to false, "error" to "说话时间太短啦")).toString())
                return
            }
            val bases = configuredHubBases()
            val activeBase = page.base
            val cookie = CookieManager.getInstance().getCookie(activeBase).orEmpty()
            thread(name = "techhub-voice-upload") {
                try {
                    val resJson = VoiceUpload.upload(
                        baseUrl = activeBase,
                        configuredBases = bases,
                        cookie = cookie,
                        room = room.ifBlank { "general" },
                        file = recorded,
                        durationMs = durationMs,
                        toCsv = toCsv,
                        replyTo = replyTo,
                    )
                    emitVoiceResultToJs(id, resJson)
                } catch (e: Exception) {
                    val msg = if (e is VoiceUpload.UserFacingException) e.message else "发送失败，请检查网络后重试"
                    emitVoiceResultToJs(id, JSONObject(mapOf("ok" to false, "error" to (msg ?: "发送失败"))).toString())
                } finally {
                    recorded.delete()
                }
            }
        }
    }

    private fun configuredHubBases(): List<String> =
        listOf(HubConfig.homeUrl(this), HubConfig.awayUrl(this)).filter(String::isNotBlank)

    private fun beginAttachmentDownload(url: String) {
        if (downloadBusy) return
        val bases = configuredHubBases()
        if (!AttachmentDownload.isAllowed(url, bases)) {
            Toast.makeText(this, "仅支持下载当前 Hub 的附件；请刷新群聊后重试", Toast.LENGTH_LONG).show()
            return
        }
        val cookie = AttachmentDownload.sessionCookie(CookieManager.getInstance().getCookie(url).orEmpty())
        if (cookie == null) {
            Toast.makeText(this, "登录已失效，请刷新群聊后重试", Toast.LENGTH_LONG).show()
            return
        }
        downloadBusy = true
        Toast.makeText(this, "正在准备附件，完成后请选择保存位置", Toast.LENGTH_SHORT).show()
        thread(name = "techhub-download-attachment") {
            var temporary: File? = null
            try {
                temporary = File.createTempFile("techhub-download-", ".tmp", cacheDir)
                val metadata = AttachmentDownload.fetch(url, bases, cookie, temporary)
                val pending = PendingDownload(
                    temporary,
                    AttachmentDownload.headerName(metadata.contentDisposition)
                        ?: AttachmentDownload.safeName(URLUtil.guessFileName(url, metadata.contentDisposition, metadata.mimeType)),
                    metadata.mimeType,
                )
                runOnUiThread {
                    if (isFinishing || isDestroyed) {
                        pending.file.delete()
                        Toast.makeText(applicationContext, "页面已关闭，请重新点击附件下载", Toast.LENGTH_LONG).show()
                        return@runOnUiThread
                    }
                    pendingDownload = pending
                    try {
                        startActivityForResult(
                            Intent(Intent.ACTION_CREATE_DOCUMENT).apply {
                                addCategory(Intent.CATEGORY_OPENABLE)
                                type = pending.mime
                                putExtra(Intent.EXTRA_TITLE, pending.name)
                            },
                            REQUEST_SAVE_ATTACHMENT,
                        )
                    } catch (_: Exception) {
                        pending.file.delete()
                        pendingDownload = null
                        downloadBusy = false
                        Toast.makeText(this, "无法打开系统保存器，请检查文件应用", Toast.LENGTH_LONG).show()
                    }
                }
            } catch (error: Exception) {
                temporary?.delete()
                runOnUiThread {
                    downloadBusy = false
                    val message = if (error is AttachmentDownload.UserFacingException) error.message
                    else "下载失败，请检查网络后重试"
                    Toast.makeText(applicationContext, message, Toast.LENGTH_LONG).show()
                }
            }
        }
    }

    private fun isHubUrl(uri: Uri): Boolean = HubConfig.candidateUrls(this).any { raw ->
        runCatching {
            val base = URI(raw)
            uri.scheme in listOf("http", "https") && uri.scheme == base.scheme &&
                uri.userInfo == null && uri.host.equals(base.host, ignoreCase = true) &&
                effectivePort(uri.scheme, uri.port) == effectivePort(base.scheme, base.port)
        }.getOrDefault(false)
    }

    private fun effectivePort(scheme: String?, port: Int): Int = when {
        port >= 0 -> port
        scheme.equals("https", true) -> 443
        else -> 80
    }

    private fun authenticateAndLoad(force: Boolean) {
        if (!HubConfig.isReady(this)) return
        if (failoverInProgress && !force) return
        val generation = ++authGeneration
        val candidates = HubConfig.candidateUrls(this)
        if (!force) {
            val cookieBase = candidates.firstOrNull { baseUrl ->
                CookieManager.getInstance().getCookie(baseUrl).orEmpty().contains("techhub_session=")
            }
            if (cookieBase != null) {
                HubConfig.setActiveBaseUrl(this, cookieBase)
                renderAddressTabs()
                webView.loadUrl("$cookieBase/ui")
                return
            }
        }

        val token = HubConfig.token(this) ?: return
        failoverInProgress = true
        statusText.setText(R.string.status_connecting)
        thread(name = "tech-hub-ui-auth") {
            for (baseUrl in candidates) {
                val cookie = runCatching { HubApi.createUiSession(baseUrl, token) }.getOrNull() ?: continue
                if (generation != authGeneration) return@thread
                runOnUiThread {
                    if (generation != authGeneration) return@runOnUiThread
                    HubConfig.setActiveBaseUrl(this, baseUrl)
                    renderAddressTabs()
                    CookieManager.getInstance().setCookie(baseUrl, cookie) {
                        if (generation != authGeneration) return@setCookie
                        CookieManager.getInstance().flush()
                        failoverInProgress = false
                        webView.loadUrl("$baseUrl/ui")
                    }
                }
                return@thread
            }
            runOnUiThread {
                if (generation != authGeneration) return@runOnUiThread
                failoverInProgress = false
                statusText.setText(R.string.status_offline)
                Toast.makeText(this, "家中和外出地址都无法连接，请检查地址、Tailscale 或 Token", Toast.LENGTH_LONG).show()
            }
        }
    }

    private fun selectAddressMode(mode: AddressMode) {
        if (!HubConfig.setAddressMode(this, mode)) {
            val missing = when (mode) {
                AddressMode.HOME -> "请先在设置里填写家中地址"
                AddressMode.AWAY -> "请先在设置里填写外出地址"
                AddressMode.AUTO -> "请先在设置里填写至少一个地址"
            }
            Toast.makeText(this, missing, Toast.LENGTH_SHORT).show()
            showSettingsDialog(required = false)
            return
        }

        renderAddressTabs()
        statusText.text = when (mode) {
            AddressMode.AUTO -> "正在自动选择地址…"
            AddressMode.HOME -> "正在切换到 Home…"
            AddressMode.AWAY -> "正在切换到 Outside…"
        }
        webView.stopLoading()
        UnreadPollingService.start(this)
        authenticateAndLoad(force = true)
    }

    private fun renderAddressTabs() {
        val mode = HubConfig.addressMode(this)
        val home = HubConfig.homeUrl(this)
        val away = HubConfig.awayUrl(this)
        val active = HubConfig.activeBaseUrl(this)

        autoAddressTab.isEnabled = home.isNotBlank() || away.isNotBlank()
        homeAddressTab.isEnabled = home.isNotBlank()
        awayAddressTab.isEnabled = away.isNotBlank()

        autoAddressTab.isActivated = mode == AddressMode.AUTO
        homeAddressTab.isActivated = mode == AddressMode.HOME
        awayAddressTab.isActivated = mode == AddressMode.AWAY

        autoAddressTab.isSelected = false
        homeAddressTab.isSelected = home.isNotBlank() && active == home
        awayAddressTab.isSelected = away.isNotBlank() && active == away

        val raised = 4f * resources.displayMetrics.density
        autoAddressTab.elevation = if (autoAddressTab.isSelected) raised else 0f
        homeAddressTab.elevation = if (homeAddressTab.isSelected) raised else 0f
        awayAddressTab.elevation = if (awayAddressTab.isSelected) raised else 0f

        autoAddressTab.contentDescription = if (mode == AddressMode.AUTO) "自动切换已开启" else "开启自动切换"
        homeAddressTab.contentDescription = if (homeAddressTab.isSelected) "当前连接家中地址" else "切换到家中地址"
        awayAddressTab.contentDescription = if (awayAddressTab.isSelected) "当前连接外出地址" else "切换到外出地址"
    }

    private fun showSettingsDialog(required: Boolean) {
        val view = layoutInflater.inflate(R.layout.dialog_settings, null)
        val homeInput = view.findViewById<EditText>(R.id.homeUrlInput)
        val awayInput = view.findViewById<EditText>(R.id.awayUrlInput)
        val tokenInput = view.findViewById<EditText>(R.id.tokenInput)
        val modeSpinner = view.findViewById<Spinner>(R.id.modeSpinner)
        val intervalSpinner = view.findViewById<Spinner>(R.id.intervalSpinner)
        val startOnBoot = view.findViewById<CheckBox>(R.id.startOnBootCheck)
        homeInput.setText(HubConfig.homeUrl(this))
        awayInput.setText(HubConfig.awayUrl(this))
        tokenInput.setText(HubConfig.token(this).orEmpty())

        val modeLabels = listOf("自动切换（推荐）", "固定家中地址", "固定外出地址")
        modeSpinner.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, modeLabels)
        modeSpinner.setSelection(HubConfig.addressMode(this).ordinal)
        val intervalLabels = listOf("1 分钟", "2 分钟（推荐）", "3 分钟")
        intervalSpinner.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, intervalLabels)
        intervalSpinner.setSelection((HubConfig.intervalMinutes(this) - 1L).toInt())
        startOnBoot.isChecked = HubConfig.startOnBoot(this)

        val dialog = AlertDialog.Builder(this)
            .setTitle("连接 tech-hub")
            .setView(view)
            .setCancelable(!required)
            .setNegativeButton(if (required) null else "取消", null)
            .setPositiveButton("保存", null)
            .create()
        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val token = tokenInput.text.toString()
                try {
                    require(token.isNotBlank()) { "Token 不能为空" }
                    val profilesChanged = HubConfig.saveProfiles(
                        this,
                        homeInput.text.toString(),
                        awayInput.text.toString(),
                        AddressMode.entries[modeSpinner.selectedItemPosition],
                        token,
                        intervalSpinner.selectedItemPosition + 1L,
                        startOnBoot.isChecked,
                    )
                    if (profilesChanged) CookieManager.getInstance().flush()
                    renderAddressTabs()
                    UnreadPollingService.start(this)
                    authenticateAndLoad(force = true)
                    dialog.dismiss()
                } catch (error: Exception) {
                    homeInput.error = error.message ?: "配置无效"
                }
            }
        }
        dialog.show()
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_NOTIFICATIONS)
        }
    }

    companion object {
        const val EXTRA_OPEN_CHAT = "open_chat"
        private const val REQUEST_NOTIFICATIONS = 7120
        private const val REQUEST_FILE_CHOOSER = 7121
        private const val REQUEST_SAVE_ATTACHMENT = 7122
        private const val REQUEST_RECORD_AUDIO = 7123
    }
}
