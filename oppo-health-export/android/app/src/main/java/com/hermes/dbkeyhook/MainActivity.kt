package com.hermes.dbkeyhook

import android.app.Activity
import android.content.Intent
import android.graphics.Color as AndroidColor
import android.os.Bundle
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.Crossfade
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.rounded.DriveFileMove
import androidx.compose.material.icons.rounded.BrightnessAuto
import androidx.compose.material.icons.rounded.CheckCircle
import androidx.compose.material.icons.rounded.Close
import androidx.compose.material.icons.rounded.CloudSync
import androidx.compose.material.icons.rounded.DarkMode
import androidx.compose.material.icons.rounded.Download
import androidx.compose.material.icons.rounded.ErrorOutline
import androidx.compose.material.icons.rounded.ExpandLess
import androidx.compose.material.icons.rounded.ExpandMore
import androidx.compose.material.icons.rounded.FolderZip
import androidx.compose.material.icons.rounded.Key
import androidx.compose.material.icons.rounded.LightMode
import androidx.compose.material.icons.rounded.Link
import androidx.compose.material.icons.rounded.Lock
import androidx.compose.material.icons.rounded.MonitorHeart
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material.icons.rounded.RestartAlt
import androidx.compose.material.icons.rounded.Schedule
import androidx.compose.material.icons.rounded.Shield
import androidx.compose.material.icons.rounded.Sync
import androidx.compose.material.icons.rounded.Tune
import androidx.compose.material.icons.rounded.Visibility
import androidx.compose.material.icons.rounded.VisibilityOff
import androidx.compose.material.icons.rounded.VpnKey
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.view.WindowCompat
import com.hermes.dbkeyhook.hc.HealthConnectTabContent
import com.hermes.dbkeyhook.hc.SyncEngine
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File

private const val PUBLIC_EXPORT_BASE = "/sdcard/Download/oppo_health_export"
private const val CACHE_EXPORT_BASE = "/data/data/com.heytap.health/cache/${ExportWorker.LOCAL_EXPORT_DIR_NAME}"
private const val PRIVATE_CONFIG_PATH = "/data/data/com.heytap.health/files/${ExportWorker.PRIVATE_CONFIG_FILE}"
private val RUN_ID_REGEX = Regex("^\\d{8}_\\d{6}$")

data class SyncProgressInfo(
    val state: String,       // waiting | running | done | up_to_date | error
    val mode: String,        // cloud | local
    val percent: Int,
    val phase: String,
    val currentTable: String,
    val tablesDone: Int,
    val tablesTotal: Int,
    val rows: Long,
    val chunks: Int,
    val startedMs: Long,
    val updatedMs: Long,
)

data class ReadyMarker(
    val runId: String,
    val exportedTables: Int,
    val totalTables: Int,
    val totalRows: Long,
    val failedTables: Int,
    val rangeLabel: String,
)

data class CollectResult(
    val ok: Boolean,
    val runId: String? = null,
    val destDir: String? = null,
    val message: String = "",
    val summaryPreview: String = "",
)

data class UiConfig(
    val localOnly: Boolean,
    val autoSync: Boolean,
    val syncIntervalHours: Int,
    val range: Int,
    val url: String,
    val urlExternal: String,
    val urlTailscale: String,
    val token: String,
)

// ── Luxury Monochrome + Emerald Vitality Palette ─────────────────────────────

@Immutable
data class StudioPalette(
    val isDark: Boolean,
    val bg: Color,
    val surface: Color,
    val surfaceElevated: Color,
    val track: Color,
    val border: Color,
    val divider: Color,
    val textPrimary: Color,
    val textSecondary: Color,
    val textMuted: Color,
    val ctaContainer: Color,
    val ctaContent: Color,
    val secondaryContainer: Color,
    val secondaryContent: Color,
    val accent: Color,
    val accentSoft: Color,
    val accentCyan: Color,
    val warn: Color,
    val warnSoft: Color,
    val danger: Color,
    val dangerSoft: Color,
)

private val DarkStudioPalette = StudioPalette(
    isDark = true,
    bg = Color(0xFF0A0D12),
    surface = Color(0xFF121720),
    surfaceElevated = Color(0xFF19212E),
    track = Color(0xFF0D1118),
    border = Color(0xFF202938),
    divider = Color(0xFF1B2330),
    textPrimary = Color(0xFFF3F6FA),
    textSecondary = Color(0xFF94A3B8),
    textMuted = Color(0xFF64748B),
    ctaContainer = Color(0xFFF3F6FA),
    ctaContent = Color(0xFF0A0D12),
    secondaryContainer = Color(0xFF171E2A),
    secondaryContent = Color(0xFFE2E8F0),
    accent = Color(0xFF34D399),
    accentSoft = Color(0x1F34D399),
    accentCyan = Color(0xFF38BDF8),
    warn = Color(0xFFF59E0B),
    warnSoft = Color(0x1FF59E0B),
    danger = Color(0xFFF87171),
    dangerSoft = Color(0x1FF87171),
)

private val LightStudioPalette = StudioPalette(
    isDark = false,
    bg = Color(0xFFF5F6F8),
    surface = Color(0xFFFFFFFF),
    surfaceElevated = Color(0xFFFFFFFF),
    track = Color(0xFFEBEEF3),
    border = Color(0xFFE2E7EF),
    divider = Color(0xFFECEFF4),
    textPrimary = Color(0xFF0F172A),
    textSecondary = Color(0xFF475569),
    textMuted = Color(0xFF8A96A8),
    ctaContainer = Color(0xFF0F172A),
    ctaContent = Color(0xFFFFFFFF),
    secondaryContainer = Color(0xFFF1F4F8),
    secondaryContent = Color(0xFF1E293B),
    accent = Color(0xFF059669),
    accentSoft = Color(0x17059669),
    accentCyan = Color(0xFF0284C7),
    warn = Color(0xFFD97706),
    warnSoft = Color(0x17D97706),
    danger = Color(0xFFDC2626),
    dangerSoft = Color(0x17DC2626),
)

class MainActivity : ComponentActivity() {
    private val refreshTick = mutableStateOf(0)
    @Volatile
    private var watcherToken = 0L
    private val restartInFlight = java.util.concurrent.atomic.AtomicBoolean(false)

