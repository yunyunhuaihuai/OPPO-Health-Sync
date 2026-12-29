package com.fengxiang.healthbridge.sync

import android.content.Context
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters

class SyncWorker(
    appContext: Context,
    params: WorkerParameters
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val isManual = inputData.getBoolean(KEY_IS_MANUAL, false)
        val includeProbe = inputData.getBoolean(KEY_INCLUDE_PROBE, false)
        val engine = SyncEngine(applicationContext)
        val outcome = engine.runSync(isManual = isManual, includeProbe = includeProbe)
        return when {
            outcome.success -> Result.success()
            outcome.authFailed -> Result.failure()
            outcome.shouldRetry && runAttemptCount < 4 -> Result.retry()
            else -> Result.failure()
        }
    }

    companion object {
        const val KEY_IS_MANUAL = "is_manual"
        const val KEY_INCLUDE_PROBE = "include_probe"
    }
}
