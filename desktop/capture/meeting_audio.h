#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
typedef struct {
    double last_signal, last_packet, started;
    bool active;
} JaroBackupMic;
bool jaro_select_mic(JaroBackupMic *gate, bool backup, double time, const float *data, size_t count);
typedef struct JaroTimeline JaroTimeline;
JaroTimeline *jaro_timeline_new(void);
void jaro_timeline_free(JaroTimeline *timeline);
void jaro_control(JaroTimeline *timeline, uint64_t frame, uint8_t flags);
uint64_t jaro_saved_frame(const JaroTimeline *timeline, uint64_t frame);
size_t jaro_apply_audio(const JaroTimeline *timeline, uint64_t frame, size_t count,
                        int16_t *mix, int16_t *mic, int16_t *system);
