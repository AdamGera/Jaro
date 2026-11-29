package ai.jard.jaro.speech

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class FastCoreMaskTest {
    private fun fastCoreMask(ratings: List<Int?>) = fastCoreMask(ratings.withIndex().associate { it.index to it.value })

    @Test fun possibleCpusKeepsHighIndicesAndHoles() {
        assertEquals((0..7).toSet(), possibleCpus("0-7\n"))
        assertEquals(setOf(0, 2, 3, 4, 7), possibleCpus("0,2-4,7"))
        assertEquals(0b11000000L, fastCoreMask(mapOf(0 to 100, 2 to 200, 6 to 1024, 7 to 1024)))
        for (invalid in listOf("", "0-64", "7-5", "0-3,", "1-2-3")) assertNull(possibleCpus(invalid))
    }
    @Test fun includesEveryCoreAtLeastHalfAsStrongAsTheFastest() {
        assertEquals(0b10110L, fastCoreMask(listOf(240, 512, 768, 500, 1024)))
    }

    @Test fun leavesAffinityAloneWithoutCompleteUsefulRatings() {
        for (capacities in listOf(emptyList(), listOf(512, null, 1024), listOf(0, 1024),
            listOf(512, 1024, 768), List(65) { if (it == 64) 1024 else 100 })) {
            assertEquals(0L, fastCoreMask(capacities))
        }
    }

    @Test fun threadLimitUsesTopologyWhenCapacityCannotDistinguishCores() {
        assertEquals(4, speechThreadLimit(fastCoreMask(List(8) { 1024 }), runtimeCount = 1, topologyCount = 8))
        assertEquals(2, speechThreadLimit(0b11000000L, runtimeCount = 1, topologyCount = 8))
        assertEquals(2, speechThreadLimit(0L, 2))
        assertEquals(1, speechThreadLimit(0L, 0))
    }

    @Test fun usesTheHighestBitForCpu63() {
        assertEquals(Long.MIN_VALUE, fastCoreMask(List(64) { if (it == 63) 1024 else 100 }))
    }
}
