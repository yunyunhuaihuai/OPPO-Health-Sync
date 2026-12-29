package com.hermes.dbkeyhook.hc

import android.content.Context
import androidx.health.connect.client.HealthConnectClient
import androidx.health.connect.client.HealthConnectFeatures
import androidx.health.connect.client.changes.DeletionChange
import androidx.health.connect.client.changes.UpsertionChange
import androidx.health.connect.client.permission.HealthPermission
import androidx.health.connect.client.records.*
import androidx.health.connect.client.request.ChangesTokenRequest
import androidx.health.connect.client.request.ReadRecordsRequest
import androidx.health.connect.client.time.TimeRangeFilter
import kotlinx.serialization.json.*
import java.time.Instant
import java.time.ZoneOffset
import java.time.temporal.ChronoUnit
import kotlin.math.round

data class HealthCapabilities(
    val sdkStatus: Int,
    val sdkStatusLabel: String,
    val bgReadFeatureStatus: Int,
    val bgReadGranted: Boolean,
    val historyReadFeatureStatus: Int,
    val historyReadGranted: Boolean,
    val grantedPermissions: Set<String>,
) {
    val sdkAvailable: Boolean get() = sdkStatus == HealthConnectClient.SDK_AVAILABLE
    val bgReadSupported: Boolean get() = bgReadFeatureStatus == HealthConnectFeatures.FEATURE_STATUS_AVAILABLE
    val historyReadSupported: Boolean get() = historyReadFeatureStatus == HealthConnectFeatures.FEATURE_STATUS_AVAILABLE
}

data class ChangesBatchResult(
    val records: List<RecordLine>,
    val sampleCount: Int,
    val nextToken: String?,
    val tokenExpired: Boolean,
    val latestTimestampMs: Long?,
)

class HealthConnectReader(private val context: Context) {

    fun getSdkStatus(): Int = HealthConnectClient.getSdkStatus(context)

    fun sdkStatusLabel(status: Int): String = when (status) {
        HealthConnectClient.SDK_AVAILABLE -> "可用"
        HealthConnectClient.SDK_UNAVAILABLE -> "设备不支持 Health Connect"
        HealthConnectClient.SDK_UNAVAILABLE_PROVIDER_UPDATE_REQUIRED -> "需更新 Health Connect"
        else -> "未知状态 ($status)"
    }

    fun getClientOrNull(): HealthConnectClient? =
        if (getSdkStatus() == HealthConnectClient.SDK_AVAILABLE) {
            HealthConnectClient.getOrCreate(context)
        } else {
            null
        }

    suspend fun inspectCapabilities(): HealthCapabilities {
        val status = getSdkStatus()
        val label = sdkStatusLabel(status)
        if (status != HealthConnectClient.SDK_AVAILABLE) {
            return HealthCapabilities(
                sdkStatus = status,
                sdkStatusLabel = label,
                bgReadFeatureStatus = HealthConnectFeatures.FEATURE_STATUS_UNAVAILABLE,
                bgReadGranted = false,
                historyReadFeatureStatus = HealthConnectFeatures.FEATURE_STATUS_UNAVAILABLE,
                historyReadGranted = false,
                grantedPermissions = emptySet(),
            )
        }
        val client = HealthConnectClient.getOrCreate(context)
        val granted = runCatching { client.permissionController.getGrantedPermissions() }.getOrDefault(emptySet())
        val bgStatus = runCatching {
            client.features.getFeatureStatus(HealthConnectFeatures.FEATURE_READ_HEALTH_DATA_IN_BACKGROUND)
        }.getOrDefault(HealthConnectFeatures.FEATURE_STATUS_UNAVAILABLE)
        val histStatus = runCatching {
            client.features.getFeatureStatus(HealthConnectFeatures.FEATURE_READ_HEALTH_DATA_HISTORY)
        }.getOrDefault(HealthConnectFeatures.FEATURE_STATUS_UNAVAILABLE)

        return HealthCapabilities(
            sdkStatus = status,
            sdkStatusLabel = label,
            bgReadFeatureStatus = bgStatus,
            bgReadGranted = HealthPermission.PERMISSION_READ_HEALTH_DATA_IN_BACKGROUND in granted,
            historyReadFeatureStatus = histStatus,
            historyReadGranted = HealthPermission.PERMISSION_READ_HEALTH_DATA_HISTORY in granted,
            grantedPermissions = granted,
        )
    }

