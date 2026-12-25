plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
}

// Release signing + versioning come from the environment (CI secrets), never
// from committed files. Local debug builds work with none of these set:
//   HELIOS_KEYSTORE_PATH / HELIOS_KEYSTORE_PASSWORD / HELIOS_KEY_ALIAS /
//   HELIOS_KEY_PASSWORD  -> stable release signing (same key every build, so
//                           updates install in place and keep app data)
//   HELIOS_VERSION_CODE  -> CI sets 1000 + github.run_number
//   HELIOS_VERSION_NAME  -> CI sets e.g. 0.1.<run_number>
fun envOrProperty(name: String): String? =
    System.getenv(name)?.takeIf { it.isNotBlank() }
        ?: (findProperty(name) as String?)?.takeIf { it.isNotBlank() }

val heliosKeystorePath = envOrProperty("HELIOS_KEYSTORE_PATH")
val heliosKeystorePassword = envOrProperty("HELIOS_KEYSTORE_PASSWORD")
val heliosKeyAlias = envOrProperty("HELIOS_KEY_ALIAS")
val heliosKeyPassword = envOrProperty("HELIOS_KEY_PASSWORD")
val hasReleaseSigning = listOf(
    heliosKeystorePath, heliosKeystorePassword, heliosKeyAlias, heliosKeyPassword,
).all { it != null } && file(heliosKeystorePath!!).exists()


android {
    namespace = "com.heliosai.connect"
    compileSdk = 35
    buildToolsVersion = "35.0.0"

    defaultConfig {
        applicationId = "com.heliosai.connect"
        minSdk = 26
        targetSdk = 35
        versionCode = envOrProperty("HELIOS_VERSION_CODE")?.toIntOrNull() ?: 1
        versionName = envOrProperty("HELIOS_VERSION_NAME") ?: "0.1.0"

        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(heliosKeystorePath!!)
                storePassword = heliosKeystorePassword
                keyAlias = heliosKeyAlias
                keyPassword = heliosKeyPassword
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            // Only sign with the stable release key when CI provided it.
            // Without it, assembleRelease falls back to the debug key and
            // must NOT be distributed as an update (signature mismatch).
            if (hasReleaseSigning) {
                signingConfig = signingConfigs.getByName("release")
            }
        }
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
    }
}

dependencies {
    implementation(platform("androidx.compose:compose-bom:2024.09.00"))
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.6")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.8.6")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-extended")
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.navigation:navigation-compose:2.8.2")
    debugImplementation("androidx.compose.ui:ui-tooling")
    implementation("com.google.android.material:material:1.12.0")

    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    implementation("androidx.datastore:datastore-preferences:1.1.1")
    implementation("androidx.security:security-crypto:1.1.0-alpha06")

    implementation("androidx.camera:camera-camera2:1.4.0")
    implementation("androidx.camera:camera-lifecycle:1.4.0")
    implementation("androidx.camera:camera-view:1.4.0")
    implementation("com.google.mlkit:barcode-scanning:17.3.0")

    testImplementation("junit:junit:4.13.2")
}
