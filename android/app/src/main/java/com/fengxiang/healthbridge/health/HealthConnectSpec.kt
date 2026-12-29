package com.fengxiang.healthbridge.health

import androidx.health.connect.client.permission.HealthPermission
import androidx.health.connect.client.records.*
import kotlin.reflect.KClass

data class HealthTypeEntry(
    val key: String,
    val displayName: String,
    val recordClass: KClass<out Record>,
    val permission: String,
    val defaultEnabled: Boolean = true
)

object HealthConnectSpec {

    val ENTRIES: List<HealthTypeEntry> = listOf(
        HealthTypeEntry("exercise_session", "运动记录", ExerciseSessionRecord::class, HealthPermission.getReadPermission(ExerciseSessionRecord::class)),
        HealthTypeEntry("heart_rate", "心率", HeartRateRecord::class, HealthPermission.getReadPermission(HeartRateRecord::class)),
        HealthTypeEntry("resting_heart_rate", "静息心率", RestingHeartRateRecord::class, HealthPermission.getReadPermission(RestingHeartRateRecord::class)),
        HealthTypeEntry("heart_rate_variability_rmssd", "心率变异性 (HRV)", HeartRateVariabilityRmssdRecord::class, HealthPermission.getReadPermission(HeartRateVariabilityRmssdRecord::class)),
        HealthTypeEntry("sleep_session", "睡眠", SleepSessionRecord::class, HealthPermission.getReadPermission(SleepSessionRecord::class)),
        HealthTypeEntry("steps", "步数", StepsRecord::class, HealthPermission.getReadPermission(StepsRecord::class)),
        HealthTypeEntry("distance", "距离", DistanceRecord::class, HealthPermission.getReadPermission(DistanceRecord::class)),
        HealthTypeEntry("speed", "速度", SpeedRecord::class, HealthPermission.getReadPermission(SpeedRecord::class)),
        HealthTypeEntry("steps_cadence", "步频", StepsCadenceRecord::class, HealthPermission.getReadPermission(StepsCadenceRecord::class)),
        HealthTypeEntry("active_calories_burned", "活动能量", ActiveCaloriesBurnedRecord::class, HealthPermission.getReadPermission(ActiveCaloriesBurnedRecord::class)),
        HealthTypeEntry("total_calories_burned", "总消耗能量", TotalCaloriesBurnedRecord::class, HealthPermission.getReadPermission(TotalCaloriesBurnedRecord::class)),
        HealthTypeEntry("oxygen_saturation", "血氧饱和度", OxygenSaturationRecord::class, HealthPermission.getReadPermission(OxygenSaturationRecord::class)),
        HealthTypeEntry("respiratory_rate", "呼吸频率", RespiratoryRateRecord::class, HealthPermission.getReadPermission(RespiratoryRateRecord::class)),
        HealthTypeEntry("floors_climbed", "爬楼层数", FloorsClimbedRecord::class, HealthPermission.getReadPermission(FloorsClimbedRecord::class)),
        HealthTypeEntry("elevation_gained", "海拔变化", ElevationGainedRecord::class, HealthPermission.getReadPermission(ElevationGainedRecord::class)),
        HealthTypeEntry("vo2_max", "最大摄氧量", Vo2MaxRecord::class, HealthPermission.getReadPermission(Vo2MaxRecord::class)),
        HealthTypeEntry("weight", "体重", WeightRecord::class, HealthPermission.getReadPermission(WeightRecord::class)),
        HealthTypeEntry("body_fat", "体脂率", BodyFatRecord::class, HealthPermission.getReadPermission(BodyFatRecord::class)),
        HealthTypeEntry("lean_body_mass", "瘦体重", LeanBodyMassRecord::class, HealthPermission.getReadPermission(LeanBodyMassRecord::class))
    )

    val BY_KEY: Map<String, HealthTypeEntry> = ENTRIES.associateBy { it.key }
    val ALL_DATA_TYPE_KEYS: List<String> = ENTRIES.map { it.key }

    fun dataPermissions(enabledKeys: Set<String>): Set<String> =
        ENTRIES.filter { it.key in enabledKeys }.map { it.permission }.toSet()

