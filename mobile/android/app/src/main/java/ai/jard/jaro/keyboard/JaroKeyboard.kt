package ai.jard.jaro.keyboard

import android.Manifest
import android.annotation.SuppressLint
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.database.ContentObserver
import android.graphics.drawable.Icon
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.UserDictionary
import android.util.Size
import android.util.TypedValue
import java.util.concurrent.Executors
import android.inputmethodservice.InputMethodService
import android.view.View
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowInsetsController
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InlineSuggestionsRequest
import android.view.inputmethod.InlineSuggestionsResponse
import android.view.inputmethod.InputMethodManager
import android.widget.inline.InlinePresentationSpec
import androidx.autofill.inline.UiVersions
import androidx.autofill.inline.common.TextViewStyle
import androidx.autofill.inline.common.ViewStyle
import androidx.autofill.inline.v1.InlineSuggestionUi
import ai.jard.jaro.MainActivity
import ai.jard.jaro.R
import ai.jard.jaro.updates.Updates
import ai.jard.jaro.speech.LocalSpeech
import ai.jard.jaro.speech.MicCapture
import ai.jard.jaro.speech.Signature
import ai.jard.jaro.speech.SpeechPhase
import ai.jard.jaro.speech.SpeechResult
import ai.jard.jaro.speech.SpeechModel
import ai.jard.jaro.speech.SpeechPreferences
import ai.jard.jaro.speech.Spoken
import ai.jard.jaro.speech.typingLayout
import ai.jard.jaro.typing.LearnedWords
import ai.jard.jaro.typing.PersonalWords
import ai.jard.jaro.typing.SpatialDecoder
import ai.jard.jaro.typing.TypingModel
import ai.jard.jaro.typing.TypingPreferences
import kotlin.math.roundToInt

/** The input method: the editor's lifecycle, the views and dictation. Typing lives in [KeyboardEngine]. */
/** Dictation's notes arrive from MicCapture as English sentences: the ones a person sees, in the phone's
 * language (one not listed here shows as it is). */
internal fun Context.speechNote(note: String?) = when (note) {
    "Allow the microphone in Jaro" -> getString(R.string.keyboard_hint_microphone)
    "Microphone unavailable. Try again." -> getString(R.string.keyboard_note_microphone)
    "Couldn’t transcribe. Try again." -> getString(R.string.keyboard_note_transcribe)
    "No speech heard" -> getString(R.string.keyboard_note_no_speech)
    "Speech model unavailable" -> getString(R.string.keyboard_note_model)
    "Stopped at 1 minute" -> getString(R.string.keyboard_note_minute)
    else -> note
}

