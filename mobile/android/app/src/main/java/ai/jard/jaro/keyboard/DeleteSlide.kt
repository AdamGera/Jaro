package ai.jard.jaro.keyboard

/** A slide left from delete, as on Gboard (black box, Pixel 8 emulator, API 36): past [start] the
 * word before the cursor is selected, one more every [step]; sliding back selects fewer, and lifting
 * deletes what is selected, or nothing. A press that moved more than [cancel] left types no delete. */
internal class DeleteGesture(private val start: Float, private val step: Float, private val cancel: Float, private val stillSlop: Float) {
    private var originX = 0f
    private var farthest = 0f
    private var moved = 0f
    fun down(x: Float) { originX = x; farthest = 0f; moved = 0f }
    /** How many words the finger asks for now. */
    fun move(x: Float): Int {
        val distance = originX - x
        farthest = maxOf(farthest, distance)
        moved = maxOf(moved, kotlin.math.abs(distance))
        return if (distance < start) 0 else ((distance - start) / step).toInt() + 1
    }
    /** Held still enough to repeat (Gboard stops repeating once the finger moves). */
    val still get() = moved < stillSlop
    /** Lifted without selecting: whether it still counts as a tap on delete. */
    val tap get() = farthest < cancel
}

/** Selects whole words back from the cursor while a delete slide runs. Words are what Option-Delete
 * takes on a Mac: the spaces and punctuation before the cursor go with the word in front of them. */
internal class DeleteSlide(private val target: KeyboardTextTarget, private val cursor: Int, before: String) {
    private val lengths = wordLengths(before)
    var words = 0
        private set

    fun select(count: Int) {
        val next = count.coerceIn(0, lengths.size)
        if (next == words) return
        words = next
        target.setSelection(if (next == 0) cursor else cursor - lengths[next - 1], cursor)
    }

    companion object {
        /** The UTF-16 length of the last character of [before] as people see it (a grapheme cluster). */
        fun lastCharacter(before: String): Int {
            var length = 0
            forEachGrapheme(before) { start, end -> length = end - start }
            return length
        }
        /** Cumulative UTF-16 lengths of the last words of [before], nearest first. */
        fun wordLengths(before: String): IntArray {
            val boundaries = ArrayList<Int>()
            forEachGrapheme(before) { start, _ -> boundaries.add(start) }
            val out = ArrayList<Int>()
            var index = boundaries.size
            while (index > 0) {
                while (index > 0 && !isWordCharacter(before, boundaries[index - 1])) index--
                while (index > 0 && isWordCharacter(before, boundaries[index - 1])) index--
                out.add(before.length - boundaries[index])
            }
            return out.toIntArray()
        }
        /** Letters, digits, emoji and apostrophes belong to a word. */
        private fun isWordCharacter(text: String, start: Int): Boolean {
            val c = text.codePointAt(start)
            return Character.isLetterOrDigit(c) || c == '_'.code || c == '\''.code || c == '’'.code ||
                Character.getType(c) == Character.OTHER_SYMBOL.toInt() || Character.getType(c) == Character.NON_SPACING_MARK.toInt()
        }
    }
}

internal object HeldDeleteWords {
    const val DEFAULT_DELAY = 500
    const val MIN_DELAY = 200
    const val MAX_DELAY = 1000
    const val DELAY_STEP = 50
    const val DEFAULT_ACCELERATION = 20
    const val MAX_ACCELERATION = 50
    const val ACCELERATION_STEP = 5
    const val MIN_GAP = 90L

    fun nextGap(gap: Long, acceleration: Int): Long =
        Math.round(gap * (100 - acceleration) / 100.0).coerceAtLeast(MIN_GAP)
}
