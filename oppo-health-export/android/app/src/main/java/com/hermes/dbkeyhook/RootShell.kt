package com.hermes.dbkeyhook

import java.io.BufferedReader
import java.io.BufferedWriter
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException
import java.util.concurrent.atomic.AtomicLong

data class TelemetryBatch(
    val rootGranted: Boolean,
    val progressText: String?,
    val lastHttpText: String?,
    val keyText: String?,
)

/**
 * Persistent single-session `su -M` shell wrapper.
 *
 * Rationale (verified on OnePlus 13 / KernelSU 2.0.0 / Android 15 kernel 6.6.66):
 * Spawning a new `/system/bin/su -M -c ...` process every second triggers KernelSU's
 * `__arm64_sys_execve` kprobe under high frequency, which can collide with OnePlus's
 * `oplus_power_hook.ko` kprobe on `handle_fasteoi_irq` and cause an ARM64 kprobe
 * reentrancy Kernel Panic (`arch/arm64/kernel/probes/kprobes.c:241`).
 *
 * Keeping ONE persistent `su -M` process and using pure mksh builtins (`[`, `read`, `print`)
 * for telemetry/file reads eliminates repeated `execve` syscalls completely.
 */
object RootShell {
    private val lock = Any()
    private val seq = AtomicLong(0L)
    private val readerExec = Executors.newSingleThreadExecutor { r ->
        Thread(r, "RootShell-Reader").apply { isDaemon = true }
    }

    @Volatile
    private var proc: Process? = null
    private var writer: BufferedWriter? = null
    private var reader: BufferedReader? = null

    private fun shSingleQuote(s: String): String = "'" + s.replace("'", "'\\''") + "'"

    private fun ensureStartedLocked(): Boolean {
        val current = proc
        if (current != null && current.isAlive && writer != null && reader != null) {
            return true
        }
        destroyLocked()
        return try {
            val p = ProcessBuilder("/system/bin/su", "-M")
                .redirectErrorStream(true)
                .start()
            proc = p
            writer = BufferedWriter(OutputStreamWriter(p.outputStream, Charsets.UTF_8))
            reader = BufferedReader(InputStreamReader(p.inputStream, Charsets.UTF_8))
            true
        } catch (t: Throwable) {
            android.util.Log.e("DBKeyHook-UI", "RootShell start failed: ${t.message}")
            destroyLocked()
            false
        }
    }

    private fun destroyLocked() {
        runCatching { writer?.close() }
        runCatching { reader?.close() }
        runCatching { proc?.destroyForcibly() }
        writer = null
        reader = null
        proc = null
    }

    fun exec(cmd: String, timeoutMs: Long = 15_000L): Pair<Int, String> {
        synchronized(lock) {
            if (!ensureStartedLocked()) {
                return Pair(-1, "su unavailable")
            }
            val w = writer ?: return Pair(-1, "su writer null")
            val r = reader ?: return Pair(-1, "su reader null")
            val markerPrefix = "__HS_END_${System.nanoTime()}_${seq.incrementAndGet()}_"
            val script = "{ $cmd\n}; __hs_rc=\$?; print -r -- \"${markerPrefix}\${__hs_rc}__\"\n"

            return try {
                w.write(script)
                w.flush()

                val future = readerExec.submit<Pair<Int, String>> {
                    val out = StringBuilder()
                    var rc = -1
                    while (true) {
                        val line = r.readLine() ?: break
                        if (line.startsWith(markerPrefix) && line.endsWith("__")) {
                            val rcStr = line.removePrefix(markerPrefix).removeSuffix("__")
                            rc = rcStr.toIntOrNull() ?: -1
                            break
                        }
                        if (out.isNotEmpty()) out.append('\n')
                        out.append(line.replace("\u0000", ""))
                    }
                    Pair(rc, out.toString())
                }

                val res = future.get(timeoutMs, TimeUnit.MILLISECONDS)
                if (res.first == -1 && proc?.isAlive != true) {
                    destroyLocked()
                }
                res
            } catch (e: TimeoutException) {
                android.util.Log.e("DBKeyHook-UI", "RootShell exec timeout (${timeoutMs}ms)")
                destroyLocked()
                Pair(-1, "timeout")
            } catch (t: Throwable) {
                android.util.Log.e("DBKeyHook-UI", "RootShell exec error: ${t.message}")
                destroyLocked()
                Pair(-1, t.message ?: "exec failed")
            }
        }
    }