    override fun onResume() {
        super.onResume()
        refreshTick.value = refreshTick.value + 1
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.statusBarColor = AndroidColor.TRANSPARENT
        window.navigationBarColor = AndroidColor.TRANSPARENT

        val prefs = getSharedPreferences("dbkey_config", MODE_PRIVATE)
        setContent {
            val systemDark = isSystemInDarkTheme()
            var themePref by remember { mutableStateOf(prefs.getString("theme_mode_v2", "system") ?: "system") }
            val isDark = when (themePref) {
                "dark" -> true
                "light" -> false
                else -> systemDark
            }
            val palette = if (isDark) DarkStudioPalette else LightStudioPalette

            val view = LocalView.current
            SideEffect {
                val w = (view.context as? Activity)?.window ?: return@SideEffect
                val ctrl = WindowCompat.getInsetsController(w, view)
                ctrl.isAppearanceLightStatusBars = !isDark
                ctrl.isAppearanceLightNavigationBars = !isDark
            }

            val m3Scheme = if (isDark) {
                darkColorScheme(
                    primary = palette.accent,
                    onPrimary = Color(0xFF062319),
                    background = palette.bg,
                    surface = palette.surface,
                    onBackground = palette.textPrimary,
                    onSurface = palette.textPrimary,
                    outline = palette.border,
                )
            } else {
                lightColorScheme(
                    primary = palette.accent,
                    onPrimary = Color.White,
                    background = palette.bg,
                    surface = palette.surface,
                    onBackground = palette.textPrimary,
                    onSurface = palette.textPrimary,
                    outline = palette.border,
                )
            }

            MaterialTheme(colorScheme = m3Scheme) {
                HealthSyncScreen(
                    palette = palette,
                    themeMode = themePref,
                    prefs = prefs,
                    refreshTick = refreshTick.value,
                    onCycleTheme = {
                        val next = when (themePref) {
                            "system" -> "light"
                            "light" -> "dark"
                            else -> "system"
                        }
                        themePref = next
                        prefs.edit().putString("theme_mode_v2", next).apply()
                    },
                    onSave = { cfg, bumpNonce ->
                        val ok = saveConfig(prefs, cfg, bumpNonce = bumpNonce)
                        if (!bumpNonce || !ok) {
                            Toast.makeText(
                                this,
                                if (ok) "配置已安全保存"
                                else "配置已存本地，但 Root 写入失败（请在 KernelSU 授权）",
                                Toast.LENGTH_SHORT
                            ).show()
                        }
                        ok
                    },
                    onRestartAndExport = { cfg, onCollected, onRestartDone ->
                        if (!restartInFlight.compareAndSet(false, true)) {
                            onRestartDone()
                            return@HealthSyncScreen
                        }
                        val myToken = System.currentTimeMillis()
                        watcherToken = myToken
                        Thread {
                            try {
                                saveConfig(prefs, cfg, bumpNonce = true)
                                val prevRunId = if (cfg.localOnly) readLatestReadyMarker()?.runId else null
                                try {
                                    RootShell.exec("am force-stop com.heytap.health", timeoutMs = 10_000L)
                                    Thread.sleep(1200)
                                } catch (_: Throwable) {}

                                // 1) 优先静默在后台拉起 :SportDaemonService（不跳转界面！）
                                val hasValidKey = readLastKey() != null
                                var silentAlive = false
                                if (hasValidKey) {
                                    try {
                                        RootShell.exec(
                                            "am startservice -n com.heytap.health/com.oplus.health.apiprovider.host.SportSmService >/dev/null 2>&1 || " +
                                                "content call --uri content://com.heytap.health.apiprovider.authorities:SportDaemonService --method ping >/dev/null 2>&1 || true",
                                            timeoutMs = 10_000L,
                                        )
                                        Thread.sleep(2200)
                                        val (pc, pout) = RootShell.exec("pidof com.heytap.health:SportDaemonService 2>/dev/null", timeoutMs = 8_000L)
                                        silentAlive = (pc == 0 && pout.trim().isNotEmpty())
                                    } catch (_: Throwable) {}
                                }

                                if (silentAlive) {
                                    runOnUiThread {
                                        Toast.makeText(this, "已在后台静默重启守护进程，开始同步…", Toast.LENGTH_SHORT).show()
                                    }
                                    if (cfg.localOnly) {
                                        pollAndCollectNewExport(prefs, prevRunId, myToken, onCollected)
                                    }
                                } else {
                                    // 2) 首次提取密钥或静默拉起受限时：短暂唤起 OPPO 健康后自动跳回 Health Sync
                                    try {
                                        val intent = packageManager.getLaunchIntentForPackage("com.heytap.health")
                                        if (intent != null) {
                                            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                                            startActivity(intent)
                                            Thread.sleep(2000)
                                            // Android 15 禁止后台进程直接 startActivity（静默拦截且不抛异常），直接通过 RootShell 切回 Health Sync
                                            RootShell.exec("am start -n com.hermes.dbkeyhook/.MainActivity --activity-reorder-to-front >/dev/null 2>&1", timeoutMs = 8_000L)
                                            if (cfg.localOnly) {
                                                pollAndCollectNewExport(prefs, prevRunId, myToken, onCollected)
                                            }
                                        } else {
                                            runOnUiThread { Toast.makeText(this, "未检测到 OPPO 健康应用", Toast.LENGTH_SHORT).show() }
                                        }
                                    } catch (t: Throwable) {
                                        runOnUiThread { Toast.makeText(this, "拉起失败: ${t.message}", Toast.LENGTH_SHORT).show() }
                                    }
                                }
                            } finally {
                                restartInFlight.set(false)
                                runOnUiThread { onRestartDone() }
                            }
                        }.start()
                    },
                    onCollectLocal = { force, onDone ->
                        Thread {
                            val res = collectLatestExportViaRoot(prefs, force = force)
                            runOnUiThread { onDone(res) }
                        }.start()
                    },
                )
            }
        }
    }

    private fun pollAndCollectNewExport(
        prefs: android.content.SharedPreferences,
        prevRunId: String?,
        myToken: Long,
        onCollected: (CollectResult) -> Unit,
    ) {
        for (i in 0 until 60) {
            try { Thread.sleep(3000) } catch (_: InterruptedException) { return }
            if (watcherToken != myToken) return
            val marker = readLatestReadyMarker() ?: continue
            if (marker.runId != prevRunId) {
                val res = collectLatestExportViaRoot(prefs, force = true)
                runOnUiThread {
                    if (res.ok) Toast.makeText(this, "已导出至 ${res.destDir}", Toast.LENGTH_LONG).show()
                    onCollected(res)
                }
                return
            }
        }
    }

    private fun saveConfig(
        prefs: android.content.SharedPreferences,
        cfg: UiConfig,
        bumpNonce: Boolean,
    ): Boolean {
        val nextNonce = if (bumpNonce) System.currentTimeMillis() else prefs.getLong("sync_nonce", 0L)
        prefs.edit()
            .putBoolean("local_only", cfg.localOnly)
            .putBoolean("auto_sync", cfg.autoSync)
            .putInt("sync_interval_hours", cfg.syncIntervalHours)
            .putLong("sync_nonce", nextNonce)
            .putInt("range", cfg.range)
            .putString("url", cfg.url)
            .putString("url_external", cfg.urlExternal)
            .putString("url_tailscale", cfg.urlTailscale)
            .putString("token", cfg.token)
            .putLong("updated_at", System.currentTimeMillis())
            .commit()
        return writeSharedConfig(cfg, nextNonce)
    }

    private fun writeSharedConfig(cfg: UiConfig, syncNonce: Long): Boolean {
        val xml = "<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\" ?>\n" +
            "<map>\n" +
            "    <boolean name=\"local_only\" value=\"${cfg.localOnly}\" />\n" +
            "    <boolean name=\"auto_sync\" value=\"${cfg.autoSync}\" />\n" +
            "    <int name=\"sync_interval_hours\" value=\"${cfg.syncIntervalHours}\" />\n" +
            "    <long name=\"sync_nonce\" value=\"$syncNonce\" />\n" +
            "    <int name=\"range\" value=\"${cfg.range}\" />\n" +
            "    <string name=\"url\">${escapeXml(cfg.url)}</string>\n" +
            "    <string name=\"url_external\">${escapeXml(cfg.urlExternal)}</string>\n" +
            "    <string name=\"url_tailscale\">${escapeXml(cfg.urlTailscale)}</string>\n" +
            "    <string name=\"token\">${escapeXml(cfg.token)}</string>\n" +
            "</map>\n"
        return try {
            val b64 = android.util.Base64.encodeToString(xml.toByteArray(Charsets.UTF_8), android.util.Base64.NO_WRAP)
            // 使用常驻 RootShell（su -M 进入全局 mount namespace），
            // 同步设置属主 + SELinux context + 0600 私有权限，并清理旧 /data/local/tmp 明文配置
            val cmd = "mkdir -p /data/data/com.heytap.health/files && " +
                "echo '$b64' | base64 -d > $PRIVATE_CONFIG_PATH && " +
                "OWN=\$(stat -c '%u:%g' /data/data/com.heytap.health/files) && " +
                "CTX=\$(stat -c '%C' /data/data/com.heytap.health/files) && " +
                "chown \$OWN $PRIVATE_CONFIG_PATH && " +
                "chcon \"\$CTX\" $PRIVATE_CONFIG_PATH && " +
                "chmod 600 $PRIVATE_CONFIG_PATH && " +
                "rm -f /data/local/tmp/dbkey_config.xml"
            val (rc, err) = RootShell.exec(cmd, timeoutMs = 15_000L)
            if (rc != 0) {
                android.util.Log.e("DBKeyHook-UI", "writeSharedConfig rc=$rc err=$err")
            }
            rc == 0
        } catch (e: Throwable) {
            android.util.Log.e("DBKeyHook-UI", "RootShell unavailable: ${e.message}")
            false
        }
    }

    private fun escapeXml(s: String): String = s
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\"", "&quot;")
        .replace("'", "&apos;")
}

// ── Custom Vector Brand Emblem (Pure ECG Heartbeat Curve, No Shield) ─────────

@Composable
private fun HealthSyncBrandMark(modifier: Modifier = Modifier) {
    Canvas(modifier = modifier) {
        val w = size.width
        val h = size.height
        val cr = w * 0.28f

        // Obsidian precision squircle backdrop
        drawRoundRect(
            brush = Brush.linearGradient(
                colors = listOf(Color(0xFF1A2535), Color(0xFF0C121B)),
                start = Offset(0f, 0f),
                end = Offset(w, h),
            ),
            cornerRadius = CornerRadius(cr, cr),
        )
        // Subtle radial emerald aura
        drawCircle(
            brush = Brush.radialGradient(
                colors = listOf(Color(0x4510B981), Color.Transparent),
                center = Offset(w * 0.5f, h * 0.52f),
                radius = w * 0.50f,
            ),
            radius = w * 0.50f,
            center = Offset(w * 0.5f, h * 0.52f),
        )
        // Hairline metallic rim
        drawRoundRect(
            color = Color(0x2EFFFFFF),
            cornerRadius = CornerRadius(cr, cr),
            style = Stroke(width = w * 0.025f),
        )

        // Pure luminous ECG heartbeat curve
        val pulse = Path().apply {
            moveTo(w * 0.16f, h * 0.53f)
            lineTo(w * 0.32f, h * 0.53f)
            lineTo(w * 0.39f, h * 0.36f)
            lineTo(w * 0.475f, h * 0.72f)
            lineTo(w * 0.56f, h * 0.28f)
            lineTo(w * 0.635f, h * 0.53f)
            lineTo(w * 0.84f, h * 0.53f)
        }
        drawPath(
            path = pulse,
            color = Color(0x3834D399),
            style = Stroke(width = w * 0.15f, cap = StrokeCap.Round, join = StrokeJoin.Round),
        )
        drawPath(
            path = pulse,
            brush = Brush.horizontalGradient(
                colors = listOf(Color(0xFF38BDF8), Color(0xFF34D399), Color(0xFFA7F3D0)),
                startX = w * 0.16f,
                endX = w * 0.84f,
            ),
            style = Stroke(width = w * 0.078f, cap = StrokeCap.Round, join = StrokeJoin.Round),
        )
        drawCircle(
            color = Color(0xFFD1FAE5),
            radius = w * 0.036f,
            center = Offset(w * 0.84f, h * 0.53f),
        )
    }
}

