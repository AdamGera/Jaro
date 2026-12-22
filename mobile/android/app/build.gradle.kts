import java.io.RandomAccessFile
import java.net.URI
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.DigestInputStream
import java.security.MessageDigest
import java.util.Properties

plugins {
    id("com.android.application")
    kotlin("android")
    id("org.jetbrains.kotlin.plugin.compose")
}

// Resolved at build time only. A clean install works with airplane mode on.
val soundAssets = layout.buildDirectory.dir("generated/sounds/assets")
val prepareDictationSounds by tasks.registering(Sync::class) {
    from(rootProject.file("../../desktop/assets/dictation-sounds")) {
        include("*/*.wav")
        exclude("*/success.wav")
        into("sounds")
    }
    from(rootProject.file("../../desktop/assets/dictation-sounds")) {
        include("start.wav", "stop.wav", "cancel.wav")
        into("sounds/classic")
    }
    into(soundAssets)
}

val modelAssets = layout.buildDirectory.dir("generated/whisper/assets")
val modelRevision = "5359861c739e955e79d9a303bcbc70fb988958b1"
val modelSha256 = "818710568da3ca15689e31a743197b520007872ff9576237bda97bd1b469c3d7"
val prepareSpeechModel by tasks.registering {
    val modelUrl = "https://huggingface.co/ggerganov/whisper.cpp/resolve/$modelRevision/ggml-tiny-q5_1.bin"
    inputs.property("url", modelUrl)
    inputs.property("sha256", modelSha256)
    val destination = modelAssets.map { it.file("whisper-tiny.bin") }
    outputs.file(destination)
    doLast {
        val file = destination.get().asFile
        file.parentFile.mkdirs()
        val part = Files.createTempFile(file.parentFile.toPath(), "whisper", ".part")
        try {
            val digest = MessageDigest.getInstance("SHA-256")
            URI(modelUrl).toURL().openConnection().apply {
                connectTimeout = 30_000
                readTimeout = 120_000
            }.getInputStream().use { stream ->
                DigestInputStream(stream, digest).use { input ->
                    Files.newOutputStream(part).use { output -> input.copyTo(output) }
                }
            }
            check(digest.digest().joinToString("") { "%02x".format(it) } == modelSha256) {
                "Whisper model checksum mismatch"
            }
            Files.move(part, file.toPath(), StandardCopyOption.REPLACE_EXISTING)
        } finally {
            Files.deleteIfExists(part)
        }
    }
}

// Resolve the key relative to its private properties file, never to a checked-in path.
val uploadProperties = providers.environmentVariable("JARO_ANDROID_KEYSTORE_PROPERTIES").orNull
    ?.let(::file) ?: File(System.getProperty("user.home"), ".config/jaro-android/keystore.properties")
val upload = Properties().apply {
    if (uploadProperties.isFile) uploadProperties.inputStream().use(::load)
}
val requireUploadKey by tasks.registering {
    doLast {
        check(listOf("storeFile", "storePassword", "keyAlias", "keyPassword").all { !upload.getProperty(it).isNullOrBlank() } &&
            uploadProperties.parentFile.resolve(upload.getProperty("storeFile")).isFile) {
            "Release packaging requires a local upload keystore and keystore.properties."
        }
    }
}

val previewProperties = providers.environmentVariable("JARO_ANDROID_PREVIEW_KEYSTORE_PROPERTIES").orNull
    ?.let(::file) ?: File(System.getProperty("user.home"), ".config/jaro-android-preview/keystore.properties")
val previewKey = Properties().apply {
    if (previewProperties.isFile) previewProperties.inputStream().use(::load)
}
val requirePreviewKey by tasks.registering {
    doLast {
        val names = listOf("storeFile", "storePassword", "keyAlias", "keyPassword")
        check(names.all { !previewKey.getProperty(it).isNullOrBlank() }) {
            "Preview packaging requires a private preview keystore and keystore.properties."
        }
        val store = previewProperties.parentFile.resolve(previewKey.getProperty("storeFile"))
        check(store.isFile) { "The preview keystore file does not exist." }
        val uploadFile = upload.getProperty("storeFile")?.let { uploadProperties.parentFile.resolve(it) }
        check(store.canonicalFile != uploadFile?.canonicalFile) { "Preview requires its own keystore." }
    }
}
val previewCode = providers.gradleProperty("jaroPreviewBuild").map { input ->
    input.toIntOrNull()?.takeIf { it in 1..2_100_000_000 }
        ?: error("jaroPreviewBuild must be an Android version code.")
}.orElse(1)

