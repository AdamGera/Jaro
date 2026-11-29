#include <pulse/pulseaudio.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef struct {
    pa_mainloop *loop;
    pa_stream *stream;
    const char *source;
} Capture;

static void write_audio(pa_stream *stream, size_t available, void *userdata) {
    Capture *capture = userdata;
    while (available) {
        const void *data;
        size_t bytes;
        if (pa_stream_peek(stream, &data, &bytes) < 0)
            break;
        if (!bytes)
            return;
        int failed = 0;
        if (data) {
            failed = fwrite(data, 1, bytes, stdout) != bytes;
        } else {
            // PulseAudio can report a gap without any sample data.
            const uint8_t silence[640] = {0};
            for (size_t left = bytes; left && !failed;) {
                size_t chunk = left < sizeof(silence) ? left : sizeof(silence);
                failed = fwrite(silence, 1, chunk, stdout) != chunk;
                left -= chunk;
            }
        }
        if (pa_stream_drop(stream) < 0 || failed || fflush(stdout) != 0)
            break;
        if (bytes >= available)
            return;
        available -= bytes;
    }
    pa_mainloop_quit(capture->loop, 1);
}

static void check_source(pa_stream *stream, void *userdata) {
    Capture *capture = userdata;
    const char *source = pa_stream_get_device_name(stream);
    if (!source || strcmp(source, capture->source) != 0)
        pa_mainloop_quit(capture->loop, 1);
}

static void stream_state(pa_stream *stream, void *userdata) {
    Capture *capture = userdata;
    pa_stream_state_t state = pa_stream_get_state(stream);
    if (state == PA_STREAM_FAILED || state == PA_STREAM_TERMINATED)
        pa_mainloop_quit(capture->loop, 1);
    else if (state == PA_STREAM_READY)
        check_source(stream, capture);
}

static void context_state(pa_context *context, void *userdata) {
    Capture *capture = userdata;
    pa_context_state_t state = pa_context_get_state(context);
    if (state == PA_CONTEXT_FAILED || state == PA_CONTEXT_TERMINATED) {
        pa_mainloop_quit(capture->loop, 1);
    } else if (state == PA_CONTEXT_READY) {
        const pa_sample_spec samples = {.format = PA_SAMPLE_S16LE, .rate = 16000, .channels = 1};
        const pa_buffer_attr buffer = {
            .maxlength = UINT32_MAX, .tlength = UINT32_MAX, .prebuf = UINT32_MAX,
            .minreq = UINT32_MAX, .fragsize = 640,
        };
        capture->stream = pa_stream_new(context, "Recording", &samples, NULL);
        if (!capture->stream) {
            pa_mainloop_quit(capture->loop, 1);
            return;
        }
        pa_stream_set_state_callback(capture->stream, stream_state, capture);
        pa_stream_set_moved_callback(capture->stream, check_source, capture);
        pa_stream_set_read_callback(capture->stream, write_audio, capture);
        if (pa_stream_connect_record(capture->stream, capture->source, &buffer,
                                     PA_STREAM_DONT_MOVE | PA_STREAM_ADJUST_LATENCY) < 0)
            pa_mainloop_quit(capture->loop, 1);
    }
}

int main(int argc, char **argv) {
    if (argc != 2 || !argv[1][0])
        return 1;
    Capture capture = {.loop = pa_mainloop_new(), .source = argv[1]};
    if (!capture.loop)
        return 1;
    pa_context *context = pa_context_new(pa_mainloop_get_api(capture.loop), "Jaro");
    int result = 1;
    if (context) {
        pa_context_set_state_callback(context, context_state, &capture);
        if (pa_context_connect(context, NULL, PA_CONTEXT_NOAUTOSPAWN, NULL) >= 0 &&
            pa_mainloop_run(capture.loop, &result) < 0)
            result = 1;
        if (capture.stream) {
            pa_stream_disconnect(capture.stream);
            pa_stream_unref(capture.stream);
        }
        pa_context_disconnect(context);
        pa_context_unref(context);
    }
    pa_mainloop_free(capture.loop);
    return result;
}
