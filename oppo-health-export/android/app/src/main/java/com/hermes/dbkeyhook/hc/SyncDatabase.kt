package com.hermes.dbkeyhook.hc

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import java.io.File

data class PendingBatchRow(
    val batchId: String,
    val filePath: String,
    val filename: String,
    val sha256: String,
    val sizeBytes: Long,
    val recordCount: Int,
    val sampleCount: Int,
    val syncKind: String,
    val windowStartUtc: String?,
    val windowEndUtc: String?,
    val status: String, // "queued", "uploaded", "confirmed"
    val createdAtMs: Long,
    val uploadedAtMs: Long?,
    val retryCount: Int,
    val lastError: String?,
)

data class SyncLogRow(
    val id: Long,
    val timestampMs: Long,
    val level: String,
    val stage: String,
    val message: String,
)

class SyncDatabase(context: Context) : SQLiteOpenHelper(context, DB_NAME, null, DB_VERSION) {

    companion object {
        private const val DB_NAME = "healthbridge_sync.db"
        private const val DB_VERSION = 1

        const val KEY_CHANGES_TOKEN = "changes_token"
        const val KEY_CHANGES_TOKEN_CREATED_MS = "changes_token_created_ms"
        const val KEY_PER_TYPE_TOKEN_MIGRATED = "per_type_token_migrated_v1"
        const val KEY_QUICK_INITIAL_DONE = "quick_initial_done"

        fun perTypeTokenKey(dataTypeKey: String): String = "changes_token_type_$dataTypeKey"
        const val KEY_BACKFILL_DONE = "backfill_done"
        const val KEY_BACKFILL_CURSOR_MS = "backfill_cursor_ms"
        const val KEY_BACKFILL_TARGET_MS = "backfill_target_ms"
        const val KEY_LAST_READ_MS = "last_read_ms"
        const val KEY_LAST_UPLOAD_MS = "last_upload_ms"
        const val KEY_LAST_SERVER_CONFIRM_MS = "last_server_confirm_ms"
        const val KEY_LAST_HEARTBEAT_MS = "last_heartbeat_ms"
        const val KEY_LATEST_HEALTH_DATA_MS = "latest_health_data_ms"
        const val KEY_LAST_SYNC_RECORDS = "last_sync_records"
        const val KEY_LAST_SYNC_SAMPLES = "last_sync_samples"
        const val KEY_LAST_SYNC_BYTES = "last_sync_bytes"
        const val KEY_LAST_SYNC_DURATION_MS = "last_sync_duration_ms"
        const val KEY_LAST_ERROR = "last_error"
        const val KEY_AUTH_ERROR_PAUSED = "auth_error_paused"
        const val KEY_LAST_PROBE_JSON = "last_probe_json"
        const val KEY_LAST_WEBDAV_STATUS = "last_webdav_status"
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS sync_state (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            )
            """.trimIndent(),
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS pending_batches (
                batch_id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                filename TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                record_count INTEGER NOT NULL,
                sample_count INTEGER NOT NULL,
                sync_kind TEXT NOT NULL,
                window_start_utc TEXT,
                window_end_utc TEXT,
                status TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL,
                uploaded_at_ms INTEGER,
                retry_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            )
            """.trimIndent(),
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS sync_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ms INTEGER NOT NULL,
                level TEXT NOT NULL,
                stage TEXT NOT NULL,
                message TEXT NOT NULL
            )
            """.trimIndent(),
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) = Unit

    @Synchronized
    fun getState(key: String): String? {
        readableDatabase.rawQuery("SELECT v FROM sync_state WHERE k = ?", arrayOf(key)).use { c ->
            return if (c.moveToFirst()) c.getString(0) else null
        }
    }

    @Synchronized
    fun getStateLong(key: String, default: Long = 0L): Long =
        getState(key)?.toLongOrNull() ?: default

    @Synchronized
    fun getStateInt(key: String, default: Int = 0): Int =
        getState(key)?.toIntOrNull() ?: default

    @Synchronized
    fun getStateBool(key: String, default: Boolean = false): Boolean =
        getState(key)?.toBooleanStrictOrNull() ?: default

    @Synchronized
    fun setState(key: String, value: String) {
        val cv = ContentValues().apply {
            put("k", key)
            put("v", value)
        }
        writableDatabase.insertWithOnConflict("sync_state", null, cv, SQLiteDatabase.CONFLICT_REPLACE)
    }

    @Synchronized
    fun setStateMulti(pairs: Map<String, String>) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            for ((k, v) in pairs) {
                val cv = ContentValues().apply {
                    put("k", k)
                    put("v", v)
                }
                db.insertWithOnConflict("sync_state", null, cv, SQLiteDatabase.CONFLICT_REPLACE)
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    @Synchronized
    fun enqueueBatchAndAdvanceState(batch: PendingBatchRow, stateUpdates: Map<String, String>) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            val cv = ContentValues().apply {
                put("batch_id", batch.batchId)
                put("file_path", batch.filePath)
                put("filename", batch.filename)
                put("sha256", batch.sha256)
                put("size_bytes", batch.sizeBytes)
                put("record_count", batch.recordCount)
                put("sample_count", batch.sampleCount)
                put("sync_kind", batch.syncKind)
                put("window_start_utc", batch.windowStartUtc)
                put("window_end_utc", batch.windowEndUtc)
                put("status", batch.status)
                put("created_at_ms", batch.createdAtMs)
                put("uploaded_at_ms", batch.uploadedAtMs)
                put("retry_count", batch.retryCount)
                put("last_error", batch.lastError)
            }
            db.insertWithOnConflict("pending_batches", null, cv, SQLiteDatabase.CONFLICT_REPLACE)
            for ((k, v) in stateUpdates) {
                val scv = ContentValues().apply {
                    put("k", k)
                    put("v", v)
                }
                db.insertWithOnConflict("sync_state", null, scv, SQLiteDatabase.CONFLICT_REPLACE)
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    @Synchronized
    fun getBatchesByStatuses(statuses: List<String>): List<PendingBatchRow> {
        val placeholders = statuses.joinToString(",") { "?" }
        val result = mutableListOf<PendingBatchRow>()
        readableDatabase.rawQuery(
            "SELECT * FROM pending_batches WHERE status IN ($placeholders) ORDER BY created_at_ms ASC",
            statuses.toTypedArray(),
        ).use { c ->
            while (c.moveToNext()) {
                result.add(
                    PendingBatchRow(
                        batchId = c.getString(c.getColumnIndexOrThrow("batch_id")),
                        filePath = c.getString(c.getColumnIndexOrThrow("file_path")),
                        filename = c.getString(c.getColumnIndexOrThrow("filename")),
                        sha256 = c.getString(c.getColumnIndexOrThrow("sha256")),
                        sizeBytes = c.getLong(c.getColumnIndexOrThrow("size_bytes")),
                        recordCount = c.getInt(c.getColumnIndexOrThrow("record_count")),
                        sampleCount = c.getInt(c.getColumnIndexOrThrow("sample_count")),
                        syncKind = c.getString(c.getColumnIndexOrThrow("sync_kind")),
                        windowStartUtc = c.getString(c.getColumnIndexOrThrow("window_start_utc")),
                        windowEndUtc = c.getString(c.getColumnIndexOrThrow("window_end_utc")),
                        status = c.getString(c.getColumnIndexOrThrow("status")),
                        createdAtMs = c.getLong(c.getColumnIndexOrThrow("created_at_ms")),
                        uploadedAtMs = if (c.isNull(c.getColumnIndexOrThrow("uploaded_at_ms"))) null else c.getLong(c.getColumnIndexOrThrow("uploaded_at_ms")),
                        retryCount = c.getInt(c.getColumnIndexOrThrow("retry_count")),
                        lastError = c.getString(c.getColumnIndexOrThrow("last_error")),
                    ),
                )
            }
        }
        return result
    }

    @Synchronized
    fun countPendingUpload(): Int {
        readableDatabase.rawQuery("SELECT COUNT(*) FROM pending_batches WHERE status = 'queued'", null).use { c ->
            return if (c.moveToFirst()) c.getInt(0) else 0
        }
    }

    @Synchronized
    fun countUnconfirmed(): Int {
        readableDatabase.rawQuery("SELECT COUNT(*) FROM pending_batches WHERE status IN ('queued', 'uploaded')", null).use { c ->
            return if (c.moveToFirst()) c.getInt(0) else 0
        }
    }

    @Synchronized
    fun totalQueuedBytes(): Long {
        readableDatabase.rawQuery("SELECT COALESCE(SUM(size_bytes), 0) FROM pending_batches WHERE status IN ('queued', 'uploaded')", null).use { c ->
            return if (c.moveToFirst()) c.getLong(0) else 0L
        }
    }

    @Synchronized
    fun markBatchUploaded(batchId: String, nowMs: Long) {
        val cv = ContentValues().apply {
            put("status", "uploaded")
            put("uploaded_at_ms", nowMs)
            putNull("last_error")
        }
        writableDatabase.update("pending_batches", cv, "batch_id = ?", arrayOf(batchId))
    }

    @Synchronized
    fun markBatchUploadFailed(batchId: String, error: String) {
        writableDatabase.execSQL(
            "UPDATE pending_batches SET retry_count = retry_count + 1, last_error = ? WHERE batch_id = ?",
            arrayOf(error.take(300), batchId),
        )
    }

    @Synchronized
    fun markBatchConfirmedAndDeleteFile(batchId: String) {
        var filePath: String? = null
        readableDatabase.rawQuery("SELECT file_path FROM pending_batches WHERE batch_id = ?", arrayOf(batchId)).use { c ->
            if (c.moveToFirst()) filePath = c.getString(0)
        }
        writableDatabase.delete("pending_batches", "batch_id = ?", arrayOf(batchId))
        if (!filePath.isNullOrBlank()) {
            runCatching { File(filePath!!).delete() }
        }
    }

    @Synchronized
    fun addLog(level: String, stage: String, message: String) {
        val cv = ContentValues().apply {
            put("timestamp_ms", System.currentTimeMillis())
            put("level", level)
            put("stage", stage)
            put("message", message.take(400))
        }
        val db = writableDatabase
        db.insert("sync_logs", null, cv)
        db.execSQL("DELETE FROM sync_logs WHERE id NOT IN (SELECT id FROM sync_logs ORDER BY id DESC LIMIT 200)")
    }

    @Synchronized
    fun getRecentLogs(limit: Int = 40): List<SyncLogRow> {
        val out = mutableListOf<SyncLogRow>()
        readableDatabase.rawQuery(
            "SELECT id, timestamp_ms, level, stage, message FROM sync_logs ORDER BY id DESC LIMIT ?",
            arrayOf(limit.toString()),
        ).use { c ->
            while (c.moveToNext()) {
                out.add(
                    SyncLogRow(
                        id = c.getLong(0),
                        timestampMs = c.getLong(1),
                        level = c.getString(2),
                        stage = c.getString(3),
                        message = c.getString(4),
                    ),
                )
            }
        }
        return out
    }
}