    fun buildRequestPermissions(caps: HealthCapabilities, enabledKeys: Set<String>): Set<String> {
        val perms = HealthConnectSpec.dataPermissions(enabledKeys).toMutableSet()
        if (caps.bgReadSupported) {
            perms.add(HealthPermission.PERMISSION_READ_HEALTH_DATA_IN_BACKGROUND)
        }
        if (caps.historyReadSupported) {
            perms.add(HealthPermission.PERMISSION_READ_HEALTH_DATA_HISTORY)
        }
        return perms
    }

    suspend fun getChangesToken(granted: Set<String>, enabledKeys: Set<String>): String? {
        val client = getClientOrNull() ?: return null
        val classes = HealthConnectSpec.ENTRIES
            .filter { it.key in enabledKeys && it.permission in granted }
            .map { it.recordClass }
            .toSet()
        if (classes.isEmpty()) return null
        return client.getChangesToken(ChangesTokenRequest(recordTypes = classes))
    }

    suspend fun getChangesTokenForEntry(entry: HealthTypeEntry): String? {
        val client = getClientOrNull() ?: return null
        return client.getChangesToken(ChangesTokenRequest(recordTypes = setOf(entry.recordClass)))
    }

    suspend fun readChanges(
        token: String,
        includeWorkoutNotes: Boolean,
        maxPages: Int = 50,
    ): ChangesBatchResult {
        val client = getClientOrNull()
            ?: return ChangesBatchResult(emptyList(), 0, token, false, null)

        var currentToken = token
        val out = mutableListOf<RecordLine>()
        var samples = 0
        var latestMs: Long? = null
        var pages = 0

        while (pages < maxPages) {
            val resp = client.getChanges(currentToken)
            if (resp.changesTokenExpired) {
                return ChangesBatchResult(out, samples, null, true, latestMs)
            }
            for (ch in resp.changes) {
                when (ch) {
                    is UpsertionChange -> {
                        val converted = convertRecord(ch.record, includeWorkoutNotes)
                        if (converted != null) {
                            out.add(converted.first)
                            samples += converted.second
                            val ts = converted.first.endTimeMs ?: converted.first.timeMs ?: converted.first.startTimeMs
                            if (ts != null && (latestMs == null || ts > latestMs)) latestMs = ts
                        }
                    }
                    is DeletionChange -> {
                        out.add(
                            RecordLine(
                                operation = "delete",
                                dataType = "unknown",
                                originalRecordId = ch.recordId,
                            ),
                        )
                    }
                }
            }
            currentToken = resp.nextChangesToken
            pages++
            if (!resp.hasMore) break
        }
        return ChangesBatchResult(out, samples, currentToken, false, latestMs)
    }

    suspend fun readRange(
        start: Instant,
        end: Instant,
        granted: Set<String>,
        enabledKeys: Set<String>,
        includeWorkoutNotes: Boolean,
        onTypeProgress: ((Int, Int, String) -> Unit)? = null,
    ): Triple<List<RecordLine>, Int, Long?> {
        val activeEntries = HealthConnectSpec.ENTRIES.filter { it.key in enabledKeys && it.permission in granted }
        return readRangeForEntries(start, end, activeEntries, includeWorkoutNotes, onTypeProgress)
    }

