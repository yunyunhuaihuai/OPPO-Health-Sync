package com.fengxiang.healthbridge.sync

import android.content.Context
import androidx.work.*
import com.fengxiang.healthbridge.security.CredentialStore
import java.util.concurrent.TimeUnit

object SyncScheduler {

    const val PERIODIC_WORK_NAME = "healthbridge_periodic_sync"
    const val ONE_TIME_WORK_NAME = "healthbridge_manual_sync"

    fun schedulePeriodic(context: Context, store: CredentialStore) {
        val wm = WorkManager.getInstance(context)
        val intervalMin = store.syncIntervalMinutes
        if (!store.autoSyncEnabled || intervalMin <= 0) {
            wm.cancelUniqueWork(PERIODIC_WORK_NAME)
            return
        }

        val networkType = if (store.allowCellular) NetworkType.CONNECTED else NetworkType.UNMETERED
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(networkType)
            .setRequiresBatteryNotLow(true)
            .build()

        val clampedMinutes = maxOf(15L, intervalMin.toLong())
        val req = PeriodicWorkRequestBuilder<SyncWorker>(clampedMinutes, TimeUnit.MINUTES)
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 15, TimeUnit.MINUTES)
            .setInputData(workDataOf(SyncWorker.KEY_IS_MANUAL to false))
            .build()

        wm.enqueueUniquePeriodicWork(
            PERIODIC_WORK_NAME,
            ExistingPeriodicWorkPolicy.UPDATE,
            req
        )
    }

    fun enqueueStrength(context: Context, store: CredentialStore) {
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(if (store.allowCellular) NetworkType.CONNECTED else NetworkType.UNMETERED)
            .setRequiresBatteryNotLow(true).build()
        val job = OneTimeWorkRequestBuilder<SyncWorker>().setConstraints(constraints)
            .setInitialDelay(20,TimeUnit.SECONDS).build()
        WorkManager.getInstance(context).enqueueUniqueWork("oppo_strength_upload",ExistingWorkPolicy.KEEP,job)
    }

    fun enqueueOneTime(context: Context, includeProbe: Boolean = false) {
        val wm = WorkManager.getInstance(context)
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()
        val req = OneTimeWorkRequestBuilder<SyncWorker>()
            .setConstraints(constraints)
            .setInputData(
                workDataOf(
                    SyncWorker.KEY_IS_MANUAL to true,
                    SyncWorker.KEY_INCLUDE_PROBE to includeProbe
                )
            )
            .build()
        wm.enqueueUniqueWork(ONE_TIME_WORK_NAME, ExistingWorkPolicy.REPLACE, req)
    }
}
