package com.hermes.dbkeyhook.hc

import android.content.Context
import android.content.Intent
import android.widget.Toast
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.CheckCircle
import androidx.compose.material.icons.rounded.CloudDone
import androidx.compose.material.icons.rounded.ErrorOutline
import androidx.compose.material.icons.rounded.ExpandLess
import androidx.compose.material.icons.rounded.ExpandMore
import androidx.compose.material.icons.rounded.Key
import androidx.compose.material.icons.rounded.Link
import androidx.compose.material.icons.rounded.Lock
import androidx.compose.material.icons.rounded.MonitorHeart
import androidx.compose.material.icons.rounded.Person
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material.icons.rounded.Schedule
import androidx.compose.material.icons.rounded.Security
import androidx.compose.material.icons.rounded.Sync
import androidx.compose.material.icons.rounded.Tune
import androidx.compose.material.icons.rounded.VerifiedUser
import androidx.compose.material.icons.rounded.Visibility
import androidx.compose.material.icons.rounded.VisibilityOff
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.health.connect.client.HealthConnectClient
import androidx.health.connect.client.PermissionController
import com.hermes.dbkeyhook.ChoicePill
import com.hermes.dbkeyhook.FieldLabel
import com.hermes.dbkeyhook.StudioCard
import com.hermes.dbkeyhook.StudioPalette
import com.hermes.dbkeyhook.StudioTextField
import com.hermes.dbkeyhook.TelemetryPill
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

private data class HcUiSnapshot(
    val caps: HealthCapabilities?,
    val grantedDataCount: Int,
    val totalDataCount: Int,
    val lastUploadMs: Long,
    val lastConfirmMs: Long,
    val latestDataMs: Long,
    val pendingCount: Int,
    val lastRecords: Int,
    val lastSamples: Int,
    val webdavStatus: String,
    val lastError: String,
    val hasPassword: Boolean,
    val logs: List<SyncLogRow>,
)

