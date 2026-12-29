package com.fengxiang.healthbridge.strength

import android.accessibilityservice.AccessibilityService
import android.app.KeyguardManager
import android.graphics.PixelFormat
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.view.Gravity
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo as Node
import android.widget.Button
import com.fengxiang.healthbridge.security.CredentialStore
import com.fengxiang.healthbridge.sync.SyncEngine
import com.fengxiang.healthbridge.sync.SyncScheduler
import kotlinx.coroutines.*

class StrengthService : AccessibilityService() {
    companion object {
        private const val PKG = "com.heytap.health"
        private const val MAIN = "com.heytap.health.main.MainActivity"
        private const val LIST = "com.heytap.sports.record.list.SportRecordListActivity"
        private const val DETAIL = "com.heytap.sports.record.details.RecordDetailsActivity"
        var current: StrengthService? = null
            private set
    }

    private val prefs by lazy { getSharedPreferences("oppo_strength",MODE_PRIVATE) }
    private val handler = Handler(Looper.getMainLooper())
    private val scope = CoroutineScope(SupervisorJob()+Dispatchers.Main.immediate)
    private val engine by lazy { SyncEngine(applicationContext) }
    private val window by lazy { getSystemService(WindowManager::class.java)!! }
    private var stopButton: Button? = null
    private var guided = false
    private var screen = ""
    private var summary: Summary? = null
    private var expected = ""
    private var previous = ""
    private var steps = 0
    private var index = 0
    private var generation = 0
    private var saving = false
    private var lastSaved = ""
    private var scrolls = 0
    private val tick = Runnable { runCatching { inspect() }.onFailure { end("页面格式变化，已停止") } }
    private val timeout = Runnable { end("补采超时，已停止") }

    override fun onServiceConnected() { current = this }
    override fun onInterrupt() { end("采集已中断") }
    override fun onDestroy() {
        end("无障碍已断开")
        scope.cancel()
        current = null
        super.onDestroy()
    }
    private fun status(s: String) = prefs.edit().putString("status",s).apply()

    fun begin() {
        end("正在打开 OPPO 健康")
        guided = true
        screen = ""
        index = 0
        steps = 0
        handler.postDelayed(timeout, 60000)
    }

    fun stopCapture() {
        prefs.edit().putBoolean("auto",false).apply()
        end("采集已停止")
    }
    private fun end(msg: String) {
        generation++
        handler.removeCallbacks(tick)
        handler.removeCallbacks(timeout)
        stopButton?.let { runCatching { window.removeView(it) } }
        stopButton=null
        guided=false
        saving=false
        expected=""
        previous=""
        summary=null
        scrolls=0
        status(msg)
    }

    private fun showStop() {
        if (stopButton!=null) return
        val b=Button(this).apply {
            text="停止补采"
            setOnClickListener { stopCapture() }
        }
        val lp=WindowManager.LayoutParams(-2,-2,WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE,PixelFormat.TRANSLUCENT).apply {
            gravity=Gravity.TOP or Gravity.END
        }
        window.addView(b,lp)
        stopButton=b
    }

    override fun onAccessibilityEvent(e: AccessibilityEvent) {
        if (e.packageName?.toString()!=PKG || (!guided && !prefs.getBoolean("auto",false))) return
        if (e.eventType==AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) {
            val cls=e.className?.toString().orEmpty()
            if (cls.startsWith("com.") && cls.endsWith("Activity")) {
                if (cls!=screen) { summary=null; scrolls=0; lastSaved="" }
                screen=cls
                if (cls !in listOf(MAIN, LIST, DETAIL) && !cls.endsWith(".LaunchActivity")) {
                    if (guided) end("已离开运动页面")
                    return
                }
            }
        }
        if (guided || screen==DETAIL) schedule()
    }

    private fun schedule() {
        if (!handler.hasCallbacksCompat()) handler.postDelayed(tick,650)
    }
    private fun Handler.hasCallbacksCompat() =
        if (android.os.Build.VERSION.SDK_INT>=29) hasCallbacks(tick) else false

    private fun Node.id(id: String) = findAccessibilityNodeInfosByViewId("$PKG:id/$id")
    private fun Node.nodes(): Sequence<Node> = sequence {
        if (packageName?.toString()==PKG && !isPassword && !isEditable) {
            yield(this@nodes)
            for (i in 0 until childCount) getChild(i)?.let { yieldAll(it.nodes()) }
        }
    }
    private fun Node.words() = nodes().mapNotNull {
        it.text?.toString()?.trim()?.trim('\u202a','\u202c','\u200e','\u200f')?.takeIf(String::isNotEmpty)
    }.toList()

