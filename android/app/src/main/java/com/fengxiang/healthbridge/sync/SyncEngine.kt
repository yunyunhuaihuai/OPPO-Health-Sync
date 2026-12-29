package com.fengxiang.healthbridge.sync

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.BatteryManager
import com.fengxiang.healthbridge.BuildConfig
import com.fengxiang.healthbridge.data.PendingBatchRow
import com.fengxiang.healthbridge.data.SyncDatabase
import com.fengxiang.healthbridge.health.HealthCapabilities
import com.fengxiang.healthbridge.health.HealthConnectReader
import com.fengxiang.healthbridge.model.BatchHeaderLine
import com.fengxiang.healthbridge.model.BatchMeta
import com.fengxiang.healthbridge.model.ProbeReportLine
import com.fengxiang.healthbridge.model.RecordLine
import com.fengxiang.healthbridge.network.WebDavResult
import com.fengxiang.healthbridge.network.WebDavUploader
import com.fengxiang.healthbridge.security.CredentialStore
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.int
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.CancellationException
import java.io.BufferedOutputStream
import java.io.File
import java.io.FileOutputStream
import java.security.DigestOutputStream
import java.security.MessageDigest
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.time.temporal.ChronoUnit
import java.util.UUID
import java.util.zip.GZIPOutputStream

data class SyncOutcome(
    val success: Boolean,
    val shouldRetry: Boolean,
    val authFailed: Boolean = false,
    val recordsRead: Int = 0,
    val samplesRead: Int = 0,
    val batchesUploaded: Int = 0,
    val bytesUploaded: Long = 0,
    val batchesConfirmed: Int = 0,
    val durationMs: Long = 0,
    val summary: String = ""
)

class SyncEngine(private val context: Context) {

    private val store = CredentialStore(context)
    private val db = SyncDatabase(context)
    private val reader = HealthConnectReader(context)
    private val json = Json { encodeDefaults = true; explicitNulls = false }
    private val batchDir = File(context.filesDir, "pending_batches").apply { mkdirs() }

    companion object {
        private val syncLock = Mutex()
        private val FILE_TS_FMT: DateTimeFormatter =
            DateTimeFormatter.ofPattern("yyyyMMdd'T'HHmmss'Z'").withZone(ZoneOffset.UTC)
        private const val HEARTBEAT_INTERVAL_MS = 24L * 3600L * 1000L
        private const val BACKFILL_CHUNK_DAYS = 7L
        private const val MAX_BACKFILL_CHUNKS_PER_RUN = 3
        private const val QUEUE_WARNING_BYTES = 100L * 1024L * 1024L // 100 MiB warning threshold (never drops!)
    }

    suspend fun runProbeOnly(): ProbeReportLine {
        val report = reader.runProbe(probeWindowDays = 7)
        val encoded = json.encodeToString(report)
        db.setState(SyncDatabase.KEY_LAST_PROBE_JSON, encoded)
        db.addLog("INFO", "probe", "探测完成: 授权=${report.grantedPermissionCount}, 心率点=${report.hrDensity.totalSamples}, 后台读取=${report.bgReadGranted}, 历史读取=${report.historyReadGranted}")
        return report
    }

    suspend fun enqueueStrength(payload: JsonObject): Boolean = syncLock.withLock {
        if ("exercise_session" !in store.enabledDataTypes) return@withLock false
        val caps = reader.inspectCapabilities()
        if ("android.permission.health.READ_EXERCISE" !in caps.grantedPermissions) return@withLock false
        val key = "strength/" + payload.getValue("minute").jsonPrimitive.content + "/" +
            payload.getValue("duration_s").jsonPrimitive.int
        val hash = MessageDigest.getInstance("SHA-256").digest(payload.toString().toByteArray())
            .joinToString("") { "%02x".format(it) }
        if (db.getState(key) == hash) return@withLock false
        val record = RecordLine(operation="upsert", dataType="strength_detail",
            originalRecordId=hash, sourcePackage="com.heytap.health",
            lastModifiedTimeMs=System.currentTimeMillis(), payload=payload)
        val batch = writeBatchFile("strength_detail", caps, listOf(record),
            payload.getValue("set_count").jsonPrimitive.int, null, null, null)
        db.enqueueBatchAndAdvanceState(batch, mapOf(key to hash))
        db.addLog("INFO", "strength", "OPPO 运动详情已校验并入队")
        true
    }

