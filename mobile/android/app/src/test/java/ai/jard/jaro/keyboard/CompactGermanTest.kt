package ai.jard.jaro.keyboard

import ai.jard.jaro.speech.Spoken
import org.junit.Assert.assertEquals
import org.junit.Test

class CompactGermanTest {
    private fun page(language: Spoken, compact: Boolean) = KeyboardPage(
        language, symbols = false, more = false, shifted = false, locked = false,
        enter = EnterKey(null, 0), compactGerman = compact)

    @Test fun compactLayoutKeepsQwertzAndPrioritizesUmlauts() {
        val regular = page(Spoken.German, false)
        val compact = page(Spoken.German, true)
        assertEquals(listOf("qwertzuiopü", "asdfghjklöä", "yxcvbnm"), regular.lines)
        assertEquals(listOf("qwertzuiop", "asdfghjkl", "yxcvbnm"), compact.lines)
        assertEquals(listOf("ä", "@"), LetterFeedback.holds('a', compact.letterLayout, null, true).take(2))
        assertEquals(listOf("ö", "9"), LetterFeedback.holds('o', compact.letterLayout, '9').take(2))
        assertEquals(listOf("Ü", "7"), LetterFeedback.holds('U', compact.letterLayout, '7').take(2))
        assertEquals(listOf("S", "ẞ"), LetterFeedback.holds('S', compact.letterLayout, null).take(2))
        assertEquals(regular.copy(symbols = true).lines, compact.copy(symbols = true).lines)
    }

    @Test fun otherLanguagesKeepTheirOwnLetters() {
        for (language in Spoken.entries.filter { it.layoutCode != "de" }) {
            assertEquals(page(language, false).lines, page(language, true).lines)
        }
    }
}
