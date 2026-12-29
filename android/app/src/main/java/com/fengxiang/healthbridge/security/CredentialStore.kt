package com.fengxiang.healthbridge.security

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import com.fengxiang.healthbridge.health.HealthConnectSpec
import java.security.KeyStore
import java.util.UUID
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

class CredentialStore(context: Context) {

    private val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    companion object {
        private const val PREFS_NAME = "healthbridge_settings"
        private const val KEYSTORE_PROVIDER = "AndroidKeyStore"
        private const val KEY_ALIAS = "healthbridge_webdav_aes_key"

        const val DEFAULT_WEBDAV_URL = "https://health.example.invalid/"
        const val DEFAULT_USERNAME = "health"
        const val DEFAULT_SYNC_INTERVAL_MIN = 120 // 2 hours
        const val DEFAULT_BACKFILL_DAYS = 180

        private const val KEY_WEBDAV_URL = "webdav_url"
        private const val KEY_WEBDAV_USER = "webdav_user"
        private const val KEY_WEBDAV_PASS_ENC = "webdav_pass_enc"
        private const val KEY_WEBDAV_PASS_IV = "webdav_pass_iv"
        private const val KEY_INSTALL_ID = "install_id"
        private const val KEY_AUTO_SYNC = "auto_sync_enabled"
        private const val KEY_SYNC_INTERVAL_MIN = "sync_interval_min"
        private const val KEY_ALLOW_CELLULAR = "allow_cellular"
        private const val KEY_BACKFILL_CHARGING_WIFI_ONLY = "backfill_charging_wifi_only"
        private const val KEY_BACKFILL_DAYS = "backfill_days"
        private const val KEY_ENABLED_TYPES = "enabled_types"
        private const val KEY_INCLUDE_WORKOUT_NOTES = "include_workout_notes"
    }

    var webdavUrl: String
        get() = prefs.getString(KEY_WEBDAV_URL, DEFAULT_WEBDAV_URL)?.trim()?.ifEmpty { DEFAULT_WEBDAV_URL }
            ?: DEFAULT_WEBDAV_URL
        set(value) {
            val cleaned = value.trim().let { if (it.endsWith("/")) it else "$it/" }
            prefs.edit().putString(KEY_WEBDAV_URL, cleaned).apply()
        }

    var webdavUsername: String
        get() = prefs.getString(KEY_WEBDAV_USER, DEFAULT_USERNAME)?.trim() ?: DEFAULT_USERNAME
        set(value) {
            prefs.edit().putString(KEY_WEBDAV_USER, value.trim()).apply()
        }

    var autoSyncEnabled: Boolean
        get() = prefs.getBoolean(KEY_AUTO_SYNC, true)
        set(value) = prefs.edit().putBoolean(KEY_AUTO_SYNC, value).apply()

    var syncIntervalMinutes: Int
        get() = prefs.getInt(KEY_SYNC_INTERVAL_MIN, DEFAULT_SYNC_INTERVAL_MIN)
        set(value) = prefs.edit().putInt(KEY_SYNC_INTERVAL_MIN, value).apply()

    var allowCellular: Boolean
        get() = prefs.getBoolean(KEY_ALLOW_CELLULAR, true)
        set(value) = prefs.edit().putBoolean(KEY_ALLOW_CELLULAR, value).apply()

    var backfillChargingWifiOnly: Boolean
        get() = prefs.getBoolean(KEY_BACKFILL_CHARGING_WIFI_ONLY, true)
        set(value) = prefs.edit().putBoolean(KEY_BACKFILL_CHARGING_WIFI_ONLY, value).apply()

    var backfillDays: Int
        get() = prefs.getInt(KEY_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS)
        set(value) = prefs.edit().putInt(KEY_BACKFILL_DAYS, value).apply()

    var includeWorkoutNotes: Boolean
        get() = prefs.getBoolean(KEY_INCLUDE_WORKOUT_NOTES, true)
        set(value) = prefs.edit().putBoolean(KEY_INCLUDE_WORKOUT_NOTES, value).apply()

    var enabledDataTypes: Set<String>
        get() = prefs.getStringSet(KEY_ENABLED_TYPES, null)?.toSet()
            ?: HealthConnectSpec.ALL_DATA_TYPE_KEYS.toSet()
        set(value) = prefs.edit().putStringSet(KEY_ENABLED_TYPES, value.toSet()).apply()

    val installId: String
        get() {
            val existing = prefs.getString(KEY_INSTALL_ID, null)
            if (!existing.isNullOrBlank()) return existing
            val generated = UUID.randomUUID().toString()
            prefs.edit().putString(KEY_INSTALL_ID, generated).apply()
            return generated
        }

    fun hasPassword(): Boolean = !prefs.getString(KEY_WEBDAV_PASS_ENC, null).isNullOrEmpty()

    fun savePassword(plainPassword: String) {
        if (plainPassword.isEmpty()) {
            prefs.edit()
                .remove(KEY_WEBDAV_PASS_ENC)
                .remove(KEY_WEBDAV_PASS_IV)
                .apply()
            return
        }
        val key = getOrCreateSecretKey()
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key)
        val encrypted = cipher.doFinal(plainPassword.toByteArray(Charsets.UTF_8))
        val iv = cipher.iv
        prefs.edit()
            .putString(KEY_WEBDAV_PASS_ENC, Base64.encodeToString(encrypted, Base64.NO_WRAP))
            .putString(KEY_WEBDAV_PASS_IV, Base64.encodeToString(iv, Base64.NO_WRAP))
            .apply()
    }

    fun getPassword(): String? {
        val encB64 = prefs.getString(KEY_WEBDAV_PASS_ENC, null) ?: return null
        val ivB64 = prefs.getString(KEY_WEBDAV_PASS_IV, null) ?: return null
        return try {
            val key = getOrCreateSecretKey()
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            val iv = Base64.decode(ivB64, Base64.NO_WRAP)
            val enc = Base64.decode(encB64, Base64.NO_WRAP)
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, iv))
            String(cipher.doFinal(enc), Charsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    private fun getOrCreateSecretKey(): SecretKey {
        val ks = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
        val existing = ks.getKey(KEY_ALIAS, null) as? SecretKey
        if (existing != null) return existing
        val keyGen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        keyGen.init(spec)
        return keyGen.generateKey()
    }
}