    suspend fun readRangeForEntries(
        start: Instant,
        end: Instant,
        entries: List<HealthTypeEntry>,
        includeWorkoutNotes: Boolean,
        onTypeProgress: ((Int, Int, String) -> Unit)? = null,
    ): Triple<List<RecordLine>, Int, Long?> {
        val client = getClientOrNull() ?: return Triple(emptyList(), 0, null)
        val out = mutableListOf<RecordLine>()
        var samples = 0
        var latestMs: Long? = null

        val total = entries.size.coerceAtLeast(1)
        for ((idx, entry) in entries.withIndex()) {
            onTypeProgress?.invoke(idx + 1, total, entry.displayName)
            var pageToken: String? = null
            do {
                val req = ReadRecordsRequest(
                    recordType = entry.recordClass,
                    timeRangeFilter = TimeRangeFilter.between(start, end),
                    pageToken = pageToken,
                    pageSize = 1000,
                )
                val resp = client.readRecords(req)
                for (rec in resp.records) {
                    val converted = convertRecord(rec, includeWorkoutNotes)
                    if (converted != null) {
                        out.add(converted.first)
                        samples += converted.second
                        val ts = converted.first.endTimeMs ?: converted.first.timeMs ?: converted.first.startTimeMs
                        if (ts != null && (latestMs == null || ts > latestMs)) latestMs = ts
                    }
                }
                pageToken = resp.pageToken
            } while (pageToken != null)
        }
        return Triple(out, samples, latestMs)
    }

