package ai.jard.jaro.typing

import android.content.ContentResolver
import android.content.ContentValues
import android.net.Uri
import android.provider.UserDictionary.Words
import java.util.Locale

internal object LearnedWords {
    private const val FREQUENCY = 250

    data class Entry(val uri: Uri, val word: String, val locale: String)

    fun allowed(enabled: Boolean, ordinary: Boolean, learns: Boolean, standIn: Boolean) =
        enabled && ordinary && learns && !standIn

    fun candidate(typed: String, before: String, spells: (Char) -> Boolean, knows: (String) -> Boolean,
                  blocked: (String) -> Boolean): String? {
        val word = typed.replace('’', '\'')
        if (word.length !in 2..TypingWord.MAX_LENGTH || !word.first().isLetter() || !word.last().isLetter()) return null
        val lower = word.lowercase()
        if (lower.any { (!it.isLetter() && it != '\'') || !spells(it) } || blocked(lower) || knows(word)) return null
        val sentenceCase = word.first().isUpperCase() && word.drop(1).none(Char::isUpperCase) && TypingWord.startsSentence(before)
        return if (sentenceCase) word.replaceFirstChar { it.lowercaseChar() } else word
    }

    /** Runs on the dictionary thread. Android may restrict access to the provider. */
    fun add(resolver: ContentResolver, word: String, language: String): Entry? {
        return try {
            val known = resolver.query(Words.CONTENT_URI, arrayOf(Words.LOCALE),
                "${Words.WORD} = ? COLLATE NOCASE", arrayOf(word), null)?.use { rows ->
                while (rows.moveToNext()) if (PersonalWords.applies(rows.getString(0), language)) return@use true
                false
            } ?: return null
            if (known) return null
            val locale = Locale.forLanguageTag(language).toString()
            val values = ContentValues(5).apply {
                put(Words.WORD, word)
                put(Words.LOCALE, locale)
                put(Words.FREQUENCY, FREQUENCY)
                put(Words.APP_ID, 0)
                putNull(Words.SHORTCUT)
            }
            resolver.insert(Words.CONTENT_URI, values)?.let { Entry(it, word, locale) }
        } catch (_: RuntimeException) {
            // A restricted dictionary does not affect keyboard input.
            null
        }
    }

    /** Remove only the row this insertion created, provided it still has its original values. */
    fun undo(resolver: ContentResolver, entry: Entry) {
        try {
            resolver.delete(entry.uri, "${Words.WORD} = ? AND ${Words.LOCALE} = ? AND ${Words.SHORTCUT} IS NULL AND ${Words.FREQUENCY} = ?",
                arrayOf(entry.word, entry.locale, FREQUENCY.toString()))
        } catch (_: RuntimeException) {
            // Android may revoke write access while the keyboard is open.
        }
    }
}

/** An undone correction is kept when the unchanged word is subsequently committed. */
internal data class KeptWord(val word: String, val language: String, val before: String, val anchor: String) {
    fun matches(text: String, token: String?, modelLanguage: String?) =
        text == anchor && token == word && modelLanguage == language
}
