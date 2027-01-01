package com.hermes.dbkeyhook

import android.app.Application
import com.hermes.dbkeyhook.hc.CredentialStore
import com.hermes.dbkeyhook.hc.SyncScheduler

/**
 * Health Sync 自身进程 Application。
 * 严格隔离：仅在 com.hermes.dbkeyhook 自身进程调度 Health Connect WorkManager 任务，
 * 绝不在 LSPosed 宿主进程（com.heytap.health）中被加载或调用。
 */
class HealthSyncApp : Application() {
    override fun onCreate() {
        super.onCreate()
        val pname = runCatching { Application.getProcessName() }.getOrDefault(packageName)
        if (pname != packageName) return
        val store = CredentialStore(this)
        if (store.autoSyncEnabled && store.syncIntervalMinutes > 0) {
            SyncScheduler.schedulePeriodic(this, store)
        }
        OppoSyncScheduler.syncSchedule(this)
    }
}
