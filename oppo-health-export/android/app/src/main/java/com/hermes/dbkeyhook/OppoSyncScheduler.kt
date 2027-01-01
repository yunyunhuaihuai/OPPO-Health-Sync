package com.hermes.dbkeyhook

import android.content.Context
import android.util.Log
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import java.util.concurrent.TimeUnit

/**
 * Schedules unattended periodic OPPO Health syncs when `force_restart_before_sync` is enabled.
 * Uses a dedicated unique work name completely isolated from Health Connect's periodic work.
 */
object OppoSyncScheduler {
    const val PERIODIC_WORK_NAME = "oppo_periodic_sync"
    private const val PREF_SCHEDULED_HOURS = "oppo_scheduled_interval_hours"
    private const val TAG = "DBKeyHook-Sched"

    fun syncSchedule(context: Context, cfgOverride: UiConfig? = null) {
        val prefs = context.getSharedPreferences(OppoSyncCoordinator.PREFS_NAME, Context.MODE_PRIVATE)
        val cfg = cfgOverride ?: OppoSyncCoordinator.readUiConfig(prefs)
        val wm = WorkManager.getInstance(context)

        val shouldSchedule = !cfg.localOnly &&
            cfg.autoSync &&
            cfg.forceRestartBeforeSync &&
            cfg.syncIntervalHours > 0 &&
            cfg.hasUploadUrl()

        if (!shouldSchedule) {
            wm.cancelUniqueWork(PERIODIC_WORK_NAME)
            prefs.edit().remove(PREF_SCHEDULED_HOURS).apply()
            Log.i(TAG, "cancelled $PERIODIC_WORK_NAME (localOnly=${cfg.localOnly}, auto=${cfg.autoSync}, forceRestart=${cfg.forceRestartBeforeSync})")
            return
        }

        val hours = cfg.syncIntervalHours.coerceIn(1, 168)
        val prevHours = prefs.getInt(PREF_SCHEDULED_HOURS, -1)
        val policy = if (prevHours == hours) {
            ExistingPeriodicWorkPolicy.KEEP
        } else {
            ExistingPeriodicWorkPolicy.UPDATE
        }

        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        val req = PeriodicWorkRequestBuilder<OppoSyncWorker>(hours.toLong(), TimeUnit.HOURS)
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 15, TimeUnit.MINUTES)
            .build()

        wm.enqueueUniquePeriodicWork(PERIODIC_WORK_NAME, policy, req)
        prefs.edit().putInt(PREF_SCHEDULED_HOURS, hours).apply()
        Log.i(TAG, "scheduled $PERIODIC_WORK_NAME every ${hours}h (policy=$policy)")
    }
}