// ── Main Screen ──────────────────────────────────────────────────────────────

@Composable
fun HealthSyncScreen(
    palette: StudioPalette,
    themeMode: String,
    prefs: android.content.SharedPreferences,
    refreshTick: Int,
    onCycleTheme: () -> Unit,
    onSave: (UiConfig, Boolean) -> Boolean,
    onRestartAndExport: (UiConfig, (CollectResult) -> Unit, () -> Unit) -> Unit,
    onCollectLocal: (Boolean, (CollectResult) -> Unit) -> Unit,
) {
    var localOnly by remember { mutableStateOf(prefs.getBoolean("local_only", false)) }
    var activeChannel by remember { mutableStateOf(prefs.getInt("active_channel_tab", 0)) } // 0 = Health Connect, 1 = OPPO 加密库
    var autoSync by remember { mutableStateOf(prefs.getBoolean("auto_sync", true)) }
    var syncInterval by remember { mutableStateOf(prefs.getInt("sync_interval_hours", 6)) }
    var rangeIdx by remember { mutableStateOf(prefs.getInt("range", 2)) }
    var url by remember { mutableStateOf(prefs.getString("url", "") ?: "") }
    var urlExternal by remember { mutableStateOf(prefs.getString("url_external", "") ?: "") }
    var urlTs by remember { mutableStateOf(prefs.getString("url_tailscale", "") ?: "") }
    var token by remember { mutableStateOf(prefs.getString("token", "") ?: "") }
    var showToken by remember { mutableStateOf(false) }
    var showAdvanced by remember { mutableStateOf(false) }

    var feedbackMsg by remember { mutableStateOf("") }
    var feedbackIsError by remember { mutableStateOf(false) }
    var rootGranted by remember { mutableStateOf(false) }
    var lastKey by remember { mutableStateOf<String?>(null) }
    var lastHttpSync by remember { mutableStateOf("") }
    var lastExportDir by remember { mutableStateOf(prefs.getString("last_local_export_dir", "") ?: "") }
    var lastSummary by remember { mutableStateOf(prefs.getString("last_local_export_summary", "") ?: "") }
    var collecting by remember { mutableStateOf(false) }
    var restarting by remember { mutableStateOf(false) }

    // Live Sync Progress State (OPPO tab)
    var progressInfo by remember { mutableStateOf<SyncProgressInfo?>(null) }
    var pollActive by remember { mutableStateOf(false) }
    var pollTriggerMs by remember { mutableStateOf(0L) }

    // Unified One-Tap Dual-Source Sync State (HC + OPPO)
    val context = LocalContext.current
    val dualScope = rememberCoroutineScope()
    var hcInnerRefreshTick by remember { mutableStateOf(0) }
    var dualVisible by remember { mutableStateOf(false) }
    var dualRunning by remember { mutableStateOf(false) }
    var dualHcState by remember { mutableStateOf("idle") }      // idle | running | done | error
    var dualHcPct by remember { mutableStateOf(0) }
    var dualHcPhase by remember { mutableStateOf("") }
    var dualOppoState by remember { mutableStateOf("idle") }    // idle | running | done | up_to_date | skipped | error
    var dualOppoPct by remember { mutableStateOf(0) }
    var dualOppoPhase by remember { mutableStateOf("") }

    val rangeLabels = listOf("7 天", "30 天", "90 天", "全量")
    val intervals = listOf(2, 6, 12, 24)

    val animatedBg by animateColorAsState(palette.bg, tween(260), label = "bg")

    fun currentCfg() = UiConfig(
        localOnly = localOnly,
        autoSync = autoSync,
        syncIntervalHours = syncInterval,
        range = rangeIdx,
        url = url.trim(),
        urlExternal = urlExternal.trim(),
        urlTailscale = urlTs.trim(),
        token = token.trim(),
    )

    val oppoBusy = dualRunning || pollActive || restarting
    val anySyncBusy = dualRunning || pollActive || restarting

    fun refreshTelemetry() {
        dualScope.launch {
            val batch = withContext(Dispatchers.IO) {
                RootShell.readTelemetryBatch(
                    progressPath = "/data/data/com.heytap.health/cache/${ExportWorker.SYNC_PROGRESS_FILE}",
                    lastHttpPath = "/data/data/com.heytap.health/cache/${ExportWorker.LAST_HTTP_SYNC_FILE}",
                    keyCachePath = "/data/data/com.heytap.health/cache/dbkey_result.txt",
                )
            }
            rootGranted = batch.rootGranted
            lastKey = readLastKeyFromLocalOrText(batch.keyText)
            lastHttpSync = parseLastHttpSyncSummary(batch.lastHttpText)
            val p = parseSyncProgress(batch.progressText)
            if (p != null) {
                val ageMs = System.currentTimeMillis() - p.updatedMs
                if (p.state == "running" && ageMs < 120_000L) {
                    progressInfo = p
                    if (!pollActive && !dualRunning) {
                        pollTriggerMs = p.startedMs
                        pollActive = true
                    }
                } else if (progressInfo == null && ageMs < 300_000L) {
                    progressInfo = p
                }
            }
        }
    }

    fun startProgressTracking(mode: String, waitingHint: String) {
        val now = System.currentTimeMillis()
        pollTriggerMs = now
        feedbackMsg = ""
        progressInfo = SyncProgressInfo(
            state = "waiting",
            mode = mode,
            percent = 0,
            phase = waitingHint,
            currentTable = "",
            tablesDone = 0,
            tablesTotal = 0,
            rows = 0L,
            chunks = 0,
            startedMs = now,
            updatedMs = now,
        )
        pollActive = true
    }

    fun launchOneTapDualSync() {
        if (anySyncBusy) return
        val cfg = currentCfg()
        val triggerMs = System.currentTimeMillis()
        dualVisible = true
        dualRunning = true
        dualHcState = "running"
        dualHcPct = 5
        dualHcPhase = "正在启动 Health Connect 同步…"
        dualOppoState = "running"
        dualOppoPct = 5
        dualOppoPhase = "正在通知 OPPO 守护进程…"

        // 1) Health Connect 通道（在本应用进程内隔离运行）
        val hcJob = dualScope.launch {
            val outcome = withContext(Dispatchers.IO) {
                SyncEngine(context).runSync(isManual = true) { pct, msg ->
                    dualScope.launch(Dispatchers.Main) {
                        dualHcPct = pct
                        dualHcPhase = msg
                    }
                }
            }
            dualHcPct = 100
            dualHcState = if (outcome.success) "done" else "error"
            dualHcPhase = outcome.summary
            hcInnerRefreshTick++
        }

        // 2) OPPO 加密库通道（通过 0600 私有配置 sync_nonce 唤醒 :SportDaemonService 独立进程）
        val oppoJob = dualScope.launch {
            if (cfg.localOnly) {
                dualOppoPct = 100
                dualOppoState = "skipped"
                dualOppoPhase = "当前为仅本地离线模式，已跳过云端上传"
                return@launch
            }
            if (cfg.url.isEmpty() && cfg.urlExternal.isEmpty() && cfg.urlTailscale.isEmpty()) {
                dualOppoPct = 100
                dualOppoState = "error"
                dualOppoPhase = "未配置 OPPO 服务端上传地址"
                return@launch
            }
            val savedOk = withContext(Dispatchers.IO) { onSave(cfg, true) }
            if (!savedOk) {
                dualOppoPct = 100
                dualOppoState = "error"
                dualOppoPhase = "Root 写入配置失败（请检查 KernelSU 授权）"
                return@launch
            }
            dualOppoPct = 10
            dualOppoPhase = "已下发增量同步指令，等待守护进程响应…"
            for (tick in 0 until 60) {
                delay(2000L)
                val snap = withContext(Dispatchers.IO) { readSyncProgress() }
                if (snap != null && snap.updatedMs >= triggerMs - 2000L) {
                    progressInfo = snap
                    dualOppoPct = snap.percent.coerceIn(10, 100)
                    dualOppoPhase = snap.phase
                    if (snap.state == "done" || snap.state == "up_to_date" || snap.state == "error") {
                        dualOppoPct = 100
                        dualOppoState = snap.state
                        return@launch
                    }
                } else if (tick == 6) {
                    dualOppoPhase = "等待 OPPO 健康守护进程响应…（如久未开始可切到 OPPO 页点强杀重启）"
                }
            }
            dualOppoPct = 100
            dualOppoState = "error"
            dualOppoPhase = "等待超时：请确认 OPPO 健康后台运行正常"
        }

        dualScope.launch {
            hcJob.join()
            oppoJob.join()
            dualRunning = false
            refreshTelemetry()
            hcInnerRefreshTick++
        }
    }

    // Background polling loop for real-time progress bar (runs on Dispatchers.IO via persistent RootShell)
    LaunchedEffect(pollActive, pollTriggerMs) {
        if (!pollActive) return@LaunchedEffect
        val triggerTs = pollTriggerMs
        for (tick in 0 until 60) {
            delay(2000L)
            val snap = withContext(Dispatchers.IO) { readSyncProgress() }
            if (snap != null && snap.updatedMs >= triggerTs - 2000L) {
                progressInfo = snap
                if (snap.state == "done" || snap.state == "up_to_date" || snap.state == "error") {
                    pollActive = false
                    refreshTelemetry()
                    return@LaunchedEffect
                }
            } else if (tick == 6) {
                progressInfo = progressInfo?.copy(
                    phase = "等待 OPPO 健康守护进程响应…（如长时间未开始可点「强杀重启 OPPO 健康并同步」）"
                )
            }
        }
        if (progressInfo?.state == "waiting" || progressInfo?.state == "running") {
            progressInfo = progressInfo?.copy(
                state = "error",
                percent = 100,
                phase = "等待超时：请检查 OPPO 健康后台权限或点击「强杀重启 OPPO 健康并同步」",
            )
        }
        pollActive = false
    }

    LaunchedEffect(refreshTick) {
        refreshTelemetry()
        if (localOnly && !collecting) {
            onCollectLocal(false) { res ->
                if (res.ok && !res.destDir.isNullOrEmpty()) {
                    lastExportDir = res.destDir
                    if (res.summaryPreview.isNotEmpty()) lastSummary = res.summaryPreview
                    feedbackIsError = false
                    feedbackMsg = "已自动收集至 ${res.destDir}"
                }
            }
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(animatedBg)
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .statusBarsPadding()
                .navigationBarsPadding()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 20.dp, vertical = 18.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp),
        ) {
            // ── 1. Top Brand Header ─────────────────────────────────────────
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                Row(
                    modifier = Modifier.weight(1f),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(12.dp),
                ) {
                    HealthSyncBrandMark(modifier = Modifier.size(40.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            Text(
                                text = "Health Sync",
                                color = palette.textPrimary,
                                fontSize = 20.sp,
                                fontWeight = FontWeight.SemiBold,
                                letterSpacing = (-0.4).sp,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                            )
                            Surface(
                                color = palette.track,
                                shape = RoundedCornerShape(6.dp),
                                border = BorderStroke(1.dp, palette.border),
                            ) {
                                Text(
                                    text = "v6.0.3",
                                    color = palette.textSecondary,
                                    fontSize = 10.sp,
                                    fontWeight = FontWeight.Medium,
                                    fontFamily = FontFamily.Monospace,
                                    maxLines = 1,
                                    softWrap = false,
                                    modifier = Modifier.padding(horizontal = 5.dp, vertical = 2.dp),
                                )
                            }
                        }
                        Text(
                            text = "双源健康自动同步",
                            color = palette.textMuted,
                            fontSize = 12.sp,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    }
                }

                // 3-State Theme Switcher Pill (自动 / 浅色 / 深色) — compact, never wraps
                val themeIcon = when (themeMode) {
                    "light" -> Icons.Rounded.LightMode
                    "dark" -> Icons.Rounded.DarkMode
                    else -> Icons.Rounded.BrightnessAuto
                }
                val themeLabel = when (themeMode) {
                    "light" -> "浅色"
                    "dark" -> "深色"
                    else -> "自动"
                }
                Surface(
                    onClick = onCycleTheme,
                    color = palette.surface,
                    shape = RoundedCornerShape(18.dp),
                    border = BorderStroke(1.dp, palette.border),
                    modifier = Modifier.height(34.dp),
                ) {
                    Row(
                        modifier = Modifier.padding(horizontal = 10.dp),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(4.dp),
                    ) {
                        Icon(
                            imageVector = themeIcon,
                            contentDescription = "切换深浅模式",
                            tint = palette.textPrimary,
                            modifier = Modifier.size(15.dp),
                        )
                        Text(
                            text = themeLabel,
                            color = palette.textSecondary,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Medium,
                            maxLines = 1,
                            softWrap = false,
                        )
                    }
                }
            }

            // ── 1.2 One-Tap Dual-Source Sync Hero Card (一键同步全部 + 实时双通道进度条) ──
            OneTapDualSyncCard(
                palette = palette,
                visible = dualVisible,
                running = dualRunning,
                buttonEnabled = !anySyncBusy,
                hcState = dualHcState,
                hcPct = dualHcPct,
                hcPhase = dualHcPhase,
                oppoState = dualOppoState,
                oppoPct = dualOppoPct,
                oppoPhase = dualOppoPhase,
                onSyncAll = { launchOneTapDualSync() },
                onDismiss = { if (!dualRunning) dualVisible = false },
            )

            // ── 1.5 Top-Level Dual-Channel Switcher ──
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(16.dp))
                    .background(palette.surface)
                    .border(1.dp, palette.border, RoundedCornerShape(16.dp))
                    .padding(4.dp),
                horizontalArrangement = Arrangement.spacedBy(4.dp),
            ) {
                SegmentOption(
                    modifier = Modifier.weight(1f),
                    palette = palette,
                    selected = activeChannel == 0,
                    icon = Icons.Rounded.MonitorHeart,
                    title = "Health Connect",
                    onClick = {
                        activeChannel = 0
                        prefs.edit().putInt("active_channel_tab", 0).apply()
                    },
                )
                SegmentOption(
                    modifier = Modifier.weight(1f),
                    palette = palette,
                    selected = activeChannel == 1,
                    icon = Icons.Rounded.CloudSync,
                    title = "OPPO 加密库",
                    onClick = {
                        activeChannel = 1
                        prefs.edit().putInt("active_channel_tab", 1).apply()
                    },
                )
            }

            Crossfade(
                targetState = activeChannel,
                animationSpec = tween(200),
                label = "channelTab",
            ) { tab ->
                Column(verticalArrangement = Arrangement.spacedBy(16.dp)) {
                    if (tab == 0) {
                        HealthConnectTabContent(palette = palette, refreshTick = refreshTick + hcInnerRefreshTick)
                    } else {
            // ── 2. System Telemetry Card (OPPO) ─────────────────────────────
            StudioCard(palette) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(IntrinsicSize.Min),
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    TelemetryPill(
                        modifier = Modifier
                            .weight(1f)
                            .fillMaxHeight(),
                        palette = palette,
                        icon = Icons.Rounded.Shield,
                        label = "Root 权限",
                        value = if (rootGranted) "已授权" else "未授权",
                        dotColor = if (rootGranted) palette.accent else palette.danger,
                        softBg = if (rootGranted) palette.accentSoft else palette.dangerSoft,
                    )
                    TelemetryPill(
                        modifier = Modifier
                            .weight(1f)
                            .fillMaxHeight(),
                        palette = palette,
                        icon = Icons.Rounded.VpnKey,
                        label = "主库密钥",
                        value = if (lastKey != null) "已就绪 (${lastKey!!.length}位)" else "等待提取",
                        dotColor = if (lastKey != null) palette.accent else palette.warn,
                        softBg = if (lastKey != null) palette.accentSoft else palette.warnSoft,
                    )
                }

                HorizontalDivider(color = palette.divider, thickness = 1.dp)

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween,
                ) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = "最近云端同步",
                            color = palette.textMuted,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Medium,
                        )
                        Spacer(Modifier.height(2.dp))
                        Text(
                            text = lastHttpSync.ifEmpty { "暂无云端增量同步记录" },
                            color = if (lastHttpSync.isNotEmpty()) palette.textPrimary else palette.textSecondary,
                            fontSize = 12.sp,
                            fontFamily = FontFamily.Monospace,
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis,
                        )
                    }
                    IconButton(
                        onClick = { refreshTelemetry() },
                        modifier = Modifier.size(34.dp),
                    ) {
                        Icon(
                            imageVector = Icons.Rounded.Refresh,
                            contentDescription = "刷新状态",
                            tint = palette.textSecondary,
                            modifier = Modifier.size(18.dp),
                        )
                    }
                }
            }

            // ── 3. Mode Segmented Control & Primary Actions Card ────────────
            StudioCard(palette) {
                Text(
                    text = "工作模式",
                    color = palette.textMuted,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.SemiBold,
                    letterSpacing = 0.6.sp,
                )

                // Sliding-pill style Segmented Control (Mutually exclusive, zero ambiguity)
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .background(palette.track)
                        .border(1.dp, palette.border, RoundedCornerShape(14.dp))
                        .padding(4.dp),
                    horizontalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    SegmentOption(
                        modifier = Modifier.weight(1f),
                        palette = palette,
                        selected = !localOnly,
                        icon = Icons.Rounded.CloudSync,
                        title = "自动增量上传",
                        onClick = { localOnly = false },
                    )
                    SegmentOption(
                        modifier = Modifier.weight(1f),
                        palette = palette,
                        selected = localOnly,
                        icon = Icons.Rounded.FolderZip,
                        title = "仅本地离线导出",
                        onClick = { localOnly = true },
                    )
                }

                Text(
                    text = if (!localOnly) {
                        "按服务端水位流式 GZIP 分块上传新增记录，自动归档并同步至 Google Drive。"
                    } else {
                        "完全离线模式，不访问服务器，导出至手机 $PUBLIC_EXPORT_BASE/ 目录。"
                    },
                    color = palette.textSecondary,
                    fontSize = 12.sp,
                    lineHeight = 17.sp,
                )

                Spacer(Modifier.height(2.dp))

                if (!localOnly) {
                    OutlinedButton(
                        enabled = !oppoBusy,
                        onClick = {
                            val cfg = currentCfg()
                            if (cfg.url.isEmpty() && cfg.urlExternal.isEmpty() && cfg.urlTailscale.isEmpty()) {
                                feedbackIsError = true
                                feedbackMsg = "请先在下方「服务端上传地址」填入完整 URL（灰色文字仅为示例占位）"
                                return@OutlinedButton
                            }
                            startProgressTracking("cloud", "正在下发免重启同步指令，等待守护进程启动…")
                            dualScope.launch {
                                val ok = withContext(Dispatchers.IO) { onSave(cfg, true) }
                                if (!ok) {
                                    pollActive = false
                                    progressInfo = null
                                    feedbackIsError = true
                                    feedbackMsg = "Root 写入失败，请先在 KernelSU 中授予本应用超级用户权限"
                                }
                            }
                        },
                        shape = RoundedCornerShape(14.dp),
                        border = BorderStroke(1.dp, palette.accent.copy(alpha = 0.45f)),
                        colors = ButtonDefaults.outlinedButtonColors(
                            containerColor = palette.accentSoft,
                            contentColor = palette.accent,
                        ),
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(48.dp),
                    ) {
                        Icon(Icons.Rounded.Sync, contentDescription = null, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.width(8.dp))
                        Text(
                            if (oppoBusy) "正在同步 OPPO 加密库…" else "仅同步 OPPO 加密库",
                            fontSize = 14.sp,
                            fontWeight = FontWeight.SemiBold,
                            maxLines = 1,
                            softWrap = false,
                        )
                    }

                    OutlinedButton(
                        enabled = !oppoBusy,
                        onClick = {
                            val cfg = currentCfg()
                            if (cfg.url.isEmpty() && cfg.urlExternal.isEmpty() && cfg.urlTailscale.isEmpty()) {
                                feedbackIsError = true
                                feedbackMsg = "请先在下方「服务端上传地址」填入完整 URL（灰色文字仅为示例占位）"
                                return@OutlinedButton
                            }
                            restarting = true
                            startProgressTracking("cloud", "正在重启 OPPO 健康，守护进程就绪后开始增量同步…")
                            onRestartAndExport(cfg, {}) { restarting = false }
                        },
                        shape = RoundedCornerShape(14.dp),
                        border = BorderStroke(1.dp, palette.border),
                        colors = ButtonDefaults.outlinedButtonColors(
                            containerColor = palette.secondaryContainer,
                            contentColor = palette.secondaryContent,
                        ),
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(46.dp),
                    ) {
                        Icon(Icons.Rounded.RestartAlt, contentDescription = null, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.width(8.dp))
                        Text(
                            if (restarting) "正在重启 OPPO 健康…" else if (oppoBusy) "同步进行中，请稍候…" else "强杀重启 OPPO 健康并同步",
                            fontSize = 13.sp,
                            fontWeight = FontWeight.Medium,
                        )
                    }
                } else {
                    Button(
                        enabled = !oppoBusy,
                        onClick = {
                            restarting = true
                            startProgressTracking("local", "正在重启 OPPO 健康并启动离线导出…")
                            onRestartAndExport(currentCfg(), { res ->
                                refreshTelemetry()
                                if (res.ok && !res.destDir.isNullOrEmpty()) {
                                    lastExportDir = res.destDir
                                    lastSummary = res.summaryPreview
                                    feedbackIsError = false
                                    feedbackMsg = "本地导出已落盘：${res.destDir}"
                                }
                            }) { restarting = false }
                        },
                        shape = RoundedCornerShape(14.dp),
                        colors = ButtonDefaults.buttonColors(
                            containerColor = palette.ctaContainer,
                            contentColor = palette.ctaContent,
                        ),
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(52.dp),
                    ) {
                        Icon(Icons.Rounded.Download, contentDescription = null, modifier = Modifier.size(19.dp))
                        Spacer(Modifier.width(8.dp))
                        Text("立即离线导出到本地", fontSize = 15.sp, fontWeight = FontWeight.SemiBold)
                    }

                    OutlinedButton(
                        enabled = !collecting,
                        onClick = {
                            collecting = true
                            onCollectLocal(true) { res ->
                                collecting = false
                                if (res.ok && !res.destDir.isNullOrEmpty()) {
                                    lastExportDir = res.destDir
                                    lastSummary = res.summaryPreview
                                    feedbackIsError = false
                                    feedbackMsg = "已收集至 ${res.destDir}"
                                } else {
                                    feedbackIsError = true
                                    feedbackMsg = res.message
                                }
                            }
                        },
                        shape = RoundedCornerShape(14.dp),
                        border = BorderStroke(1.dp, palette.border),
                        colors = ButtonDefaults.outlinedButtonColors(
                            containerColor = palette.secondaryContainer,
                            contentColor = palette.secondaryContent,
                        ),
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(46.dp),
                    ) {
                        Icon(Icons.AutoMirrored.Rounded.DriveFileMove, contentDescription = null, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.width(8.dp))
                        Text(
                            if (collecting) "正在收集…" else "手动收集至 Download 目录",
                            fontSize = 13.sp,
                            fontWeight = FontWeight.Medium,
                        )
                    }
                }

                // ── Live Sync Progress Panel ────────────────────────────────
                AnimatedVisibility(
                    visible = progressInfo != null,
                    enter = fadeIn() + expandVertically(),
                    exit = fadeOut() + shrinkVertically(),
                ) {
                    progressInfo?.let { info ->
                        SyncProgressPanel(palette = palette, info = info)
                    }
                }

                AnimatedVisibility(
                    visible = feedbackMsg.isNotEmpty(),
                    enter = fadeIn() + expandVertically(),
                    exit = fadeOut() + shrinkVertically(),
                ) {
                    Surface(
                        color = if (feedbackIsError) palette.dangerSoft else palette.accentSoft,
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(
                            text = feedbackMsg,
                            color = if (feedbackIsError) palette.danger else palette.accent,
                            fontSize = 12.sp,
                            lineHeight = 17.sp,
                            modifier = Modifier.padding(horizontal = 12.dp, vertical = 9.dp),
                        )
                    }
                }
            }

            // ── 4. Contextual Configuration Card ────────────────────────────
            if (!localOnly) {
                StudioCard(palette) {
                    // Schedule Header
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween,
                    ) {
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(10.dp),
                            modifier = Modifier.weight(1f),
                        ) {
                            Icon(
                                Icons.Rounded.Schedule,
                                contentDescription = null,
                                tint = palette.accent,
                                modifier = Modifier.size(19.dp),
                            )
                            Column {
                                Text(
                                    text = "无人值守定时同步",
                                    color = palette.textPrimary,
                                    fontSize = 14.sp,
                                    fontWeight = FontWeight.SemiBold,
                                )
                                Text(
                                    text = "后台守护进程按周期自动增量上报",
                                    color = palette.textMuted,
                                    fontSize = 11.sp,
                                )
                            }
                        }
                        Switch(
                            checked = autoSync,
                            onCheckedChange = { autoSync = it },
                            colors = SwitchDefaults.colors(
                                checkedThumbColor = Color.White,
                                checkedTrackColor = palette.accent,
                                uncheckedThumbColor = palette.textMuted,
                                uncheckedTrackColor = palette.track,
                                uncheckedBorderColor = palette.border,
                            ),
                        )
                    }

                    AnimatedVisibility(visible = autoSync) {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .padding(top = 4.dp),
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            intervals.forEach { h ->
                                ChoicePill(
                                    modifier = Modifier.weight(1f),
                                    palette = palette,
                                    selected = syncInterval == h,
                                    label = "${h}h",
                                    onClick = { syncInterval = h },
                                )
                            }
                        }
                    }

                    HorizontalDivider(color = palette.divider, thickness = 1.dp)

                    // Server URL Field
                    FieldLabel(palette, "服务端上传地址")
                    StudioTextField(
                        palette = palette,
                        value = url,
                        onValueChange = { url = it },
                        placeholder = "请填写 https://.../oppo/api/upload",
                        leadingIcon = Icons.Rounded.Link,
                    )

                    // Masked Token Field
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween,
                    ) {
                        FieldLabel(palette, "Bearer Token")
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(4.dp),
                        ) {
                            Icon(
                                Icons.Rounded.Lock,
                                contentDescription = null,
                                tint = palette.accent,
                                modifier = Modifier.size(12.dp),
                            )
                            Text(
                                text = if (token.isNotBlank()) "0600 私有存储 · ${token.trim().length} 位" else "0600 私有存储",
                                color = palette.textMuted,
                                fontSize = 11.sp,
                            )
                        }
                    }
                    StudioTextField(
                        palette = palette,
                        value = token,
                        onValueChange = { token = it },
                        placeholder = "粘贴 64 位同步令牌（默认掩码隐藏）",
                        leadingIcon = Icons.Rounded.Key,
                        visualTransformation = if (showToken) VisualTransformation.None else PasswordVisualTransformation(),
                        trailingIcon = {
                            IconButton(onClick = { showToken = !showToken }) {
                                Icon(
                                    imageVector = if (showToken) Icons.Rounded.VisibilityOff else Icons.Rounded.Visibility,
                                    contentDescription = if (showToken) "隐藏令牌" else "显示令牌",
                                    tint = palette.textSecondary,
                                    modifier = Modifier.size(19.dp),
                                )
                            }
                        },
                    )

                    HorizontalDivider(color = palette.divider, thickness = 1.dp)

                    // Collapsible Advanced Settings
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clip(RoundedCornerShape(10.dp))
                            .clickable(
                                interactionSource = remember { MutableInteractionSource() },
                                indication = null,
                            ) { showAdvanced = !showAdvanced }
                            .padding(vertical = 4.dp),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween,
                    ) {
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Icon(
                                Icons.Rounded.Tune,
                                contentDescription = null,
                                tint = palette.textSecondary,
                                modifier = Modifier.size(17.dp),
                            )
                            Text(
                                text = "高级选项（首次窗口与备用地址）",
                                color = palette.textSecondary,
                                fontSize = 13.sp,
                                fontWeight = FontWeight.Medium,
                            )
                        }
                        Icon(
                            imageVector = if (showAdvanced) Icons.Rounded.ExpandLess else Icons.Rounded.ExpandMore,
                            contentDescription = null,
                            tint = palette.textMuted,
                            modifier = Modifier.size(20.dp),
                        )
                    }

                    AnimatedVisibility(visible = showAdvanced) {
                        Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                            FieldLabel(palette, "首次无水位回溯窗口")
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                            ) {
                                rangeLabels.forEachIndexed { idx, label ->
                                    ChoicePill(
                                        modifier = Modifier.weight(1f),
                                        palette = palette,
                                        selected = rangeIdx == idx,
                                        label = label,
                                        onClick = { rangeIdx = idx },
                                    )
                                }
                            }
                            FieldLabel(palette, "备用外网地址（可选）")
                            StudioTextField(
                                palette = palette,
                                value = urlExternal,
                                onValueChange = { urlExternal = it },
                                placeholder = "留空即可",
                                leadingIcon = Icons.Rounded.Link,
                            )
                            FieldLabel(palette, "Tailscale 地址（可选）")
                            StudioTextField(
                                palette = palette,
                                value = urlTs,
                                onValueChange = { urlTs = it },
                                placeholder = "留空即可",
                                leadingIcon = Icons.Rounded.Link,
                            )
                        }
                    }

                    Spacer(Modifier.height(2.dp))

                    OutlinedButton(
                        onClick = {
                            val ok = onSave(currentCfg(), false)
                            feedbackIsError = !ok
                            feedbackMsg = if (ok) "配置已安全保存至宿主私有目录 (0600)" else "Root 写入失败"
                            refreshTelemetry()
                        },
                        shape = RoundedCornerShape(14.dp),
                        border = BorderStroke(1.dp, palette.accent.copy(alpha = 0.45f)),
                        colors = ButtonDefaults.outlinedButtonColors(
                            containerColor = palette.accentSoft,
                            contentColor = palette.accent,
                        ),
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(48.dp),
                    ) {
                        Icon(Icons.Rounded.CheckCircle, contentDescription = null, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.width(8.dp))
                        Text("保存配置", fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
                    }
                }
            } else {
                // Local Offline Export Configuration Card
                StudioCard(palette) {
                    FieldLabel(palette, "离线导出时间范围")
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        rangeLabels.forEachIndexed { idx, label ->
                            ChoicePill(
                                modifier = Modifier.weight(1f),
                                palette = palette,
                                selected = rangeIdx == idx,
                                label = label,
                                onClick = { rangeIdx = idx },
                            )
                        }
                    }

                    if (lastExportDir.isNotEmpty()) {
                        HorizontalDivider(color = palette.divider, thickness = 1.dp)
                        Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            Text(
                                text = "最近离线导出目录",
                                color = palette.textMuted,
                                fontSize = 11.sp,
                                fontWeight = FontWeight.Medium,
                            )
                            Text(
                                text = lastExportDir,
                                color = palette.textPrimary,
                                fontSize = 12.sp,
                                fontFamily = FontFamily.Monospace,
                            )
                            if (lastSummary.isNotEmpty()) {
                                Text(
                                    text = lastSummary,
                                    color = palette.textSecondary,
                                    fontSize = 11.sp,
                                    fontFamily = FontFamily.Monospace,
                                )
                            }
                        }
                    }

                    OutlinedButton(
                        onClick = {
                            val ok = onSave(currentCfg(), false)
                            feedbackIsError = !ok
                            feedbackMsg = if (ok) "离线导出配置已保存" else "Root 写入失败"
                            refreshTelemetry()
                        },
                        shape = RoundedCornerShape(14.dp),
                        border = BorderStroke(1.dp, palette.accent.copy(alpha = 0.45f)),
                        colors = ButtonDefaults.outlinedButtonColors(
                            containerColor = palette.accentSoft,
                            contentColor = palette.accent,
                        ),
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(48.dp),
                    ) {
                        Icon(Icons.Rounded.CheckCircle, contentDescription = null, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.width(8.dp))
                        Text("保存配置", fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
                    }
                }
            }

                    }
                }
            } // end Crossfade channelTab

            // Minimal Footer
            Text(
                text = "双源进程隔离 · Health Connect (2h) + OPPO 加密库 (6h)",
                color = palette.textMuted,
                fontSize = 11.sp,
                modifier = Modifier
                    .align(Alignment.CenterHorizontally)
                    .padding(top = 4.dp, bottom = 12.dp),
            )
        }
    }
}

