package ai.jard.jaro.keyboard

import ai.jard.jaro.typing.Suggestion
import ai.jard.jaro.typing.Suggestion.Kind

/** Preserves a tappable suggestion's position across updates for the current word. */
internal class SuggestionSlots {
    private var token = ""
    private var displayed = emptyList<Suggestion?>()

    fun reset() {
        token = ""
        displayed = emptyList()
    }

    fun update(word: String, candidates: List<Suggestion>, literal: Suggestion? = null,
               waitingForCorrection: Boolean = false): List<Suggestion?> {
        val continuing = token.isNotEmpty() && word.isNotEmpty() &&
            (word.startsWith(token, ignoreCase = true) || token.startsWith(word, ignoreCase = true))
        val keepLiteral = waitingForCorrection || (continuing && displayed.firstOrNull()?.kind == Kind.Typed)
        val choices = candidates.distinctBy { it.kind to it.text.lowercase() }
        val layout = if (literal != null && keepLiteral && choices.none { it.kind == Kind.Typed } &&
            choices.any { it.kind == Kind.Word }) {
            val words = choices.filter { it.kind == Kind.Word }
            val emoji = choices.firstOrNull { it.kind == Kind.Emoji }
            if (emoji == null) listOf(literal, words.getOrNull(1), words.first()) else listOf(literal, words.first(), emoji)
        } else Suggestion.place(choices)

        if (!continuing) {
            displayed = layout
        } else {
            val slots = layout.map { it?.takeUnless { suggestion -> suggestion.kind == Kind.Word } }.toMutableList()
            // Reserve the literal, correction, and emoji before moving any ordinary suggestions.
            val order = if (layout.firstOrNull()?.kind == Kind.Typed) listOf(0, 1, 2) else listOf(1, 0, 2)
            val newWords = mutableListOf<Pair<Int, Suggestion>>()
            for (index in order) {
                val suggestion = layout.getOrNull(index)?.takeIf { it.kind == Kind.Word } ?: continue
                val oldIndex = displayed.indexOfFirst {
                    (it?.kind == Kind.Word || it?.kind == Kind.Fix) && it.text.equals(suggestion.text, ignoreCase = true)
                }
                if (oldIndex in slots.indices && slots[oldIndex] == null) slots[oldIndex] = suggestion
                else newWords.add(index to suggestion)
            }
            for ((preferred, suggestion) in newWords) {
                val position = if (slots[preferred] == null) preferred else slots.indexOf(null)
                if (position >= 0) slots[position] = suggestion
            }
            displayed = slots
        }
        token = word
        return displayed
    }
}
