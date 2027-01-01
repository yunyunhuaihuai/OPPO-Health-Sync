package com.hermes.dbkeyhook

import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.util.Base64
import android.util.Log
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean

data class CloudSyncRoundResult(
    val state: String, // done | up_to_date | error
    val phase: String,
    val progress: SyncProgressInfo?,
    val restarted: Boolean,
)

/**
 * Coordinates OPPO Health cloud sync rounds inside the privileged Health Sync app process.
 *
 * Guarantees:
 * - Single-flight per round: at most one `am force-stop com.heytap.health` per sync round;
 *   chunk uploads and network retries stay inside the single daemon session.
 * - Never clears OPPO Health app data (only `am force-stop`).
 * - Silent background daemon restart first; foreground Activity launch is strictly limited
 *   to interactive calls (`isBackground = false`) when no cached key exists or silent wake fails.
 * - Emits structured stage-by-stage [SyncProgressInfo] updates throughout the round.
 */
object OppoSyncCoordinator {
    const val PREFS_NAME = "dbkey_config"
    const val KEY_FORCE_RESTART = "force_restart_before_sync"
    const val PRIVATE_CONFIG_PATH = "/data/data/com.heytap.health/files/${ExportWorker.PRIVATE_CONFIG_FILE}"
    const val PROGRESS_PATH = "/data/data/com.heytap.health/cache/${ExportWorker.SYNC_PROGRESS_FILE}"
    const val LAST_HTTP_PATH = "/data/data/com.heytap.health/cache/${ExportWorker.LAST_HTTP_SYNC_FILE}"
    const val KEY_CACHE_PATH = "/data/data/com.heytap.health/cache/dbkey_result.txt"

    private const val TAG = "DBKeyHook-Coord"
    private const val TARGET_PKG = "com.heytap.health"
    private const val DAEMON_PROCESS = "com.heytap.health:SportDaemonService"
    private const val ACTIVE_PROGRESS_STALE_MS = 120_000L
    private const val STARTUP_WAIT_TICKS = 35 // ~70s
    private const val HARD_ROUND_CAP_MS = 600_000L
    private const val POLL_INTERVAL_MS = 2_000L

    private val syncInFlight = AtomicBoolean(false)

    fun isSyncInFlight(): Boolean = syncInFlight.get()

    fun readUiConfig(prefs: SharedPreferences): UiConfig = UiConfig(
        localOnly = prefs.getBoolean("local_only", false),
        autoSync = prefs.getBoolean("auto_sync", true),
        forceRestartBeforeSync = prefs.getBoolean(KEY_FORCE_RESTART, true),
        syncIntervalHours = prefs.getInt("sync_interval_hours", 6),
        range = prefs.getInt("range", 2),
        url = (prefs.getString("url", "") ?: "").trim(),
        urlExternal = (prefs.getString("url_external", "") ?: "").trim(),
        urlTailscale = (prefs.getString("url_tailscale", "") ?: "").trim(),
        token = (prefs.getString("token", "") ?: "").trim(),
    )

    /**
     * Persists config to local SharedPreferences, syncs WorkManager schedule,
     * and writes the 0600 private config XML into the host app directory.
     */
    fun saveConfig(
        context: Context,
        prefs: SharedPreferences,
        cfg: UiConfig,
        bumpNonce: Boolean,
    ): Pair<Boolean, Long> {
        val prevNonce = prefs.getLong("sync_nonce", 0L)
        val nextNonce = if (bumpNonce) {
            maxOf(System.currentTimeMillis(), prevNonce + 1L)
        } else {
            prevNonce
        }
        prefs.edit()
            .putBoolean("local_only", cfg.localOnly)
            .putBoolean("auto_sync", cfg.autoSync)
            .putBoolean(KEY_FORCE_RESTART, cfg.forceRestartBeforeSync)
            .putInt("sync_interval_hours", cfg.syncIntervalHours)
            .putLong("sync_nonce", nextNonce)
            .putInt("range", cfg.range)
            .putString("url", cfg.url)
            .putString("url_external", cfg.urlExternal)
            .putString("url_tailscale", cfg.urlTailscale)
            .putString("token", cfg.token)
            .putLong("updated_at", System.currentTimeMillis())
            .commit()

        OppoSyncScheduler.syncSchedule(context, cfg)
        val ok = writeSharedConfig(cfg, nextNonce)
        return Pair(ok, nextNonce)
    }

