package com.fengxiang.healthbridge

import android.app.Application
import com.fengxiang.healthbridge.security.CredentialStore
import com.fengxiang.healthbridge.sync.SyncScheduler

class HealthBridgeApp : Application() {
    override fun onCreate() {
        super.onCreate()
        val store = CredentialStore(this)
        if (store.autoSyncEnabled && store.syncIntervalMinutes > 0) {
            SyncScheduler.schedulePeriodic(this, store)
        }
    }
}
