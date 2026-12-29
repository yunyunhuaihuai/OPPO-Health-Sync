package com.hermes.dbkeyhook.hc

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonObject

@Serializable
data class BatchHeaderLine(
    val type: String = "batch_header",
    @SerialName("schema_version") val schemaVersion: String = "healthbridge.v1",
    @SerialName("batch_id") val batchId: String,
    @SerialName("app_version") val appVersion: String,
    @SerialName("install_id") val installId: String,
    @SerialName("source_provider") val sourceProvider: String = "android_health_connect",
    @SerialName("sync_kind") val syncKind: String,
    @SerialName("generated_at_utc") val generatedAtUtc: String,
    @SerialName("sdk_status") val sdkStatus: Int,
    @SerialName("bg_read_supported") val bgReadSupported: Boolean,
    @SerialName("bg_read_granted") val bgReadGranted: Boolean,
    @SerialName("history_read_supported") val historyReadSupported: Boolean,
    @SerialName("history_read_granted") val historyReadGranted: Boolean,
    @SerialName("window_start_utc") val windowStartUtc: String? = null,
    @SerialName("window_end_utc") val windowEndUtc: String? = null,
)

@Serializable
data class DeviceMeta(
    val manufacturer: String? = null,
    val model: String? = null,
    val type: Int? = null,
)

@Serializable
data class RecordLine(
    val type: String = "record",
    val operation: String, // "upsert" or "delete"
    @SerialName("data_type") val dataType: String,
    @SerialName("original_record_id") val originalRecordId: String,
    @SerialName("client_record_id") val clientRecordId: String? = null,
    @SerialName("client_record_version") val clientRecordVersion: Long? = null,
    @SerialName("last_modified_time_ms") val lastModifiedTimeMs: Long? = null,
    @SerialName("source_package") val sourcePackage: String = "",
    val device: DeviceMeta? = null,
    @SerialName("recording_method") val recordingMethod: Int? = null,
    @SerialName("start_time_ms") val startTimeMs: Long? = null,
    @SerialName("end_time_ms") val endTimeMs: Long? = null,
    @SerialName("start_zone_offset_s") val startZoneOffsetS: Int? = null,
    @SerialName("end_zone_offset_s") val endZoneOffsetS: Int? = null,
    @SerialName("time_ms") val timeMs: Long? = null,
    @SerialName("zone_offset_s") val zoneOffsetS: Int? = null,
    val payload: JsonObject? = null,
)

@Serializable
data class BatchMeta(
    @SerialName("schema_version") val schemaVersion: String = "healthbridge.v1",
    @SerialName("batch_id") val batchId: String,
    val filename: String,
    @SerialName("size_bytes") val sizeBytes: Long,
    val sha256: String,
    @SerialName("record_count") val recordCount: Int,
    @SerialName("sample_count") val sampleCount: Int,
    @SerialName("sync_kind") val syncKind: String,
    @SerialName("app_version") val appVersion: String,
    @SerialName("install_id") val installId: String,
    @SerialName("generated_at_utc") val generatedAtUtc: String,
    @SerialName("window_start_utc") val windowStartUtc: String? = null,
    @SerialName("window_end_utc") val windowEndUtc: String? = null,
)

@Serializable
data class ServerReceiptEntry(
    @SerialName("batch_id") val batchId: String,
    val status: String,
    val sha256: String = "",
    @SerialName("processed_at_utc") val processedAtUtc: String = "",
    @SerialName("records_ingested") val recordsIngested: Int = 0,
)

@Serializable
data class ReceiptIndex(
    @SerialName("schema_version") val schemaVersion: String = "",
    @SerialName("updated_at_utc") val updatedAtUtc: String = "",
    @SerialName("archive_workouts_total") val archiveWorkoutsTotal: Int = 0,
    @SerialName("archive_hr_samples_total") val archiveHrSamplesTotal: Int = 0,
    val receipts: Map<String, ServerReceiptEntry> = emptyMap(),
)

@Serializable
data class ProbeTypeSummary(
    @SerialName("data_type") val dataType: String,
    @SerialName("display_name") val displayName: String,
    @SerialName("permission_granted") val permissionGranted: Boolean,
    @SerialName("record_count") val recordCount: Int,
    @SerialName("sample_count") val sampleCount: Int,
    @SerialName("source_packages") val sourcePackages: List<String>,
    @SerialName("earliest_utc") val earliestUtc: String? = null,
    @SerialName("latest_utc") val latestUtc: String? = null,
    val details: String = "",
)

@Serializable
data class HrDensityStats(
    @SerialName("total_samples") val totalSamples: Int = 0,
    @SerialName("median_interval_s") val medianIntervalS: Double? = null,
    @SerialName("p90_interval_s") val p90IntervalS: Double? = null,
    @SerialName("max_interval_le_1h_s") val maxIntervalLe1hS: Double? = null,
    @SerialName("workout_samples") val workoutSamples: Int = 0,
    @SerialName("workout_median_interval_s") val workoutMedianIntervalS: Double? = null,
    @SerialName("non_workout_samples") val nonWorkoutSamples: Int = 0,
    @SerialName("non_workout_median_interval_s") val nonWorkoutMedianIntervalS: Double? = null,
)

@Serializable
data class ProbeReportLine(
    val type: String = "probe_report",
    @SerialName("probed_at_utc") val probedAtUtc: String,
    @SerialName("sdk_status") val sdkStatus: Int,
    @SerialName("sdk_status_label") val sdkStatusLabel: String,
    @SerialName("bg_read_feature_status") val bgReadFeatureStatus: Int,
    @SerialName("bg_read_granted") val bgReadGranted: Boolean,
    @SerialName("history_read_feature_status") val historyReadFeatureStatus: Int,
    @SerialName("history_read_granted") val historyReadGranted: Boolean,
    @SerialName("changes_api_available") val changesApiAvailable: Boolean,
    @SerialName("granted_permission_count") val grantedPermissionCount: Int,
    @SerialName("probe_window_days") val probeWindowDays: Int,
    @SerialName("hr_density") val hrDensity: HrDensityStats,
    @SerialName("sleep_stages_present") val sleepStagesPresent: Boolean,
    @SerialName("swim_laps_present") val swimLapsPresent: Boolean,
    @SerialName("workout_segments_present") val workoutSegmentsPresent: Boolean,
    @SerialName("strength_reps_present") val strengthRepsPresent: Boolean,
    val types: List<ProbeTypeSummary>,
)