// ── Reusable High-Craft Components ───────────────────────────────────────────

@Composable
private fun OneTapDualSyncCard(
    palette: StudioPalette,
    visible: Boolean,
    running: Boolean,
    buttonEnabled: Boolean,
    hcState: String,
    hcPct: Int,
    hcPhase: String,
    oppoState: String,
    oppoPct: Int,
    oppoPhase: String,
    onSyncAll: () -> Unit,
    onDismiss: () -> Unit,
) {
    val totalPct = ((hcPct.coerceIn(0, 100) + oppoPct.coerceIn(0, 100)) / 2).coerceIn(0, 100)
    val animTotal by animateFloatAsState(totalPct / 100f, tween(300), label = "dualTotalPct")
    val hasError = !running && (hcState == "error" || oppoState == "error")
    val allOk = !running && visible && !hasError

    val spinAngle = if (running) {
        val inf = rememberInfiniteTransition(label = "dualSpin")
        inf.animateFloat(
            initialValue = 0f,
            targetValue = 360f,
            animationSpec = infiniteRepeatable(tween(1100, easing = LinearEasing), RepeatMode.Restart),
            label = "spinAngle",
        ).value
    } else 0f

    StudioCard(palette) {
        Button(
            enabled = buttonEnabled,
            onClick = onSyncAll,
            shape = RoundedCornerShape(14.dp),
            contentPadding = PaddingValues(horizontal = 16.dp, vertical = 12.dp),
            colors = ButtonDefaults.buttonColors(
                containerColor = palette.ctaContainer,
                contentColor = palette.ctaContent,
                disabledContainerColor = palette.ctaContainer.copy(alpha = 0.72f),
                disabledContentColor = palette.ctaContent.copy(alpha = 0.85f),
            ),
            modifier = Modifier
                .fillMaxWidth()
                .height(50.dp),
        ) {
            Icon(
                imageVector = Icons.Rounded.Sync,
                contentDescription = null,
                modifier = Modifier
                    .size(19.dp)
                    .rotate(spinAngle),
            )
            Spacer(Modifier.width(8.dp))
            Text(
                text = if (running) "正在同步全部数据 · $totalPct%" else "一键同步全部数据",
                fontSize = 15.sp,
                fontWeight = FontWeight.SemiBold,
                maxLines = 1,
                softWrap = false,
                overflow = TextOverflow.Ellipsis,
            )
        }

        AnimatedVisibility(
            visible = visible,
            enter = fadeIn() + expandVertically(),
            exit = fadeOut() + shrinkVertically(),
        ) {
            Surface(
                color = palette.track,
                shape = RoundedCornerShape(14.dp),
                border = BorderStroke(
                    1.dp,
                    when {
                        hasError -> palette.danger.copy(alpha = 0.45f)
                        allOk -> palette.accent.copy(alpha = 0.45f)
                        else -> palette.border
                    },
                ),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Column(
                    modifier = Modifier.padding(14.dp),
                    verticalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    // Overall progress header
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween,
                    ) {
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            when {
                                allOk -> Icon(Icons.Rounded.CheckCircle, null, tint = palette.accent, modifier = Modifier.size(16.dp))
                                hasError -> Icon(Icons.Rounded.ErrorOutline, null, tint = palette.danger, modifier = Modifier.size(16.dp))
                                else -> Box(Modifier.size(8.dp).clip(CircleShape).background(palette.accent))
                            }
                            Text(
                                text = when {
                                    running -> "双源并行同步中"
                                    allOk -> "双源同步已完成"
                                    else -> "部分通道异常"
                                },
                                color = if (hasError) palette.danger else if (allOk) palette.accent else palette.textPrimary,
                                fontSize = 12.sp,
                                fontWeight = FontWeight.SemiBold,
                            )
                        }
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            Text(
                                text = "$totalPct%",
                                color = if (hasError) palette.danger else palette.textPrimary,
                                fontSize = 13.sp,
                                fontWeight = FontWeight.SemiBold,
                                fontFamily = FontFamily.Monospace,
                            )
                            if (!running) {
                                IconButton(
                                    onClick = onDismiss,
                                    modifier = Modifier.size(22.dp),
                                ) {
                                    Icon(
                                        imageVector = Icons.Rounded.Close,
                                        contentDescription = "收起进度",
                                        tint = palette.textMuted,
                                        modifier = Modifier.size(15.dp),
                                    )
                                }
                            }
                        }
                    }

                    // Combined progress bar
                    LinearProgressIndicator(
                        progress = { animTotal },
                        color = if (hasError) palette.danger else palette.accent,
                        trackColor = palette.border,
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(7.dp)
                            .clip(RoundedCornerShape(4.dp)),
                    )

                    HorizontalDivider(color = palette.divider, thickness = 1.dp)

                    // Sub-channel 1: Health Connect
                    DualChannelSubRow(
                        palette = palette,
                        title = "Health Connect",
                        state = hcState,
                        pct = hcPct,
                        phase = hcPhase,
                    )

                    // Sub-channel 2: OPPO 加密库
                    DualChannelSubRow(
                        palette = palette,
                        title = "OPPO 加密库",
                        state = oppoState,
                        pct = oppoPct,
                        phase = oppoPhase,
                    )
                }
            }
        }
    }
}