    suspend fun runProbe(probeWindowDays: Int = 7): ProbeReportLine {
        val caps = inspectCapabilities()
        val now = Instant.now()
        val effectiveDays = if (caps.historyReadGranted) probeWindowDays else minOf(probeWindowDays, 30)
        val start = now.minus(effectiveDays.toLong(), ChronoUnit.DAYS)

        val client = getClientOrNull()
        val changesAvail = if (client != null) {
            runCatching { getChangesToken(caps.grantedPermissions, HealthConnectSpec.ALL_DATA_TYPE_KEYS.toSet()) != null }
                .getOrDefault(false)
        } else false

        val summaries = mutableListOf<ProbeTypeSummary>()
        val workoutIntervals = mutableListOf<Pair<Long, Long>>()
        val allHrTimestamps = mutableListOf<Long>()
        var sleepStagesPresent = false
        var swimLapsPresent = false
        var workoutSegmentsPresent = false
        var strengthRepsPresent = false

        for (entry in HealthConnectSpec.ENTRIES) {
            val isGranted = entry.permission in caps.grantedPermissions
            if (!isGranted || client == null) {
                summaries.add(
                    ProbeTypeSummary(
                        dataType = entry.key,
                        displayName = entry.displayName,
                        permissionGranted = isGranted,
                        recordCount = 0,
                        sampleCount = 0,
                        sourcePackages = emptyList(),
                        details = if (!isGranted) "未授权" else "SDK不可用",
                    ),
                )
                continue
            }

            var recCount = 0
            var sampleCount = 0
            val sources = linkedSetOf<String>()
            var earliest: Instant? = null
            var latest: Instant? = null
            val detailNotes = mutableListOf<String>()

            var pageToken: String? = null
            do {
                val req = ReadRecordsRequest(
                    recordType = entry.recordClass,
                    timeRangeFilter = TimeRangeFilter.between(start, now),
                    pageToken = pageToken,
                    pageSize = 1000,
                )
                val resp = runCatching { client.readRecords(req) }.getOrNull() ?: break
                for (rec in resp.records) {
                    recCount++
                    sources.add(rec.metadata.dataOrigin.packageName)
                    val (t0, t1) = recordInstants(rec)
                    if (t0 != null && (earliest == null || t0.isBefore(earliest))) earliest = t0
                    if (t1 != null && (latest == null || t1.isAfter(latest))) latest = t1

                    when (rec) {
                        is HeartRateRecord -> {
                            sampleCount += rec.samples.size
                            for (s in rec.samples) allHrTimestamps.add(s.time.toEpochMilli())
                        }
                        is SpeedRecord -> sampleCount += rec.samples.size
                        is StepsCadenceRecord -> sampleCount += rec.samples.size
                        is ExerciseSessionRecord -> {
                            workoutIntervals.add(rec.startTime.toEpochMilli() to rec.endTime.toEpochMilli())
                            if (rec.segments.isNotEmpty()) {
                                workoutSegmentsPresent = true
                                if (rec.segments.any { it.repetitions > 0 && HealthConnectSpec.isStrengthSegment(it.segmentType) }) {
                                    strengthRepsPresent = true
                                }
                            }
                            if (rec.laps.isNotEmpty()) swimLapsPresent = true
                        }
                        is SleepSessionRecord -> {
                            sampleCount += rec.stages.size
                            if (rec.stages.isNotEmpty()) sleepStagesPresent = true
                        }
                        else -> sampleCount++
                    }
                }
                pageToken = resp.pageToken
            } while (pageToken != null)

            if (entry.key == "exercise_session" && recCount > 0) {
                detailNotes.add("分段=${if (workoutSegmentsPresent) "有" else "无"}, 圈次=${if (swimLapsPresent) "有" else "无"}, 力量次数=${if (strengthRepsPresent) "有" else "无"}")
            }
            if (entry.key == "sleep_session" && recCount > 0) {
                detailNotes.add("分期=${if (sleepStagesPresent) "有(${sampleCount}段)" else "无"}")
            }

            summaries.add(
                ProbeTypeSummary(
                    dataType = entry.key,
                    displayName = entry.displayName,
                    permissionGranted = true,
                    recordCount = recCount,
                    sampleCount = sampleCount,
                    sourcePackages = sources.toList(),
                    earliestUtc = earliest?.toString(),
                    latestUtc = latest?.toString(),
                    details = detailNotes.joinToString("; "),
                ),
            )
        }

        allHrTimestamps.sort()
        val allDiffs = mutableListOf<Double>()
        val wkDiffs = mutableListOf<Double>()
        val nonWkDiffs = mutableListOf<Double>()
        var wkSamples = 0
        var nonWkSamples = 0

        fun inWorkout(ms: Long): Boolean = workoutIntervals.any { ms in it.first..it.second }

        for (i in allHrTimestamps.indices) {
            val t = allHrTimestamps[i]
            val isWk = inWorkout(t)
            if (isWk) wkSamples++ else nonWkSamples++
            if (i > 0) {
                val d = (t - allHrTimestamps[i - 1]) / 1000.0
                if (d > 0.0 && d <= 3600.0) {
                    allDiffs.add(d)
                    if (isWk && inWorkout(allHrTimestamps[i - 1])) wkDiffs.add(d)
                    else if (!isWk && !inWorkout(allHrTimestamps[i - 1])) nonWkDiffs.add(d)
                }
            }
        }

        fun median(list: MutableList<Double>): Double? {
            if (list.isEmpty()) return null
            list.sort()
            val mid = list.size / 2
            val v = if (list.size % 2 == 1) list[mid] else (list[mid - 1] + list[mid]) / 2.0
            return round(v * 100.0) / 100.0
        }

        allDiffs.sort()
        val hrDensity = HrDensityStats(
            totalSamples = allHrTimestamps.size,
            medianIntervalS = median(allDiffs),
            p90IntervalS = if (allDiffs.isEmpty()) null else round(allDiffs[minOf(allDiffs.size - 1, (allDiffs.size * 0.9).toInt())] * 100.0) / 100.0,
            maxIntervalLe1hS = allDiffs.lastOrNull()?.let { round(it * 100.0) / 100.0 },
            workoutSamples = wkSamples,
            workoutMedianIntervalS = median(wkDiffs),
            nonWorkoutSamples = nonWkSamples,
            nonWorkoutMedianIntervalS = median(nonWkDiffs),
        )

        return ProbeReportLine(
            probedAtUtc = Instant.now().toString(),
            sdkStatus = caps.sdkStatus,
            sdkStatusLabel = caps.sdkStatusLabel,
            bgReadFeatureStatus = caps.bgReadFeatureStatus,
            bgReadGranted = caps.bgReadGranted,
            historyReadFeatureStatus = caps.historyReadFeatureStatus,
            historyReadGranted = caps.historyReadGranted,
            changesApiAvailable = changesAvail,
            grantedPermissionCount = caps.grantedPermissions.size,
            probeWindowDays = effectiveDays,
            hrDensity = hrDensity,
            sleepStagesPresent = sleepStagesPresent,
            swimLapsPresent = swimLapsPresent,
            workoutSegmentsPresent = workoutSegmentsPresent,
            strengthRepsPresent = strengthRepsPresent,
            types = summaries,
        )
    }