// Rumble2 is built from the shared mobile runtime and is available only in explicitly configured builds.
val rumbleLibrary = providers.environmentVariable("JARO_ANDROID_RUMBLE_LIBRARY").orNull?.let(::file)
val rumbleSha = providers.environmentVariable("JARO_ANDROID_RUMBLE_SHA256").orNull
if (rumbleLibrary != null) {
    check(rumbleLibrary.isFile && rumbleLibrary.name == "libjaro_rumble.so") {
        "JARO_ANDROID_RUMBLE_LIBRARY must point to libjaro_rumble.so."
    }
    check(rumbleSha?.matches(Regex("[a-f0-9]{64}")) == true) {
        "Set JARO_ANDROID_RUMBLE_SHA256 to the approved runtime's checksum."
    }
}
val verifyRumbleLibrary by tasks.registering {
    if (rumbleLibrary != null) {
        inputs.file(rumbleLibrary)
        inputs.property("sha256", rumbleSha.orEmpty())
        doLast {
            val actual = MessageDigest.getInstance("SHA-256").digest(rumbleLibrary.readBytes()).joinToString("") { "%02x".format(it) }
            check(actual == rumbleSha) { "Unverified Rumble2 runtime" }
            RandomAccessFile(rumbleLibrary, "r").use { elf ->
                fun read(size: Int) = ByteBuffer.wrap(ByteArray(size).also(elf::readFully)).order(ByteOrder.LITTLE_ENDIAN)
                val header = read(64)
                check(header.getInt(0) == 0x464c457f && header[4] == 2.toByte() && header[5] == 1.toByte() &&
                    header.getShort(16) == 3.toShort() && header.getShort(18) == 183.toShort()) {
                    "Rumble2 runtime must be an ARM64 shared library."
                }
                val offset = header.getLong(32)
                val stride = header.getShort(54).toInt()
                val segments = header.getShort(56).toInt()
                check(stride >= 56 && segments > 0) { "Rumble2 runtime has no ELF program headers." }
                var loadable = false
                repeat(segments) { index ->
                    elf.seek(offset + index.toLong() * stride)
                    val segment = read(56)
                    if (segment.getInt(0) == 1) {
                        loadable = true
                        val fileOffset = segment.getLong(8)
                        val vaddr = segment.getLong(16)
                        check(segment.getLong(48) >= 16_384 && fileOffset % 16_384 == vaddr % 16_384) {
                            "Rumble2 runtime requires 16 KiB-aligned ELF load segments."
                        }
                    }
                }
                check(loadable) { "Rumble2 runtime has no loadable segment." }
            }
        }
    }
}

val rumbleAssets = layout.buildDirectory.dir("generated/rumble/assets")
val copyRumbleNotices by tasks.registering(Sync::class) {
    if (rumbleLibrary != null) {
        from(rootProject.file("../rumble/licenses")) {
            exclude("Apache-2.0.txt") // Already bundled as assets/licenses/apache-2.0.txt.
            into("licenses")
        }
        into(rumbleAssets)
    }
}