@Composable
private fun DualChannelSubRow(
    palette: StudioPalette,
    title: String,
    state: String,
    pct: Int,
    phase: String,
) {
    val isErr = state == "error"
    val isOk = state == "done" || state == "up_to_date" || state == "skipped"
    val animSub by animateFloatAsState(pct.coerceIn(0, 100) / 100f, tween(260), label = "subPct_$title")
    val dotColor = when {
        isErr -> palette.danger
        isOk -> palette.accent
        else -> palette.accentCyan
    }
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                Box(Modifier.size(6.dp).clip(CircleShape).background(dotColor))
                Text(title, color = palette.textPrimary, fontSize = 12.sp, fontWeight = FontWeight.Medium)
            }
            Text(
                text = when (state) {
                    "done" -> "已完成 · 100%"
                    "up_to_date" -> "已是最新 · 100%"
                    "skipped" -> "已跳过"
                    "error" -> "失败"
                    else -> "$pct%"
                },
                color = if (isErr) palette.danger else if (isOk) palette.accent else palette.textSecondary,
                fontSize = 11.sp,
                fontFamily = FontFamily.Monospace,
            )
        }
        LinearProgressIndicator(
            progress = { animSub },
            color = dotColor,
            trackColor = palette.border,
            modifier = Modifier
                .fillMaxWidth()
                .height(3.5.dp)
                .clip(RoundedCornerShape(2.dp)),
        )
        if (phase.isNotEmpty()) {
            Text(
                text = phase,
                color = if (isErr) palette.danger else palette.textMuted,
                fontSize = 11.sp,
                lineHeight = 15.sp,
                maxLines = 2,
                overflow = TextOverflow.Ellipsis,
            )
        }
    }
}