    private fun recordInstants(rec: Record): Pair<Instant?, Instant?> = when (rec) {
        is ExerciseSessionRecord -> rec.startTime to rec.endTime
        is HeartRateRecord -> rec.startTime to rec.endTime
        is SleepSessionRecord -> rec.startTime to rec.endTime
        is StepsRecord -> rec.startTime to rec.endTime
        is DistanceRecord -> rec.startTime to rec.endTime
        is ActiveCaloriesBurnedRecord -> rec.startTime to rec.endTime
        is TotalCaloriesBurnedRecord -> rec.startTime to rec.endTime
        is FloorsClimbedRecord -> rec.startTime to rec.endTime
        is ElevationGainedRecord -> rec.startTime to rec.endTime
        is SpeedRecord -> rec.startTime to rec.endTime
        is StepsCadenceRecord -> rec.startTime to rec.endTime
        is RestingHeartRateRecord -> rec.time to rec.time
        is HeartRateVariabilityRmssdRecord -> rec.time to rec.time
        is OxygenSaturationRecord -> rec.time to rec.time
        is RespiratoryRateRecord -> rec.time to rec.time
        is Vo2MaxRecord -> rec.time to rec.time
        is WeightRecord -> rec.time to rec.time
        is BodyFatRecord -> rec.time to rec.time
        is LeanBodyMassRecord -> rec.time to rec.time
        else -> null to null
    }

    private fun deviceMeta(rec: Record): DeviceMeta? {
        val d = rec.metadata.device ?: return null
        return DeviceMeta(manufacturer = d.manufacturer, model = d.model, type = d.type)
    }

