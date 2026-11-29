package ai.jard.jaro

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.material3.Slider
import androidx.compose.material3.SliderDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.colorResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import ai.jard.jaro.keyboard.HeldDeleteWords
import ai.jard.jaro.typing.TypingPreferences
import kotlin.math.roundToInt

@Composable
internal fun DeleteWordsSettings(typing: TypingPreferences, revision: Int) {
    val enabled = remember(revision) { typing.deleteWords }
    Toggle(stringResource(R.string.delete_words_held), stringResource(R.string.delete_words_held_detail), enabled) {
        typing.deleteWords = it
    }
    if (!enabled) return

    var delay by remember(revision) { mutableIntStateOf(typing.deleteWordDelay) }
    var acceleration by remember(revision) { mutableIntStateOf(typing.deleteWordAcceleration) }
    DeleteSlider(
        label = stringResource(R.string.delete_words_delay),
        description = stringResource(R.string.delete_words_delay_ms, delay),
        value = delay, range = HeldDeleteWords.MIN_DELAY..HeldDeleteWords.MAX_DELAY,
        step = HeldDeleteWords.DELAY_STEP, change = { delay = it }, save = { typing.deleteWordDelay = delay },
    )
    DeleteSlider(
        label = stringResource(R.string.delete_words_acceleration),
        description = stringResource(R.string.delete_words_acceleration_percent, acceleration),
        value = acceleration, range = 0..HeldDeleteWords.MAX_ACCELERATION,
        step = HeldDeleteWords.ACCELERATION_STEP, change = { acceleration = it },
        save = { typing.deleteWordAcceleration = acceleration },
    )
}

@Composable
private fun DeleteSlider(label: String, description: String, value: Int, range: IntRange, step: Int,
                         change: (Int) -> Unit, save: () -> Unit) {
    val ink = colorResource(R.color.ink)
    val track = colorResource(R.color.modifier)
    Label(label, size = 14, mod = Modifier.padding(start = 16.dp, end = 16.dp, top = 4.dp))
    Row(
        Modifier.fillMaxWidth().padding(horizontal = 16.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Slider(
            value = value.toFloat(),
            onValueChange = {
                val index = ((it.coerceIn(range.first.toFloat(), range.last.toFloat()) - range.first) / step).roundToInt()
                change(range.first + index * step)
            },
            onValueChangeFinished = save, valueRange = range.first.toFloat()..range.last.toFloat(),
            steps = (range.last - range.first) / step - 1,
            colors = SliderDefaults.colors(thumbColor = ink, activeTrackColor = ink, inactiveTrackColor = track,
                activeTickColor = track, inactiveTickColor = ink),
            modifier = Modifier.weight(1f).semantics { contentDescription = label },
        )
        Label(description, size = 14, mod = Modifier.widthIn(min = 56.dp))
    }
}
