package com.hermes.dbkeyhook

import android.content.Context
import android.util.Log
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

/**
 * Unattended periodic worker for OPPO Health sync when pre-upload force-restart is enabled.
 * Always returns Result.success() so WorkManager backoff never triggers a duplicate force-restart
 * within the same scheduled cycle; transient network retries happen inside ExportWorker.
 */
class OppoSyncWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val prefs = applicationContext.getSharedPreferences(OppoSyncCoordinator.PREFS_NAME, Context.MODE_PRIVATE)
        val cfg = OppoSyncCoordinator.readUiConfig(prefs)

        if (cfg.localOnly || !cfg.autoSync || !cfg.forceRestartBeforeSync || !cfg.hasUploadUrl()) {
            Log.i(TAG, "skip: disabled or unconfigured")
            return@withContext Result.success()
        }

        if (OppoSyncCoordinator.isSyncInFlight()) {
            Log.i(TAG, "skip: sync round already in flight")
            return@withContext Result.success()
        }

        // Prevent immediate redundant restart right after a manual or recent sync
        val kv = OppoSyncCoordinator.readLastHttpSyncKv()
        val lastMs = kv["last_sync_ms"]?.toLongOrNull() ?: 0L
        val intervalMs = cfg.syncIntervalHours.coerceIn(1, 168).toLong() * 3600_000L
        val elapsedMs = System.currentTimeMillis() - lastMs
        val guardWindowMs = (intervalMs - RECENT_SYNC_TOLERANCE_MS).coerceAtLeast(MIN_GUARD_MS)
        if (lastMs > 0L && elapsedMs in 0L until guardWindowMs) {
            Log.i(TAG, "skip: last sync was ${elapsedMs / 1000}s ago (< ${guardWindowMs / 1000}s)")
            return@withContext Result.success()
        }

        val result = OppoSyncCoordinator.runCloudSyncRound(
            context = applicationContext,
            prefs = prefs,
            cfg = cfg,
            isBackground = true,
        )
        Log.i(TAG, "periodic round finished: state=${result.state} restarted=${result.restarted} phase=${result.phase}")
        // Never return Result.retry() here to guarantee at most one force-restart per cycle.
        Result.success()
    }

    companion object {
        private const val TAG = "DBKeyHook-OppoWorker"
        private const val RECENT_SYNC_TOLERANCE_MS = 5 * 60_000L
        private const val MIN_GUARD_MS = 5 * 60_000L
    }
}