    suspend fun runSync(isManual: Boolean, includeProbe: Boolean = false): SyncOutcome = syncLock.withLock {
        try {
            syncLocked(isManual, includeProbe)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            val msg = "同步中断，本次未提交的进度将重试（${e.javaClass.simpleName}）"
            db.setState(SyncDatabase.KEY_LAST_ERROR, msg)
            db.addLog("WARN", "sync", msg)
            SyncOutcome(false, shouldRetry=true, summary=msg)
        }
    }

    private suspend fun syncLocked(isManual: Boolean, includeProbe: Boolean): SyncOutcome {
        val t0 = System.currentTimeMillis()
        if (!isManual && db.getStateBool(SyncDatabase.KEY_AUTH_ERROR_PAUSED, false)) {
            return SyncOutcome(
                success = false,
                shouldRetry = false,
                authFailed = true,
                summary = "因认证错误暂停自动重试，请在设置中修正 WebDAV 密码后手动同步"
            )
        }

        val caps = reader.inspectCapabilities()
        if (!caps.sdkAvailable) {
            val msg = "Health Connect 不可用: ${caps.sdkStatusLabel}"
            db.setState(SyncDatabase.KEY_LAST_ERROR, msg)
            db.addLog("ERROR", "read", msg)
            return SyncOutcome(false, shouldRetry = false, summary = msg)
        }

        val enabledKeys = store.enabledDataTypes
        val grantedDataCount = com.fengxiang.healthbridge.health.HealthConnectSpec.ENTRIES.count {
            it.key in enabledKeys && it.permission in caps.grantedPermissions
        }
        if (grantedDataCount == 0) {
            val msg = "尚未授予任何 Health Connect 读取权限"
            db.setState(SyncDatabase.KEY_LAST_ERROR, msg)
            db.addLog("WARN", "read", msg)
            return SyncOutcome(false, shouldRetry = false, summary = msg)
        }

        // Background guard: if running in background without background read permission, do not fake success!
        if (!isManual && !caps.bgReadGranted) {
            val msg = "未获得后台读取权限 (READ_HEALTH_DATA_IN_BACKGROUND)，跳过后台读取，请打开应用手动同步或授予后台读取权限"
            db.setState(SyncDatabase.KEY_LAST_ERROR, msg)
            db.addLog("WARN", "read", msg)
            return SyncOutcome(false, shouldRetry = false, summary = msg)
        }

        var totalRecordsRead = 0
        var totalSamplesRead = 0
        var latestDataMs = db.getStateLong(SyncDatabase.KEY_LATEST_HEALTH_DATA_MS, 0L)

        // Optional probe attachment on first sync or manual probe
        val probeLine: ProbeReportLine? = if (includeProbe || db.getState(SyncDatabase.KEY_LAST_PROBE_JSON).isNullOrBlank()) {
            runCatching { runProbeOnly() }.getOrNull()
        } else null

        // Phase A: Ensure Changes Token exists BEFORE initial read so nothing between backfill & incremental is missed!
        var changesToken = db.getState(SyncDatabase.KEY_CHANGES_TOKEN)
        if (changesToken.isNullOrBlank()) {
            changesToken = runCatching { reader.getChangesToken(caps.grantedPermissions, enabledKeys) }.getOrNull()
            if (!changesToken.isNullOrBlank()) {
                db.setStateMulti(
                    mapOf(
                        SyncDatabase.KEY_CHANGES_TOKEN to changesToken,
                        SyncDatabase.KEY_CHANGES_TOKEN_CREATED_MS to System.currentTimeMillis().toString()
                    )
                )
            }
        }

        val now = Instant.now()
        val quickDone = db.getStateBool(SyncDatabase.KEY_QUICK_INITIAL_DONE, false)

        // Phase B: Quick 7-day initial sync so real data appears immediately
        if (!quickDone) {
            val start7d = now.minus(7, ChronoUnit.DAYS)
            val (recs, samples, maxTs) = reader.readRange(start7d, now, caps.grantedPermissions, enabledKeys, store.includeWorkoutNotes)
            totalRecordsRead += recs.size
            totalSamplesRead += samples
            if (maxTs != null && maxTs > latestDataMs) latestDataMs = maxTs

            val targetDays = if (caps.historyReadGranted) store.backfillDays else minOf(store.backfillDays, 30)
            val backfillTarget = now.minus(targetDays.toLong(), ChronoUnit.DAYS)
            val updates = mutableMapOf(
                SyncDatabase.KEY_QUICK_INITIAL_DONE to "true",
                SyncDatabase.KEY_BACKFILL_CURSOR_MS to start7d.toEpochMilli().toString(),
                SyncDatabase.KEY_BACKFILL_TARGET_MS to backfillTarget.toEpochMilli().toString(),
                SyncDatabase.KEY_BACKFILL_DONE to (if (targetDays <= 7) "true" else "false"),
                SyncDatabase.KEY_LAST_READ_MS to System.currentTimeMillis().toString()
            )
            if (latestDataMs > 0) updates[SyncDatabase.KEY_LATEST_HEALTH_DATA_MS] = latestDataMs.toString()

            if (recs.isNotEmpty() || probeLine != null) {
                val batch = writeBatchFile(
                    syncKind = "quick_initial",
                    caps = caps,
                    records = recs,
                    sampleCount = samples,
                    windowStart = start7d,
                    windowEnd = now,
                    probeLine = probeLine
                )
                db.enqueueBatchAndAdvanceState(batch, updates)
                db.addLog("INFO", "read", "首次7天快同步入队: 记录=${recs.size}, 采样点=$samples")
            } else {
                db.setStateMulti(updates)
                db.addLog("INFO", "read", "首次7天快同步完成，当前时间窗内无记录")
            }
        } else {
            // Phase C: Incremental sync via Changes API (with fallback overlap if token expired or unavailable)
            if (!changesToken.isNullOrBlank()) {
                val chRes = reader.readChanges(changesToken, store.includeWorkoutNotes)
                if (!chRes.tokenExpired) {
                    totalRecordsRead += chRes.records.size
                    totalSamplesRead += chRes.sampleCount
                    if (chRes.latestTimestampMs != null && chRes.latestTimestampMs > latestDataMs) {
                        latestDataMs = chRes.latestTimestampMs
                    }
                    val updates = mutableMapOf(
                        SyncDatabase.KEY_LAST_READ_MS to System.currentTimeMillis().toString()
                    )
                    if (!chRes.nextToken.isNullOrBlank()) {
                        updates[SyncDatabase.KEY_CHANGES_TOKEN] = chRes.nextToken
                    }
                    if (latestDataMs > 0) updates[SyncDatabase.KEY_LATEST_HEALTH_DATA_MS] = latestDataMs.toString()

                    if (chRes.records.isNotEmpty() || probeLine != null) {
                        val batch = writeBatchFile(
                            syncKind = "incremental",
                            caps = caps,
                            records = chRes.records,
                            sampleCount = chRes.sampleCount,
                            windowStart = null,
                            windowEnd = now,
                            probeLine = probeLine
                        )
                        db.enqueueBatchAndAdvanceState(batch, updates)
                        db.addLog("INFO", "read", "增量读取入队: 变更记录=${chRes.records.size}, 采样点=${chRes.sampleCount}")
                    } else {
                        db.setStateMulti(updates)
                    }
                } else {
                    // Token expired -> obtain fresh token and reconcile last 7 days with overlap (idempotent on server!)
                    db.addLog("WARN", "read", "Changes Token 已失效，执行7天重叠窗口对账")
                    val freshToken = runCatching { reader.getChangesToken(caps.grantedPermissions, enabledKeys) }.getOrNull()
                        ?: error("Changes token unavailable")
                    val startRec = now.minus(7, ChronoUnit.DAYS)
                    val (recs, samples, maxTs) = reader.readRange(startRec, now, caps.grantedPermissions, enabledKeys, store.includeWorkoutNotes)
                    totalRecordsRead += recs.size
                    totalSamplesRead += samples
                    if (maxTs != null && maxTs > latestDataMs) latestDataMs = maxTs
                    val updates = mutableMapOf(
                        SyncDatabase.KEY_LAST_READ_MS to System.currentTimeMillis().toString()
                    )
                    if (!freshToken.isNullOrBlank()) {
                        updates[SyncDatabase.KEY_CHANGES_TOKEN] = freshToken
                        updates[SyncDatabase.KEY_CHANGES_TOKEN_CREATED_MS] = System.currentTimeMillis().toString()
                    }
                    if (latestDataMs > 0) updates[SyncDatabase.KEY_LATEST_HEALTH_DATA_MS] = latestDataMs.toString()
                    if (recs.isNotEmpty()) {
                        val batch = writeBatchFile("reconcile", caps, recs, samples, startRec, now, probeLine)
                        db.enqueueBatchAndAdvanceState(batch, updates)
                    } else {
                        db.setStateMulti(updates)
                    }
                }
            }

            // Phase D: Resumable chunked historical backfill (prefer charging + Wi-Fi unless manual)
            val backfillDone = db.getStateBool(SyncDatabase.KEY_BACKFILL_DONE, true)
            if (!backfillDone && (isManual || canRunBackfillNow())) {
                var cursorMs = db.getStateLong(SyncDatabase.KEY_BACKFILL_CURSOR_MS, 0L)
                val targetMs = db.getStateLong(SyncDatabase.KEY_BACKFILL_TARGET_MS, 0L)
                var chunks = 0
                while (cursorMs > targetMs && chunks < MAX_BACKFILL_CHUNKS_PER_RUN) {
                    val chunkEnd = Instant.ofEpochMilli(cursorMs)
                    val chunkStartMs = maxOf(targetMs, chunkEnd.minus(BACKFILL_CHUNK_DAYS, ChronoUnit.DAYS).toEpochMilli())
                    val chunkStart = Instant.ofEpochMilli(chunkStartMs)
                    val (recs, samples, maxTs) = reader.readRange(chunkStart, chunkEnd, caps.grantedPermissions, enabledKeys, store.includeWorkoutNotes)
                    totalRecordsRead += recs.size
                    totalSamplesRead += samples
                    if (maxTs != null && maxTs > latestDataMs) latestDataMs = maxTs

                    val finished = chunkStartMs <= targetMs
                    val updates = mutableMapOf(
                        SyncDatabase.KEY_BACKFILL_CURSOR_MS to chunkStartMs.toString(),
                        SyncDatabase.KEY_BACKFILL_DONE to finished.toString()
                    )
                    if (latestDataMs > 0) updates[SyncDatabase.KEY_LATEST_HEALTH_DATA_MS] = latestDataMs.toString()

                    if (recs.isNotEmpty()) {
                        val batch = writeBatchFile("backfill", caps, recs, samples, chunkStart, chunkEnd, null)
                        db.enqueueBatchAndAdvanceState(batch, updates)
                        db.addLog("INFO", "backfill", "历史补传分段入队: ${chunkStart.toString().take(10)}~${chunkEnd.toString().take(10)}, 记录=${recs.size}")
                    } else {
                        db.setStateMulti(updates)
                    }
                    cursorMs = chunkStartMs
                    chunks++
                }
            }
        }

        // Phase E: Lightweight heartbeat at most once per 24h when nothing new is queued
        val pendingCountBeforeUpload = db.countPendingUpload()
        val lastHeartbeat = db.getStateLong(SyncDatabase.KEY_LAST_HEARTBEAT_MS, 0L)
        val nowMs = System.currentTimeMillis()
        if (pendingCountBeforeUpload == 0 && (nowMs - lastHeartbeat) >= HEARTBEAT_INTERVAL_MS) {
            val hbBatch = writeBatchFile("heartbeat", caps, emptyList(), 0, null, now, null)
            db.enqueueBatchAndAdvanceState(hbBatch, mapOf(SyncDatabase.KEY_LAST_HEARTBEAT_MS to nowMs.toString()))
        }

        // Queue capacity monitoring (warn only, NEVER drop unuploaded data!)
        val queuedBytes = db.totalQueuedBytes()
        if (queuedBytes > QUEUE_WARNING_BYTES) {
            db.addLog("WARN", "queue", "待上传本地队列占用超过 100 MiB (${queuedBytes / (1024 * 1024)} MiB)，请检查网络与服务器连接")
        }

        // Phase F: Fast no-op exit when nothing pending & nothing awaiting confirmation
        val queuedBatches = db.getBatchesByStatuses(listOf("queued"))
        val uploadedBatches = db.getBatchesByStatuses(listOf("uploaded"))
        if (queuedBatches.isEmpty() && uploadedBatches.isEmpty()) {
            val dur = System.currentTimeMillis() - t0
            db.setStateMulti(
                mapOf(
                    SyncDatabase.KEY_LAST_SYNC_RECORDS to "0",
                    SyncDatabase.KEY_LAST_SYNC_SAMPLES to "0",
                    SyncDatabase.KEY_LAST_SYNC_BYTES to "0",
                    SyncDatabase.KEY_LAST_SYNC_DURATION_MS to dur.toString(),
                    SyncDatabase.KEY_LAST_ERROR to ""
                )
            )
            return SyncOutcome(true, shouldRetry = false, durationMs = dur, summary = "无新增健康数据，已快速结束")
        }

        // Phase G: Upload queued batches & fetch server receipts
        val password = store.getPassword()
        if (password.isNullOrEmpty()) {
            val msg = "数据已安全暂存本地队列(${queuedBatches.size}批)，请在设置中填写 WebDAV 密码后上传"
            db.setState(SyncDatabase.KEY_LAST_ERROR, msg)
            db.setState(SyncDatabase.KEY_LAST_WEBDAV_STATUS, "未配置密码")
            return SyncOutcome(false, shouldRetry = false, recordsRead = totalRecordsRead, samplesRead = totalSamplesRead, durationMs = System.currentTimeMillis() - t0, summary = msg)
        }

        val uploader = WebDavUploader(store.webdavUrl, store.webdavUsername, password)
        var batchesUploaded = 0
        var bytesUploaded = 0L

        for (b in queuedBatches) {
            val file = File(b.filePath)
            val meta = BatchMeta(
                batchId = b.batchId,
                filename = b.filename,
                sizeBytes = b.sizeBytes,
                sha256 = b.sha256,
                recordCount = b.recordCount,
                sampleCount = b.sampleCount,
                syncKind = b.syncKind,
                appVersion = BuildConfig.VERSION_NAME,
                installId = store.installId,
                generatedAtUtc = Instant.ofEpochMilli(b.createdAtMs).toString(),
                windowStartUtc = b.windowStartUtc,
                windowEndUtc = b.windowEndUtc
            )
            when (val res = uploader.uploadBatchAtomic(file, meta)) {
                is WebDavResult.Success -> {
                    val upNow = System.currentTimeMillis()
                    db.markBatchUploaded(b.batchId, upNow)
                    db.setStateMulti(
                        mapOf(
                            SyncDatabase.KEY_LAST_UPLOAD_MS to upNow.toString(),
                            SyncDatabase.KEY_LAST_WEBDAV_STATUS to "正常",
                            SyncDatabase.KEY_AUTH_ERROR_PAUSED to "false",
                            SyncDatabase.KEY_LAST_ERROR to ""
                        )
                    )
                    batchesUploaded++
                    bytesUploaded += b.sizeBytes
                    db.addLog("INFO", "upload", "上传成功: ${b.filename} (${b.sizeBytes} B, 记录=${b.recordCount}, 采样点=${b.sampleCount})")
                }
                is WebDavResult.AuthError -> {
                    db.markBatchUploadFailed(b.batchId, res.message)
                    db.setStateMulti(
                        mapOf(
                            SyncDatabase.KEY_LAST_ERROR to res.message,
                            SyncDatabase.KEY_LAST_WEBDAV_STATUS to "认证失败",
                            SyncDatabase.KEY_AUTH_ERROR_PAUSED to "true"
                        )
                    )
                    db.addLog("ERROR", "upload", res.message)
                    return SyncOutcome(false, shouldRetry = false, authFailed = true, recordsRead = totalRecordsRead, samplesRead = totalSamplesRead, batchesUploaded = batchesUploaded, bytesUploaded = bytesUploaded, durationMs = System.currentTimeMillis() - t0, summary = res.message)
                }
                is WebDavResult.ConfigError -> {
                    db.setState(SyncDatabase.KEY_LAST_ERROR, res.message)
                    db.setState(SyncDatabase.KEY_LAST_WEBDAV_STATUS, "配置错误")
                    db.addLog("ERROR", "upload", res.message)
                    return SyncOutcome(false, shouldRetry = false, recordsRead = totalRecordsRead, samplesRead = totalSamplesRead, durationMs = System.currentTimeMillis() - t0, summary = res.message)
                }
                is WebDavResult.TransientError -> {
                    db.markBatchUploadFailed(b.batchId, res.message)
                    db.setState(SyncDatabase.KEY_LAST_ERROR, res.message)
                    db.setState(SyncDatabase.KEY_LAST_WEBDAV_STATUS, "临时异常")
                    db.addLog("WARN", "upload", "上传将退避重试: ${res.message}")
                    return SyncOutcome(false, shouldRetry = true, recordsRead = totalRecordsRead, samplesRead = totalSamplesRead, batchesUploaded = batchesUploaded, bytesUploaded = bytesUploaded, durationMs = System.currentTimeMillis() - t0, summary = res.message)
                }
            }
        }

        // Phase H: Fetch server receipts in one request & clean up confirmed local files
        var confirmedCount = 0
        val unconfirmed = db.getBatchesByStatuses(listOf("uploaded"))
        if (unconfirmed.isNotEmpty()) {
            when (val rRes = uploader.fetchReceiptIndex()) {
                is WebDavResult.Success -> {
                    val idx = rRes.value
                    if (idx != null) {
                        for (b in unconfirmed) {
                            val r = idx.receipts[b.batchId]
                            if (r != null && (r.status == "ingested" || r.status == "duplicate") && (r.sha256.isEmpty() || r.sha256 == b.sha256)) {
                                db.markBatchConfirmedAndDeleteFile(b.batchId)
                                confirmedCount++
                            }
                        }
                        if (confirmedCount > 0) {
                            db.setState(SyncDatabase.KEY_LAST_SERVER_CONFIRM_MS, System.currentTimeMillis().toString())
                            db.addLog("INFO", "receipt", "服务器已确认入库 $confirmedCount 批，本地临时文件已清理")
                        }
                    }
                }
                else -> Unit // Will check receipts cleanly on next sync
            }
        }

        val dur = System.currentTimeMillis() - t0
        db.setStateMulti(
            mapOf(
                SyncDatabase.KEY_LAST_SYNC_RECORDS to totalRecordsRead.toString(),
                SyncDatabase.KEY_LAST_SYNC_SAMPLES to totalSamplesRead.toString(),
                SyncDatabase.KEY_LAST_SYNC_BYTES to bytesUploaded.toString(),
                SyncDatabase.KEY_LAST_SYNC_DURATION_MS to dur.toString()
            )
        )
        val summary = "完成: 读取${totalRecordsRead}条(${totalSamplesRead}采样点), 上传${batchesUploaded}批(${bytesUploaded}B), 确认${confirmedCount}批"
        return SyncOutcome(
            success = true,
            shouldRetry = false,
            recordsRead = totalRecordsRead,
            samplesRead = totalSamplesRead,
            batchesUploaded = batchesUploaded,
            bytesUploaded = bytesUploaded,
            batchesConfirmed = confirmedCount,
            durationMs = dur,
            summary = summary
        )
    }

