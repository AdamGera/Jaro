package ai.jard.jaro.typing

import org.junit.Assert.*
import org.junit.Test

class LearnedWordsTest {
    @Test fun learningIsOffForRestrictedEditorsAndFallbackLayouts() {
        assertTrue(LearnedWords.allowed(true, true, true, false))
        assertFalse(LearnedWords.allowed(false, true, true, false))
        assertFalse(LearnedWords.allowed(true, false, true, false))
        assertFalse(LearnedWords.allowed(true, true, false, false))
        assertFalse(LearnedWords.allowed(true, true, true, true))
    }

    @Test fun onlyUnknownSingleWordsInTheCurrentAlphabetAreLearned() {
        fun candidate(word: String, before: String = "") = LearnedWords.candidate(word, before,
            { it in 'a'..'z' || it == '\'' }, { it.equals("existing", true) }, { it == "excluded" })
        assertEquals("zorbiz", candidate("Zorbiz"))
        assertEquals("Zorbiz", candidate("Zorbiz", "ask "))
        assertEquals("ZaTriz", candidate("ZaTriz"))
        assertEquals("zorb'iz", candidate("zorb’iz"))
        for (word in listOf("Existing", "Excluded", "zörr", "za9z", "two words", "zorbiz'", "z")) {
            assertNull(word, candidate(word))
        }
    }

    @Test fun keepingAnUndoneWordRequiresTheUnchangedFieldAndModel() {
        val kept = KeptWord("zorbiz", "en", "tell ", "tell zorbiz")
        assertTrue(kept.matches("tell zorbiz", "zorbiz", "en"))
        assertFalse(kept.matches("say zorbiz", "zorbiz", "en"))
        assertFalse(kept.matches("tell zorbiz", "zorb", "en"))
        assertFalse(kept.matches("tell zorbiz", "zorbiz", "de"))
    }
}