@Composable
private fun SyncProgressPanel(
    palette: StudioPalette,
    info: SyncProgressInfo,
) {
    val isDone = info.state == "done" || info.state == "up_to_date"
    val isError = info.state == "error"
    val isWaiting = info.state == "waiting"
    val barColor = when {
        isError -> palette.danger
        else -> palette.accent
    }
    val badgeBg = when {
        isError -> palette.dangerSoft
        isDone -> palette.accentSoft
        else -> palette.track
    }
    val badgeText = when (info.state) {
        "waiting" -> "等待启动"
        "running" -> "进行中"
        "done" -> "已完成"
        "up_to_date" -> "已是最新"
        "error" -> "同步失败"
        else -> info.state
    }
    val animProgress by animateFloatAsState(
        targetValue = (info.percent.coerceIn(0, 100)) / 100f,
        animationSpec = tween(320),
        label = "syncPct",
    )

    Surface(
        color = palette.track,
        shape = RoundedCornerShape(14.dp),
        border = BorderStroke(
            width = 1.dp,
            color = when {
                isError -> palette.danger.copy(alpha = 0.45f)
                isDone -> palette.accent.copy(alpha = 0.45f)
                else -> palette.border
            },
        ),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(
            modifier = Modifier.padding(14.dp),
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    if (isDone) {
                        Icon(Icons.Rounded.CheckCircle, contentDescription = null, tint = palette.accent, modifier = Modifier.size(15.dp))
                    } else if (isError) {
                        Icon(Icons.Rounded.ErrorOutline, contentDescription = null, tint = palette.danger, modifier = Modifier.size(15.dp))
                    } else {
                        Box(
                            modifier = Modifier
                                .size(8.dp)
                                .clip(CircleShape)
                                .background(palette.accent),
                        )
                    }
                    Surface(
                        color = badgeBg,
                        shape = RoundedCornerShape(6.dp),
                    ) {
                        Text(
                            text = badgeText,
                            color = if (isError) palette.danger else if (isDone) palette.accent else palette.textPrimary,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.SemiBold,
                            modifier = Modifier.padding(horizontal = 7.dp, vertical = 2.dp),
                        )
                    }
                }
                Text(
                    text = if (isWaiting) "准备中" else "${info.percent}%",
                    color = if (isError) palette.danger else palette.textPrimary,
                    fontSize = 13.sp,
                    fontWeight = FontWeight.SemiBold,
                    fontFamily = FontFamily.Monospace,
                )
            }

            if (isWaiting) {
                LinearProgressIndicator(
                    color = palette.accent,
                    trackColor = palette.border,
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(6.dp)
                        .clip(RoundedCornerShape(3.dp)),
                )
            } else {
                LinearProgressIndicator(
                    progress = { animProgress },
                    color = barColor,
                    trackColor = palette.border,
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(6.dp)
                        .clip(RoundedCornerShape(3.dp)),
                )
            }

            Text(
                text = info.phase,
                color = if (isError) palette.danger else palette.textSecondary,
                fontSize = 12.sp,
                lineHeight = 17.sp,
            )

            if (info.tablesTotal > 0 || info.rows > 0L || info.chunks > 0) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(12.dp),
                ) {
                    if (info.tablesTotal > 0) {
                        Text(
                            text = "表 ${info.tablesDone}/${info.tablesTotal}",
                            color = palette.textMuted,
                            fontSize = 11.sp,
                            fontFamily = FontFamily.Monospace,
                        )
                    }
                    if (info.rows > 0L) {
                        Text(
                            text = "新增 ${info.rows} 行",
                            color = palette.textMuted,
                            fontSize = 11.sp,
                            fontFamily = FontFamily.Monospace,
                        )
                    }
                    if (info.chunks > 0) {
                        Text(
                            text = "分块 ${info.chunks}",
                            color = palette.textMuted,
                            fontSize = 11.sp,
                            fontFamily = FontFamily.Monospace,
                        )
                    }
                }
            }
        }
    }
}