    private fun canRunBackfillNow(): Boolean {
        if (!store.backfillChargingWifiOnly) return true
        val bmIntent = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val status = bmIntent?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
        val isCharging = status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
        val net = cm?.activeNetwork
        val nc = cm?.getNetworkCapabilities(net)
        val isWifi = nc?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) == true
        return isCharging && isWifi
    }

    private fun writeBatchFile(
        syncKind: String,
        caps: HealthCapabilities,
        records: List<RecordLine>,
        sampleCount: Int,
        windowStart: Instant?,
        windowEnd: Instant?,
        probeLine: ProbeReportLine?
    ): PendingBatchRow {
        val now = Instant.now()
        val batchId = UUID.randomUUID().toString()
        val filename = "healthbridge_${FILE_TS_FMT.format(now)}_$batchId.ndjson.gz"
        val outFile = File(batchDir, filename)
        val tmpFile = File(batchDir, ".$filename.tmp")

        val md = MessageDigest.getInstance("SHA-256")
        FileOutputStream(tmpFile).use { fos ->
            DigestOutputStream(fos, md).use { dos ->
                GZIPOutputStream(BufferedOutputStream(dos, 32 * 1024)).use { gzos ->
                    val header = BatchHeaderLine(
                        sourceProvider = if (syncKind == "strength_detail") "oppo_ui" else "android_health_connect",
                        batchId = batchId,
                        appVersion = BuildConfig.VERSION_NAME,
                        installId = store.installId,
                        syncKind = syncKind,
                        generatedAtUtc = now.toString(),
                        sdkStatus = caps.sdkStatus,
                        bgReadSupported = caps.bgReadSupported,
                        bgReadGranted = caps.bgReadGranted,
                        historyReadSupported = caps.historyReadSupported,
                        historyReadGranted = caps.historyReadGranted,
                        windowStartUtc = windowStart?.toString(),
                        windowEndUtc = windowEnd?.toString()
                    )
                    gzos.write((json.encodeToString(header) + "\n").toByteArray(Charsets.UTF_8))
                    if (probeLine != null) {
                        gzos.write((json.encodeToString(probeLine) + "\n").toByteArray(Charsets.UTF_8))
                    }
                    for (rec in records) {
                        gzos.write((json.encodeToString(rec) + "\n").toByteArray(Charsets.UTF_8))
                    }
                }
            }
        }
        if (!tmpFile.renameTo(outFile)) {
            tmpFile.copyTo(outFile, overwrite = true)
            tmpFile.delete()
        }
        val shaHex = md.digest().joinToString("") { "%02x".format(it) }
        return PendingBatchRow(
            batchId = batchId,
            filePath = outFile.absolutePath,
            filename = filename,
            sha256 = shaHex,
            sizeBytes = outFile.length(),
            recordCount = records.size,
            sampleCount = sampleCount,
            syncKind = syncKind,
            windowStartUtc = windowStart?.toString(),
            windowEndUtc = windowEnd?.toString(),
            status = "queued",
            createdAtMs = now.toEpochMilli(),
            uploadedAtMs = null,
            retryCount = 0,
            lastError = null
        )
    }
}