@Composable
fun HealthConnectTabContent(
    palette: StudioPalette,
    refreshTick: Int,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val store = remember { CredentialStore(context) }
    val db = remember { SyncDatabase(context) }
    val reader = remember { HealthConnectReader(context) }

    var snap by remember { mutableStateOf<HcUiSnapshot?>(null) }

    // Editable WebDAV & Schedule state
    var autoSync by remember { mutableStateOf(store.autoSyncEnabled) }
    var intervalHours by remember { mutableStateOf((store.syncIntervalMinutes / 60).coerceIn(1, 24)) }
    var webdavUrl by remember { mutableStateOf(store.webdavUrl) }
    var webdavUser by remember { mutableStateOf(store.webdavUsername) }
    var webdavPass by remember { mutableStateOf("") }
    var showPass by remember { mutableStateOf(false) }
    var hasSavedPass by remember { mutableStateOf(store.hasPassword()) }

    // Live sync / test state
    var syncing by remember { mutableStateOf(false) }
    var testingConn by remember { mutableStateOf(false) }
    var syncPct by remember { mutableStateOf(0) }
    var syncPhase by remember { mutableStateOf("") }
    var syncState by remember { mutableStateOf("") } // running | done | error
    var feedbackMsg by remember { mutableStateOf("") }
    var feedbackIsError by remember { mutableStateOf(false) }
    var showLogs by remember { mutableStateOf(false) }

    val intervalOptions = listOf(1, 2, 4, 6)

    suspend fun loadSnapshot(): HcUiSnapshot = withContext(Dispatchers.IO) {
        val caps = runCatching { reader.inspectCapabilities() }.getOrNull()
        val enabledKeys = store.enabledDataTypes
        val grantedData = if (caps != null) {
            HealthConnectSpec.ENTRIES.count { it.key in enabledKeys && it.permission in caps.grantedPermissions }
        } else 0
        HcUiSnapshot(
            caps = caps,
            grantedDataCount = grantedData,
            totalDataCount = HealthConnectSpec.ENTRIES.size,
            lastUploadMs = db.getStateLong(SyncDatabase.KEY_LAST_UPLOAD_MS, 0L),
            lastConfirmMs = db.getStateLong(SyncDatabase.KEY_LAST_SERVER_CONFIRM_MS, 0L),
            latestDataMs = db.getStateLong(SyncDatabase.KEY_LATEST_HEALTH_DATA_MS, 0L),
            pendingCount = db.countUnconfirmed(),
            lastRecords = db.getStateInt(SyncDatabase.KEY_LAST_SYNC_RECORDS, 0),
            lastSamples = db.getStateInt(SyncDatabase.KEY_LAST_SYNC_SAMPLES, 0),
            webdavStatus = db.getState(SyncDatabase.KEY_LAST_WEBDAV_STATUS) ?: if (store.hasPassword()) "就绪" else "未配置密码",
            lastError = db.getState(SyncDatabase.KEY_LAST_ERROR) ?: "",
            hasPassword = store.hasPassword(),
            logs = db.getRecentLogs(15),
        )
    }

    fun triggerRefresh() {
        scope.launch {
            snap = loadSnapshot()
            hasSavedPass = store.hasPassword()
        }
    }

    LaunchedEffect(refreshTick) {
        snap = loadSnapshot()
        hasSavedPass = store.hasPassword()
    }

    val permLauncher = rememberLauncherForActivityResult(
        contract = PermissionController.createRequestPermissionResultContract(),
    ) { grantedSet ->
        scope.launch {
            snap = loadSnapshot()
            val cnt = grantedSet.size
            feedbackIsError = cnt == 0
            feedbackMsg = if (cnt > 0) "权限已更新（共授予 $cnt 项 Health Connect 权限）" else "未授予新权限，可在系统 Health Connect 设置中开启"
        }
    }

    val caps = snap?.caps
    val permReady = (snap?.grantedDataCount ?: 0) > 0
    val bgGranted = caps?.bgReadGranted == true
    val permValue = when {
        caps == null -> "检测中…"
        !caps.sdkAvailable -> "SDK 不可用"
        !permReady -> "未授权 (0/${snap?.totalDataCount ?: 19})"
        bgGranted -> "全部就绪 (${snap?.grantedDataCount}/${snap?.totalDataCount})"
        else -> "${snap?.grantedDataCount}/${snap?.totalDataCount} · 缺后台"
    }
    val permDotColor = when {
        permReady && bgGranted -> palette.accent
        permReady -> palette.warn
        else -> palette.danger
    }
    val permSoftBg = when {
        permReady && bgGranted -> palette.accentSoft
        permReady -> palette.warnSoft
        else -> palette.dangerSoft
    }

    val wdStatus = snap?.webdavStatus ?: if (hasSavedPass) "就绪" else "未配置密码"
    val wdOk = wdStatus == "正常" || wdStatus == "就绪"
    val wdDotColor = if (wdOk) palette.accent else if (wdStatus == "未配置密码") palette.warn else palette.danger
    val wdSoftBg = if (wdOk) palette.accentSoft else if (wdStatus == "未配置密码") palette.warnSoft else palette.dangerSoft

    // ── 1. Health Connect Status Telemetry Card ─────────────────────────────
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
                icon = Icons.Rounded.VerifiedUser,
                label = "读取权限",
                value = permValue,
                dotColor = permDotColor,
                softBg = permSoftBg,
            )
            TelemetryPill(
                modifier = Modifier
                    .weight(1f)
                    .fillMaxHeight(),
                palette = palette,
                icon = Icons.Rounded.CloudDone,
                label = "WebDAV 通道",
                value = wdStatus,
                dotColor = wdDotColor,
                softBg = wdSoftBg,
            )
        }

        HorizontalDivider(color = palette.divider, thickness = 1.dp)

        Column(verticalArrangement = Arrangement.spacedBy(7.dp)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween,
            ) {
                Text(
                    text = "同步遥测",
                    color = palette.textMuted,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.SemiBold,
                    letterSpacing = 0.5.sp,
                )
                IconButton(
                    onClick = { triggerRefresh() },
                    modifier = Modifier.size(28.dp),
                ) {
                    Icon(
                        imageVector = Icons.Rounded.Refresh,
                        contentDescription = "刷新状态",
                        tint = palette.textSecondary,
                        modifier = Modifier.size(16.dp),
                    )
                }
            }

            HcMetricRow(palette, "上次上传", formatTsShort(snap?.lastUploadMs ?: 0L))
            HcMetricRow(palette, "服务端确认", formatTsShort(snap?.lastConfirmMs ?: 0L))
            HcMetricRow(palette, "最新数据时间", formatTsShort(snap?.latestDataMs ?: 0L))
            HcMetricRow(palette, "待确认队列", "${snap?.pendingCount ?: 0} 批")
            if ((snap?.lastRecords ?: 0) > 0 || (snap?.lastSamples ?: 0) > 0) {
                HcMetricRow(palette, "最近同步量", "${snap?.lastRecords ?: 0} 条 · ${snap?.lastSamples ?: 0} 采样点")
            }

            val err = snap?.lastError.orEmpty()
            if (err.isNotEmpty()) {
                Surface(
                    color = palette.dangerSoft,
                    shape = RoundedCornerShape(8.dp),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(
                        text = err,
                        color = palette.danger,
                        fontSize = 11.sp,
                        lineHeight = 15.sp,
                        maxLines = 3,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.padding(horizontal = 10.dp, vertical = 7.dp),
                    )
                }
            }
        }
    }

    // ── 2. Authorization & Manual Sync Card ─────────────────────────────────
    StudioCard(palette) {
        Text(
            text = "权限与即时同步",
            color = palette.textMuted,
            fontSize = 11.sp,
            fontWeight = FontWeight.SemiBold,
            letterSpacing = 0.6.sp,
        )
        Text(
            text = "采集 1 秒级运动心率、跑步逐秒速度/步频、全天心率、步数与睡眠，经 WebDAV 原子上传至自托管服务器自动融合。",
            color = palette.textSecondary,
            fontSize = 12.sp,
            lineHeight = 17.sp,
        )

        // Primary CTA: Authorize first if missing permissions, else Sync Now
        if (!permReady || !bgGranted) {
            Button(
                onClick = {
                    scope.launch {
                        val c = withContext(Dispatchers.IO) { reader.inspectCapabilities() }
                        if (!c.sdkAvailable) {
                            feedbackIsError = true
                            feedbackMsg = "Health Connect 不可用：${c.sdkStatusLabel}"
                            return@launch
                        }
                        val reqPerms = reader.buildRequestPermissions(c, store.enabledDataTypes)
                        runCatching { permLauncher.launch(reqPerms) }.onFailure {
                            openHealthConnectSettings(context)
                        }
                    }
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
                Icon(Icons.Rounded.Security, contentDescription = null, modifier = Modifier.size(19.dp))
                Spacer(Modifier.width(8.dp))
                Text(
                    text = if (!permReady) "一键授权 Health Connect（含后台读取）" else "补充授予后台读取权限",
                    fontSize = 14.sp,
                    fontWeight = FontWeight.SemiBold,
                )
            }
        }

        OutlinedButton(
            enabled = !syncing,
            onClick = {
                syncing = true
                syncState = "running"
                syncPct = 5
                syncPhase = "正在启动 Health Connect 同步引擎…"
                feedbackMsg = ""
                scope.launch {
                    val outcome = withContext(Dispatchers.IO) {
                        SyncEngine(context).runSync(isManual = true) { pct, msg ->
                            scope.launch(Dispatchers.Main) {
                                syncPct = pct
                                syncPhase = msg
                            }
                        }
                    }
                    syncing = false
                    syncPct = 100
                    syncState = if (outcome.success) "done" else "error"
                    syncPhase = outcome.summary
                    snap = loadSnapshot()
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
                text = if (syncing) "正在同步 Health Connect…" else "仅同步 Health Connect",
                fontSize = 14.sp,
                fontWeight = FontWeight.SemiBold,
                maxLines = 1,
                softWrap = false,
            )
        }

        OutlinedButton(
            enabled = !syncing,
            onClick = {
                syncing = true
                syncState = "running"
                syncPct = 5
                syncPhase = "正在启动近 7 天全量对账补传…"
                feedbackMsg = ""
                scope.launch {
                    val outcome = withContext(Dispatchers.IO) {
                        SyncEngine(context).runSync(isManual = true, forceReconcile7d = true) { pct, msg ->
                            scope.launch(Dispatchers.Main) {
                                syncPct = pct
                                syncPhase = msg
                            }
                        }
                    }
                    syncing = false
                    syncPct = 100
                    syncState = if (outcome.success) "done" else "error"
                    syncPhase = outcome.summary
                    snap = loadSnapshot()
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
                .height(44.dp),
        ) {
            Icon(Icons.Rounded.Refresh, contentDescription = null, modifier = Modifier.size(17.dp))
            Spacer(Modifier.width(8.dp))
            Text(
                text = if (syncing) "对账同步进行中…" else "近7天对账补传",
                fontSize = 13.sp,
                fontWeight = FontWeight.Medium,
                maxLines = 1,
                softWrap = false,
            )
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            OutlinedButton(
                onClick = { openHealthConnectSettings(context) },
                shape = RoundedCornerShape(12.dp),
                border = BorderStroke(1.dp, palette.border),
                colors = ButtonDefaults.outlinedButtonColors(
                    containerColor = palette.secondaryContainer,
                    contentColor = palette.secondaryContent,
                ),
                modifier = Modifier
                    .weight(1f)
                    .height(42.dp),
            ) {
                Icon(Icons.Rounded.MonitorHeart, contentDescription = null, modifier = Modifier.size(16.dp))
                Spacer(Modifier.width(6.dp))
                Text("系统权限页", fontSize = 12.sp, fontWeight = FontWeight.Medium)
            }

            OutlinedButton(
                enabled = !testingConn,
                onClick = {
                    val pwd = webdavPass.ifEmpty { store.getPassword() ?: "" }
                    if (pwd.isEmpty()) {
                        feedbackIsError = true
                        feedbackMsg = "请先在下方填写 WebDAV 密码"
                        return@OutlinedButton
                    }
                    testingConn = true
                    feedbackMsg = ""
                    scope.launch {
                        val res = withContext(Dispatchers.IO) {
                            WebDavUploader(webdavUrl.trim(), webdavUser.trim(), pwd).testConnection()
                        }
                        testingConn = false
                        when (res) {
                            is WebDavResult.Success -> {
                                feedbackIsError = false
                                feedbackMsg = res.value
                            }
                            is WebDavResult.AuthError -> {
                                feedbackIsError = true
                                feedbackMsg = res.message
                            }
                            is WebDavResult.ConfigError -> {
                                feedbackIsError = true
                                feedbackMsg = res.message
                            }
                            is WebDavResult.TransientError -> {
                                feedbackIsError = true
                                feedbackMsg = res.message
                            }
                        }
                    }
                },
                shape = RoundedCornerShape(12.dp),
                border = BorderStroke(1.dp, palette.border),
                colors = ButtonDefaults.outlinedButtonColors(
                    containerColor = palette.secondaryContainer,
                    contentColor = palette.secondaryContent,
                ),
                modifier = Modifier
                    .weight(1f)
                    .height(42.dp),
            ) {
                Icon(Icons.Rounded.CloudDone, contentDescription = null, modifier = Modifier.size(16.dp))
                Spacer(Modifier.width(6.dp))
                Text(if (testingConn) "测试中…" else "测试连接", fontSize = 12.sp, fontWeight = FontWeight.Medium)
            }
        }

        // Live Progress Bar for Health Connect Sync
        AnimatedVisibility(
            visible = syncState.isNotEmpty(),
            enter = fadeIn() + expandVertically(),
            exit = fadeOut() + shrinkVertically(),
        ) {
            val isErr = syncState == "error"
            val isDone = syncState == "done"
            val animPct by animateFloatAsState(syncPct.coerceIn(0, 100) / 100f, tween(280), label = "hcPct")
            Surface(
                color = palette.track,
                shape = RoundedCornerShape(14.dp),
                border = BorderStroke(
                    1.dp,
                    when {
                        isErr -> palette.danger.copy(alpha = 0.45f)
                        isDone -> palette.accent.copy(alpha = 0.45f)
                        else -> palette.border
                    },
                ),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween,
                    ) {
                        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            if (isDone) {
                                Icon(Icons.Rounded.CheckCircle, null, tint = palette.accent, modifier = Modifier.size(15.dp))
                            } else if (isErr) {
                                Icon(Icons.Rounded.ErrorOutline, null, tint = palette.danger, modifier = Modifier.size(15.dp))
                            } else {
                                Box(Modifier.size(8.dp).clip(CircleShape).background(palette.accent))
                            }
                            Text(
                                text = when (syncState) {
                                    "done" -> "同步完成"
                                    "error" -> "同步异常"
                                    else -> "同步中"
                                },
                                color = if (isErr) palette.danger else if (isDone) palette.accent else palette.textPrimary,
                                fontSize = 11.sp,
                                fontWeight = FontWeight.SemiBold,
                            )
                        }
                        Text(
                            text = "$syncPct%",
                            color = if (isErr) palette.danger else palette.textPrimary,
                            fontSize = 12.sp,
                            fontWeight = FontWeight.SemiBold,
                            fontFamily = FontFamily.Monospace,
                        )
                    }
                    LinearProgressIndicator(
                        progress = { animPct },
                        color = if (isErr) palette.danger else palette.accent,
                        trackColor = palette.border,
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(6.dp)
                            .clip(RoundedCornerShape(3.dp)),
                    )
                    Text(
                        text = syncPhase,
                        color = if (isErr) palette.danger else palette.textSecondary,
                        fontSize = 12.sp,
                        lineHeight = 17.sp,
                    )
                }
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

    // ── 3. Periodic Schedule & WebDAV Config Card ───────────────────────────
    StudioCard(palette) {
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
                Icon(Icons.Rounded.Schedule, contentDescription = null, tint = palette.accent, modifier = Modifier.size(19.dp))
                Column {
                    Text(
                        text = "定时后台自动同步",
                        color = palette.textPrimary,
                        fontSize = 14.sp,
                        fontWeight = FontWeight.SemiBold,
                    )
                    Text(
                        text = "WorkManager 在本应用进程周期增量上传（默认 2h）",
                        color = palette.textMuted,
                        fontSize = 11.sp,
                    )
                }
            }
            Switch(
                checked = autoSync,
                onCheckedChange = { enabled ->
                    autoSync = enabled
                    store.autoSyncEnabled = enabled
                    SyncScheduler.schedulePeriodic(context, store)
                },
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
                intervalOptions.forEach { h ->
                    ChoicePill(
                        modifier = Modifier.weight(1f),
                        palette = palette,
                        selected = intervalHours == h,
                        label = "${h}h",
                        onClick = {
                            intervalHours = h
                            store.syncIntervalMinutes = h * 60
                            SyncScheduler.schedulePeriodic(context, store)
                        },
                    )
                }
            }
        }

        HorizontalDivider(color = palette.divider, thickness = 1.dp)

        FieldLabel(palette, "WebDAV 服务端地址（HTTPS）")
        StudioTextField(
            palette = palette,
            value = webdavUrl,
            onValueChange = { webdavUrl = it },
            placeholder = "https://health.example.invalid/",
            leadingIcon = Icons.Rounded.Link,
        )

        FieldLabel(palette, "WebDAV 用户名")
        StudioTextField(
            palette = palette,
            value = webdavUser,
            onValueChange = { webdavUser = it },
            placeholder = "health",
            leadingIcon = Icons.Rounded.Person,
        )

        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            FieldLabel(palette, "WebDAV 密码")
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                Icon(Icons.Rounded.Lock, contentDescription = null, tint = palette.accent, modifier = Modifier.size(12.dp))
                Text(
                    text = if (hasSavedPass) "KeyStore 已加密保存" else "AES-256-GCM 加密",
                    color = palette.textMuted,
                    fontSize = 11.sp,
                )
            }
        }
        StudioTextField(
            palette = palette,
            value = webdavPass,
            onValueChange = { webdavPass = it },
            placeholder = if (hasSavedPass) "已加密保存（留空保持不变）" else "输入 WebDAV 密码",
            leadingIcon = Icons.Rounded.Key,
            visualTransformation = if (showPass) VisualTransformation.None else PasswordVisualTransformation(),
            trailingIcon = {
                IconButton(onClick = { showPass = !showPass }) {
                    Icon(
                        imageVector = if (showPass) Icons.Rounded.VisibilityOff else Icons.Rounded.Visibility,
                        contentDescription = if (showPass) "隐藏密码" else "显示密码",
                        tint = palette.textSecondary,
                        modifier = Modifier.size(19.dp),
                    )
                }
            },
        )

        OutlinedButton(
            onClick = {
                val u = webdavUrl.trim()
                if (!u.startsWith("https://", ignoreCase = true)) {
                    feedbackIsError = true
                    feedbackMsg = "WebDAV 地址必须以 https:// 开头"
                    return@OutlinedButton
                }
                store.webdavUrl = u
                store.webdavUsername = webdavUser.trim()
                store.autoSyncEnabled = autoSync
                store.syncIntervalMinutes = intervalHours * 60
                if (webdavPass.isNotEmpty()) {
                    store.savePassword(webdavPass)
                    webdavPass = ""
                    hasSavedPass = true
                }
                db.setState(SyncDatabase.KEY_AUTH_ERROR_PAUSED, "false")
                SyncScheduler.schedulePeriodic(context, store)
                feedbackIsError = false
                feedbackMsg = "WebDAV 配置已安全保存，定时同步周期已更新为每 ${intervalHours} 小时"
                Toast.makeText(context, "WebDAV 配置已保存", Toast.LENGTH_SHORT).show()
                triggerRefresh()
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
            Text("保存 WebDAV 配置", fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
        }
    }

    // ── 4. Collapsible Sync Logs Card ───────────────────────────────────────
    StudioCard(palette) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .clip(RoundedCornerShape(10.dp))
                .clickable(
                    interactionSource = remember { MutableInteractionSource() },
                    indication = null,
                ) { showLogs = !showLogs }
                .padding(vertical = 2.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Icon(Icons.Rounded.Tune, contentDescription = null, tint = palette.textSecondary, modifier = Modifier.size(17.dp))
                Text(
                    text = "最近同步日志（${snap?.logs?.size ?: 0} 条）",
                    color = palette.textSecondary,
                    fontSize = 13.sp,
                    fontWeight = FontWeight.Medium,
                )
            }
            Icon(
                imageVector = if (showLogs) Icons.Rounded.ExpandLess else Icons.Rounded.ExpandMore,
                contentDescription = null,
                tint = palette.textMuted,
                modifier = Modifier.size(20.dp),
            )
        }
        AnimatedVisibility(visible = showLogs) {
            val logs = snap?.logs.orEmpty()
            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                if (logs.isEmpty()) {
                    Text("暂无同步日志", color = palette.textMuted, fontSize = 12.sp)
                } else {
                    for (log in logs) {
                        val tStr = formatTsShort(log.timestampMs)
                        val c = when (log.level) {
                            "ERROR" -> palette.danger
                            "WARN" -> palette.warn
                            else -> palette.textSecondary
                        }
                        Text(
                            text = "$tStr [${log.stage}] ${log.message}",
                            color = c,
                            fontSize = 11.sp,
                            fontFamily = FontFamily.Monospace,
                            lineHeight = 15.sp,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun HcMetricRow(palette: StudioPalette, label: String, value: String) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween,
    ) {
        Text(
            text = label,
            color = palette.textSecondary,
            fontSize = 12.sp,
            maxLines = 1,
            softWrap = false,
        )
        Text(
            text = value,
            color = palette.textPrimary,
            fontSize = 12.sp,
            fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.Medium,
            maxLines = 1,
            softWrap = false,
        )
    }
}

private fun formatTsShort(ms: Long): String {
    if (ms <= 0L) return "暂无"
    return SimpleDateFormat("MM-dd HH:mm", Locale.US).format(Date(ms))
}

private fun openHealthConnectSettings(context: Context) {
    val intent = Intent(HealthConnectClient.ACTION_HEALTH_CONNECT_SETTINGS).apply {
        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    }
    runCatching { context.startActivity(intent) }.onFailure {
        Toast.makeText(context, "请在系统设置 → 隐私/健康中打开 Health Connect 权限", Toast.LENGTH_LONG).show()
    }
}