    fun convertRecord(rec: Record, includeWorkoutNotes: Boolean): Pair<RecordLine, Int>? {
        val m = rec.metadata
        val commonPkg = m.dataOrigin.packageName
        val commonDev = deviceMeta(rec)
        val commonMod = m.lastModifiedTime.toEpochMilli()

        return when (rec) {
            is ExerciseSessionRecord -> {
                val segArr = buildJsonArray {
                    for (seg in rec.segments) {
                        add(buildJsonObject {
                            put("start_time_ms", seg.startTime.toEpochMilli())
                            put("end_time_ms", seg.endTime.toEpochMilli())
                            put("segment_type_code", seg.segmentType)
                            put("segment_type_sdk_name", HealthConnectSpec.segmentTypeSdkName(seg.segmentType))
                            put("repetitions", seg.repetitions)
                        })
                    }
                }
                val lapArr = buildJsonArray {
                    for (lap in rec.laps) {
                        add(buildJsonObject {
                            put("start_time_ms", lap.startTime.toEpochMilli())
                            put("end_time_ms", lap.endTime.toEpochMilli())
                            if (lap.length != null) put("length_m", lap.length!!.inMeters)
                        })
                    }
                }
                val payload = buildJsonObject {
                    put("exercise_type_code", rec.exerciseType)
                    put("exercise_type_sdk_name", HealthConnectSpec.exerciseTypeSdkName(rec.exerciseType))
                    if (includeWorkoutNotes && !rec.title.isNullOrBlank()) put("title", rec.title)
                    if (includeWorkoutNotes && !rec.notes.isNullOrBlank()) put("notes", rec.notes)
                    put("segments", segArr)
                    put("laps", lapArr)
                }
                RecordLine(
                    operation = "upsert",
                    dataType = "exercise_session",
                    originalRecordId = m.id,
                    clientRecordId = m.clientRecordId,
                    clientRecordVersion = m.clientRecordVersion,
                    lastModifiedTimeMs = commonMod,
                    sourcePackage = commonPkg,
                    device = commonDev,
                    recordingMethod = m.recordingMethod,
                    startTimeMs = rec.startTime.toEpochMilli(),
                    endTimeMs = rec.endTime.toEpochMilli(),
                    startZoneOffsetS = rec.startZoneOffset?.totalSeconds,
                    endZoneOffsetS = rec.endZoneOffset?.totalSeconds,
                    payload = payload,
                ) to 1
            }

            is HeartRateRecord -> {
                val arr = buildJsonArray {
                    for (s in rec.samples) {
                        add(buildJsonObject {
                            put("time_ms", s.time.toEpochMilli())
                            put("bpm", s.beatsPerMinute)
                        })
                    }
                }
                RecordLine(
                    operation = "upsert",
                    dataType = "heart_rate",
                    originalRecordId = m.id,
                    clientRecordId = m.clientRecordId,
                    clientRecordVersion = m.clientRecordVersion,
                    lastModifiedTimeMs = commonMod,
                    sourcePackage = commonPkg,
                    device = commonDev,
                    recordingMethod = m.recordingMethod,
                    startTimeMs = rec.startTime.toEpochMilli(),
                    endTimeMs = rec.endTime.toEpochMilli(),
                    startZoneOffsetS = rec.startZoneOffset?.totalSeconds,
                    endZoneOffsetS = rec.endZoneOffset?.totalSeconds,
                    payload = buildJsonObject { put("samples", arr) },
                ) to rec.samples.size
            }

            is SleepSessionRecord -> {
                val stagesArr = buildJsonArray {
                    for (st in rec.stages) {
                        add(buildJsonObject {
                            put("start_time_ms", st.startTime.toEpochMilli())
                            put("end_time_ms", st.endTime.toEpochMilli())
                            put("stage_type_code", st.stage)
                            put("stage_type_sdk_name", HealthConnectSpec.sleepStageSdkName(st.stage))
                        })
                    }
                }
                val payload = buildJsonObject {
                    if (includeWorkoutNotes && !rec.title.isNullOrBlank()) put("title", rec.title)
                    if (includeWorkoutNotes && !rec.notes.isNullOrBlank()) put("notes", rec.notes)
                    put("stages", stagesArr)
                }
                RecordLine(
                    operation = "upsert",
                    dataType = "sleep_session",
                    originalRecordId = m.id,
                    clientRecordId = m.clientRecordId,
                    clientRecordVersion = m.clientRecordVersion,
                    lastModifiedTimeMs = commonMod,
                    sourcePackage = commonPkg,
                    device = commonDev,
                    recordingMethod = m.recordingMethod,
                    startTimeMs = rec.startTime.toEpochMilli(),
                    endTimeMs = rec.endTime.toEpochMilli(),
                    startZoneOffsetS = rec.startZoneOffset?.totalSeconds,
                    endZoneOffsetS = rec.endZoneOffset?.totalSeconds,
                    payload = payload,
                ) to maxOf(1, rec.stages.size)
            }

            is StepsRecord -> intervalLine(rec, rec.startTime, rec.endTime, rec.startZoneOffset, rec.endZoneOffset, "steps", buildJsonObject { put("count", rec.count) }) to 1
            is DistanceRecord -> intervalLine(rec, rec.startTime, rec.endTime, rec.startZoneOffset, rec.endZoneOffset, "distance", buildJsonObject { put("distance_m", rec.distance.inMeters) }) to 1
            is ActiveCaloriesBurnedRecord -> intervalLine(rec, rec.startTime, rec.endTime, rec.startZoneOffset, rec.endZoneOffset, "active_calories_burned", buildJsonObject { put("energy_kcal", rec.energy.inKilocalories) }) to 1
            is TotalCaloriesBurnedRecord -> intervalLine(rec, rec.startTime, rec.endTime, rec.startZoneOffset, rec.endZoneOffset, "total_calories_burned", buildJsonObject { put("energy_kcal", rec.energy.inKilocalories) }) to 1
            is FloorsClimbedRecord -> intervalLine(rec, rec.startTime, rec.endTime, rec.startZoneOffset, rec.endZoneOffset, "floors_climbed", buildJsonObject { put("floors", rec.floors) }) to 1
            is ElevationGainedRecord -> intervalLine(rec, rec.startTime, rec.endTime, rec.startZoneOffset, rec.endZoneOffset, "elevation_gained", buildJsonObject { put("elevation_m", rec.elevation.inMeters) }) to 1

            is SpeedRecord -> {
                val arr = buildJsonArray {
                    for (s in rec.samples) {
                        add(buildJsonObject {
                            put("time_ms", s.time.toEpochMilli())
                            put("speed_mps", s.speed.inMetersPerSecond)
                        })
                    }
                }
                intervalLine(rec, rec.startTime, rec.endTime, rec.startZoneOffset, rec.endZoneOffset, "speed", buildJsonObject { put("samples", arr) }) to rec.samples.size
            }

            is StepsCadenceRecord -> {
                val arr = buildJsonArray {
                    for (s in rec.samples) {
                        add(buildJsonObject {
                            put("time_ms", s.time.toEpochMilli())
                            put("rate_spm", s.rate)
                        })
                    }
                }
                intervalLine(rec, rec.startTime, rec.endTime, rec.startZoneOffset, rec.endZoneOffset, "steps_cadence", buildJsonObject { put("samples", arr) }) to rec.samples.size
            }

            is RestingHeartRateRecord -> instantLine(rec, rec.time, rec.zoneOffset, "resting_heart_rate", buildJsonObject { put("bpm", rec.beatsPerMinute) }) to 1
            is HeartRateVariabilityRmssdRecord -> instantLine(rec, rec.time, rec.zoneOffset, "heart_rate_variability_rmssd", buildJsonObject { put("rmssd_ms", rec.heartRateVariabilityMillis) }) to 1
            is OxygenSaturationRecord -> instantLine(rec, rec.time, rec.zoneOffset, "oxygen_saturation", buildJsonObject { put("percentage", rec.percentage.value) }) to 1
            is RespiratoryRateRecord -> instantLine(rec, rec.time, rec.zoneOffset, "respiratory_rate", buildJsonObject { put("rate_rpm", rec.rate) }) to 1
            is Vo2MaxRecord -> instantLine(rec, rec.time, rec.zoneOffset, "vo2_max", buildJsonObject {
                put("vo2_ml_per_min_kg", rec.vo2MillilitersPerMinuteKilogram)
                put("measurement_method", rec.measurementMethod)
            }) to 1
            is WeightRecord -> instantLine(rec, rec.time, rec.zoneOffset, "weight", buildJsonObject { put("weight_kg", rec.weight.inKilograms) }) to 1
            is BodyFatRecord -> instantLine(rec, rec.time, rec.zoneOffset, "body_fat", buildJsonObject { put("percentage", rec.percentage.value) }) to 1
            is LeanBodyMassRecord -> instantLine(rec, rec.time, rec.zoneOffset, "lean_body_mass", buildJsonObject { put("mass_kg", rec.mass.inKilograms) }) to 1
            else -> null
        }
    }