@Composable
internal fun StudioCard(
    palette: StudioPalette,
    content: @Composable ColumnScope.() -> Unit,
) {
    Surface(
        color = palette.surface,
        shape = RoundedCornerShape(20.dp),
        border = BorderStroke(1.dp, palette.border),
        shadowElevation = if (palette.isDark) 0.dp else 1.dp,
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(
            modifier = Modifier.padding(18.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp),
            content = content,
        )
    }
}

@Composable
internal fun TelemetryPill(
    modifier: Modifier = Modifier,
    palette: StudioPalette,
    icon: ImageVector,
    label: String,
    value: String,
    dotColor: Color,
    softBg: Color,
) {
    Surface(
        color = palette.track,
        shape = RoundedCornerShape(14.dp),
        border = BorderStroke(1.dp, palette.border),
        modifier = modifier,
    ) {
        Column(
            modifier = Modifier.padding(horizontal = 12.dp, vertical = 11.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(5.dp),
            ) {
                Icon(icon, contentDescription = null, tint = palette.textMuted, modifier = Modifier.size(13.dp))
                Text(
                    text = label,
                    color = palette.textMuted,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.Medium,
                    maxLines = 1,
                    softWrap = false,
                    overflow = TextOverflow.Ellipsis,
                )
            }
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                Box(
                    modifier = Modifier
                        .size(13.dp)
                        .clip(CircleShape)
                        .background(softBg),
                    contentAlignment = Alignment.Center,
                ) {
                    Box(
                        modifier = Modifier
                            .size(6.dp)
                            .clip(CircleShape)
                            .background(dotColor),
                    )
                }
                Text(
                    text = value,
                    color = palette.textPrimary,
                    fontSize = 12.sp,
                    fontWeight = FontWeight.SemiBold,
                    maxLines = 1,
                    softWrap = false,
                    overflow = TextOverflow.Ellipsis,
                )
            }
        }
    }
}