    /**
     * Reads a file using pure mksh builtins (zero fork/execve).
     */
    fun readFileBuiltin(path: String): String? {
        val qp = shSingleQuote(path)
        val cmd = "if [ -r $qp ]; then while IFS= read -r __hs_l || [ -n \"\$__hs_l\" ]; do print -r -- \"\$__hs_l\"; done < $qp; fi"
        val (rc, out) = exec(cmd, timeoutMs = 8_000L)
        if (rc != 0) return null
        val cleaned = out.replace("\u0000", "").trim()
        return cleaned.ifEmpty { null }
    }

    fun isRootReady(): Boolean {
        val (rc, out) = exec("print -r -- \"\${USER_ID:-\${UID:-}}\"", timeoutMs = 8_000L)
        if (rc != 0) return false
        val uid = out.trim()
        if (uid == "0") return true
        if (uid.isNotEmpty()) return false
        val (rc2, out2) = exec("id -u", timeoutMs = 8_000L)
        return rc2 == 0 && out2.trim() == "0"
    }

    /**
     * Reads root UID + progress + last HTTP status + cached key in ONE round-trip using pure mksh builtins.
     */
    fun readTelemetryBatch(
        progressPath: String,
        lastHttpPath: String,
        keyCachePath: String,
    ): TelemetryBatch {
        val qProg = shSingleQuote(progressPath)
        val qHttp = shSingleQuote(lastHttpPath)
        val qKey = shSingleQuote(keyCachePath)
        val cmd = buildString {
            append("print -r -- \"__HS_UID__:\${USER_ID:-\${UID:-}}\"\n")
            append("print -r -- \"__HS_PROG__\"\n")
            append("if [ -r $qProg ]; then while IFS= read -r __hs_l || [ -n \"\$__hs_l\" ]; do print -r -- \"\$__hs_l\"; done < $qProg; fi\n")
            append("print -r -- \"__HS_HTTP__\"\n")
            append("if [ -r $qHttp ]; then while IFS= read -r __hs_l || [ -n \"\$__hs_l\" ]; do print -r -- \"\$__hs_l\"; done < $qHttp; fi\n")
            append("print -r -- \"__HS_KEY__\"\n")
            append("if [ -r $qKey ]; then while IFS= read -r __hs_l || [ -n \"\$__hs_l\" ]; do print -r -- \"\$__hs_l\"; done < $qKey; fi")
        }
        val (rc, out) = exec(cmd, timeoutMs = 10_000L)
        if (rc != 0) {
            return TelemetryBatch(rootGranted = false, progressText = null, lastHttpText = null, keyText = null)
        }
        var uidVal = ""
        val progBuf = StringBuilder()
        val httpBuf = StringBuilder()
        val keyBuf = StringBuilder()
        var section = ""
        for (rawLine in out.lineSequence()) {
            val line = rawLine.replace("\u0000", "")
            when {
                line.startsWith("__HS_UID__:") -> {
                    uidVal = line.removePrefix("__HS_UID__:").trim()
                    section = ""
                }
                line == "__HS_PROG__" -> section = "prog"
                line == "__HS_HTTP__" -> section = "http"
                line == "__HS_KEY__" -> section = "key"
                else -> {
                    val target = when (section) {
                        "prog" -> progBuf
                        "http" -> httpBuf
                        "key" -> keyBuf
                        else -> null
                    }
                    if (target != null) {
                        if (target.isNotEmpty()) target.append('\n')
                        target.append(line)
                    }
                }
            }
        }
        val isRoot = if (uidVal == "0") {
            true
        } else if (uidVal.isNotEmpty()) {
            false
        } else {
            val (rc2, out2) = exec("id -u", timeoutMs = 8_000L)
            rc2 == 0 && out2.trim() == "0"
        }
        return TelemetryBatch(
            rootGranted = isRoot,
            progressText = progBuf.toString().trim().ifEmpty { null },
            lastHttpText = httpBuf.toString().trim().ifEmpty { null },
            keyText = keyBuf.toString().trim().ifEmpty { null },
        )
    }

    fun close() {
        synchronized(lock) {
            destroyLocked()
        }
    }
}