class JaroKeyboard : InputMethodService() {
    private var view: KeyboardView? = null
    private lateinit var capture: MicCapture
    private val dictationField = DictationField()
    internal val preferences by lazy { SpeechPreferences(this) }
    internal var nextEnglish: Boolean? = null
    /** The options the dictation in flight started with: its language decides mid-sentence case. */
    internal val feedback by lazy { TypingPreferences(this) }
    internal val layoutLanguage get() = feedback.layout ?: preferences.spoken.layout ?: Spoken.English
    /** The keys' typing model, if the selected language has one. */
    internal val typingLanguage get() = typingLayout(feedback.layout, preferences.spoken)?.layoutCode
    // Android's personal dictionary is read off the main thread, and again whenever it changes.
    private val words = Executors.newSingleThreadExecutor { Thread(it, "Jaro personal words") }
    private val main = Handler(Looper.getMainLooper())
    private val dictionaryChanged = object : ContentObserver(main) {
        override fun onChange(selfChange: Boolean) = engine.personalWordsChanged()
    }
    internal val engine by lazy {
        KeyboardEngine(InputConnectionTarget(this), feedback, { layoutLanguage }, { typingLanguage },
            { SpatialDecoder(TypingModel.asset(assets, it)) },
            readPersonal = { PersonalWords.read(contentResolver, it) }, background = words,
            emoji = EmojiWords(assets, words), learnWord = ::learnWord, swipeUnavailable = ::showSwipeUnavailable)
    }
    private val typingChanged = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
        if (key == TypingPreferences.SUGGEST_SWEAR_WORDS) engine.swearWordsChanged()
        if (key == TypingPreferences.NUMBER_ROW) engine.numberRowChanged()
        if (key == TypingPreferences.COMPACT_GERMAN) engine.compactGermanChanged()
        if (key == TypingPreferences.LOCAL_CURRENCY) engine.localCurrencyChanged()
        if (key == TypingPreferences.EMOJI_SUGGESTIONS) engine.emojiSuggestionsChanged()
        if (key == TypingPreferences.KEYBOARD_TOOLS) { engine.keyboardToolsChanged(); watchClipboard() }
        if (key == TypingPreferences.LEARN_WORDS && !feedback.learnWords) invalidateLearnedNotice()
        if (key == TypingPreferences.PASSWORD_MANAGER_SUGGESTIONS && !feedback.passwordManagerSuggestions) {
            clearInlineSuggestions()
        }
    }
    // The strip's Paste tool comes and goes with the clipboard (Labs › Keyboard › Keyboard tools): the
    // listener exists only while the lab is on and the input view is shown.
    private val clipboard by lazy { getSystemService(ClipboardManager::class.java) }
    private val clipboardChanged = ClipboardManager.OnPrimaryClipChangedListener { engine.clipboardChanged() }
    private var viewing = false
    private var watchingClipboard = false
    private fun watchClipboard() {
        val watch = viewing && feedback.keyboardTools
        if (watch == watchingClipboard) return
        watchingClipboard = watch
        if (watch) clipboard.addPrimaryClipChangedListener(clipboardChanged)
        else clipboard.removePrimaryClipChangedListener(clipboardChanged)
    }
    internal val previewAllowed get() = !engine.secure

    private fun showSwipeUnavailable() {
        val layout = feedback.layout ?: preferences.spoken.layout
        val language = layout?.label ?: preferences.spoken.label
        view?.notice(StripNotice(getString(R.string.keyboard_note_swipe, language),
            getString(R.string.keyboard_note_dismiss), tap = {}, dismiss = {}))
    }

    private var learnedNoticeGeneration = 0L
    private var learnedNotice: StripNotice? = null
    private val clearLearnedNotice = Runnable {
        if (learnedNotice != null && view?.shownNotice === learnedNotice) view?.notice(null)
        learnedNotice = null
    }

    private fun invalidateLearnedNotice() {
        learnedNoticeGeneration++
        main.removeCallbacks(clearLearnedNotice)
        clearLearnedNotice.run()
    }

    private fun learnWord(word: String, language: String) {
        val generation = ++learnedNoticeGeneration
        words.execute {
            if (!feedback.learnWords) return@execute
            val entry = LearnedWords.add(contentResolver, word, language) ?: return@execute
            main.post {
                if (generation != learnedNoticeGeneration || !viewing || !feedback.learnWords ||
                    engine.secure || !engine.learnsTyping) return@post
                val keyboard = view ?: return@post
                if (keyboard.shownNotice != null && keyboard.shownNotice !== learnedNotice) return@post
                val notice = StripNotice(getString(R.string.keyboard_note_learned_word, word),
                    getString(R.string.keyboard_keep_learned_word),
                    tap = { words.execute { LearnedWords.undo(contentResolver, entry) } }, dismiss = {})
                keyboard.notice(notice)
                if (keyboard.shownNotice === notice) {
                    learnedNotice = notice
                    main.removeCallbacks(clearLearnedNotice)
                    main.postDelayed(clearLearnedNotice, 4_000L)
                }
            }
        }
    }

    override fun onCreate() {
        setTheme(R.style.JaroIme)
        super.onCreate()
        getSharedPreferences("typing", MODE_PRIVATE).registerOnSharedPreferenceChangeListener(typingChanged)
        contentResolver.registerContentObserver(UserDictionary.Words.CONTENT_URI, true, dictionaryChanged)
        capture = MicCapture(LocalSpeech(applicationContext),
            update = { phase, note -> view?.status(phase, speechNote(note) ?: idleHint(), note != null) },
            meter = { view?.setLevel(it) }, insert = ::commitSpeech)
    }
    override fun onEvaluateFullscreenMode() = false

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        updateNavigationBar()
    }

    private fun updateNavigationBar() {
        val imeWindow = window?.window ?: return
        // Older Android versions draw this color instead of the keyboard behind the buttons.
        @Suppress("DEPRECATION")
        imeWindow.navigationBarColor = getColor(R.color.keyboard)
        val lightBar = WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS
        val appearance = if (resources.getBoolean(R.bool.light_bars)) lightBar else 0
        imeWindow.insetsController?.setSystemBarsAppearance(appearance, lightBar)
    }

    override fun onCreateInputView(): View = KeyboardView(this, this).also {
        it.addOnAttachStateChangeListener(object : View.OnAttachStateChangeListener {
            override fun onViewAttachedToWindow(v: View) = Unit
            override fun onViewDetachedFromWindow(v: View) {
                if (view === v) { clearInlineSuggestions(); invalidateLearnedNotice() }
                Updates.keyboardHidden()
                viewing = false
                watchClipboard()
            }
        })
        view = it; engine.surface = it
    }

    /** The field's type as Jaro last started in it: an app can change it in place (restarting the same box). */
    private var fieldType = 0 to 0
    private var typeChanged = false
    override fun onStartInput(attribute: EditorInfo, restarting: Boolean) {
        super.onStartInput(attribute, restarting)
        clearInlineSuggestions()
        invalidateLearnedNotice()
        view?.notice(null)
        view?.cancelGestures()
        typeChanged = restarting && fieldType != attribute.inputType to attribute.imeOptions
        fieldType = attribute.inputType to attribute.imeOptions
        nextEnglish = null
        // Android can restart input when focus moves between two web or Compose fields.
        dictationField.start()
        capture.cancel()
        engine.startInput(attribute)
    }
    override fun onStartInputView(info: EditorInfo, restarting: Boolean) {
        super.onStartInputView(info, restarting)
        updateNavigationBar()
        view?.cancelGestures()
        // Another type in the same box: back to its keys, as a new field opens (configureTyping draws them).
        if (typeChanged) view?.closeMenu(configure = false)
        engine.configureTyping()
        view?.status(capture.phase, idleHint())
        Updates.keyboardShown(this, engine.secure) { view?.notice(it) }
        viewing = true
        watchClipboard()
        pendingInlineResponse?.let(::showInlineSuggestions)
    }
    override fun onUpdateSelection(oldSelStart: Int, oldSelEnd: Int, newSelStart: Int, newSelEnd: Int,
                                   candidatesStart: Int, candidatesEnd: Int) {
        super.onUpdateSelection(oldSelStart, oldSelEnd, newSelStart, newSelEnd, candidatesStart, candidatesEnd)
        engine.updateSelection(oldSelStart, oldSelEnd, newSelStart, newSelEnd)
    }

    private var inlineGeneration = 0
    private var pendingInlineResponse: InlineSuggestionsResponse? = null

    private fun clearInlineSuggestions() {
        inlineGeneration++
        pendingInlineResponse = null
        view?.clearInlineSuggestions()
    }

    override fun onCreateInlineSuggestionsRequest(uiExtras: Bundle): InlineSuggestionsRequest? {
        if (!feedback.passwordManagerSuggestions) return null
        val density = resources.displayMetrics.density
        val height = (30 * density).roundToInt()
        val style = InlineSuggestionUi.newStyleBuilder()
            .setChipStyle(autofillChipStyle())
            .setSingleIconChipStyle(autofillChipStyle())
            .setTitleStyle(TextViewStyle.Builder().setTextColor(getColor(R.color.ink))
                .setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f).build())
            .setSubtitleStyle(TextViewStyle.Builder().setTextColor(getColor(R.color.quiet))
                .setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f).build())
            .build()
        val spec = InlinePresentationSpec.Builder(Size((56 * density).roundToInt(), height),
            Size((240 * density).roundToInt(), height))
            .setStyle(UiVersions.newStylesBuilder().addStyle(style).build())
            .build()
        return InlineSuggestionsRequest.Builder(listOf(spec)).setMaxSuggestionCount(6).build()
    }

    // InlineSuggestionUi documents setBackground on ViewStyle.Builder. Lint resolves the
    // method against its library-restricted base builder.
    @SuppressLint("RestrictedApi")
    private fun autofillChipStyle(): ViewStyle {
        val background = Icon.createWithResource(this, R.drawable.autofill_chip).setTint(getColor(R.color.key))
        return ViewStyle.Builder().setBackground(background).build()
    }

    override fun onInlineSuggestionsResponse(response: InlineSuggestionsResponse): Boolean {
        if (!feedback.passwordManagerSuggestions) return false
        clearInlineSuggestions()
        if (viewing) showInlineSuggestions(response) else pendingInlineResponse = response
        return true
    }

    private fun showInlineSuggestions(response: InlineSuggestionsResponse) {
        pendingInlineResponse = null
        val keyboard = view ?: return
        val generation = inlineGeneration
        // The provider supplies the content and handles the tap. Insert chips in provider order
        // as they arrive, and ignore late inflation after a field change or dismissal.
        for (pinned in listOf(false, true)) {
            val suggestions = response.inlineSuggestions.filter { it.info.isPinned == pinned }
            val displayed = BooleanArray(suggestions.size)
            suggestions.forEachIndexed { index, suggestion ->
                suggestion.inflate(this, Size(WRAP_CONTENT, WRAP_CONTENT), mainExecutor) { chip ->
                    if (chip == null || generation != inlineGeneration || view !== keyboard) return@inflate
                    val position = (0 until index).count { displayed[it] }
                    keyboard.addInlineSuggestion(chip, position, pinned)
                    displayed[index] = true
                }
            }
        }
    }

    /** The strip's Paste tool: the editor's own paste, so Jaro never reads the clipboard itself. */
    internal fun pasteClipboard() {
        if (!engine.secure && currentInputConnection?.performContextMenuAction(android.R.id.paste) == true) engine.pasted()
    }
    /** The strip's Settings tool: Jaro opens on its Keyboard page, not Home. */
    internal fun openKeyboardSettings() = startActivity(Intent(this, MainActivity::class.java)
        .putExtra(MainActivity.EXTRA_PAGE, MainActivity.PAGE_KEYBOARD)
        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP))
    internal fun nextIme() {
        capture.cancel()
        if (!switchToNextInputMethod(false)) getSystemService(InputMethodManager::class.java).showInputMethodPicker()
    }
    private fun idleHint() = getString(when {
        engine.secure -> R.string.keyboard_hint_password
        checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED -> R.string.keyboard_hint_microphone
        else -> R.string.keyboard_hint_hold
    })
    internal fun beginSpeech(): Boolean {
        if (dictationField.current == 0L || engine.secure || currentInputConnection == null || !capture.canStart ||
            checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            view?.status(capture.phase, idleHint())
            return false
        }
        engine.clearForDictation()
        capture.start(preferences.options(nextEnglish), dictationField.current)
        nextEnglish = null
        return true
    }
    internal fun toggleSpeech() = when (capture.phase) {
        // A dictation may start while the one before still transcribes; texts go in in order.
        SpeechPhase.Idle, SpeechPhase.Transcribing -> { beginSpeech(); Unit }
        SpeechPhase.Opening, SpeechPhase.Listening -> finishSpeech()
    }
    internal fun finishSpeech() {
        if (capture.phase == SpeechPhase.Listening || capture.phase == SpeechPhase.Opening) capture.finish()
    }
    internal fun cancelSpeech() = capture.cancelLatest()
    internal fun cancelSpeechGesture() {
        if (isInputViewShown) cancelSpeech() else finishSpeech()
    }

    private fun commitSpeech(result: SpeechResult, field: Long) {
        if (!dictationField.accepts(field, currentInputConnection != null, engine.secure)) return
        // Read now, so a toggle or text changed while it transcribed applies to this dictation. Jaro's own
        // fields, such as Settings' practice box, never get the signature.
        val own = currentInputEditorInfo?.packageName == packageName
        val signed = if (own) null else Signature.append(result.text, preferences.signatureText, preferences.signature)
        engine.insertDictation(signed ?: result.text, result.language, signed != null)
    }
    private fun leaveEditor(fieldGone: Boolean) {
        clearInlineSuggestions()
        invalidateLearnedNotice()
        if (fieldGone) {
            dictationField.finish()
            capture.cancel()
        } else {
            finishSpeech()
        }
        Updates.keyboardHidden()
        viewing = false; watchClipboard()
        view?.reset(); view?.cancelGestures(); engine.leave(); nextEnglish = null
    }
    override fun onFinishInputView(finishingInput: Boolean) {
        leaveEditor(finishingInput)
        super.onFinishInputView(finishingInput)
    }
    override fun onFinishInput() { leaveEditor(fieldGone = true); super.onFinishInput() }
    override fun onWindowHidden() { leaveEditor(fieldGone = false); super.onWindowHidden() }
    // The speech model is a few hundred MB while loaded; give it back when Android runs short. Not on
    // TRIM_MEMORY_UI_HIDDEN, which only says the keyboard hid (every app switch), not that memory is low.
    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        if (level >= TRIM_MEMORY_RUNNING_LOW && level != TRIM_MEMORY_UI_HIDDEN) SpeechModel.releaseSoon()
    }
    override fun onDestroy() {
        clearInlineSuggestions()
        invalidateLearnedNotice()
        Updates.keyboardHidden()
        getSharedPreferences("typing", MODE_PRIVATE).unregisterOnSharedPreferenceChangeListener(typingChanged)
        contentResolver.unregisterContentObserver(dictionaryChanged); words.shutdownNow()
        viewing = false; watchClipboard()
        view?.cancelGestures(); view = null; engine.surface = null; capture.close(); super.onDestroy()
    }
}