    private fun intervalLine(
        rec: Record,
        startTime: Instant,
        endTime: Instant,
        startZoneOffset: ZoneOffset?,
        endZoneOffset: ZoneOffset?,
        dataType: String,
        payload: JsonObject,
    ): RecordLine {
        val m = rec.metadata
        return RecordLine(
            operation = "upsert",
            dataType = dataType,
            originalRecordId = m.id,
            clientRecordId = m.clientRecordId,
            clientRecordVersion = m.clientRecordVersion,
            lastModifiedTimeMs = m.lastModifiedTime.toEpochMilli(),
            sourcePackage = m.dataOrigin.packageName,
            device = deviceMeta(rec),
            recordingMethod = m.recordingMethod,
            startTimeMs = startTime.toEpochMilli(),
            endTimeMs = endTime.toEpochMilli(),
            startZoneOffsetS = startZoneOffset?.totalSeconds,
            endZoneOffsetS = endZoneOffset?.totalSeconds,
            payload = payload,
        )
    }

    private fun instantLine(
        rec: Record,
        time: Instant,
        zoneOffset: ZoneOffset?,
        dataType: String,
        payload: JsonObject,
    ): RecordLine {
        val m = rec.metadata
        return RecordLine(
            operation = "upsert",
            dataType = dataType,
            originalRecordId = m.id,
            clientRecordId = m.clientRecordId,
            clientRecordVersion = m.clientRecordVersion,
            lastModifiedTimeMs = m.lastModifiedTime.toEpochMilli(),
            sourcePackage = m.dataOrigin.packageName,
            device = deviceMeta(rec),
            recordingMethod = m.recordingMethod,
            timeMs = time.toEpochMilli(),
            zoneOffsetS = zoneOffset?.totalSeconds,
            payload = payload,
        )
    }
}
