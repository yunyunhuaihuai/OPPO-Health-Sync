package com.fengxiang.healthbridge.network

import com.fengxiang.healthbridge.model.BatchMeta
import com.fengxiang.healthbridge.model.ReceiptIndex
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import okhttp3.Credentials
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit

sealed class WebDavResult<out T> {
    data class Success<T>(val value: T) : WebDavResult<T>()
    data class AuthError(val code: Int, val message: String) : WebDavResult<Nothing>()
    data class TransientError(val message: String) : WebDavResult<Nothing>()
    data class ConfigError(val message: String) : WebDavResult<Nothing>()
}

class WebDavUploader(
    baseUrlRaw: String,
    private val username: String,
    private val password: String
) {
    private val json = Json { ignoreUnknownKeys = true }
    private val normalizedBase: String = baseUrlRaw.trim().let { if (it.endsWith("/")) it else "$it/" }
    private val baseHttpUrl = normalizedBase.toHttpUrlOrNull()

    // Strict HTTPS, NO redirects (prevents forwarding Basic Auth to other domains), standard system TLS validation
    private val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .writeTimeout(120, TimeUnit.SECONDS)
        .followRedirects(false)
        .followSslRedirects(false)
        .retryOnConnectionFailure(false)
        .build()

    private fun authHeader(): String = Credentials.basic(username, password, Charsets.UTF_8)

    private fun validateConfig(): String? {
        val u = baseHttpUrl ?: return "WebDAV 地址格式无效"
        if (!u.isHttps) return "安全策略要求必须使用 HTTPS 地址"
        if (username.isBlank()) return "未配置 WebDAV 用户名"
        if (password.isEmpty()) return "未配置 WebDAV 密码"
        return null
    }

    private fun buildRequest(method: String, relPath: String, body: okhttp3.RequestBody? = null, extraHeaders: Map<String, String> = emptyMap()): Request {
        val fullUrl = normalizedBase + relPath.trimStart('/')
        val parsed = fullUrl.toHttpUrlOrNull() ?: throw IllegalArgumentException("Invalid target URL")
        // Host lock: refuse to attach credentials if host doesn't match configured base host
        require(parsed.isHttps && parsed.host == baseHttpUrl?.host) { "Blocked cross-host credential request" }
        val b = Request.Builder()
            .url(parsed)
            .header("Authorization", authHeader())
            .method(method, body)
        for ((k, v) in extraHeaders) b.header(k, v)
        return b.build()
    }

    fun testConnection(): WebDavResult<String> {
        validateConfig()?.let { return WebDavResult.ConfigError(it) }
        return try {
            client.newCall(buildRequest("OPTIONS", "")).execute().use { resp ->
                when (resp.code) {
                    in 200..299 -> {
                        val dav = resp.header("DAV") ?: "OK"
                        WebDavResult.Success("HTTPS WebDAV 连接正常 (HTTP ${resp.code}, DAV=$dav)")
                    }
                    401, 403 -> WebDavResult.AuthError(resp.code, "认证失败 (HTTP ${resp.code})，请检查用户名与密码")
                    in 300..399 -> WebDavResult.TransientError("服务器返回重定向 (HTTP ${resp.code})，已按安全策略拒绝跳转")
                    else -> WebDavResult.TransientError("服务器返回异常状态 HTTP ${resp.code}")
                }
            }
        } catch (e: IOException) {
            WebDavResult.TransientError("网络连接失败: ${e.javaClass.simpleName}: ${e.message ?: "超时或不可达"}")
        }
    }

    fun ensureDirectories(): WebDavResult<Unit> {
        validateConfig()?.let { return WebDavResult.ConfigError(it) }
        for (dir in listOf("batches/", "receipts/")) {
            val res = try {
                client.newCall(buildRequest("MKCOL", dir, "".toRequestBody(null))).execute().use { resp ->
                    when (resp.code) {
                        200, 201, 204, 405, 409 -> WebDavResult.Success(Unit)
                        401, 403 -> WebDavResult.AuthError(resp.code, "创建目录认证失败 (HTTP ${resp.code})")
                        else -> WebDavResult.TransientError("创建目录 $dir 失败 (HTTP ${resp.code})")
                    }
                }
            } catch (e: IOException) {
                WebDavResult.TransientError("MKCOL 网络异常: ${e.javaClass.simpleName}")
            }
            if (res !is WebDavResult.Success) return res
        }
        return WebDavResult.Success(Unit)
    }

    /**
     * Atomic 3-step upload:
     * 1. PUT batches/<filename>.part
     * 2. MOVE batches/<filename>.part -> batches/<filename>
     * 3. PUT batches/<base>.meta.json
     */
    fun uploadBatchAtomic(file: File, meta: BatchMeta): WebDavResult<Unit> {
        validateConfig()?.let { return WebDavResult.ConfigError(it) }
        if (!file.exists() || file.length() <= 0L) {
            return WebDavResult.TransientError("本地批次文件不存在或为空")
        }

        val dirRes = ensureDirectories()
        if (dirRes !is WebDavResult.Success) return dirRes

        val partRel = "batches/${meta.filename}.part"
        val finalRel = "batches/${meta.filename}"
        val metaRel = "batches/${meta.filename.removeSuffix(".ndjson.gz")}.meta.json"

        return try {
            // Step 1: PUT .part
            val fileBody = file.asRequestBody("application/gzip".toMediaType())
            client.newCall(buildRequest("PUT", partRel, fileBody)).execute().use { resp ->
                when (resp.code) {
                    in 200..299 -> Unit
                    401, 403 -> return WebDavResult.AuthError(resp.code, "上传认证失败 (HTTP ${resp.code})")
                    else -> return WebDavResult.TransientError("PUT .part 失败 (HTTP ${resp.code})")
                }
            }

            // Step 2: MOVE .part -> final .ndjson.gz
            val destUrl = normalizedBase + finalRel
            client.newCall(
                buildRequest(
                    method = "MOVE",
                    relPath = partRel,
                    body = null,
                    extraHeaders = mapOf("Destination" to destUrl, "Overwrite" to "T")
                )
            ).execute().use { resp ->
                when (resp.code) {
                    200, 201, 204 -> Unit
                    401, 403 -> return WebDavResult.AuthError(resp.code, "MOVE 认证失败 (HTTP ${resp.code})")
                    else -> return WebDavResult.TransientError("MOVE 重命名失败 (HTTP ${resp.code})")
                }
            }

            // Step 3: PUT .meta.json commit manifest
            val metaJson = json.encodeToString(meta)
            val metaBody = metaJson.toRequestBody("application/json; charset=utf-8".toMediaType())
            client.newCall(buildRequest("PUT", metaRel, metaBody)).execute().use { resp ->
                when (resp.code) {
                    in 200..299 -> WebDavResult.Success(Unit)
                    401, 403 -> WebDavResult.AuthError(resp.code, "提交清单认证失败 (HTTP ${resp.code})")
                    else -> WebDavResult.TransientError("PUT .meta.json 失败 (HTTP ${resp.code})")
                }
            }
        } catch (e: IOException) {
            WebDavResult.TransientError("上传网络中断: ${e.javaClass.simpleName}: ${e.message ?: "IO异常"}")
        }
    }

    fun fetchReceiptIndex(): WebDavResult<ReceiptIndex?> {
        validateConfig()?.let { return WebDavResult.ConfigError(it) }
        return try {
            client.newCall(buildRequest("GET", "receipts/index.json")).execute().use { resp ->
                when (resp.code) {
                    200 -> {
                        val txt = resp.body?.string() ?: return WebDavResult.Success(null)
                        val idx = runCatching { json.decodeFromString<ReceiptIndex>(txt) }.getOrNull()
                        WebDavResult.Success(idx)
                    }
                    404 -> WebDavResult.Success(null)
                    401, 403 -> WebDavResult.AuthError(resp.code, "读取回执认证失败 (HTTP ${resp.code})")
                    else -> WebDavResult.TransientError("读取回执失败 (HTTP ${resp.code})")
                }
            }
        } catch (e: IOException) {
            WebDavResult.TransientError("读取回执网络异常: ${e.javaClass.simpleName}")
        }
    }
}
