package ai.jard.jaro.keyboard

/** Where spaces go, as Gboard puts them (black box, Pixel 8 emulator, API 36), and iPhone Jaro where
 * Gboard differs for the worse. */
internal object SpaceRules {
    /** Two spaces this close together after a word become ". " (Gboard: 0.87 s did, 1.07 s didn't). */
    const val DOUBLE_SPACE_MS = 950L
    const val QUOTE_LOOKBACK = 1000

    /** Marks that take the space a picked suggestion typed ("Hello" picked, then "," gives "Hello,"). */
    const val CLAUSE_MARKS = ",.!?;:)"

    /** What goes against the word before rather than after a space a pick held (iPhone Jaro's joiners).
     * The closing typographic quote and apostrophe (Labs › Keyboard › Smart quotes) join as their
     * straight forms do; the opening forms never do, so a long-pressed “ keeps the space before it. */
    const val JOINERS = ",.!?;:)]}'-/\"»…’”"

    /** A keyboard-added space belongs after prose punctuation only when the option is enabled. */
    fun ownedPunctuation(mark: Char, kind: FieldKind, keepSpace: Boolean): String? = when {
        kind != FieldKind.Text && (mark in JOINERS || mark == '@') -> mark.toString()
        mark in CLAUSE_MARKS -> if (keepSpace) "$mark " else mark.toString()
        else -> null
    }

    /** Whether ". " may replace the space that ends [before]: it follows a letter or a digit. */
    fun periodFits(before: String) = before.length >= 2 && before.last() == ' ' &&
        before[before.length - 2].let { it.isLetterOrDigit() }

    /** A closing double quote can absorb one space if a quote is open in the current paragraph. */
    fun closingQuoteTakesSpace(before: String): Boolean {
        if (before.length < 2 || before.last() != ' ') return false
        val last = before[before.length - 2]
        if (last.isWhitespace() || last == '"' || last == '“') return false
        val paragraph = before.dropLast(1).substringAfterLast('\n').substringAfterLast('\r')
        return paragraph.count { it == '"' } % 2 == 1 || paragraph.count { it == '“' } > paragraph.count { it == '”' }
    }

    /** Whether the text after the cursor already separates the word before it from what follows: a
     * space (not a line break) or a closing mark. A picked word then holds its space (iPhone Jaro
     * #2214): Gboard steps over the space instead, and a word typed next joins the one after it. */
    fun separates(after: String?): Boolean {
        val first = after?.firstOrNull() ?: return false
        if (first.isWhitespace()) return first != '\n'
        return first in ".,!?;:)]}\"'»…’”"
    }
}
