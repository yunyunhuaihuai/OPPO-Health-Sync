package com.fengxiang.healthbridge.ui

import android.content.Intent
import android.os.Bundle
import android.view.View
import androidx.appcompat.app.AppCompatActivity
import androidx.health.connect.client.HealthConnectFeatures
import androidx.health.connect.client.PermissionController
import androidx.lifecycle.lifecycleScope
import com.fengxiang.healthbridge.BuildConfig
import com.fengxiang.healthbridge.data.SyncDatabase
import com.fengxiang.healthbridge.databinding.ActivityMainBinding
import com.fengxiang.healthbridge.health.HealthConnectReader
import com.fengxiang.healthbridge.health.HealthConnectSpec
import com.fengxiang.healthbridge.network.WebDavResult
import com.fengxiang.healthbridge.network.WebDavUploader
import com.fengxiang.healthbridge.security.CredentialStore
import com.fengxiang.healthbridge.sync.SyncEngine
import com.fengxiang.healthbridge.sync.SyncScheduler
import com.fengxiang.healthbridge.strength.StrengthService
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private lateinit var store: CredentialStore
    private lateinit var db: SyncDatabase
    private lateinit var reader: HealthConnectReader
    private lateinit var engine: SyncEngine

    private val cstFmt = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss").withZone(ZoneId.of("Asia/Shanghai"))

    private val requestPermissionsLauncher =
        registerForActivityResult(PermissionController.createRequestPermissionResultContract()) { granted ->
            binding.tvActionResult.text = "权限请求已返回：已授予 ${granted.size} 项权限"
            db.addLog("INFO", "perm", "用户更新 Health Connect 权限，当前授权数=${granted.size}")
            lifecycleScope.launch {
                if (granted.isNotEmpty()) {
                    binding.tvActionResult.text = "正在探测 Health Connect 实际数据..."
                    val report = withContext(Dispatchers.IO) { engine.runProbeOnly() }
                    binding.tvActionResult.text =
                        "探测完成：授权 ${report.grantedPermissionCount} 项，最近7天心率点 ${report.hrDensity.totalSamples} 个（点击“查看同步记录与探测报告”查看完整中文报告）"
                }
                refreshStatus()
            }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        store = CredentialStore(this)
        db = SyncDatabase(this)
        reader = HealthConnectReader(this)
        engine = SyncEngine(this)

        binding.tvSubtitle.text = "HealthBridge v${BuildConfig.VERSION_NAME} · 仅只读同步至个人 HTTPS WebDAV"

        binding.btnSyncNow.setOnClickListener { triggerManualSync() }
        val prefs = getSharedPreferences("oppo_strength", MODE_PRIVATE)
        binding.autoStrength.isChecked = prefs.getBoolean("auto",false)
        fun requestService() {
            android.app.AlertDialog.Builder(this)
                .setTitle("需要本人开启无障碍服务")
                .setMessage("请在系统设置中开启“健康同步 · OPPO 力量详情”，返回后再选择补采或自动采集。只读取 OPPO 历史训练组次，沿用个人服务器上传设置。")
                .setPositiveButton("前往设置") { _, _ -> startActivity(Intent(android.provider.Settings.ACTION_ACCESSIBILITY_SETTINGS)) }
                .setNegativeButton("取消",null).show()
        }
        binding.autoStrength.setOnClickListener {
            if (binding.autoStrength.isChecked && StrengthService.current == null) {
                binding.autoStrength.isChecked=false
                requestService()
            }
            prefs.edit().putBoolean("auto",binding.autoStrength.isChecked).apply()
        }
        binding.btnStrength.setOnClickListener {
            val service = StrengthService.current
            val launch = packageManager.getLaunchIntentForPackage("com.heytap.health")
            when {
                service == null -> requestService()
                launch == null -> binding.strengthStatus.text="未找到 OPPO 健康"
                else -> {
                    service.begin()
                    startActivity(launch)
                }
            }
        }
        binding.btnStrengthStop.setOnClickListener {
            binding.autoStrength.isChecked=false
            prefs.edit().putBoolean("auto",false).apply()
            StrengthService.current?.stopCapture()
            binding.strengthStatus.text="已停止。已入队的数据保留。"
        }
        binding.btnCheckPermissions.setOnClickListener { triggerPermissionCheck() }
        binding.btnTestServer.setOnClickListener { triggerServerTest() }
        binding.btnViewLogs.setOnClickListener {
            startActivity(Intent(this, SyncLogActivity::class.java))
        }
        binding.btnSettings.setOnClickListener {
            startActivity(Intent(this, SettingsActivity::class.java))
        }
    }

    override fun onResume() {
        super.onResume()
        val prefs = getSharedPreferences("oppo_strength", MODE_PRIVATE)
        binding.autoStrength.isChecked=prefs.getBoolean("auto",false)
        binding.strengthStatus.text=(if (StrengthService.current==null) "无障碍未连接。" else "无障碍已连接。") +
            prefs.getString("status","主动补采会在前台翻页，请保持解锁。自动模式只读打开的详情。")
        refreshStatus()
    }

    private fun fmtMs(ms: Long): String =
        if (ms <= 0L) "暂无" else cstFmt.format(Instant.ofEpochMilli(ms))

    private fun featureText(featureStatus: Int, granted: Boolean): String = when {
        granted -> "支持且已授权"
        featureStatus == HealthConnectFeatures.FEATURE_STATUS_AVAILABLE -> "系统支持（未授权）"
        else -> "当前系统不支持"
    }

    private fun refreshStatus() {
        lifecycleScope.launch {
            val caps = withContext(Dispatchers.IO) { reader.inspectCapabilities() }
            val enabledKeys = store.enabledDataTypes
            val grantedDataCount = HealthConnectSpec.ENTRIES.count {
                it.key in enabledKeys && it.permission in caps.grantedPermissions
            }
            val pendingQueued = withContext(Dispatchers.IO) { db.countPendingUpload() }
            val pendingTotal = withContext(Dispatchers.IO) { db.countUnconfirmed() }
            val lastRead = db.getStateLong(SyncDatabase.KEY_LAST_READ_MS)
            val lastUpload = db.getStateLong(SyncDatabase.KEY_LAST_UPLOAD_MS)
            val lastConfirm = db.getStateLong(SyncDatabase.KEY_LAST_SERVER_CONFIRM_MS)
            val latestData = db.getStateLong(SyncDatabase.KEY_LATEST_HEALTH_DATA_MS)
            val lastRecs = db.getStateInt(SyncDatabase.KEY_LAST_SYNC_RECORDS)
            val lastSamples = db.getStateInt(SyncDatabase.KEY_LAST_SYNC_SAMPLES)
            val lastBytes = db.getStateLong(SyncDatabase.KEY_LAST_SYNC_BYTES)
            val lastDur = db.getStateLong(SyncDatabase.KEY_LAST_SYNC_DURATION_MS)
            val lastErr = db.getState(SyncDatabase.KEY_LAST_ERROR).orEmpty()
            val wdStatus = db.getState(SyncDatabase.KEY_LAST_WEBDAV_STATUS)
                ?: if (store.hasPassword()) "已配置（待测试）" else "未设置密码"

            val intervalLabel = if (!store.autoSyncEnabled || store.syncIntervalMinutes <= 0) {
                "已关闭（仅手动）"
            } else {
                "已开启（每 ${store.syncIntervalMinutes} 分钟）"
            }

            val sb = StringBuilder()
            sb.appendLine("Health Connect 状态：${caps.sdkStatusLabel}")
            sb.appendLine("已授权数据类型：$grantedDataCount / ${enabledKeys.size} 项")
            sb.appendLine("后台读取权限：${featureText(caps.bgReadFeatureStatus, caps.bgReadGranted)}")
            sb.appendLine("历史读取权限：${featureText(caps.historyReadFeatureStatus, caps.historyReadGranted)}")
            sb.appendLine("WebDAV 状态：$wdStatus（${store.webdavUrl}）")
            sb.appendLine("自动同步：$intervalLabel")
            sb.appendLine("最近成功读取：${fmtMs(lastRead)}")
            sb.appendLine("最近成功上传：${fmtMs(lastUpload)}")
            sb.appendLine("服务器确认入库：${fmtMs(lastConfirm)}")
            sb.appendLine("最新健康数据时间：${fmtMs(latestData)}")
            sb.appendLine("待上传 / 待确认批次：$pendingQueued 批待传 / $pendingTotal 批待确认")
            sb.append("最近一次同步：记录 $lastRecs 条，采样点 $lastSamples 个，上传 $lastBytes B，耗时 ${lastDur} ms")

            binding.tvStatusSummary.text = sb.toString()

            if (lastErr.isNotBlank()) {
                binding.cardError.visibility = View.VISIBLE
                binding.tvError.text = "当前提示 / 错误：$lastErr"
            } else {
                binding.cardError.visibility = View.GONE
            }
        }
    }

    private fun triggerPermissionCheck() {
        lifecycleScope.launch {
            val caps = withContext(Dispatchers.IO) { reader.inspectCapabilities() }
            if (!caps.sdkAvailable) {
                binding.tvActionResult.text = "Health Connect 不可用：${caps.sdkStatusLabel}"
                return@launch
            }
            val needed = reader.buildRequestPermissions(caps, store.enabledDataTypes)
            val missing = needed - caps.grantedPermissions
            if (missing.isEmpty()) {
                binding.tvActionResult.text = "全部所选权限已授予，正在刷新数据探测..."
                val report = withContext(Dispatchers.IO) { engine.runProbeOnly() }
                binding.tvActionResult.text = "全部权限已就绪（${report.grantedPermissionCount} 项），心率采样点 ${report.hrDensity.totalSamples} 个"
                refreshStatus()
            } else {
                requestPermissionsLauncher.launch(needed)
            }
        }
    }

    private fun triggerServerTest() {
        val pw = store.getPassword()
        if (pw.isNullOrEmpty()) {
            binding.tvActionResult.text = "请先进入“设置”填写 WebDAV 密码"
            return
        }
        binding.btnTestServer.isEnabled = false
        binding.tvActionResult.text = "正在测试 HTTPS WebDAV 连接..."
        lifecycleScope.launch {
            val res = withContext(Dispatchers.IO) {
                WebDavUploader(store.webdavUrl, store.webdavUsername, pw).testConnection()
            }
            when (res) {
                is WebDavResult.Success -> {
                    db.setStateMulti(
                        mapOf(
                            SyncDatabase.KEY_LAST_WEBDAV_STATUS to "正常",
                            SyncDatabase.KEY_AUTH_ERROR_PAUSED to "false",
                            SyncDatabase.KEY_LAST_ERROR to ""
                        )
                    )
                    db.addLog("INFO", "test", res.value)
                    binding.tvActionResult.text = res.value
                }
                is WebDavResult.AuthError -> {
                    db.setState(SyncDatabase.KEY_LAST_WEBDAV_STATUS, "认证失败")
                    db.setState(SyncDatabase.KEY_LAST_ERROR, res.message)
                    binding.tvActionResult.text = res.message
                }
                is WebDavResult.ConfigError -> {
                    db.setState(SyncDatabase.KEY_LAST_WEBDAV_STATUS, "配置错误")
                    db.setState(SyncDatabase.KEY_LAST_ERROR, res.message)
                    binding.tvActionResult.text = res.message
                }
                is WebDavResult.TransientError -> {
                    db.setState(SyncDatabase.KEY_LAST_WEBDAV_STATUS, "连接异常")
                    db.setState(SyncDatabase.KEY_LAST_ERROR, res.message)
                    binding.tvActionResult.text = res.message
                }
            }
            binding.btnTestServer.isEnabled = true
            refreshStatus()
        }
    }

    private fun triggerManualSync() {
        binding.btnSyncNow.isEnabled = false
        binding.tvActionResult.text = "正在读取 Health Connect 并同步..."
        lifecycleScope.launch {
            val outcome = withContext(Dispatchers.IO) {
                engine.runSync(isManual = true, includeProbe = false)
            }
            if (store.autoSyncEnabled && store.syncIntervalMinutes > 0) {
                SyncScheduler.schedulePeriodic(this@MainActivity, store)
            }
            binding.tvActionResult.text = outcome.summary
            binding.btnSyncNow.isEnabled = true
            refreshStatus()
        }
    }
}
