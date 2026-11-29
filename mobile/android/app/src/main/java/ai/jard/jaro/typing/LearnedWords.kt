package ai.jard.jaro.typing

import android.content.Context
import android.provider.UserDictionary
import java.util.Locale

internal object LearnedWords {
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
    fun add(context: Context, word: String, language: String) {
        val resolver = context.contentResolver
        try {
            val known = resolver.query(UserDictionary.Words.CONTENT_URI, arrayOf(UserDictionary.Words.LOCALE),
                "${UserDictionary.Words.WORD} = ? COLLATE NOCASE", arrayOf(word), null)?.use { rows ->
                while (rows.moveToNext()) if (PersonalWords.applies(rows.getString(0), language)) return@use true
                false
            } ?: return
            if (!known) UserDictionary.Words.addWord(context, word, 250, null, Locale.forLanguageTag(language))
        } catch (_: RuntimeException) {
            // A restricted dictionary does not affect keyboard input.
        }
    }
}

/** An undone correction is kept when the unchanged word is subsequently committed. */
internal data class KeptWord(val word: String, val language: String, val before: String, val anchor: String) {
    fun matches(text: String, token: String?, modelLanguage: String?) =
        text == anchor && token == word && modelLanguage == language
}
