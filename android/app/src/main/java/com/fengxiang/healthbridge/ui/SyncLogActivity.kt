package com.fengxiang.healthbridge.ui

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.os.Bundle
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import com.fengxiang.healthbridge.data.SyncDatabase
import com.fengxiang.healthbridge.databinding.ActivitySyncLogBinding
import com.fengxiang.healthbridge.model.ProbeReportLine
import kotlinx.serialization.json.Json
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

class SyncLogActivity : AppCompatActivity() {

    private val cstFmt = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss").withZone(ZoneId.of("Asia/Shanghai"))
    private val json = Json { ignoreUnknownKeys = true }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val binding = ActivitySyncLogBinding.inflate(layoutInflater)
        setContentView(binding.root)

        val db = SyncDatabase(this)
        val reportText = buildFullDiagnosticText(db)
        binding.tvLogs.text = reportText

        binding.btnCopyDiag.setOnClickListener {
            val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            cm.setPrimaryClip(ClipData.newPlainText("HealthBridge诊断报告", reportText))
            Toast.makeText(this, "已复制诊断报告（不含密码）", Toast.LENGTH_SHORT).show()
        }
        binding.btnBack.setOnClickListener { finish() }
    }

    private fun buildFullDiagnosticText(db: SyncDatabase): String {
        val sb = StringBuilder()
        sb.appendLine("=== Health Connect 探测报告 ===")
        val probeRaw = db.getState(SyncDatabase.KEY_LAST_PROBE_JSON)
        if (probeRaw.isNullOrBlank()) {
            sb.appendLine("尚未执行探测。请在主页面授权后点击“立即同步”或设置页“运行数据探测”。")
        } else {
            val rep = runCatching { json.decodeFromString<ProbeReportLine>(probeRaw) }.getOrNull()
            if (rep != null) {
                sb.appendLine("探测时间(UTC): ${rep.probedAtUtc}")
                sb.appendLine("SDK 状态: ${rep.sdkStatusLabel} (code=${rep.sdkStatus})")
                sb.appendLine("后台读取: featureStatus=${rep.bgReadFeatureStatus}, 已授权=${rep.bgReadGranted}")
                sb.appendLine("历史读取: featureStatus=${rep.historyReadFeatureStatus}, 已授权=${rep.historyReadGranted}")
                sb.appendLine("Changes API: ${if (rep.changesApiAvailable) "可用" else "不可用"}")
                sb.appendLine("已授权权限数: ${rep.grantedPermissionCount} | 探测窗口: 最近 ${rep.probeWindowDays} 天")
                sb.appendLine("睡眠分期: ${if (rep.sleepStagesPresent) "有" else "无"} | 运动分段: ${if (rep.workoutSegmentsPresent) "有" else "无"} | 圈次: ${if (rep.swimLapsPresent) "有" else "无"} | 力量次数: ${if (rep.strengthRepsPresent) "有" else "无"}")
                val hr = rep.hrDensity
                sb.appendLine("心率采样: 总点数=${hr.totalSamples}, 中位间隔=${hr.medianIntervalS ?: "-"}s, P90=${hr.p90IntervalS ?: "-"}s, 最大(<=1h)=${hr.maxIntervalLe1hS ?: "-"}s")
                sb.appendLine("心率密度对比: 运动中=${hr.workoutSamples}点(中位${hr.workoutMedianIntervalS ?: "-"}s) vs 非运动=${hr.nonWorkoutSamples}点(中位${hr.nonWorkoutMedianIntervalS ?: "-"}s)")
                sb.appendLine("")
                sb.appendLine("各数据类型明细:")
                for (t in rep.types) {
                    val src = if (t.sourcePackages.isEmpty()) "-" else t.sourcePackages.joinToString(",")
                    sb.appendLine("- ${t.displayName}(${t.dataType}): 权限=${if (t.permissionGranted) "有" else "无"}, 记录=${t.recordCount}, 采样点=${t.sampleCount}, 来源=$src ${if (t.details.isNotBlank()) "[${t.details}]" else ""}")
                }
            }
        }

        sb.appendLine("")
        sb.appendLine("=== 最近同步日志（不含密码与原始明细） ===")
        val logs = db.getRecentLogs(60)
        if (logs.isEmpty()) {
            sb.appendLine("暂无同步记录。")
        } else {
            for (l in logs) {
                val ts = cstFmt.format(Instant.ofEpochMilli(l.timestampMs))
                sb.appendLine("$ts [${l.level}/${l.stage}] ${l.message}")
            }
        }
        return sb.toString()
    }
}
