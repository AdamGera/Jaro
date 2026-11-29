package ai.jard.jaro.keyboard

import ai.jard.jaro.typing.Suggestion
import ai.jard.jaro.typing.Suggestion.Kind
import org.junit.Assert.assertEquals
import org.junit.Test

class SuggestionSlotsTest {
    private fun word(text: String) = Suggestion(text, Kind.Word)
    private fun typed(text: String) = Suggestion(text, Kind.Typed)

    @Test fun correctionCanAppearWithoutMovingTheCompletion() {
        val slots = SuggestionSlots()
        val literal = typed("gon")
        assertEquals(listOf(literal, word("going"), word("gonna")),
            slots.update("gon", listOf(word("gonna"), word("going")), literal, waitingForCorrection = true))
        val correction = Suggestion("gone", Kind.Fix)
        assertEquals(listOf(literal, correction, word("gonna")),
            slots.update("gon", listOf(literal, correction, word("gonna")), literal))
    }

    @Test fun survivingWordsKeepTheirSlotsAcrossTypingAndDeleting() {
        val slots = SuggestionSlots()
        assertEquals(listOf(word("calling"), word("call"), null),
            slots.update("ca", listOf(word("call"), word("calling"))))
        assertEquals(listOf(word("calling"), word("call"), word("calls")),
            slots.update("cal", listOf(word("calling"), word("call"), word("calls"))))
        assertEquals(listOf(word("calling"), word("call"), null),
            slots.update("ca", listOf(word("calling"), word("call"))))
        slots.reset()
        assertEquals(listOf(word("call"), word("calling"), null),
            slots.update("ca", listOf(word("calling"), word("call"))))
    }

    @Test fun reservesTheEmojiAndKeepsTheLiteralWhenNoCorrectionAppears() {
        val slots = SuggestionSlots()
        val literal = typed("pizz")
        val emoji = Suggestion("🍕", Kind.Emoji)
        val expected = listOf(literal, word("pizza"), emoji)
        assertEquals(expected, slots.update("pizz", listOf(word("pizza"), word("pizzeria"), emoji),
            literal, waitingForCorrection = true))
        assertEquals(expected, slots.update("pizz", listOf(word("pizza"), emoji), literal))
        assertEquals(listOf(null, null, emoji), slots.update("pizz", listOf(emoji), literal))
    }

    @Test fun smartQuotesCanCollapseTwoCandidatesWithOnlyOneWordSlot() {
        val slots = SuggestionSlots()
        val literal = typed("don")
        val emoji = Suggestion("👍", Kind.Emoji)
        val expected = listOf(literal, word("don’t"), emoji)
        slots.update("do", listOf(word("don’t")), typed("do"), waitingForCorrection = true)
        assertEquals(expected, slots.update("don", listOf(word("don’t"), word("don’t"), emoji), literal))
        assertEquals(expected, slots.update("don", listOf(word("don’t"), word("DON’T"), emoji), literal))
    }
}
