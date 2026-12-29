package com.hermes.dbkeyhook.hc

import android.graphics.Color as AndroidColor
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.view.WindowCompat

/**
 * Health Connect SDK 要求的隐私与权限用途说明页面（支持 Android 14+ VIEW_PERMISSION_USAGE）。
 */
class PermissionsRationaleActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.statusBarColor = AndroidColor.TRANSPARENT
        window.navigationBarColor = AndroidColor.TRANSPARENT

        setContent {
            val dark = isSystemInDarkTheme()
            val bg = if (dark) Color(0xFF0A0D12) else Color(0xFFF5F6F8)
            val card = if (dark) Color(0xFF121720) else Color.White
            val border = if (dark) Color(0xFF202938) else Color(0xFFE2E7EF)
            val fg = if (dark) Color(0xFFF3F6FA) else Color(0xFF0F172A)
            val sub = if (dark) Color(0xFF94A3B8) else Color(0xFF475569)
            val ctaBg = if (dark) Color(0xFFF3F6FA) else Color(0xFF0F172A)
            val ctaFg = if (dark) Color(0xFF0A0D12) else Color.White

            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .background(bg)
                    .statusBarsPadding()
                    .navigationBarsPadding(),
            ) {
                Column(
                    modifier = Modifier
                        .fillMaxSize()
                        .verticalScroll(rememberScrollState())
                        .padding(20.dp),
                    verticalArrangement = Arrangement.spacedBy(16.dp),
                ) {
                    Text("隐私与健康权限说明", color = fg, fontSize = 22.sp, fontWeight = FontWeight.SemiBold)

                    Surface(
                        color = card,
                        shape = RoundedCornerShape(20.dp),
                        border = BorderStroke(1.dp, border),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Column(Modifier.padding(18.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                            Text("仅用于本人私有健康数据备份", color = fg, fontSize = 15.sp, fontWeight = FontWeight.SemiBold)
                            Text(
                                "1. 严格只读：仅请求读取运动、心率、睡眠、步数、距离、速度、步频、能量与基础生理指标，不向 Health Connect 写入或删除任何数据，不读取 GPS 位置轨迹。\n\n" +
                                    "2. 后台与历史读取：用于按用户设定的 2 小时周期在后台自动增量同步并回填历史记录。\n\n" +
                                    "3. 私有加密传输：所有数据仅通过 HTTPS Basic Auth 加密上传至用户自建个人服务器（WebDAV），WebDAV 密码使用 AndroidKeyStore AES-256-GCM 本地加密保存，绝不向任何第三方分享。",
                                color = sub,
                                fontSize = 13.sp,
                                lineHeight = 20.sp,
                            )
                        }
                    }

                    Button(
                        onClick = { finish() },
                        shape = RoundedCornerShape(14.dp),
                        colors = ButtonDefaults.buttonColors(containerColor = ctaBg, contentColor = ctaFg),
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(50.dp),
                    ) {
                        Text("我已知晓", fontSize = 15.sp, fontWeight = FontWeight.SemiBold)
                    }
                }
            }
        }
    }
}
