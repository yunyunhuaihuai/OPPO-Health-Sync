package com.hermes.dbkeyhook

import android.content.Context
import android.content.Intent
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedWriter
import java.io.File
import java.io.FileOutputStream
import java.io.OutputStreamWriter
import java.lang.reflect.Method
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.zip.GZIPOutputStream

/**
 * v5.5.0 — 双模式导出引擎：
 *   1. 在线自动增量同步模式（localOnly = false）：
 *      - 对接 /oppo/api/cursor（获取各表水位）+ /oppo/api/upload（分块 GZIP + batch_id/chunk/final/total_chunks + 3次重试）
 *      - 支持 :SportDaemonService 常驻周期调度（2/6/12/24 小时）与 UI sync_nonce 免重启即时触发
 *      - 仅在 :SportDaemonService 进程放行，零重复导出，跳过 DBAccountInfo 隐私表
 *   2. 仅本地导出离线模式（localOnly = true）：
 *      - 不连服务器、不连 Tailscale，按时间窗口流式写入 cacheDir/oppo_health_local_export/YYYYMMDD_HHMMSS/
 *      - 由模块 UI 通过 su 收集到 /sdcard/Download/oppo_health_export/YYYYMMDD_HHMMSS/
 */
class ExportWorker(
    private val ctx: Context,
    private val cl: ClassLoader,
    private val dbKey: String,
    private val lspLog: (String) -> Unit = { Log.i("DBKeyHook-Export", it) },
    private val toast: (String) -> Unit = {},
    private val isScheduled: Boolean = false,
) {
    companion object {
        private val RUNNING = java.util.concurrent.atomic.AtomicBoolean(false)
        const val LOCAL_EXPORT_DIR_NAME = "oppo_health_local_export"
        const val LATEST_READY_FILE = "latest_ready.txt"
        const val LAST_HTTP_SYNC_FILE = "last_http_sync_status.txt"
        const val SYNC_PROGRESS_FILE = "sync_progress.txt"
        const val PRIVATE_CONFIG_FILE = "dbkey_config.xml"
        private const val APP_VERSION = "6.0.4"
        private const val USER_AGENT = "HealthBridge-OPPO-Android/6.0.4"
        private const val FIELD_TYPE_NULL = 0
        private const val FIELD_TYPE_BLOB = 4

        fun readSharedConfig(ctx: Context? = null): ConfigVals {
            return try {
                val candidates = listOfNotNull(
                    ctx?.let { File(it.filesDir, PRIVATE_CONFIG_FILE) },
                    File("/data/data/com.heytap.health/files/$PRIVATE_CONFIG_FILE"),
                    File("/data/local/tmp/dbkey_config.xml"),
                )
                val f = candidates.firstOrNull { it.exists() && it.canRead() } ?: return ConfigVals()
                val text = f.readText()
                var localOnly = false
                var autoSync = true
                var forceRestartBeforeSync = true
                var syncIntervalHours = 6
                var syncNonce = 0L
                var range = 2
                var url = ""
                var urlExternal = ""
                var urlTs = ""
                var token = ""
                Regex("name=\"local_only\" value=\"(true|false)\"").find(text)?.let { localOnly = it.groupValues[1] == "true" }
                Regex("name=\"auto_sync\" value=\"(true|false)\"").find(text)?.let { autoSync = it.groupValues[1] == "true" }
                Regex("name=\"force_restart_before_sync\" value=\"(true|false)\"").find(text)?.let { forceRestartBeforeSync = it.groupValues[1] == "true" }
                Regex("name=\"sync_interval_hours\" value=\"(\\d+)\"").find(text)?.let { syncIntervalHours = it.groupValues[1].toInt().coerceIn(1, 168) }
                Regex("name=\"sync_nonce\" value=\"(\\d+)\"").find(text)?.let { syncNonce = it.groupValues[1].toLong() }
                Regex("name=\"range\" value=\"(\\d+)\"").find(text)?.let { range = it.groupValues[1].toInt() }
                Regex("name=\"url\">([^<]*)<").find(text)?.let { url = unescapeXmlStatic(it.groupValues[1]) }
                Regex("name=\"url_external\">([^<]*)<").find(text)?.let { urlExternal = unescapeXmlStatic(it.groupValues[1]) }
                Regex("name=\"url_tailscale\">([^<]*)<").find(text)?.let { urlTs = unescapeXmlStatic(it.groupValues[1]) }
                Regex("name=\"token\">([^<]*)<").find(text)?.let { token = unescapeXmlStatic(it.groupValues[1]) }
                ConfigVals(localOnly, autoSync, forceRestartBeforeSync, syncIntervalHours, syncNonce, range, url, urlExternal, urlTs, token)
            } catch (_: Throwable) {
                ConfigVals()
            }
        }

        private fun unescapeXmlStatic(s: String): String = s
            .replace("&amp;", "&")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&quot;", "\"")
            .replace("&apos;", "'")

        fun shouldTriggerBackgroundSync(ctx: Context): Boolean {
            if (RUNNING.get()) return false
            val cfg = readSharedConfig(ctx)
            if (cfg.localOnly) return false
            if (cfg.url.isBlank() && cfg.urlExternal.isBlank() && cfg.urlTailscale.isBlank()) return false

            val kv = readLastHttpSyncKv(ctx)
            val lastNonce = kv["last_nonce"]?.toLongOrNull() ?: 0L
            if (cfg.syncNonce > lastNonce) return true
            if (!cfg.autoSync) return false
            // 开启「每次上传前强制重启 OPPO 健康」时，定时周期改由 Health Sync 的 WorkManager (OppoSyncWorker)
            // 先静默重启再递增 sync_nonce 触发，避免守护进程绕过重启直接上传。
            if (cfg.forceRestartBeforeSync) return false

            val lastMs = kv["last_sync_ms"]?.toLongOrNull() ?: 0L
            val intervalMs = cfg.syncIntervalHours.toLong() * 3600_000L
            return (System.currentTimeMillis() - lastMs) >= intervalMs
        }

        private fun readLastHttpSyncKv(ctx: Context): Map<String, String> {
            return try {
                val f = File(ctx.cacheDir, LAST_HTTP_SYNC_FILE)
                if (!f.exists()) return emptyMap()
                val m = mutableMapOf<String, String>()
                f.readLines(Charsets.UTF_8).forEach { line ->
                    val idx = line.indexOf('=')
                    if (idx > 0) m[line.substring(0, idx).trim()] = line.substring(idx + 1).trim()
                }
                m
            } catch (_: Throwable) {
                emptyMap()
            }
        }
    }

    data class ConfigVals(
        val localOnly: Boolean = false,
        val autoSync: Boolean = true,
        val forceRestartBeforeSync: Boolean = true,
        val syncIntervalHours: Int = 6,
        val syncNonce: Long = 0L,
        val range: Int = 2,
        val url: String = "",
        val urlExternal: String = "",
        val urlTailscale: String = "",
        val token: String = "",
    )

    private val dbPath = "/data/data/com.heytap.health/databases/database.db"
    private val BATCH = 2000          // 单表查询分批大小（防 OOM）
    private val CHUNK_ROWS = 20000L   // 每满 2 万行上传一个分块
    private val SMALL_LIMIT = 2000    // HTTP 增量模式下无时间戳/未知时间单位小表上限（如 DBExerciseLoad 46 行）
    private val INITIAL_DAYS = 90L    // 默认初始窗口：近 90 天
    private val excludedTables = setOf("room_master_table", "sqlite_sequence", "android_metadata")
    private val httpPrivacyExcluded = setOf("DBAccountInfo")
    private val timeColKeywords = listOf(
        "data_created_timestamp", "start_timestamp", "start_time",
        "measurement_timestamp", "created_timestamp", "create_time",
        "modified_timestamp", "modified_time", "updated", "update_timestamp"
    )

    private data class StreamStats(val rows: Int, val minTs: Long?, val maxTs: Long?)

    private data class TableExportInfo(
        val name: String,
        val file: String?,
        val columns: List<String>,
        val timeCol: String?,
        val timeUnit: String,
        val totalRowsInDb: Long,
        val exportedRows: Int,
        val minTs: Long?,
        val maxTs: Long?,
        val error: String?,
    )

    fun run(): Boolean {
        if (!RUNNING.compareAndSet(false, true)) {
            lspLog("export already running, skip")
            return false
        }
        return try { doExport() } finally { RUNNING.set(false) }
    }

    private fun tsReachable(url: String): Boolean = try {
        val conn = (URL(url).openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"; connectTimeout = 3000; readTimeout = 3000
            setRequestProperty("User-Agent", USER_AGENT)
        }
        conn.responseCode
        conn.disconnect(); true
    } catch (_: Throwable) { false }

    private fun tsIntent(action: String) {
        try {
            ctx.sendBroadcast(Intent(action).setPackage("com.tailscale.ipn"))
            lspLog("tailscale: $action sent")
        } catch (t: Throwable) { lspLog("tailscale intent fail: $t") }
    }

    private fun doExport(): Boolean {
        val pname = android.os.Process.myProcessName()
        // 严格仅在 :SportDaemonService 进程执行，避免 6.11.7 主进程与守护进程双份重复导出
        if (!pname.endsWith(":SportDaemonService")) {
            lspLog("skip export in non-daemon process: $pname")
            return false
        }
        val cfg = readSharedConfig(ctx)
        if (cfg.localOnly) {
            return doLocalExport(cfg, pname)
        }
        var tsStarted = false
        if (cfg.urlTailscale.isNotEmpty() && !tsReachable(cfg.urlTailscale)) {
            lspLog("tailscale down, auto-connecting…")
            tsIntent("com.tailscale.ipn.CONNECT_VPN")
            var waited = 0
            while (waited < 12000 && !tsReachable(cfg.urlTailscale)) { Thread.sleep(2000); waited += 2000 }
            tsStarted = tsReachable(cfg.urlTailscale)
            lspLog(if (tsStarted) "tailscale up (waited ${waited}ms)" else "tailscale failed to start")
        }
        return try { doHttpExport(cfg, pname) } finally { if (tsStarted) tsIntent("com.tailscale.ipn.DISCONNECT_VPN") }
    }

    // ======================== 仅本地导出（离线模式） ========================

    private fun doLocalExport(prefs: ConfigVals, pname: String): Boolean {
        val startWallMs = System.currentTimeMillis()
        lspLog("local export start in process=$pname, range=${prefs.range} (${rangeLabel(prefs.range)})")
        writeSyncProgress("running", "local", 5, "正在加载加密数据库引擎…", "", 0, 0, 0L, 0, startWallMs)

        val sqliteCls = openSqLite() ?: run {
            lspLog("local export: SQLCipher not ready in $pname")
            writeSyncProgress("error", "local", 100, "SQLCipher 加载失败", "", 0, 0, 0L, 0, startWallMs)
            toast("❌ SQLCipher 加载失败")
            return false
        }
        writeSyncProgress("running", "local", 10, "正在解密并打开 OPPO 健康数据库…", "", 0, 0, 0L, 0, startWallMs)
        val db = openDatabaseWithRetry(sqliteCls) ?: run {
            writeSyncProgress("error", "local", 100, "数据库打开失败，请确认密钥已提取", "", 0, 0, 0L, 0, startWallMs)
            return false
        }

        val runId = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date(startWallMs))
        val isoTime = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ssXXX", Locale.US).format(Date(startWallMs))
        val stagingBase = File(ctx.cacheDir, LOCAL_EXPORT_DIR_NAME)
        val runDir = File(stagingBase, runId)
        val tablesDir = File(runDir, "tables")
        if (!tablesDir.exists() && !tablesDir.mkdirs()) {
            closeDatabaseQuietly(db)
            writeSyncProgress("error", "local", 100, "无法创建本地缓存目录", "", 0, 0, 0L, 0, startWallMs)
            toast("❌ 无法创建本地导出目录")
            return false
        }

        val windowDays = rangeDays(prefs.range)
        val windowStartMs = if (windowDays > 0L) startWallMs - windowDays * 24L * 3600L * 1000L else 0L
        val tableInfos = mutableListOf<TableExportInfo>()
        var totalExportedRows = 0L
        var exportedTableCount = 0
        var failedTableCount = 0

        try {
            val tables = listTables(db)
            val totalT = tables.size.coerceAtLeast(1)
            for ((idx, t) in tables.withIndex()) {
                val pct = 12 + ((idx * 80) / totalT)
                if (idx == 0 || idx % 2 == 0 || idx == totalT - 1) {
                    writeSyncProgress("running", "local", pct, "正在导出数据表 (${idx + 1}/$totalT)：$t", t, idx + 1, totalT, totalExportedRows, 0, startWallMs)
                }
                val (cols, timeCol) = try {
                    analyzeTable(db, t)
                } catch (e: Throwable) {
                    failedTableCount++
                    tableInfos.add(TableExportInfo(t, null, emptyList(), null, "none", -1L, 0, null, null, e.toString()))
                    continue
                }
                if (cols.isEmpty()) continue

                val totalRowsInDb = countTableRows(db, t)
                val timeUnit = if (timeCol != null && timeCol in cols) detectTimeUnit(db, t, timeCol) else "none"
                val cutoff = computeTableCutoff(windowStartMs, timeUnit)
                val csvFile = File(tablesDir, "$t.csv")

                try {
                    val stats = BufferedWriter(OutputStreamWriter(FileOutputStream(csvFile), Charsets.UTF_8)).use { w ->
                        if (timeCol != null && timeCol in cols) {
                            streamTableByTime(db, t, cols, timeCol, cutoff, w, includeSectionHeader = false)
                        } else {
                            streamUnboundedTable(db, t, cols, w, includeSectionHeader = false, maxRows = Int.MAX_VALUE)
                        }
                    }
                    val relFile = if (stats.rows > 0) {
                        exportedTableCount++
                        totalExportedRows += stats.rows
                        "tables/$t.csv"
                    } else {
                        try { csvFile.delete() } catch (_: Throwable) {}
                        null
                    }
                    tableInfos.add(TableExportInfo(t, relFile, cols, timeCol, timeUnit, totalRowsInDb, stats.rows, stats.minTs, stats.maxTs, null))
                } catch (e: Throwable) {
                    failedTableCount++
                    try { csvFile.delete() } catch (_: Throwable) {}
                    tableInfos.add(TableExportInfo(t, null, cols, timeCol, timeUnit, totalRowsInDb, 0, null, null, "${e.javaClass.simpleName}: ${e.message}"))
                }
            }

            writeSyncProgress("running", "local", 96, "正在生成清单与校验摘要…", "", totalT, totalT, totalExportedRows, 0, startWallMs)
            val durationMs = System.currentTimeMillis() - startWallMs
            writeLocalManifest(runDir, runId, isoTime, startWallMs, pname, prefs.range, windowDays, windowStartMs, durationMs, exportedTableCount, failedTableCount, totalExportedRows, tableInfos)
            writeLocalSummary(runDir, runId, isoTime, pname, prefs.range, durationMs, exportedTableCount, failedTableCount, totalExportedRows, tableInfos)
            writeLatestReadyMarker(stagingBase, runId, exportedTableCount, tableInfos.size, totalExportedRows, failedTableCount, rangeLabel(prefs.range))
            pruneOldStagingDirs(stagingBase, keepCount = 2)

            writeSyncProgress("done", "local", 100, "离线导出完成 · $totalExportedRows 行（$exportedTableCount/${tableInfos.size} 表）", "", totalT, totalT, totalExportedRows, 0, startWallMs)
            lspLog("local export done: runId=$runId, rows=$totalExportedRows, tables=$exportedTableCount/${tableInfos.size}, failed=$failedTableCount, ${durationMs}ms")
            toast("✅ 本地导出完成：$totalExportedRows 行（$exportedTableCount/${tableInfos.size} 表）")
            return true
        } finally {
            closeDatabaseQuietly(db)
        }
    }

    // ======================== 在线自动增量分块上传模式 ========================

    private fun doHttpExport(prefs: ConfigVals, pname: String): Boolean {
        val startMs = System.currentTimeMillis()
        val urls = listOf(prefs.url, prefs.urlExternal, prefs.urlTailscale).map { it.trim() }.filter { it.isNotEmpty() }
        if (urls.isEmpty()) {
            writeSyncProgress("error", "cloud", 100, "未配置服务端上传地址", "", 0, 0, 0L, 0, startMs)
            if (!isScheduled) toast("⚠️ 未配置上传地址（离线导出请开启「仅本地导出」）")
            return false
        }
        val token = prefs.token.trim()

        writeSyncProgress("running", "cloud", 5, "正在连接服务器获取各表同步水位…", "", 0, 0, 0L, 0, startMs)
        val cursor = fetchCursor(urls, token)
        if (cursor == null) {
            val msg = "无法连接服务器或 Token 鉴权失败（/oppo/api/cursor）"
            lspLog("http export abort: $msg")
            writeLastHttpSyncStatus("auth_or_network_error", 0L, 0, prefs.syncNonce, msg)
            writeSyncProgress("error", "cloud", 100, msg, "", 0, 0, 0L, 0, startMs)
            if (!isScheduled) toast("❌ $msg")
            return false
        }
        lspLog("server watermark fetched: ${cursor.size} tables")

        writeSyncProgress("running", "cloud", 12, "水位已获取（${cursor.size} 表），正在打开加密数据库…", "", 0, 0, 0L, 0, startMs)
        val sqliteCls = openSqLite() ?: run {
            writeSyncProgress("error", "cloud", 100, "SQLCipher 加载失败", "", 0, 0, 0L, 0, startMs)
            if (!isScheduled) toast("❌ SQLCipher 加载失败")
            return false
        }
        val db = openDatabaseWithRetry(sqliteCls) ?: run {
            writeSyncProgress("error", "cloud", 100, "数据库打开失败，请确认密钥已提取", "", 0, 0, 0L, 0, startMs)
            return false
        }

        try {
            val tables = listTables(db).filter { it !in httpPrivacyExcluded }
            val totalT = tables.size.coerceAtLeast(1)
            val batchId = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date(startMs)) + "_" + (startMs % 10000)
            lspLog("http incremental export start: batch=$batchId, tables=${tables.size}, chunk=$CHUNK_ROWS")

            val windowDays = rangeDays(prefs.range)
            val initialTs = if (windowDays > 0L) startMs - windowDays * 24L * 3600L * 1000L else 0L

            var chunkFile: File? = null
            var chunkW: BufferedWriter? = null
            var chunkRows = 0L
            var uploadedChunks = 0
            var failedChunks = 0
            var uploadedRowsTotal = 0L
            var chunkIndex = 0
            var scannedTables = 0

            fun ensureChunk(): BufferedWriter {
                if (chunkW == null) {
                    val f = File(ctx.cacheDir, "health_part_${batchId}_${chunkIndex + 1}.csv.gz")
                    chunkFile = f
                    val w = BufferedWriter(OutputStreamWriter(GZIPOutputStream(FileOutputStream(f)), Charsets.UTF_8))
                    w.write("# OPPO Health Incremental Stream (v$APP_VERSION batch=$batchId)\n")
                    chunkW = w
                    chunkRows = 0L
                }
                return chunkW!!
            }

            fun flushChunk(isFinal: Boolean): Boolean {
                if (chunkW == null) return true
                try { chunkW!!.flush(); chunkW!!.close() } catch (_: Throwable) {}
                val f = chunkFile!!
                chunkIndex++
                val totalForMeta = if (isFinal) chunkIndex else 0
                val upPct = if (isFinal) 92 else (86 + (chunkIndex.coerceAtMost(5)))
                writeSyncProgress(
                    "running", "cloud", upPct,
                    if (isFinal) "正在上传最终分块 #$chunkIndex 并触发云端融合…" else "正在上传增量分块 #$chunkIndex…",
                    "", scannedTables, totalT, uploadedRowsTotal, uploadedChunks, startMs
                )
                val ok = uploadWithRetry(f, urls, token, "incremental", batchId, chunkIndex, isFinal, totalForMeta)
                try { f.delete() } catch (_: Throwable) {}
                if (ok) uploadedChunks++ else failedChunks++
                chunkW = null; chunkFile = null; chunkRows = 0L
                return ok
            }

            try {
                for ((idx, t) in tables.withIndex()) {
                    scannedTables = idx + 1
                    val scanPct = 15 + ((idx * 70) / totalT)
                    if (idx == 0 || idx % 3 == 0 || idx == totalT - 1) {
                        writeSyncProgress("running", "cloud", scanPct, "正在比对增量表 ($scannedTables/$totalT)：$t", t, scannedTables, totalT, uploadedRowsTotal, uploadedChunks, startMs)
                    }
                    val (cols, timeCol) = analyzeTable(db, t)
                    if (cols.isEmpty()) continue
                    try {
                        var n = 0
                        if (timeCol != null && timeCol in cols) {
                            val timeUnit = detectTimeUnit(db, t, timeCol)
                            if (timeUnit == "ms" || timeUnit == "sec") {
                                val cutoff = if (cursor.containsKey(t)) {
                                    cursor[t]!!
                                } else {
                                    computeTableCutoff(initialTs, timeUnit)
                                }
                                // 预检是否有新行，避免在空表时创建空分块文件
                                if (hasNewRowsAfter(db, t, timeCol, cutoff)) {
                                    val w = ensureChunk()
                                    n = streamTableByTime(db, t, cols, timeCol, cutoff, w, includeSectionHeader = true).rows
                                    if (n > 0) {
                                        uploadedRowsTotal += n
                                        lspLog("  $t: +$n (cutoff=$cutoff)")
                                        writeSyncProgress("running", "cloud", scanPct, "发现新增：$t (+$n 行)", t, scannedTables, totalT, uploadedRowsTotal, uploadedChunks, startMs)
                                    }
                                }
                            } else {
                                // 如 DBExerciseLoad / DBBreathRateStat (modified_timestamp=0)：仅当行数 <= SMALL_LIMIT 时增量携带
                                val cnt = countTableRows(db, t)
                                if (cnt in 1..SMALL_LIMIT.toLong()) {
                                    val w = ensureChunk()
                                    n = streamUnboundedTable(db, t, cols, w, includeSectionHeader = true, maxRows = SMALL_LIMIT).rows
                                    if (n > 0) {
                                        uploadedRowsTotal += n
                                        lspLog("  $t: +$n (small_stat)")
                                    }
                                }
                            }
                        } else {
                            val cnt = countTableRows(db, t)
                            if (cnt in 1..SMALL_LIMIT.toLong()) {
                                val w = ensureChunk()
                                n = streamUnboundedTable(db, t, cols, w, includeSectionHeader = true, maxRows = SMALL_LIMIT).rows
                                if (n > 0) {
                                    uploadedRowsTotal += n
                                    lspLog("  $t: +$n (small)")
                                }
                            }
                        }
                        chunkRows += n
                        if (chunkRows >= CHUNK_ROWS) {
                            flushChunk(false)
                        }
                    } catch (e: Throwable) {
                        lspLog("  $t fail: $e")
                    }
                }
            } finally {
                if (chunkW != null && chunkRows > 0L) {
                    try { flushChunk(true) } catch (_: Throwable) {}
                } else {
                    if (chunkW != null) {
                        try { chunkW!!.close() } catch (_: Throwable) {}
                        try { chunkFile?.delete() } catch (_: Throwable) {}
                        chunkW = null; chunkFile = null
                    }
                    // 若前序已上传非 final 分块且后续表无新增行，补发一个空 final 封包触发服务端合批入库
                    if (uploadedChunks > 0 && failedChunks == 0) {
                        try {
                            ensureChunk()
                            flushChunk(true)
                        } catch (_: Throwable) {}
                    }
                }
            }

            val durMs = System.currentTimeMillis() - startMs
            lspLog("http incremental done: batch=$batchId, rows=$uploadedRowsTotal, okChunks=$uploadedChunks, failChunks=$failedChunks, ${durMs}ms")

            if (failedChunks > 0) {
                val msg = "有 $failedChunks 个分块上传失败，将在下个周期重试"
                writeLastHttpSyncStatus("partial_failed", uploadedRowsTotal, uploadedChunks, prefs.syncNonce, msg)
                writeSyncProgress("error", "cloud", 100, msg, "", totalT, totalT, uploadedRowsTotal, uploadedChunks, startMs)
                return false
            }
            if (uploadedChunks == 0) {
                val msg = "已是最新，无新增数据"
                writeLastHttpSyncStatus("up_to_date", 0L, 0, prefs.syncNonce, msg)
                writeSyncProgress("up_to_date", "cloud", 100, "同步完成 · $msg", "", totalT, totalT, 0L, 0, startMs)
                return true
            }
            val okMsg = "同步成功：$uploadedRowsTotal 行（$uploadedChunks 分块，${durMs}ms）"
            writeLastHttpSyncStatus("ok", uploadedRowsTotal, uploadedChunks, prefs.syncNonce, okMsg)
            writeSyncProgress("done", "cloud", 100, "同步完成 · 已上传 $uploadedRowsTotal 行（$uploadedChunks 个分块）", "", totalT, totalT, uploadedRowsTotal, uploadedChunks, startMs)
            return true
        } finally {
            closeDatabaseQuietly(db)
        }
    }

    private fun writeSyncProgress(
        state: String,
        mode: String,
        percent: Int,
        phase: String,
        currentTable: String,
        tablesDone: Int,
        tablesTotal: Int,
        rows: Long,
        chunks: Int,
        startedMs: Long,
    ) {
        try {
            val nowMs = System.currentTimeMillis()
            val content = buildString {
                append("state=$state\n")
                append("mode=$mode\n")
                append("percent=${percent.coerceIn(0, 100)}\n")
                append("phase=${phase.replace("\n", " ")}\n")
                append("current_table=$currentTable\n")
                append("tables_done=$tablesDone\n")
                append("tables_total=$tablesTotal\n")
                append("rows=$rows\n")
                append("chunks=$chunks\n")
                append("started_ms=$startedMs\n")
                append("updated_ms=$nowMs\n")
            }
            val tmp = File(ctx.cacheDir, "${SYNC_PROGRESS_FILE}.tmp")
            val target = File(ctx.cacheDir, SYNC_PROGRESS_FILE)
            tmp.writeText(content, Charsets.UTF_8)
            if (!tmp.renameTo(target)) {
                target.writeText(content, Charsets.UTF_8)
                tmp.delete()
            }
        } catch (_: Throwable) {}
    }

    private fun hasNewRowsAfter(db: Any, table: String, timeCol: String, cutoff: Long): Boolean {
        if (cutoff <= 0L) return countTableRows(db, table) > 0L
        return try {
            val rows = query(db, "SELECT 1 FROM ${quoteIdent(table)} WHERE ${quoteIdent(timeCol)} > $cutoff LIMIT 1")
            rows.isNotEmpty()
        } catch (_: Throwable) {
            true
        }
    }

    private fun writeLastHttpSyncStatus(status: String, rows: Long, chunks: Int, nonce: Long, message: String) {
        try {
            val nowMs = System.currentTimeMillis()
            val nowStr = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date(nowMs))
            val content = buildString {
                append("status=$status\n")
                append("last_sync_ms=$nowMs\n")
                append("last_sync_time=$nowStr\n")
                append("last_nonce=$nonce\n")
                append("rows=$rows\n")
                append("chunks=$chunks\n")
                append("message=$message\n")
            }
            File(ctx.cacheDir, LAST_HTTP_SYNC_FILE).writeText(content, Charsets.UTF_8)
        } catch (_: Throwable) {}
    }

    // ======================== 流式分片查询 ========================

    private fun streamTableByTime(
        db: Any,
        table: String,
        cols: List<String>,
        timeCol: String,
        lastTs: Long,
        w: BufferedWriter,
        includeSectionHeader: Boolean,
    ): StreamStats {
        val ti = cols.indexOf(timeCol)
        val colListSql = cols.joinToString(",") { quoteIdent(it) }
        val tableSql = quoteIdent(table)
        val timeColSql = quoteIdent(timeCol)

        var cursorTs = lastTs
        var useGte = false
        var offset = 0
        var n = 0
        var minTs: Long? = null
        var maxTsOverall: Long? = null
        var wroteHeader = false

        while (true) {
            val where = when {
                useGte -> "$timeColSql >= $cursorTs"
                cursorTs > 0L -> "$timeColSql > $cursorTs"
                else -> null
            }
            val sql = buildString {
                append("SELECT ").append(colListSql).append(" FROM ").append(tableSql)
                if (where != null) append(" WHERE ").append(where)
                append(" ORDER BY ").append(timeColSql).append(" ASC LIMIT ").append(BATCH)
                if (offset > 0) append(" OFFSET ").append(offset)
            }
            val batch = query(db, sql)
            if (batch.isEmpty()) break

            if (!wroteHeader) {
                if (includeSectionHeader) {
                    w.write("===TABLE:$table|TIMECOL:$timeCol===\n")
                }
                w.write(cols.joinToString(",") { csvCell(it) })
                w.write("\n")
                wroteHeader = true
            }

            var batchMaxT: Long? = null
            var tiesAtBatchMax = 0
            for (r in batch) {
                w.write(r.joinToString(",") { csvCell(it) })
                w.write("\n")
                n++
                val v = r[ti].toLongOrNull()
                if (v != null) {
                    if (minTs == null || v < minTs) minTs = v
                    if (maxTsOverall == null || v > maxTsOverall) maxTsOverall = v
                    if (batchMaxT == null || v > batchMaxT) {
                        batchMaxT = v
                        tiesAtBatchMax = 1
                    } else if (v == batchMaxT) {
                        tiesAtBatchMax++
                    }
                }
            }
            w.flush()

            if (batch.size < BATCH) break

            if (batchMaxT == null) {
                offset += batch.size
            } else if (useGte && batchMaxT == cursorTs) {
                offset += batch.size
            } else {
                cursorTs = batchMaxT
                useGte = true
                offset = tiesAtBatchMax
            }
        }
        return StreamStats(n, minTs, maxTsOverall)
    }

    private fun streamUnboundedTable(
        db: Any,
        table: String,
        cols: List<String>,
        w: BufferedWriter,
        includeSectionHeader: Boolean,
        maxRows: Int,
    ): StreamStats {
        val colListSql = cols.joinToString(",") { quoteIdent(it) }
        val tableSql = quoteIdent(table)
        var offset = 0
        var n = 0
        var wroteHeader = false

        while (n < maxRows) {
            val limit = minOf(BATCH, maxRows - n)
            val sql = "SELECT $colListSql FROM $tableSql LIMIT $limit OFFSET $offset"
            val batch = query(db, sql)
            if (batch.isEmpty()) break

            if (!wroteHeader) {
                if (includeSectionHeader) {
                    w.write("===TABLE:$table|TIMECOL:===\n")
                }
                w.write(cols.joinToString(",") { csvCell(it) })
                w.write("\n")
                wroteHeader = true
            }
            for (r in batch) {
                w.write(r.joinToString(",") { csvCell(it) })
                w.write("\n")
                n++
            }
            w.flush()
            offset += batch.size
            if (batch.size < limit) break
        }
        return StreamStats(n, null, null)
    }

    private fun quoteIdent(ident: String): String = "\"" + ident.replace("\"", "\"\"") + "\""

    private fun csvCell(raw: String): String {
        val clean = raw.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")
        return if (clean.contains(',') || clean.contains('"')) {
            "\"" + clean.replace("\"", "\"\"") + "\""
        } else {
            clean
        }
    }

    private fun rangeDays(rangeIdx: Int): Long = when (rangeIdx) {
        0 -> 7L
        1 -> 30L
        2 -> INITIAL_DAYS
        3 -> 0L
        else -> INITIAL_DAYS
    }

    private fun rangeLabel(rangeIdx: Int): String = when (rangeIdx) {
        0 -> "最近7天"
        1 -> "最近30天"
        2 -> "最近90天"
        3 -> "全部"
        else -> "最近90天"
    }

    private fun computeTableCutoff(windowStartMs: Long, timeUnit: String): Long {
        if (windowStartMs <= 0L) return 0L
        return when (timeUnit) {
            "ms" -> windowStartMs
            "sec" -> windowStartMs / 1000L
            else -> 0L
        }
    }

    private fun countTableRows(db: Any, table: String): Long {
        return try {
            val rows = query(db, "SELECT COUNT(*) FROM ${quoteIdent(table)}")
            rows.firstOrNull()?.firstOrNull()?.toLongOrNull() ?: 0L
        } catch (_: Throwable) {
            -1L
        }
    }

    private fun detectTimeUnit(db: Any, table: String, timeCol: String): String {
        return try {
            val rows = query(db, "SELECT MAX(${quoteIdent(timeCol)}) FROM ${quoteIdent(table)}")
            val maxVal = rows.firstOrNull()?.firstOrNull()?.toLongOrNull() ?: return "unknown"
            when {
                maxVal in 1_000_000_000_000L..9_999_999_999_999L -> "ms"
                maxVal in 1_000_000_000L..9_999_999_999L -> "sec"
                else -> "unknown"
            }
        } catch (_: Throwable) {
            "unknown"
        }
    }

    // ======================== 服务端游标 & 上传 ========================

    private fun resolveCursorUrl(rawUrl: String): String {
        val u = rawUrl.trim().trimEnd('/')
        return when {
            u.endsWith("/api/upload") -> u.removeSuffix("/api/upload") + "/api/cursor"
            u.endsWith("/api/cursor") -> u
            u.endsWith("/oppo") -> "$u/api/cursor"
            else -> "$u/oppo/api/cursor"
        }
    }

    private fun resolveUploadUrl(rawUrl: String): String {
        val u = rawUrl.trim().trimEnd('/')
        return when {
            u.endsWith("/api/upload") -> u
            u.endsWith("/api/cursor") -> u.removeSuffix("/api/cursor") + "/api/upload"
            u.endsWith("/oppo") -> "$u/api/upload"
            else -> "$u/oppo/api/upload"
        }
    }

    /** 返回 null 表示所有地址均不可达或鉴权失败（与空 map 表示首次无水位区分） */
    private fun fetchCursor(urls: List<String>, token: String): Map<String, Long>? {
        for (u in urls) {
            if (u.isBlank()) continue
            val target = resolveCursorUrl(u)
            try {
                val conn = (URL(target).openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = 10000
                    readTimeout = 15000
                    setRequestProperty("User-Agent", USER_AGENT)
                    if (token.isNotEmpty()) setRequestProperty("Authorization", "Bearer $token")
                }
                val code = conn.responseCode
                if (code == 200) {
                    val body = String(conn.inputStream.readBytes(), Charsets.UTF_8)
                    conn.disconnect()
                    val m = mutableMapOf<String, Long>()
                    Regex("\"([^\"]+)\":\\s*(-?\\d+)").findAll(body).forEach {
                        m[it.groupValues[1]] = it.groupValues[2].toLong()
                    }
                    return m
                } else {
                    lspLog("cursor HTTP $code from $target")
                    conn.disconnect()
                }
            } catch (t: Throwable) {
                lspLog("cursor fail: $target $t")
            }
        }
        return null
    }

    private fun uploadWithRetry(
        f: File,
        urls: List<String>,
        token: String,
        mode: String,
        batchId: String,
        chunkIndex: Int,
        isFinal: Boolean,
        totalChunks: Int,
    ): Boolean {
        val delays = longArrayOf(0L, 2000L, 5000L)
        for (attempt in delays.indices) {
            if (delays[attempt] > 0) {
                try { Thread.sleep(delays[attempt]) } catch (_: InterruptedException) { return false }
            }
            for (u in urls) {
                if (u.isBlank()) continue
                if (tryUpload(f, resolveUploadUrl(u), token, mode, batchId, chunkIndex, isFinal, totalChunks)) {
                    return true
                }
            }
        }
        return false
    }

    private fun tryUpload(
        f: File,
        url: String,
        token: String,
        mode: String,
        batchId: String,
        chunkIndex: Int,
        isFinal: Boolean,
        totalChunks: Int,
    ): Boolean {
        return try {
            val boundary = "----DBKeyHook" + System.currentTimeMillis()
            val conn = (URL(url).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 10000
                readTimeout = 90000
                setRequestProperty("User-Agent", USER_AGENT)
                setRequestProperty("Content-Type", "multipart/form-data; boundary=$boundary")
                if (token.isNotEmpty()) setRequestProperty("Authorization", "Bearer $token")
            }
            val meta = "{\"source\":\"oppo-health\",\"mode\":\"$mode\",\"batch_id\":\"$batchId\"," +
                "\"chunk\":$chunkIndex,\"final\":${if (isFinal) 1 else 0},\"total_chunks\":$totalChunks}"
            val os = conn.outputStream
            os.write("--$boundary\r\nContent-Disposition: form-data; name=\"meta\"\r\n\r\n$meta\r\n".toByteArray(Charsets.UTF_8))
            os.write("--$boundary\r\nContent-Disposition: form-data; name=\"file\"; filename=\"${f.name}\"\r\nContent-Type: application/gzip\r\n\r\n".toByteArray(Charsets.UTF_8))
            f.inputStream().use { is_ ->
                val buf = ByteArray(8192)
                var n: Int
                while (is_.read(buf).also { n = it } > 0) os.write(buf, 0, n)
            }
            os.write("\r\n--$boundary--\r\n".toByteArray(Charsets.UTF_8))
            os.close()
            val code = conn.responseCode
            lspLog("upload chunk#$chunkIndex (final=$isFinal) HTTP $code (${f.length()}B)")
            conn.disconnect()
            code == 200
        } catch (t: Throwable) {
            lspLog("upload fail: $t")
            false
        }
    }

    // ======================== 本地离线落盘辅助 ========================

    private fun writeLocalManifest(
        runDir: File, runId: String, isoTime: String, exportedAtMs: Long, pname: String,
        rangeIdx: Int, windowDays: Long, windowStartMs: Long, durationMs: Long,
        exportedTableCount: Int, failedTableCount: Int, totalExportedRows: Long, tables: List<TableExportInfo>,
    ) {
        val root = JSONObject().apply {
            put("schema_version", 1); put("app_version", APP_VERSION); put("mode", "local_only")
            put("run_id", runId); put("exported_at_iso", isoTime); put("exported_at_ms", exportedAtMs)
            put("process_name", pname); put("db_path", dbPath); put("range_index", rangeIdx)
            put("range_label", rangeLabel(rangeIdx)); put("window_days", windowDays)
            put("window_start_ms", windowStartMs); put("total_tables", tables.size)
            put("exported_tables", exportedTableCount); put("failed_tables", failedTableCount)
            put("total_exported_rows", totalExportedRows); put("duration_ms", durationMs)
            val arr = JSONArray()
            for (t in tables) {
                arr.put(JSONObject().apply {
                    put("name", t.name); put("file", t.file ?: JSONObject.NULL)
                    put("columns", JSONArray(t.columns)); put("time_col", t.timeCol ?: JSONObject.NULL)
                    put("time_unit", t.timeUnit); put("total_rows_in_db", t.totalRowsInDb)
                    put("exported_rows", t.exportedRows); put("min_ts", t.minTs ?: JSONObject.NULL)
                    put("max_ts", t.maxTs ?: JSONObject.NULL); put("error", t.error ?: JSONObject.NULL)
                })
            }
            put("tables", arr)
        }
        File(runDir, "export_manifest.json").writeText(root.toString(2), Charsets.UTF_8)
    }

    private fun writeLocalSummary(
        runDir: File, runId: String, isoTime: String, pname: String, rangeIdx: Int,
        durationMs: Long, exportedTableCount: Int, failedTableCount: Int, totalExportedRows: Long, tables: List<TableExportInfo>,
    ) {
        val sb = StringBuilder()
        sb.append("OPPO Health Local Export Summary\n================================\n")
        sb.append("Run ID        : $runId\nExported At   : $isoTime\nProcess       : $pname\n")
        sb.append("Window        : ${rangeLabel(rangeIdx)}\n")
        sb.append("Tables        : $exportedTableCount non-empty / ${tables.size} total (failed: $failedTableCount)\n")
        sb.append("Exported Rows : $totalExportedRows\nDuration      : ${durationMs} ms\n\n")
        sb.append(String.format(Locale.US, "%-36s %10s %10s  %-24s %s\n", "TABLE", "EXPORTED", "DB_TOTAL", "TIME_COL[UNIT]", "STATUS"))
        sb.append("-".repeat(96)).append("\n")
        for (t in tables) {
            val tc = if (t.timeCol != null) "${t.timeCol}[${t.timeUnit}]" else "-"
            val st = when {
                t.error != null -> "ERROR: ${t.error}"
                t.exportedRows > 0 -> "OK"
                t.totalRowsInDb == 0L -> "EMPTY_IN_DB"
                else -> "FILTERED_0"
            }
            sb.append(String.format(Locale.US, "%-36s %10d %10d  %-24s %s\n", t.name, t.exportedRows, t.totalRowsInDb, tc, st))
        }
        File(runDir, "summary.txt").writeText(sb.toString(), Charsets.UTF_8)
    }

    private fun writeLatestReadyMarker(
        stagingBase: File, runId: String, exportedTableCount: Int, totalTableCount: Int,
        totalExportedRows: Long, failedTableCount: Int, rangeLabel: String,
    ) {
        val content = "run_id=$runId\nexported_tables=$exportedTableCount\ntotal_tables=$totalTableCount\n" +
            "total_rows=$totalExportedRows\nfailed_tables=$failedTableCount\nrange_label=$rangeLabel\n"
        val tmp = File(stagingBase, "$LATEST_READY_FILE.tmp")
        val target = File(stagingBase, LATEST_READY_FILE)
        tmp.writeText(content, Charsets.UTF_8)
        if (!tmp.renameTo(target)) {
            target.writeText(content, Charsets.UTF_8)
            try { tmp.delete() } catch (_: Throwable) {}
        }
    }

    private fun pruneOldStagingDirs(stagingBase: File, keepCount: Int) {
        try {
            val dirs = stagingBase.listFiles { f -> f.isDirectory && Regex("^\\d{8}_\\d{6}$").matches(f.name) }
                ?.sortedByDescending { it.name } ?: return
            for (d in dirs.drop(keepCount)) d.deleteRecursively()
        } catch (_: Throwable) {}
    }

    // ======================== SQLCipher 反射访问 ========================

    private fun listTables(db: Any): List<String> {
        val rows = query(db, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        return rows.map { it[0] }.filter { it !in excludedTables }
    }

    private fun analyzeTable(db: Any, table: String): Pair<List<String>, String?> {
        val rows = query(db, "PRAGMA table_info(${quoteIdent(table)})")
        val cols = rows.map { it[1] }
        var timeCol: String? = null
        for (c in cols) { if (c in timeColKeywords) { timeCol = c; break } }
        if (timeCol == null) timeCol = cols.firstOrNull { it.contains("timestamp", ignoreCase = true) }
        return Pair(cols, timeCol)
    }

    private fun openSqLite(): Class<*>? {
        val candidates = listOf("net.zetetic.database.sqlcipher.SQLiteDatabase", "net.sqlcipher.database.SQLiteDatabase")
        val loaders = mutableListOf<ClassLoader>(ctx.classLoader, cl)
        for (cn in candidates) { try { Class.forName(cn).classLoader?.let { loaders.add(it) } } catch (_: Throwable) {} }
        for (cn in candidates) for (l in loaders) { try { return Class.forName(cn, false, l) } catch (_: Throwable) {} }
        return null
    }

    private fun openDatabaseWithRetry(sqliteCls: Class<*>): Any? {
        for (attempt in 1..6) {
            try {
                return openDatabase(sqliteCls, dbPath, dbKey)
            } catch (t: Throwable) {
                val cause = (t as? java.lang.reflect.InvocationTargetException)?.targetException ?: t
                val emsg = cause.message ?: ""
                lspLog("openDatabase attempt#$attempt failed: ${cause.javaClass.simpleName}: $emsg")
                // 若明确为密钥不匹配错误，立刻清理错误缓存以便重新抓取 database.db 主密钥
                if (emsg.contains("not a database", ignoreCase = true) || emsg.contains("file is encrypted", ignoreCase = true)) {
                    try { File(ctx.cacheDir, "dbkey_result.txt").delete() } catch (_: Throwable) {}
                    return null
                }
                if (attempt == 6) return null
                Thread.sleep(3000)
            }
        }
        return null
    }

    private fun openDatabase(sqliteCls: Class<*>, path: String, key: String): Any {
        val factoryCls = Class.forName("${sqliteCls.name}\$CursorFactory", false, sqliteCls.classLoader)
        val hookCls = Class.forName("net.zetetic.database.sqlcipher.SQLiteDatabaseHook", false, sqliteCls.classLoader)
        val m = sqliteCls.getDeclaredMethod(
            "openDatabase",
            String::class.java, String::class.java, factoryCls, Int::class.javaPrimitiveType, hookCls
        )
        m.isAccessible = true
        return m.invoke(null, path, key, null, 268435456, null)!!
    }

    private fun closeDatabaseQuietly(db: Any) {
        try { db.javaClass.getMethod("close").invoke(db) } catch (_: Throwable) {}
    }

    private fun query(db: Any, sql: String): List<Array<String>> {
        val rawQuery = db.javaClass.getMethod("rawQuery", String::class.java, Array<String>::class.java)
        val cursor = rawQuery.invoke(db, sql, null)!!
        val rows = mutableListOf<Array<String>>()
        try {
            val moveToNext: Method = cursor.javaClass.getMethod("moveToNext")
            val getColumnCount: Method = cursor.javaClass.getMethod("getColumnCount")
            val getString: Method = cursor.javaClass.getMethod("getString", Int::class.javaPrimitiveType)
            val getType: Method? = try { cursor.javaClass.getMethod("getType", Int::class.javaPrimitiveType) } catch (_: Throwable) { null }
            val getBlob: Method? = try { cursor.javaClass.getMethod("getBlob", Int::class.javaPrimitiveType) } catch (_: Throwable) { null }
            val cols = getColumnCount.invoke(cursor) as Int
            while (moveToNext.invoke(cursor) as Boolean) {
                val row = Array(cols) { "" }
                for (i in 0 until cols) {
                    val colType = try { if (getType != null) getType.invoke(cursor, i) as Int else -1 } catch (_: Throwable) { -1 }
                    row[i] = when (colType) {
                        FIELD_TYPE_NULL -> ""
                        FIELD_TYPE_BLOB -> formatBlob(getBlob, cursor, i)
                        else -> try { getString.invoke(cursor, i)?.toString() ?: "" } catch (_: Throwable) { formatBlob(getBlob, cursor, i) }
                    }
                }
                rows.add(row)
            }
        } finally {
            try { cursor.javaClass.getMethod("close").invoke(cursor) } catch (_: Throwable) {}
        }
        return rows
    }

    private fun formatBlob(getBlob: Method?, cursor: Any, colIdx: Int): String {
        return try {
            val bytes = getBlob?.invoke(cursor, colIdx) as? ByteArray ?: return ""
            "<BLOB:${bytes.size}B>"
        } catch (_: Throwable) {
            "<BLOB>"
        }
    }
}