android {
    namespace = "ai.jard.jaro"
    compileSdk = 36
    ndkVersion = "27.1.12297006"

    defaultConfig {
        applicationId = "ai.jard.jaro"
        minSdk = 31
        targetSdk = 36
        versionCode = 3
        versionName = "0.0.23"
        buildConfigField("boolean", "DIAGNOSTICS", "false")
        buildConfigField("boolean", "RUMBLE2_ENABLED", (rumbleLibrary != null).toString())
        ndk { abiFilters += "arm64-v8a" }
        externalNativeBuild.cmake {
            arguments += listOf("-DANDROID_STL=c++_static", "-DANDROID_SUPPORT_FLEXIBLE_PAGE_SIZES=ON")
            targets += listOf("jarospeech", "jaroenglish")
            if (rumbleLibrary != null) {
                arguments += listOf("-DJARO_RUMBLE_LIBRARY=${rumbleLibrary.absolutePath}",
                    "-DJARO_RUMBLE_INCLUDE=${rootProject.file("../rumble/include").absolutePath}")
                targets += "jarorumblejni"
            } else {
                arguments += "-DJARO_RUMBLE_LIBRARY="
            }
        }
    }
    externalNativeBuild.cmake {
        path = file("src/main/cpp/CMakeLists.txt")
        version = "3.22.1"
    }
    signingConfigs {
        create("upload") {
            storeFile = upload.getProperty("storeFile")?.let { uploadProperties.parentFile.resolve(it) }
            storePassword = upload.getProperty("storePassword")
            keyAlias = upload.getProperty("keyAlias")
            keyPassword = upload.getProperty("keyPassword")
        }
        create("preview") {
            storeFile = previewKey.getProperty("storeFile")?.let { previewProperties.parentFile.resolve(it) }
            storePassword = previewKey.getProperty("storePassword")
            keyAlias = previewKey.getProperty("keyAlias")
            keyPassword = previewKey.getProperty("keyPassword")
        }
    }
    buildTypes {
        release {
            isDebuggable = false
            isJniDebuggable = false
            isMinifyEnabled = true
            isShrinkResources = true
            signingConfig = signingConfigs.getByName("upload")
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
        create("preview") {
            initWith(getByName("release"))
            applicationIdSuffix = ".preview"
            signingConfig = signingConfigs.getByName("preview")
            matchingFallbacks += "release"
        }
    }
    sourceSets["debug"].java.srcDir("src/play/java")
    sourceSets["release"].java.srcDir("src/play/java")
    packaging.resources.excludes += "DebugProbesKt.bin"
    if (rumbleLibrary != null) sourceSets["main"].assets.srcDir(rumbleAssets)
    buildFeatures { compose = true; buildConfig = true }
    androidResources { noCompress += listOf("bin", "jarotm", "valid", "capitals", "spellings") }
    sourceSets["main"].assets.srcDir(modelAssets)
    sourceSets["main"].assets.srcDir(soundAssets)
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

androidComponents {
    onVariants(selector().withBuildType("preview")) { variant ->
        val name = android.defaultConfig.versionName
        variant.outputs.forEach { output ->
            output.versionCode.set(previewCode)
            output.versionName.set(previewCode.map { "$name-preview.$it" })
        }
    }
}
kotlin.compilerOptions { jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17) }
tasks.matching { it.name in setOf("packageRelease", "packageReleaseBundle", "signReleaseBundle", "bundleRelease", "assembleRelease") }
    .configureEach { dependsOn(requireUploadKey) }
tasks.matching { it.name in setOf("packagePreview", "packagePreviewBundle", "signPreviewBundle", "bundlePreview", "assemblePreview") }
    .configureEach { dependsOn(requirePreviewKey) }
// Unmodified InterVariable.ttf from rsms/inter v4.1, stored locally for offline builds.
val verifyInter by tasks.registering {
    val font = file("src/main/res/font/inter_variable.ttf")
    inputs.file(font)
    doLast {
        check(MessageDigest.getInstance("SHA-256").digest(font.readBytes()).joinToString("") { "%02x".format(it) }
            == "4989b125924991b90d05b2d16e0e388c48f7d5bb8b30539bbf9c755278d0ccaf") { "Inter v4.1 checksum mismatch" }
    }
}
// Pin the licensed HXTM files. An older prototype word-pair list cannot slip into an APK.
val verifyTypingModels by tasks.registering {
    val dir = file("src/main/assets/typing")
    val names = listOf("en.jarotm", "es.jarotm", "de.jarotm", "nb.jarotm", "fr.jarotm", "it.jarotm", "pt.jarotm", "en.valid",
        "es.valid", "de.valid", "nb.valid", "fr.valid", "it.valid", "pt.valid",
        "en.capitals", "es.capitals", "de.capitals", "fr.capitals", "it.capitals", "pt.capitals", "en.spellings")
    val manifest = dir.resolve("SHA256SUMS")
    inputs.files(names.map(dir::resolve) + manifest)
    doLast {
        val entries = manifest.readLines().map { it.trim().split(Regex("\\s+")) }.associate { it.last() to it.first() }
        check(entries.keys == names.toSet())
        for (name in names) {
            val actual = MessageDigest.getInstance("SHA-256").digest(dir.resolve(name).readBytes()).joinToString("") { "%02x".format(it) }
            check(entries[name] == actual) { "Unverified typing model: $name" }
        }
    }
}
tasks.named("preBuild").configure {
    dependsOn(prepareDictationSounds)
    dependsOn(prepareSpeechModel, verifyInter, verifyTypingModels)
    if (rumbleLibrary != null) dependsOn(verifyRumbleLibrary, copyRumbleNotices)
}

dependencies {
    implementation("androidx.activity:activity-compose:1.10.1")
    implementation("androidx.autofill:autofill:1.3.0")
    implementation(platform("androidx.compose:compose-bom:2025.05.01"))
    implementation("androidx.compose.material3:material3")
    // The keyboard's emoji panel (Apache 2.0): categories, recents and skin tones, all kept on the device.
    implementation("androidx.emoji2:emoji2-emojipicker:1.7.0")
    testImplementation("junit:junit:4.13.2")
    add("testPreviewImplementation", "org.json:json:20240303")
}