    private fun unlocked() = getSystemService(PowerManager::class.java)!!.isInteractive &&
        !getSystemService(KeyguardManager::class.java)!!.isKeyguardLocked
    private fun action(n: Node?, next: String, scroll: Boolean=false) {
        if (!guided || n==null || !unlocked() || !n.isVisibleToUser || n.packageName?.toString()!=PKG ||
            n.isPassword || n.isEditable || rootInActiveWindow?.windowId!=n.windowId) {
            end("页面已变化，已停止")
            return
        }
        expected=next
        previous=screen
        val code=if (scroll) Node.ACTION_SCROLL_FORWARD else Node.ACTION_CLICK
        if (!n.performAction(code)) end("控件不支持操作，请手动浏览详情")
        else schedule()
    }

    private fun inspect() {
        if (saving || (!guided && (!prefs.getBoolean("auto",false) || screen!=DETAIL))) return
        if (!unlocked()) return end("屏幕已锁定")
        val root = rootInActiveWindow
        if (root==null || root.packageName?.toString()!=PKG || root.isPassword) return end("已离开 OPPO 健康")
        if (guided) {
            if (++steps>36) return end("达到本轮操作上限")
            if (screen.isEmpty() || screen.endsWith(".LaunchActivity")) return
            if (expected.isNotEmpty() && screen!=expected) {
                if (screen==previous) return schedule()
                return end("用户切换页面，已停止")
            }
            expected=""
            showStop()
        }
        when (screen) {
            MAIN -> if (guided) {
                val sport=root.id("app_navigation_sport").singleOrNull() ?: return end("未找到运动页")
                if (!sport.isSelected) return action(sport, MAIN)
                val link=root.id("recycler_card_layout").singleOrNull()?.nodes()
                    ?.firstOrNull { it.contentDescription?.toString()=="运动记录" || it.text?.toString()=="运动记录" }
                action(link?.let { if (it.isClickable) it else it.parent },LIST)
            }
            LIST -> if (guided) {
                if (root.id("his_title_spinner").isEmpty()) return end("未识别运动记录")
                val rows=root.nodes().filter { n ->
                    n.isClickable && n.isVisibleToUser && n.words().let { tx ->
                        tx.any { it.contains("力量训练") } && tx.count { it.matches(Regex("""(?:\d+:)?\d+:\d\d""")) }==1 &&
                            tx.any { it.matches(Regex("""\d{1,2}/\d{1,2}|今天|昨天""")) }
                    }
                }.toList()
                if (index>=3 || index>=rows.size) return end("本轮已核对 $index 条，重复内容不再入队")
                action(rows[index],DETAIL)
            }
            DETAIL -> {
                val scroll=root.id("scroll_sports_record_details").singleOrNull() ?: return
                if (summary==null) {
                    val base=root.id("base_card_root").singleOrNull() ?: return
                    summary=runCatching { StrengthParser.summary(base.words()) }.getOrNull()
                    if (summary==null) {
                        if (guided) end("缺少历史力量训练汇总，请手动打开详情")
                        return
                    }
                }
                val s=summary ?: return
                val card=root.id("compose_view").firstOrNull {
                    it.findAccessibilityNodeInfosByText("训练动作列表").isNotEmpty()
                }
                val data=card?.let { runCatching { StrengthParser.parse(s,it.words()) }.getOrNull() }
                if (data==null) {
                    if (guided) {
                        if (++scrolls>4) return end("未读到完整动作表")
                        action(scroll,DETAIL,true)
                    }
                    return
                }
                if (!guided && lastSaved==data.toString()) return
                val run=generation
                saving=true
                scope.launch {
                    try {
                        val changed=withContext(Dispatchers.IO) { engine.enqueueStrength(data) }
                        if (changed) {
                            val store=CredentialStore(applicationContext)
                            if (store.autoSyncEnabled || guided)
                                SyncScheduler.enqueueStrength(applicationContext,store)
                        }
                        if (run!=generation) return@launch
                        lastSaved=data.toString()
                        status(if (changed) "已校验并入队" else "无新增或未授权运动记录")
                        if (guided && screen==DETAIL) {
                            index++
                            action(root.id("coui_toolbar_back_view").singleOrNull(),LIST)
                        }
                    } catch (_: Exception) {
                        if (run==generation) end("入队失败，请检查权限和同步记录")
                    } finally { if (run==generation) saving=false }
                }
            }
        }
    }
}