@Composable
private fun SegmentOption(
    modifier: Modifier = Modifier,
    palette: StudioPalette,
    selected: Boolean,
    icon: ImageVector,
    title: String,
    onClick: () -> Unit,
) {
    val bg by animateColorAsState(
        targetValue = if (selected) palette.surfaceElevated else Color.Transparent,
        animationSpec = tween(200),
        label = "segBg",
    )
    val contentColor by animateColorAsState(
        targetValue = if (selected) palette.textPrimary else palette.textMuted,
        animationSpec = tween(200),
        label = "segFg",
    )
    val iconColor by animateColorAsState(
        targetValue = if (selected) palette.accent else palette.textMuted,
        animationSpec = tween(200),
        label = "segIcon",
    )
    Surface(
        onClick = onClick,
        color = bg,
        shape = RoundedCornerShape(10.dp),
        border = if (selected) BorderStroke(1.dp, palette.border) else null,
        shadowElevation = if (selected && !palette.isDark) 1.dp else 0.dp,
        modifier = modifier.height(42.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxSize(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.Center,
        ) {
            Icon(icon, contentDescription = null, tint = iconColor, modifier = Modifier.size(16.dp))
            Spacer(Modifier.width(6.dp))
            Text(
                text = title,
                color = contentColor,
                fontSize = 13.sp,
                fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Medium,
                maxLines = 1,
            )
        }
    }
}

@Composable
internal fun ChoicePill(
    modifier: Modifier = Modifier,
    palette: StudioPalette,
    selected: Boolean,
    label: String,
    onClick: () -> Unit,
) {
    Surface(
        onClick = onClick,
        color = if (selected) palette.accentSoft else palette.track,
        shape = RoundedCornerShape(10.dp),
        border = BorderStroke(
            width = 1.dp,
            color = if (selected) palette.accent else palette.border,
        ),
        modifier = modifier.height(38.dp),
    ) {
        Box(contentAlignment = Alignment.Center) {
            Text(
                text = label,
                color = if (selected) palette.accent else palette.textSecondary,
                fontSize = 13.sp,
                fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Medium,
            )
        }
    }
}

@Composable
internal fun FieldLabel(palette: StudioPalette, text: String) {
    Text(
        text = text,
        color = palette.textSecondary,
        fontSize = 12.sp,
        fontWeight = FontWeight.Medium,
    )
}

@Composable
internal fun StudioTextField(
    palette: StudioPalette,
    value: String,
    onValueChange: (String) -> Unit,
    placeholder: String,
    leadingIcon: ImageVector,
    visualTransformation: VisualTransformation = VisualTransformation.None,
    trailingIcon: (@Composable () -> Unit)? = null,
) {
    OutlinedTextField(
        value = value,
        onValueChange = onValueChange,
        singleLine = true,
        visualTransformation = visualTransformation,
        shape = RoundedCornerShape(12.dp),
        leadingIcon = {
            Icon(leadingIcon, contentDescription = null, tint = palette.textMuted, modifier = Modifier.size(18.dp))
        },
        trailingIcon = trailingIcon,
        placeholder = {
            Text(
                text = placeholder,
                color = palette.textMuted,
                fontSize = 13.sp,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
        },
        textStyle = LocalTextStyle.current.copy(
            color = palette.textPrimary,
            fontSize = 13.sp,
            fontFamily = FontFamily.Monospace,
        ),
        colors = OutlinedTextFieldDefaults.colors(
            focusedBorderColor = palette.accent,
            unfocusedBorderColor = palette.border,
            focusedContainerColor = palette.track,
            unfocusedContainerColor = palette.track,
            cursorColor = palette.accent,
        ),
        modifier = Modifier.fillMaxWidth(),
    )
}

// ── Root / File Helpers (persistent RootShell + pure mksh builtins) ──────────

private fun parseSyncProgress(out: String?): SyncProgressInfo? {
    if (out.isNullOrBlank()) return null
    val kv = mutableMapOf<String, String>()
    out.replace("\u0000", "").lineSequence().forEach { line ->
        val idx = line.indexOf('=')
        if (idx > 0) kv[line.substring(0, idx).trim()] = line.substring(idx + 1).trim()
    }
    val state = kv["state"] ?: return null
    return SyncProgressInfo(
        state = state,
        mode = kv["mode"] ?: "cloud",
        percent = kv["percent"]?.toIntOrNull() ?: 0,
        phase = kv["phase"] ?: "",
        currentTable = kv["current_table"] ?: "",
        tablesDone = kv["tables_done"]?.toIntOrNull() ?: 0,
        tablesTotal = kv["tables_total"]?.toIntOrNull() ?: 0,
        rows = kv["rows"]?.toLongOrNull() ?: 0L,
        chunks = kv["chunks"]?.toIntOrNull() ?: 0,
        startedMs = kv["started_ms"]?.toLongOrNull() ?: 0L,
        updatedMs = kv["updated_ms"]?.toLongOrNull() ?: 0L,
    )
}

private fun readSyncProgress(): SyncProgressInfo? =
    parseSyncProgress(RootShell.readFileBuiltin("/data/data/com.heytap.health/cache/${ExportWorker.SYNC_PROGRESS_FILE}"))

private fun parseLastHttpSyncSummary(out: String?): String {
    if (out.isNullOrBlank()) return ""
    val kv = mutableMapOf<String, String>()
    out.replace("\u0000", "").lineSequence().forEach { line ->
        val idx = line.indexOf('=')
        if (idx > 0) kv[line.substring(0, idx).trim()] = line.substring(idx + 1).trim()
    }
    val tm = kv["last_sync_time"] ?: return ""
    val msg = kv["message"] ?: kv["status"] ?: ""
    return "$tm · $msg"
}

private fun readLatestReadyMarker(): ReadyMarker? {
    val out = RootShell.readFileBuiltin("$CACHE_EXPORT_BASE/${ExportWorker.LATEST_READY_FILE}") ?: return null
    val kv = mutableMapOf<String, String>()
    out.lineSequence().forEach { line ->
        val idx = line.indexOf('=')
        if (idx > 0) kv[line.substring(0, idx).trim()] = line.substring(idx + 1).trim()
    }
    val runId = kv["run_id"] ?: return null
    if (!RUN_ID_REGEX.matches(runId)) return null
    return ReadyMarker(
        runId = runId,
        exportedTables = kv["exported_tables"]?.toIntOrNull() ?: 0,
        totalTables = kv["total_tables"]?.toIntOrNull() ?: 0,
        totalRows = kv["total_rows"]?.toLongOrNull() ?: 0L,
        failedTables = kv["failed_tables"]?.toIntOrNull() ?: 0,
        rangeLabel = kv["range_label"] ?: "",
    )
}

private fun collectLatestExportViaRoot(prefs: android.content.SharedPreferences, force: Boolean): CollectResult {
    val marker = readLatestReadyMarker()
        ?: return CollectResult(false, message = "暂未发现已完成的本地导出")
    val runId = marker.runId
    val lastCollected = prefs.getString("last_collected_run_id", "") ?: ""
    val destDir = "$PUBLIC_EXPORT_BASE/$runId"
    if (!force && lastCollected == runId) {
        return CollectResult(false, runId = runId, destDir = destDir, message = "")
    }
    val srcDir = "$CACHE_EXPORT_BASE/$runId"
    val (code, out) = RootShell.exec("mkdir -p '$destDir' && cp -r '$srcDir'/. '$destDir'/ && [ -f '$destDir/export_manifest.json' ]", timeoutMs = 30_000L)
    if (code != 0) return CollectResult(false, runId = runId, message = "复制失败（code=$code）：${out.take(160)}")
    val summaryHead = RootShell.exec("head -n 10 '$destDir/summary.txt' 2>/dev/null", timeoutMs = 8_000L).second.trim()
    val preview = summaryHead.ifEmpty { "窗口：${marker.rangeLabel} | 表：${marker.exportedTables}/${marker.totalTables} | 行数：${marker.totalRows}" }
    prefs.edit()
        .putString("last_collected_run_id", runId)
        .putString("last_local_export_dir", destDir)
        .putString("last_local_export_summary", preview)
        .apply()
    return CollectResult(true, runId = runId, destDir = destDir, message = "导出成功", summaryPreview = preview)
}

private fun readLastKeyFromLocalOrText(remoteKeyText: String?): String? {
    try {
        val f = File("/data/local/tmp/dbkey_result.txt")
        if (f.exists()) f.readText().trim().ifEmpty { null }?.let { return it }
    } catch (_: Throwable) {}
    return remoteKeyText?.trim()?.ifEmpty { null }
}

private fun readLastKey(): String? {
    try {
        val f = File("/data/local/tmp/dbkey_result.txt")
        if (f.exists()) f.readText().trim().ifEmpty { null }?.let { return it }
    } catch (_: Throwable) {}
    return RootShell.readFileBuiltin("/data/data/com.heytap.health/cache/dbkey_result.txt")
}
