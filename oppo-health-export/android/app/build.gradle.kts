plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
    id("org.jetbrains.kotlin.plugin.serialization")
}

android {
    namespace = "com.hermes.dbkeyhook"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.hermes.dbkeyhook"
        minSdk = 28
        targetSdk = 35
        versionCode = 603
        versionName = "6.0.3"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }
    // 固定 debug 签名 keystore（与已安装版本一致，避免签名冲突）。
    signingConfigs {
        getByName("debug") {
            storeFile = file(System.getenv("DEBUG_KEYSTORE")
                ?: "${System.getProperty("user.home")}/.android/debug.keystore")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    packaging {
        resources.excludes += setOf("META-INF/DEPENDENCIES", "META-INF/LICENSE*", "META-INF/NOTICE*")
    }
}

dependencies {
    // libxposed API：compileOnly（框架在运行时提供，不能打包进 APK）
    compileOnly(fileTree("libs") { include("*.jar") })

    // Compose UI
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.7")
    implementation("androidx.compose.ui:ui:1.6.8")
    implementation("androidx.compose.material3:material3:1.2.1")
    implementation("androidx.compose.material:material-icons-extended:1.6.8")

    // Health Connect + WorkManager + WebDAV (仅在 Health Sync 自身 App 进程运行，与 LSPosed Hook 严格隔离)
    implementation("androidx.health.connect:connect-client:1.1.0")
    implementation("androidx.work:work-runtime-ktx:2.10.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.7.3")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
}
