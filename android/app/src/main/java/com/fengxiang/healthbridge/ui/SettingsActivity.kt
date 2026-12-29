package com.fengxiang.healthbridge.ui

import android.os.Bundle
import android.widget.ArrayAdapter
import android.widget.CheckBox
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.fengxiang.healthbridge.data.SyncDatabase
import com.fengxiang.healthbridge.databinding.ActivitySettingsBinding
import com.fengxiang.healthbridge.health.HealthConnectSpec
import com.fengxiang.healthbridge.security.CredentialStore
import com.fengxiang.healthbridge.sync.SyncEngine
import com.fengxiang.healthbridge.sync.SyncScheduler
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class SettingsActivity : AppCompatActivity() {

    private lateinit var binding: ActivitySettingsBinding
    private lateinit var store: CredentialStore
    private lateinit var db: SyncDatabase

    private val intervalOptions = listOf(
        30 to "每 30 分钟",
        60 to "每 1 小时",
        120 to "每 2 小时（推荐）",
        240 to "每 4 小时",
        360 to "每 6 小时",
        720 to "每 12 小时",
        1440 to "每 24 小时",
        0 to "仅手动同步"
    )

    private val backfillOptions = listOf(
        30 to "最近 30 天",
        90 to "最近 90 天",
        180 to "最近 180 天（推荐）",
        365 to "最近 365 天",
        730 to "最近 730 天"
    )

    private val typeCheckBoxes = linkedMapOf<String, CheckBox>()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivitySettingsBinding.inflate(layoutInflater)
        setContentView(binding.root)

        store = CredentialStore(this)
        db = SyncDatabase(this)

        binding.etWebdavUrl.setText(store.webdavUrl)
        binding.etUsername.setText(store.webdavUsername)
        if (store.hasPassword()) {
            binding.tvPasswordLabel.text = "密码（已加密保存；留空保持不变）"
        }

        binding.swAutoSync.isChecked = store.autoSyncEnabled
        binding.swAllowCellular.isChecked = store.allowCellular
        binding.swBackfillCharging.isChecked = store.backfillChargingWifiOnly
        binding.swIncludeNotes.isChecked = store.includeWorkoutNotes

        binding.spInterval.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            intervalOptions.map { it.second }
        )
        val curIntIdx = intervalOptions.indexOfFirst { it.first == store.syncIntervalMinutes }.takeIf { it >= 0 } ?: 2
        binding.spInterval.setSelection(curIntIdx)

        binding.spBackfillDays.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            backfillOptions.map { it.second }
        )
        val curBfIdx = backfillOptions.indexOfFirst { it.first == store.backfillDays }.takeIf { it >= 0 } ?: 2
        binding.spBackfillDays.setSelection(curBfIdx)

        val enabledSet = store.enabledDataTypes
        for (entry in HealthConnectSpec.ENTRIES) {
            val cb = CheckBox(this).apply {
                text = "${entry.displayName} (${entry.key})"
                isChecked = entry.key in enabledSet
            }
            typeCheckBoxes[entry.key] = cb
            binding.containerDataTypes.addView(cb)
        }

        binding.btnSaveSettings.setOnClickListener { saveSettings() }
        binding.btnRunProbe.setOnClickListener {
            binding.btnRunProbe.isEnabled = false
            lifecycleScope.launch {
                val rep = withContext(Dispatchers.IO) { SyncEngine(this@SettingsActivity).runProbeOnly() }
                binding.btnRunProbe.isEnabled = true
                Toast.makeText(
                    this@SettingsActivity,
                    "探测完成：心率 ${rep.hrDensity.totalSamples} 点，请到记录页查看",
                    Toast.LENGTH_LONG
                ).show()
            }
        }
    }

    private fun saveSettings() {
        val url = binding.etWebdavUrl.text.toString().trim()
        if (!url.startsWith("https://")) {
            Toast.makeText(this, "安全策略要求 WebDAV 地址必须以 https:// 开头", Toast.LENGTH_LONG).show()
            return
        }
        val user = binding.etUsername.text.toString().trim()
        if (user.isBlank()) {
            Toast.makeText(this, "请填写 WebDAV 用户名", Toast.LENGTH_SHORT).show()
            return
        }

        store.webdavUrl = url
        store.webdavUsername = user
        val newPw = binding.etPassword.text.toString()
        if (newPw.isNotEmpty()) {
            store.savePassword(newPw)
            db.setState(SyncDatabase.KEY_AUTH_ERROR_PAUSED, "false")
            db.setState(SyncDatabase.KEY_LAST_WEBDAV_STATUS, "密码已更新（待测试）")
        }

        store.autoSyncEnabled = binding.swAutoSync.isChecked
        store.allowCellular = binding.swAllowCellular.isChecked
        store.backfillChargingWifiOnly = binding.swBackfillCharging.isChecked
        store.includeWorkoutNotes = binding.swIncludeNotes.isChecked
        store.syncIntervalMinutes = intervalOptions[binding.spInterval.selectedItemPosition].first
        store.backfillDays = backfillOptions[binding.spBackfillDays.selectedItemPosition].first

        val selected = typeCheckBoxes.filterValues { it.isChecked }.keys
        if (selected.isEmpty()) {
            Toast.makeText(this, "请至少选择一种健康数据类型", Toast.LENGTH_SHORT).show()
            return
        }
        store.enabledDataTypes = selected

        SyncScheduler.schedulePeriodic(this, store)
        Toast.makeText(this, "设置已保存", Toast.LENGTH_SHORT).show()
        finish()
    }
}