    fun exerciseTypeSdkName(code: Int): String = when (code) {
        ExerciseSessionRecord.EXERCISE_TYPE_OTHER_WORKOUT -> "OTHER_WORKOUT"
        ExerciseSessionRecord.EXERCISE_TYPE_BADMINTON -> "BADMINTON"
        ExerciseSessionRecord.EXERCISE_TYPE_BASEBALL -> "BASEBALL"
        ExerciseSessionRecord.EXERCISE_TYPE_BASKETBALL -> "BASKETBALL"
        ExerciseSessionRecord.EXERCISE_TYPE_BIKING -> "BIKING"
        ExerciseSessionRecord.EXERCISE_TYPE_BIKING_STATIONARY -> "BIKING_STATIONARY"
        ExerciseSessionRecord.EXERCISE_TYPE_BOOT_CAMP -> "BOOT_CAMP"
        ExerciseSessionRecord.EXERCISE_TYPE_BOXING -> "BOXING"
        ExerciseSessionRecord.EXERCISE_TYPE_CALISTHENICS -> "CALISTHENICS"
        ExerciseSessionRecord.EXERCISE_TYPE_CRICKET -> "CRICKET"
        ExerciseSessionRecord.EXERCISE_TYPE_DANCING -> "DANCING"
        ExerciseSessionRecord.EXERCISE_TYPE_ELLIPTICAL -> "ELLIPTICAL"
        ExerciseSessionRecord.EXERCISE_TYPE_EXERCISE_CLASS -> "EXERCISE_CLASS"
        ExerciseSessionRecord.EXERCISE_TYPE_FENCING -> "FENCING"
        ExerciseSessionRecord.EXERCISE_TYPE_FOOTBALL_AMERICAN -> "FOOTBALL_AMERICAN"
        ExerciseSessionRecord.EXERCISE_TYPE_FOOTBALL_AUSTRALIAN -> "FOOTBALL_AUSTRALIAN"
        ExerciseSessionRecord.EXERCISE_TYPE_FRISBEE_DISC -> "FRISBEE_DISC"
        ExerciseSessionRecord.EXERCISE_TYPE_GOLF -> "GOLF"
        ExerciseSessionRecord.EXERCISE_TYPE_GUIDED_BREATHING -> "GUIDED_BREATHING"
        ExerciseSessionRecord.EXERCISE_TYPE_GYMNASTICS -> "GYMNASTICS"
        ExerciseSessionRecord.EXERCISE_TYPE_HANDBALL -> "HANDBALL"
        ExerciseSessionRecord.EXERCISE_TYPE_HIGH_INTENSITY_INTERVAL_TRAINING -> "HIGH_INTENSITY_INTERVAL_TRAINING"
        ExerciseSessionRecord.EXERCISE_TYPE_HIKING -> "HIKING"
        ExerciseSessionRecord.EXERCISE_TYPE_ICE_HOCKEY -> "ICE_HOCKEY"
        ExerciseSessionRecord.EXERCISE_TYPE_ICE_SKATING -> "ICE_SKATING"
        ExerciseSessionRecord.EXERCISE_TYPE_MARTIAL_ARTS -> "MARTIAL_ARTS"
        ExerciseSessionRecord.EXERCISE_TYPE_PADDLING -> "PADDLING"
        ExerciseSessionRecord.EXERCISE_TYPE_PARAGLIDING -> "PARAGLIDING"
        ExerciseSessionRecord.EXERCISE_TYPE_PILATES -> "PILATES"
        ExerciseSessionRecord.EXERCISE_TYPE_RACQUETBALL -> "RACQUETBALL"
        ExerciseSessionRecord.EXERCISE_TYPE_ROCK_CLIMBING -> "ROCK_CLIMBING"
        ExerciseSessionRecord.EXERCISE_TYPE_ROLLER_HOCKEY -> "ROLLER_HOCKEY"
        ExerciseSessionRecord.EXERCISE_TYPE_ROWING -> "ROWING"
        ExerciseSessionRecord.EXERCISE_TYPE_ROWING_MACHINE -> "ROWING_MACHINE"
        ExerciseSessionRecord.EXERCISE_TYPE_RUGBY -> "RUGBY"
        ExerciseSessionRecord.EXERCISE_TYPE_RUNNING -> "RUNNING"
        ExerciseSessionRecord.EXERCISE_TYPE_RUNNING_TREADMILL -> "RUNNING_TREADMILL"
        ExerciseSessionRecord.EXERCISE_TYPE_SAILING -> "SAILING"
        ExerciseSessionRecord.EXERCISE_TYPE_SCUBA_DIVING -> "SCUBA_DIVING"
        ExerciseSessionRecord.EXERCISE_TYPE_SKATING -> "SKATING"
        ExerciseSessionRecord.EXERCISE_TYPE_SKIING -> "SKIING"
        ExerciseSessionRecord.EXERCISE_TYPE_SNOWBOARDING -> "SNOWBOARDING"
        ExerciseSessionRecord.EXERCISE_TYPE_SNOWSHOEING -> "SNOWSHOEING"
        ExerciseSessionRecord.EXERCISE_TYPE_SOCCER -> "SOCCER"
        ExerciseSessionRecord.EXERCISE_TYPE_SOFTBALL -> "SOFTBALL"
        ExerciseSessionRecord.EXERCISE_TYPE_SQUASH -> "SQUASH"
        ExerciseSessionRecord.EXERCISE_TYPE_STAIR_CLIMBING -> "STAIR_CLIMBING"
        ExerciseSessionRecord.EXERCISE_TYPE_STAIR_CLIMBING_MACHINE -> "STAIR_CLIMBING_MACHINE"
        ExerciseSessionRecord.EXERCISE_TYPE_STRENGTH_TRAINING -> "STRENGTH_TRAINING"
        ExerciseSessionRecord.EXERCISE_TYPE_STRETCHING -> "STRETCHING"
        ExerciseSessionRecord.EXERCISE_TYPE_SURFING -> "SURFING"
        ExerciseSessionRecord.EXERCISE_TYPE_SWIMMING_OPEN_WATER -> "SWIMMING_OPEN_WATER"
        ExerciseSessionRecord.EXERCISE_TYPE_SWIMMING_POOL -> "SWIMMING_POOL"
        ExerciseSessionRecord.EXERCISE_TYPE_TABLE_TENNIS -> "TABLE_TENNIS"
        ExerciseSessionRecord.EXERCISE_TYPE_TENNIS -> "TENNIS"
        ExerciseSessionRecord.EXERCISE_TYPE_VOLLEYBALL -> "VOLLEYBALL"
        ExerciseSessionRecord.EXERCISE_TYPE_WALKING -> "WALKING"
        ExerciseSessionRecord.EXERCISE_TYPE_WATER_POLO -> "WATER_POLO"
        ExerciseSessionRecord.EXERCISE_TYPE_WEIGHTLIFTING -> "WEIGHTLIFTING"
        ExerciseSessionRecord.EXERCISE_TYPE_WHEELCHAIR -> "WHEELCHAIR"
        ExerciseSessionRecord.EXERCISE_TYPE_YOGA -> "YOGA"
        else -> "UNKNOWN_$code"
    }