    /**
     * Immediately persists the force-restart toggle using already-saved config values
     * (never accidentally saving unsaved UI text drafts).
     */
    fun updateForceRestartSetting(
        context: Context,
        prefs: SharedPreferences,
        enabled: Boolean,
    ): Boolean {
        prefs.edit()
            .putBoolean(KEY_FORCE_RESTART, enabled)
            .putLong("updated_at", System.currentTimeMillis())
            .commit()
        val savedCfg = readUiConfig(prefs)
        val savedNonce = prefs.getLong("sync_nonce", 0L)
        OppoSyncScheduler.syncSchedule(context, savedCfg)
        return writeSharedConfig(savedCfg, savedNonce)
    }

    private fun writeSharedConfig(cfg: UiConfig, syncNonce: Long): Boolean {
        val xml = "<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\" ?>\n" +
            "<map>\n" +
            "    <boolean name=\"local_only\" value=\"${cfg.localOnly}\" />\n" +
            "    <boolean name=\"auto_sync\" value=\"${cfg.autoSync}\" />\n" +
            "    <boolean name=\"force_restart_before_sync\" value=\"${cfg.forceRestartBeforeSync}\" />\n" +
            "    <int name=\"sync_interval_hours\" value=\"${cfg.syncIntervalHours}\" />\n" +
            "    <long name=\"sync_nonce\" value=\"$syncNonce\" />\n" +
            "    <int name=\"range\" value=\"${cfg.range}\" />\n" +
            "    <string name=\"url\">${escapeXml(cfg.url)}</string>\n" +
            "    <string name=\"url_external\">${escapeXml(cfg.urlExternal)}</string>\n" +
            "    <string name=\"url_tailscale\">${escapeXml(cfg.urlTailscale)}</string>\n" +
            "    <string name=\"token\">${escapeXml(cfg.token)}</string>\n" +
            "</map>\n"
        return try {
            val b64 = Base64.encodeToString(xml.toByteArray(Charsets.UTF_8), Base64.NO_WRAP)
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
                Log.e(TAG, "writeSharedConfig rc=$rc err=$err")
            }
            rc == 0
        } catch (e: Throwable) {
            Log.e(TAG, "RootShell unavailable: ${e.message}")
            false
        }
    }

    private fun escapeXml(s: String): String = s
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\"", "&quot;")
        .replace("'", "&apos;")

    fun parseSyncProgress(out: String?): SyncProgressInfo? {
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

    fun readSyncProgress(): SyncProgressInfo? =
        parseSyncProgress(RootShell.readFileBuiltin(PROGRESS_PATH))

    fun parseLastHttpSyncKv(out: String?): Map<String, String> {
        if (out.isNullOrBlank()) return emptyMap()
        val kv = mutableMapOf<String, String>()
        out.replace("\u0000", "").lineSequence().forEach { line ->
            val idx = line.indexOf('=')
            if (idx > 0) kv[line.substring(0, idx).trim()] = line.substring(idx + 1).trim()
        }
        return kv
    }

    fun readLastHttpSyncKv(): Map<String, String> =
        parseLastHttpSyncKv(RootShell.readFileBuiltin(LAST_HTTP_PATH))

    fun readLastKeyFromLocalOrText(remoteKeyText: String?): String? {
        try {
            val f = File("/data/local/tmp/dbkey_result.txt")
            if (f.exists()) f.readText().trim().ifEmpty { null }?.let { return it }
        } catch (_: Throwable) {}
        return remoteKeyText?.trim()?.ifEmpty { null }
    }

    fun readLastKey(): String? {
        try {
            val f = File("/data/local/tmp/dbkey_result.txt")
            if (f.exists()) f.readText().trim().ifEmpty { null }?.let { return it }
        } catch (_: Throwable) {}
        return RootShell.readFileBuiltin(KEY_CACHE_PATH)
    }

    private fun isDaemonAlive(): Boolean {
        val (pc, pout) = RootShell.exec("pidof $DAEMON_PROCESS 2>/dev/null", timeoutMs = 8_000L)
        return pc == 0 && pout.trim().isNotEmpty()
    }

    private fun waitForDaemonExit(maxWaitMs: Long = 1_500L) {
        val deadline = System.currentTimeMillis() + maxWaitMs
        while (System.currentTimeMillis() < deadline) {
            if (!isDaemonAlive()) return
            try { Thread.sleep(250L) } catch (_: InterruptedException) { return }
        }
    }

    private fun waitForDaemonAlive(maxWaitMs: Long): Boolean {
        val deadline = System.currentTimeMillis() + maxWaitMs
        while (System.currentTimeMillis() < deadline) {
            if (isDaemonAlive()) return true
            try { Thread.sleep(400L) } catch (_: InterruptedException) { return false }
        }
        return isDaemonAlive()
    }

    private fun makeProgress(
        state: String,
        percent: Int,
        phase: String,
        startedMs: Long,
        base: SyncProgressInfo? = null,
    ): SyncProgressInfo = SyncProgressInfo(
        state = state,
        mode = "cloud",
        percent = percent.coerceIn(0, 100),
        phase = phase,
        currentTable = base?.currentTable ?: "",
        tablesDone = base?.tablesDone ?: 0,
        tablesTotal = base?.tablesTotal ?: 0,
        rows = base?.rows ?: 0L,
        chunks = base?.chunks ?: 0,
        startedMs = startedMs,
        updatedMs = System.currentTimeMillis(),
    )

    /**
     * Runs one complete OPPO cloud sync round synchronously (call on background thread / Dispatchers.IO).
     */
    fun runCloudSyncRound(
        context: Context,
        prefs: SharedPreferences,
        cfg: UiConfig,
        isBackground: Boolean,
        onProgress: (SyncProgressInfo) -> Unit = {},
    ): CloudSyncRoundResult {
        val startedMs = System.currentTimeMillis()

        fun emit(info: SyncProgressInfo) {
            runCatching { onProgress(info) }
        }

        if (!cfg.hasUploadUrl()) {
            val msg = "未配置 OPPO 服务端上传地址"
            val p = makeProgress("error", 100, msg, startedMs)
            emit(p)
            return CloudSyncRoundResult("error", msg, p, restarted = false)
        }

        if (!syncInFlight.compareAndSet(false, true)) {
            val msg = "已有 OPPO 同步任务正在执行，已跳过重复触发"
            val active = readSyncProgress()
            return CloudSyncRoundResult(active?.state ?: "running", msg, active, restarted = false)
        }

        var restarted = false
        var triggerMs = startedMs
        try {
            // 若守护进程当前正在执行活跃同步（120s 内有心跳），不强杀打断，直接挂载跟踪进度
            val existing = readSyncProgress()
            val attachedToExisting = existing != null &&
                existing.mode == "cloud" &&
                existing.state == "running" &&
                (System.currentTimeMillis() - existing.updatedMs) < ACTIVE_PROGRESS_STALE_MS

            if (attachedToExisting) {
                triggerMs = existing!!.startedMs.takeIf { it > 0L } ?: (System.currentTimeMillis() - 5_000L)
                emit(existing.copy(phase = existing.phase.ifEmpty { "检测到已有同步任务进行中，正在继续跟踪…" }))
            } else if (cfg.forceRestartBeforeSync) {
                // 1) 强制停止 OPPO 健康（不清除应用数据）
                emit(makeProgress("waiting", 3, "正在强制停止 OPPO 健康（不清除应用数据）…", startedMs))
                val (stopRc, stopErr) = RootShell.exec("am force-stop $TARGET_PKG", timeoutMs = 10_000L)
                if (stopRc != 0) {
                    val msg = "强制停止 OPPO 健康失败（请确认 KernelSU 已授权 Root）" +
                        if (stopErr.isNotBlank()) "：${stopErr.take(80)}" else ""
                    Log.e(TAG, "force-stop failed rc=$stopRc err=$stopErr")
                    val p = makeProgress("error", 100, msg, startedMs)
                    emit(p)
                    return CloudSyncRoundResult("error", msg, p, restarted = false)
                }
                restarted = true
                waitForDaemonExit(maxWaitMs = 1_500L)
                try { Thread.sleep(300L) } catch (_: InterruptedException) {}

                // 2) 在旧进程停止后再写入递增 sync_nonce，避免旧守护进程在退出瞬间误消费
                triggerMs = System.currentTimeMillis()
                emit(makeProgress("waiting", 6, "正在写入同步配置…", startedMs))
                val (savedOk, _) = saveConfig(context, prefs, cfg, bumpNonce = true)
                if (!savedOk) {
                    val msg = "Root 写入配置失败（请检查 KernelSU 授权）"
                    val p = makeProgress("error", 100, msg, startedMs)
                    emit(p)
                    return CloudSyncRoundResult("error", msg, p, restarted = true)
                }

                // 3) 优先后台静默拉起 :SportDaemonService（不跳转前台界面）
                emit(makeProgress("waiting", 9, "正在后台静默重启 OPPO 健康…", startedMs))
                val hasValidKey = readLastKey() != null
                var silentAlive = false
                if (hasValidKey) {
                    try {
                        RootShell.exec(
                            "am startservice -n $TARGET_PKG/com.oplus.health.apiprovider.host.SportSmService >/dev/null 2>&1 || true",
                            timeoutMs = 10_000L,
                        )
                        silentAlive = waitForDaemonAlive(maxWaitMs = 2_400L)
                        if (!silentAlive) {
                            RootShell.exec(
                                "am start-foreground-service -n $TARGET_PKG/com.oplus.health.apiprovider.host.SportSmService >/dev/null 2>&1 || " +
                                    "content call --uri content://com.heytap.health.apiprovider.authorities:SportDaemonService --method ping >/dev/null 2>&1 || true",
                                timeoutMs = 10_000L,
                            )
                            silentAlive = waitForDaemonAlive(maxWaitMs = 2_400L)
                        }
                    } catch (t: Throwable) {
                        Log.w(TAG, "silent daemon wake failed: ${t.message}")
                    }
                }

                if (!silentAlive) {
                    if (isBackground) {
                        // 无人值守后台模式绝不弹前台 Activity 打断用户
                        val lateAlive = waitForDaemonAlive(maxWaitMs = 3_000L)
                        if (!lateAlive) {
                            val msg = "后台静默拉起 OPPO 健康守护进程失败，请检查后台自启动权限或先手动同步一次"
                            val p = makeProgress("error", 100, msg, startedMs)
                            emit(p)
                            return CloudSyncRoundResult("error", msg, p, restarted = true)
                        }
                    } else {
                        // 交互模式且无密钥或静默拉起失败时：短暂唤起后自动切回 Health Sync
                        emit(
                            makeProgress(
                                "waiting",
                                10,
                                if (!hasValidKey) "未检测到主库密钥，正在短暂唤起 OPPO 健康提取密钥…"
                                else "静默拉起受限，正在短暂唤起 OPPO 健康并自动切回…",
                                startedMs,
                            )
                        )
                        try {
                            val intent = context.packageManager.getLaunchIntentForPackage(TARGET_PKG)
                            if (intent == null) {
                                val msg = "未检测到 OPPO 健康应用"
                                val p = makeProgress("error", 100, msg, startedMs)
                                emit(p)
                                return CloudSyncRoundResult("error", msg, p, restarted = true)
                            }
                            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                            context.startActivity(intent)
                            try { Thread.sleep(2_000L) } catch (_: InterruptedException) {}
                            RootShell.exec(
                                "am start -n com.hermes.dbkeyhook/.MainActivity --activity-reorder-to-front >/dev/null 2>&1",
                                timeoutMs = 8_000L,
                            )
                            waitForDaemonAlive(maxWaitMs = 3_000L)
                        } catch (t: Throwable) {
                            Log.w(TAG, "fallback launch failed: ${t.message}")
                            val msg = "拉起 OPPO 健康失败：${t.message ?: "未知错误"}"
                            val p = makeProgress("error", 100, msg, startedMs)
                            emit(p)
                            return CloudSyncRoundResult("error", msg, p, restarted = true)
                        }
                    }
                }

                // 4) 守护进程已就绪，等待增量同步启动
                emit(makeProgress("waiting", 12, "OPPO 健康已就绪，等待增量同步启动…", startedMs))
            } else {
                // 免重启同步模式（保留原逻辑）
                emit(makeProgress("waiting", 5, "正在下发免重启同步指令…", startedMs))
                triggerMs = System.currentTimeMillis()
                val (savedOk, _) = saveConfig(context, prefs, cfg, bumpNonce = true)
                if (!savedOk) {
                    val msg = "Root 写入配置失败（请检查 KernelSU 授权）"
                    val p = makeProgress("error", 100, msg, startedMs)
                    emit(p)
                    return CloudSyncRoundResult("error", msg, p, restarted = false)
                }
                emit(makeProgress("waiting", 10, "已下发免重启同步指令，等待 OPPO 健康响应…", startedMs))
            }

            // 5) 轮询 sync_progress.txt 直至本轮结束（分块上传与网络重试均在守护进程内完成，绝不重复重启）
            var sawActiveSnapshot = attachedToExisting
            var waitTick = 0
            val pollDeadline = System.currentTimeMillis() + HARD_ROUND_CAP_MS
            var lastProgress: SyncProgressInfo? = if (attachedToExisting) existing else null

            while (System.currentTimeMillis() < pollDeadline) {
                try { Thread.sleep(POLL_INTERVAL_MS) } catch (_: InterruptedException) { break }
                val snap = readSyncProgress()
                if (snap != null && snap.updatedMs >= triggerMs - 2_000L && snap.mode == "cloud") {
                    sawActiveSnapshot = true
                    val mapped = if (snap.state == "running" && restarted) {
                        snap.copy(percent = maxOf(12, snap.percent))
                    } else {
                        snap
                    }
                    lastProgress = mapped
                    emit(mapped)

                    if (snap.state == "done" || snap.state == "up_to_date" || snap.state == "error") {
                        return CloudSyncRoundResult(snap.state, snap.phase, mapped, restarted = restarted)
                    }
                    if (snap.state == "running" && (System.currentTimeMillis() - snap.updatedMs) >= ACTIVE_PROGRESS_STALE_MS) {
                        val msg = "同步进度长时间未更新，请检查网络或 OPPO 健康后台状态"
                        val p = makeProgress("error", 100, msg, startedMs, mapped)
                        emit(p)
                        return CloudSyncRoundResult("error", msg, p, restarted = restarted)
                    }
                } else if (!sawActiveSnapshot) {
                    waitTick++
                    if (waitTick == 6) {
                        val hintPct = if (restarted) 12 else 10
                        emit(makeProgress("waiting", hintPct, "等待 OPPO 健康响应…", startedMs))
                    }
                    if (waitTick >= STARTUP_WAIT_TICKS) {
                        val msg = if (restarted) {
                            "等待超时：OPPO 健康已重启，但未收到增量同步进度，请检查后台运行权限与模块状态"
                        } else {
                            "等待超时：请检查 OPPO 健康的后台运行权限，或开启「每次上传前强制重启 OPPO 健康」后重试"
                        }
                        val p = makeProgress("error", 100, msg, startedMs)
                        emit(p)
                        return CloudSyncRoundResult("error", msg, p, restarted = restarted)
                    }
                }
            }

            val msg = "同步等待超时，请稍后刷新查看最近同步状态"
            val p = makeProgress("error", 100, msg, startedMs, lastProgress)
            emit(p)
            return CloudSyncRoundResult("error", msg, p, restarted = restarted)
        } finally {
            syncInFlight.set(false)
        }
    }
}
