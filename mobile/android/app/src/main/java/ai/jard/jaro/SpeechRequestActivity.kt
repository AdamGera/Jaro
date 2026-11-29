package ai.jard.jaro

import android.Manifest
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Bundle
import android.os.SystemClock
import android.provider.Settings
import android.speech.RecognizerIntent
import android.view.WindowInsets
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import ai.jard.jaro.keyboard.speechNote
import ai.jard.jaro.speech.LocalSpeech
import ai.jard.jaro.speech.MicCapture
import ai.jard.jaro.speech.SpeechPhase
import ai.jard.jaro.speech.SpeechPreferences

private const val IME_SETTLE_MS = 50L
private const val IME_RETURN_TIMEOUT_MS = 400L

internal object SpeechRequests {
    private fun component(context: Context) = ComponentName(context, SpeechRequestActivity::class.java)

    fun enabled(context: Context) =
        context.packageManager.getComponentEnabledSetting(component(context)) == PackageManager.COMPONENT_ENABLED_STATE_ENABLED

    fun setEnabled(context: Context, enabled: Boolean) {
        context.packageManager.setComponentEnabledSetting(component(context),
            if (enabled) PackageManager.COMPONENT_ENABLED_STATE_ENABLED else PackageManager.COMPONENT_ENABLED_STATE_DEFAULT,
            PackageManager.DONT_KILL_APP)
    }
}

/** Returns one local dictation to the app Android identified as this activity's result recipient. */
class SpeechRequestActivity : ComponentActivity() {
    private lateinit var capture: MicCapture
    private var phase by mutableStateOf(SpeechPhase.Idle)
    private var note by mutableStateOf<String?>(null)
    private var transcript by mutableStateOf<String?>(null)
    private var needsSettings by mutableStateOf(false)
    private var askingPermission = false
    private var startOnFocus = false
    private val finishResult = Runnable { if (!isFinishing) finish() }
    private val permission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        askingPermission = false
        if (isFinishing) return@registerForActivityResult
        if (granted) {
            startOnFocus = true
            startIfFocused()
        } else {
            note = getString(R.string.keyboard_hint_microphone)
            needsSettings = !shouldShowRequestPermissionRationale(Manifest.permission.RECORD_AUDIO)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setResult(RESULT_CANCELED)
        val caller = callingPackage
        if (savedInstanceState != null || caller == null || intent.action != RecognizerIntent.ACTION_RECOGNIZE_SPEECH ||
            !SpeechRequests.enabled(this)) {
            finish()
            return
        }
        val name = runCatching {
            packageManager.getApplicationLabel(packageManager.getApplicationInfo(caller, 0)).toString()
        }.getOrDefault(caller)
        enableEdgeToEdge()
        window.addFlags(WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM or WindowManager.LayoutParams.FLAG_DIM_BEHIND)
        window.setDimAmount(0.32f)
        capture = MicCapture(LocalSpeech(applicationContext), update = { next, reason ->
            phase = next
            note = speechNote(reason)
            if (next == SpeechPhase.Opening || next == SpeechPhase.Listening)
                window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }, meter = {}, insert = { result, _ -> returnTranscript(result.text) })
        val selectedKeyboard = Settings.Secure.getString(contentResolver, Settings.Secure.DEFAULT_INPUT_METHOD)
            ?.let(ComponentName::unflattenFromString)?.packageName
        // The mic tap in the active SwiftKey keyboard is already an explicit recording action.
        // Requests from other apps still need Jaro's Record button.
        startOnFocus = caller == selectedKeyboard && (caller == "com.touchtype.swiftkey" || caller == "com.touchtype.swiftkey.beta")
            && checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
        setContent {
            JaroTheme {
                if (transcript == null) QuickSheet(phase, note, false, needsSettings, dismiss = ::cancel,
                    primary = ::primary, settings = {
                        startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName")))
                    }, description = getString(R.string.speech_request_consent, name))
            }
        }
        startIfFocused()
    }

    private fun primary() {
        if (!hasWindowFocus() || isFinishing || askingPermission) return
        if (!SpeechRequests.enabled(this)) { finish(); return }
        when (phase) {
            SpeechPhase.Idle -> if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                startOnFocus = true
                startIfFocused()
            } else {
                askingPermission = true
                permission.launch(Manifest.permission.RECORD_AUDIO)
            }
            SpeechPhase.Opening, SpeechPhase.Listening -> capture.finish()
            SpeechPhase.Transcribing -> Unit
        }
    }

    private fun startIfFocused() {
        if (!startOnFocus || !hasWindowFocus() || isFinishing) return
        startOnFocus = false
        if (SpeechRequests.enabled(this)) capture.start(SpeechPreferences(this).options(null))
        else finish()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) startIfFocused()
        else if (transcript == null && phase != SpeechPhase.Idle) cancel()
    }

    private fun returnTranscript(text: String) {
        if (isFinishing || !hasWindowFocus() || transcript != null) return
        if (!SpeechRequests.enabled(this)) { cancel(); return }
        transcript = text
        // Publish the result before handing window and IME focus back to the caller.
        setResult(RESULT_OK, Intent()
            .putStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS, arrayListOf(text))
            .putExtra(RecognizerIntent.EXTRA_CONFIDENCE_SCORES, floatArrayOf(-1f)))
        // Let the requesting keyboard reconnect before closing the sheet. Some editors restart input on return.
        val decor = window.decorView
        val started = SystemClock.uptimeMillis()
        decor.setOnApplyWindowInsetsListener { view, insets ->
            if (insets.isVisible(WindowInsets.Type.ime())) {
                view.setOnApplyWindowInsetsListener(null)
                val remaining = (IME_RETURN_TIMEOUT_MS - (SystemClock.uptimeMillis() - started)).coerceAtLeast(0L)
                view.removeCallbacks(finishResult)
                view.postDelayed(finishResult, minOf(IME_SETTLE_MS, remaining))
            }
            view.onApplyWindowInsets(insets)
        }
        decor.postDelayed(finishResult, IME_RETURN_TIMEOUT_MS)
        window.clearFlags(WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM)
    }

    override fun onStop() {
        super.onStop()
        if (!isFinishing && !askingPermission && transcript == null) cancel()
    }

    private fun cancel() {
        if (transcript != null) return
        if (::capture.isInitialized) capture.cancel()
        finish()
    }

    override fun onDestroy() {
        window.decorView.removeCallbacks(finishResult)
        window.decorView.setOnApplyWindowInsetsListener(null)
        if (::capture.isInitialized) capture.close()
        super.onDestroy()
    }
}