    fun sleepStageSdkName(code: Int): String = when (code) {
        SleepSessionRecord.STAGE_TYPE_UNKNOWN -> "unknown"
        SleepSessionRecord.STAGE_TYPE_AWAKE -> "awake"
        SleepSessionRecord.STAGE_TYPE_SLEEPING -> "sleeping"
        SleepSessionRecord.STAGE_TYPE_OUT_OF_BED -> "out_of_bed"
        SleepSessionRecord.STAGE_TYPE_LIGHT -> "light"
        SleepSessionRecord.STAGE_TYPE_DEEP -> "deep"
        SleepSessionRecord.STAGE_TYPE_REM -> "rem"
        SleepSessionRecord.STAGE_TYPE_AWAKE_IN_BED -> "awake_in_bed"
        else -> "unknown_$code"
    }

    private val strengthSegments = setOf(
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_ARM_CURL,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_BACK_EXTENSION,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_BARBELL_SHOULDER_PRESS,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_BENCH_PRESS,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_BENCH_SIT_UP,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_CRUNCH,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DEADLIFT,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DOUBLE_ARM_TRICEPS_EXTENSION,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DUMBBELL_CURL_LEFT_ARM,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DUMBBELL_CURL_RIGHT_ARM,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DUMBBELL_FRONT_RAISE,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DUMBBELL_LATERAL_RAISE,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DUMBBELL_ROW,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DUMBBELL_TRICEPS_EXTENSION_LEFT_ARM,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DUMBBELL_TRICEPS_EXTENSION_RIGHT_ARM,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DUMBBELL_TRICEPS_EXTENSION_TWO_ARM,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_FRONT_RAISE,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_LATERAL_RAISE,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_LAT_PULL_DOWN,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_LEG_CURL,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_LEG_EXTENSION,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_LEG_PRESS,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_LEG_RAISE,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_LUNGE,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_PLANK,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_PULL_UP,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SHOULDER_PRESS,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SINGLE_ARM_TRICEPS_EXTENSION,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SIT_UP,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SQUAT,
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_WEIGHTLIFTING
    )

    fun isStrengthSegment(code: Int) = code in strengthSegments

    fun segmentTypeSdkName(code: Int): String = when (code) {
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_OTHER_WORKOUT -> "other_workout"

        ExerciseSegment.EXERCISE_SEGMENT_TYPE_PAUSE -> "pause"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_REST -> "rest"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_RUNNING -> "running"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_RUNNING_TREADMILL -> "running_treadmill"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_WALKING -> "walking"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_STAIR_CLIMBING -> "stair_climbing"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_STAIR_CLIMBING_MACHINE -> "stair_climbing_machine"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SWIMMING_BACKSTROKE -> "swimming_backstroke"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SWIMMING_BREASTSTROKE -> "swimming_breaststroke"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SWIMMING_BUTTERFLY -> "swimming_butterfly"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SWIMMING_FREESTYLE -> "swimming_freestyle"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SWIMMING_MIXED -> "swimming_mixed"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SWIMMING_OPEN_WATER -> "swimming_open_water"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SWIMMING_OTHER -> "swimming_other"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SWIMMING_POOL -> "swimming_pool"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_SQUAT -> "squat"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_BENCH_PRESS -> "bench_press"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_DEADLIFT -> "deadlift"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_PULL_UP -> "pull_up"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_PLANK -> "plank"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_BIKING -> "biking"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_BIKING_STATIONARY -> "biking_stationary"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_WEIGHTLIFTING -> "weightlifting"
        ExerciseSegment.EXERCISE_SEGMENT_TYPE_YOGA -> "yoga"
        else -> "segment_$code"
    }
}
