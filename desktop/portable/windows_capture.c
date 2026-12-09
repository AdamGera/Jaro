#define COBJMACROS
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <initguid.h>
#include <mmdeviceapi.h>
#include <audioclient.h>
#include <audiopolicy.h>
#include <functiondiscoverykeys_devpkey.h>
#include <tlhelp32.h>

#include <fcntl.h>
#include <io.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#include "capture_timeline.h"

int jaro_browser_pages(int count, wchar_t **binaries);
int jaro_foreground_page(const wchar_t *window, const wchar_t *process);

enum { OUTPUT_BLOCK = CAPTURE_RATE / 50, CAPTURE_LAG = CAPTURE_RATE / 5, MIC_PACKET_TIMEOUT = 3 * CAPTURE_RATE,
       SYSTEM_SILENCE_SECONDS = 15,
       APP_ACTIVATION_TIMEOUT = 5 * CAPTURE_RATE, MAX_APP_ACTIVATION_TIMEOUTS = 2,
       MAX_SECONDS = 3 * 3600,
       MAX_MEETING_OUTPUTS = 32 };

typedef struct AppActivation AppActivation;

typedef struct {
    uint32_t rate, pending;
    int64_t sum;
    uint64_t through, position;
    bool active;
} AppPCM;

typedef struct {
    IAudioClient *client;
    IAudioCaptureClient *capture;
    CaptureTimeline timeline;
    int64_t last_packet_at;
    uint64_t silent_frames;
    bool heard_audio;
    bool started;
    AppPCM app_pcm;
} Input;

typedef struct Output {
    Input input;
    wchar_t *id;
    DWORD pid;
    HANDLE process, packet_event;
    AppActivation *activation;
    IActivateAudioInterfaceAsyncOperation *operation;
    int64_t app_retry_at;
    unsigned app_activation_timeouts;
    bool seen;
    int64_t first_frame;
    struct Output *next;
} Output;

typedef struct {
    int32_t samples[QUEUE_FRAMES];
    int64_t written, cutover;
} OutputTail;

typedef enum { ALL_OUTPUTS, CALL_APP, MIC_HOLDER, SELECTED_OUTPUT, SELECTED_APP } RouteScope;

typedef struct {
    bool enabled;
    wchar_t id[4097];
} OutputChoice;

typedef struct {
    RouteScope scope;
    unsigned count;
    const wchar_t *ids[MAX_MEETING_OUTPUTS];
} Route;

typedef struct {
    int binaries_count;
    wchar_t **binaries;
    HANDLE ready, stop;
    SRWLOCK lock;
    Route latest;
} RouteProbe;

static bool route_contains(const Route *route, const wchar_t *id) {
    for (unsigned i = 0; i < route->count; ++i) {
        if (!wcscmp(route->ids[i], id)) return true;
    }
    return false;
}

static HRESULT microphone_device(IMMDeviceEnumerator *enumerator, const wchar_t *id, IMMDevice **device) {
    HRESULT result = IMMDeviceEnumerator_GetDevice(enumerator, id, device);
    if (FAILED(result)) return result;
    DWORD state = 0;
    result = IMMDevice_GetState(*device, &state);
    if (SUCCEEDED(result) && state != DEVICE_STATE_ACTIVE) result = AUDCLNT_E_DEVICE_INVALIDATED;
    if (SUCCEEDED(result)) {
        IMMEndpoint *endpoint = NULL;
        result = IMMDevice_QueryInterface(*device, &IID_IMMEndpoint, (void **)&endpoint);
        if (SUCCEEDED(result)) {
            EDataFlow flow;
            result = IMMEndpoint_GetDataFlow(endpoint, &flow);
            if (SUCCEEDED(result) && flow != eCapture) result = E_INVALIDARG;
            IMMEndpoint_Release(endpoint);
        }
    }
    if (FAILED(result)) {
        IMMDevice_Release(*device);
        *device = NULL;
    }
    return result;
}

static HRESULT initialize_input(Input *input, DWORD flags, unsigned rate, unsigned channels, HANDLE event) {
    WAVEFORMATEX format = {
        .wFormatTag = WAVE_FORMAT_PCM, .nChannels = channels, .nSamplesPerSec = rate,
        .nAvgBytesPerSec = rate * channels * sizeof(int16_t), .nBlockAlign = channels * sizeof(int16_t),
        .wBitsPerSample = 16,
    };
    flags |= AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY;
    if (event) flags |= AUDCLNT_STREAMFLAGS_EVENTCALLBACK;
    HRESULT result = IAudioClient_Initialize(input->client, AUDCLNT_SHAREMODE_SHARED, flags,
                                             event ? 0 : 500000, 0, &format, NULL);
    if (SUCCEEDED(result) && event) result = IAudioClient_SetEventHandle(input->client, event);
    if (FAILED(result)) return result;
    return IAudioClient_GetService(input->client, &IID_IAudioCaptureClient, (void **)&input->capture);
}

static HRESULT open_device_input(IMMDevice *device, Input *input, bool loopback) {
    HRESULT result = IMMDevice_Activate(device, &IID_IAudioClient, CLSCTX_ALL, NULL, (void **)&input->client);
    return FAILED(result) ? result : initialize_input(input, loopback ? AUDCLNT_STREAMFLAGS_LOOPBACK : 0,
                                                       CAPTURE_RATE, 1, NULL);
}

static const PROPERTYKEY JARO_PKEY_DEVICE_ENUMERATOR = {
    {0xa45c254e, 0xdf1c, 0x4efd, {0x80, 0x20, 0x67, 0xd1, 0x46, 0xa8, 0x50, 0xe0}}, 24
};

static bool contains_insensitive(const wchar_t *haystack, const wchar_t *needle) {
    if (!haystack || !needle || !*needle) return false;
    size_t hay_len = wcslen(haystack);
    size_t needle_len = wcslen(needle);
    if (needle_len > hay_len) return false;
    for (size_t i = 0; i <= hay_len - needle_len; ++i) {
        if (CompareStringOrdinal(haystack + i, (int)needle_len, needle, (int)needle_len, TRUE) == CSTR_EQUAL)
            return true;
    }
    return false;
}

static bool device_is_bluetooth(IMMDevice *device) {
    bool bluetooth = false;
    IPropertyStore *properties = NULL;
    if (FAILED(IMMDevice_OpenPropertyStore(device, STGM_READ, &properties))) return false;
    PROPVARIANT value = {0};
    if (SUCCEEDED(IPropertyStore_GetValue(properties, &JARO_PKEY_DEVICE_ENUMERATOR, &value))
        && value.vt == VT_LPWSTR && value.pwszVal) {
        bluetooth = contains_insensitive(value.pwszVal, L"BTH");
    }
    PropVariantClear(&value);
    if (!bluetooth && SUCCEEDED(IPropertyStore_GetValue(properties, &PKEY_Device_FriendlyName, &value))
        && value.vt == VT_LPWSTR && value.pwszVal) {
        bluetooth = contains_insensitive(value.pwszVal, L"Hands-Free")
            || contains_insensitive(value.pwszVal, L"Bluetooth")
            || contains_insensitive(value.pwszVal, L"AirPods");
    }
    PropVariantClear(&value);
    IPropertyStore_Release(properties);
    return bluetooth;
}

static HRESULT open_input(IMMDeviceEnumerator *enumerator, Input *input, bool loopback, const wchar_t *id,
                          wchar_t **current, bool *bluetooth) {
    IMMDevice *device = NULL;
    HRESULT result = id ? (loopback ? IMMDeviceEnumerator_GetDevice(enumerator, id, &device)
                                   : microphone_device(enumerator, id, &device))
                        : IMMDeviceEnumerator_GetDefaultAudioEndpoint(
                            enumerator, loopback ? eRender : eCapture, eMultimedia, &device);
    if (FAILED(result)) return result;
    result = open_device_input(device, input, loopback);
    if (SUCCEEDED(result) && bluetooth) *bluetooth = device_is_bluetooth(device);
    if (SUCCEEDED(result) && current) {
        CoTaskMemFree(*current);
        *current = NULL;
        IMMDevice_GetId(device, current);
    }
    IMMDevice_Release(device);
    return result;
}

static void close_input(Input *input) {
    if (input->started) IAudioClient_Stop(input->client);
    if (input->capture) IAudioCaptureClient_Release(input->capture);
    if (input->client) IAudioClient_Release(input->client);
    input->client = NULL;
    input->capture = NULL;
    input->heard_audio = false;
    input->silent_frames = 0;
    input->started = false;
}

static HRESULT start_input(Input *input) {
    HRESULT result = IAudioClient_Start(input->client);
    input->started = SUCCEEDED(result);
    input->last_packet_at = -1;
    return result;
}

static bool refresh_default_input(IMMDeviceEnumerator *enumerator, Input *input, bool loopback, wchar_t **current) {
    IMMDevice *device = NULL;
    if (FAILED(IMMDeviceEnumerator_GetDefaultAudioEndpoint(
        enumerator, loopback ? eRender : eCapture, eMultimedia, &device))) return false;
    wchar_t *id = NULL;
    if (FAILED(IMMDevice_GetId(device, &id)) || !id || (input->started && *current && !wcscmp(id, *current))) {
        IMMDevice_Release(device);
        CoTaskMemFree(id);
        return false;
    }
    Input replacement = {0};
    HRESULT result = open_device_input(device, &replacement, loopback);
    IMMDevice_Release(device);
    if (FAILED(result) || FAILED(start_input(&replacement))) {
        close_input(&replacement);
        CoTaskMemFree(id);
        return false;
    }
    // Keep already buffered audio. Only the device positions reset at handoff.
    close_input(input);
    input->client = replacement.client;
    input->capture = replacement.capture;
    input->started = true;
    input->last_packet_at = replacement.last_packet_at;
    input->timeline.has_packet = false;
    CoTaskMemFree(*current);
    *current = id;
    return true;
}

static void cancel_app_activation(Output *output);

static void free_output(Output *output) {
    cancel_app_activation(output);
    close_input(&output->input);
    if (output->packet_event) CloseHandle(output->packet_event);
    if (output->process) CloseHandle(output->process);
    CoTaskMemFree(output->id);
    free(output);
}

static void retire_output(Output **cursor, OutputTail *tail) {
    Output *out = *cursor;
    *cursor = out->next;
    // Keep packets already read before the cutover, on the same recording clock.
    int64_t end = out->input.timeline.through;
    if (end > tail->cutover) end = tail->cutover;
    if (end > tail->written + QUEUE_FRAMES) end = tail->written + QUEUE_FRAMES;
    for (int64_t frame = tail->written; frame < end; ++frame)
        tail->samples[frame % QUEUE_FRAMES] += capture_take(&out->input.timeline, frame);
    free_output(out);
}

static bool refresh_outputs(IMMDeviceEnumerator *enumerator, Output **outputs, const Route *route, OutputTail *tail) {
    IMMDeviceCollection *devices = NULL;
    if (FAILED(IMMDeviceEnumerator_EnumAudioEndpoints(enumerator, eRender, DEVICE_STATE_ACTIVE, &devices))) return false;
    UINT count = 0;
    if (FAILED(IMMDeviceCollection_GetCount(devices, &count))) {
        IMMDeviceCollection_Release(devices);
        return false;
    }
    for (Output *out = *outputs; out; out = out->next) {
        out->seen = false;
    }
    bool complete = true;
    bool started = false;
    unsigned tracked = 0;
    for (UINT index = 0; index < count; ++index) {
        IMMDevice *device = NULL;
        wchar_t *id = NULL;
        if (FAILED(IMMDeviceCollection_Item(devices, index, &device))) {
            complete = false;
            continue;
        }
        IMMDevice_GetId(device, &id);
        if (!id) {
            IMMDevice_Release(device);
            complete = false;
            continue;
        }
        if (tracked >= MAX_MEETING_OUTPUTS || (route->scope != ALL_OUTPUTS && !route_contains(route, id))) {
            CoTaskMemFree(id);
            IMMDevice_Release(device);
            continue;
        }
        Output *out = *outputs;
        while (out && wcscmp(out->id, id) != 0) out = out->next;
        bool new_output = !out;
        if (new_output) {
            out = calloc(1, sizeof(*out));
            if (!out) {
                CoTaskMemFree(id);
                IMMDevice_Release(device);
                complete = false;
                continue;
            }
            out->id = id;
        } else {
            CoTaskMemFree(id);
        }
        if (!out->input.started) {
            if (SUCCEEDED(open_device_input(device, &out->input, true)) && SUCCEEDED(start_input(&out->input))) {
                out->first_frame = tail->cutover;
                out->input.timeline.has_packet = false;
            } else {
                close_input(&out->input);
            }
        }
        IMMDevice_Release(device);
        if (new_output) {
            if (!out->input.started) {
                free_output(out);
                continue;
            }
            out->next = *outputs;
            *outputs = out;
        }
        out->seen = true;
        ++tracked;
        if (out->input.started) started = true;
    }
    IMMDeviceCollection_Release(devices);
    if (!started && (!complete || route->scope == CALL_APP || route->scope == MIC_HOLDER)) return false;
    for (Output **cursor = outputs; *cursor;) {
        Output *out = *cursor;
        bool wanted = route->scope == ALL_OUTPUTS || route_contains(route, out->id);
        if (out->seen || (!complete && wanted)) {
            cursor = &out->next;
        } else retire_output(cursor, tail);
    }
    return started;
}

static int16_t take_system(Input *system, Output *outputs, OutputTail *tail, int64_t frame) {
    if (system) return capture_take(&system->timeline, frame);
    int64_t index = frame % QUEUE_FRAMES;
    int32_t sample = tail->samples[index];
    tail->samples[index] = 0;
    for (Output *out = outputs; out; out = out->next) {
        sample += capture_take(&out->input.timeline, frame);
    }
    return sample > INT16_MAX ? INT16_MAX : sample < INT16_MIN ? INT16_MIN : (int16_t)sample;
}

static void read_app_packet(Input *input, int64_t written, int64_t first_frame, uint64_t device_frame,
                            const int16_t *stereo, uint32_t frames, bool timed, bool discontinuity) {
    AppPCM *pcm = &input->app_pcm;
    if (!pcm->active || discontinuity || (device_frame && device_frame != pcm->through)) {
        pcm->pending = 0;
        pcm->sum = 0;
        pcm->position = device_frame * CAPTURE_RATE / pcm->rate;
        pcm->through = device_frame;
        pcm->active = true;
    }
    // Accumulate the part of each stereo frame inside each 16 kHz output
    // sample. Carry fractional frames between packets, including at 44.1 kHz.
    int16_t mono[QUEUE_FRAMES];
    unsigned length = 0;
    for (uint32_t i = 0; i < frames; ++i) {
        int32_t sum = stereo ? (int32_t)stereo[2 * i] + stereo[2 * i + 1] : 0;
        uint32_t available = CAPTURE_RATE;
        uint32_t needed = pcm->rate - pcm->pending;
        if (available >= needed) {
            available -= needed;
            pcm->sum += (int64_t)sum * needed;
            if (length < ARRAYSIZE(mono)) mono[length++] = (int16_t)(pcm->sum / (2 * pcm->rate));
            pcm->pending = 0;
            pcm->sum = 0;
        }
        pcm->pending += available;
        pcm->sum += (int64_t)sum * available;
    }
    if (length) capture_packet(&input->timeline, written, first_frame, pcm->position,
                               mono, length, timed, discontinuity);
    else if (discontinuity) input->timeline.has_packet = false;
    pcm->position += length;
    pcm->through += frames;
}

typedef enum { WATCH_NONE, WATCH_MICROPHONE, WATCH_LOOPBACK } InputWatch;

static bool loopback_stalled(Input *input, const int16_t *samples, UINT32 frames, bool discontinuity) {
    unsigned rate = input->app_pcm.rate;
    size_t channels = rate ? 2 : 1;
    if (discontinuity) input->silent_frames = 0;
    if (samples) {
        // Check the original channels. Opposite-polarity stereo can mix to zero.
        for (size_t index = (size_t)frames * channels; index > 0; --index) {
            if (samples[index - 1] != 0) {
                input->heard_audio = true;
                input->silent_frames = frames - (index - 1) / channels - 1;
                return false;
            }
        }
    }
    // Leading silence is normal, including after reopening a stalled source.
    if (!input->heard_audio) return false;
    input->silent_frames += frames;
    return input->silent_frames >= SYSTEM_SILENCE_SECONDS * (uint64_t)(rate ? rate : CAPTURE_RATE);
}

static HRESULT read_input(Input *input, int64_t written, int64_t first_tick, int64_t elapsed, InputWatch watch) {
    if (!input->started) return S_OK;
    if (input->last_packet_at < 0) input->last_packet_at = elapsed;
    bool stalled = false;
    for (;;) {
        UINT32 available;
        HRESULT result = IAudioCaptureClient_GetNextPacketSize(input->capture, &available);
        if (FAILED(result)) return result;
        if (!available) break;
        BYTE *data = NULL;
        UINT32 frames;
        DWORD flags;
        UINT64 tick = 0, device_frame = 0;
        result = IAudioCaptureClient_GetBuffer(input->capture, &data, &frames, &flags, &device_frame, &tick);
        if (result == AUDCLNT_S_BUFFER_EMPTY) break;
        if (FAILED(result)) return result;
        if (!frames) {
            result = IAudioCaptureClient_ReleaseBuffer(input->capture, 0);
            if (FAILED(result)) return result;
            break;
        }
        input->last_packet_at = elapsed;

        // QPC runs on the same clock for both endpoints. A timestamp marked
        // unreliable falls back to the previous packet or the present clock.
        bool timed = tick != 0 && !(flags & AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR);
        const int16_t *samples = flags & AUDCLNT_BUFFERFLAGS_SILENT ? NULL : (const int16_t *)data;
        bool discontinuity = (flags & AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY) != 0;
        if (watch == WATCH_LOOPBACK) stalled = loopback_stalled(input, samples, frames, discontinuity);
        unsigned rate = input->app_pcm.rate;
        int64_t length = rate ? (int64_t)frames * CAPTURE_RATE / rate : frames;
        int64_t frame = timed ? capture_frame((int64_t)tick - first_tick) : elapsed - length;
        if (rate) read_app_packet(input, written, frame, device_frame, samples, frames, timed, discontinuity);
        else capture_packet(&input->timeline, written, frame, device_frame, samples, frames, timed, discontinuity);
        result = IAudioCaptureClient_ReleaseBuffer(input->capture, frames);
        if (FAILED(result)) return result;
    }
    // Drain any packets already queued. New sound can clear the silence during this read.
    if (stalled) return AUDCLNT_E_DEVICE_INVALIDATED;
    // WASAPI loopback may stop delivering packets entirely between sounds.
    return watch == WATCH_MICROPHONE && elapsed - input->last_packet_at >= MIC_PACKET_TIMEOUT
        ? AUDCLNT_E_DEVICE_INVALIDATED : S_OK;
}

typedef struct {
    Input *input;
    const wchar_t *id;
    wchar_t *current;
    bool loopback, unavailable;
    int64_t check_at, first_frame;
} RecordingInput;

static void report_audio_status(bool loopback, bool available) {
    fprintf(stderr, "jaro-audio-source %s %s\n", loopback ? "system" : "mic",
            available ? "ready" : "unavailable");
    fflush(stderr);
}

static void set_input_unavailable(RecordingInput *source, bool unavailable) {
    if (source->unavailable == unavailable) return;
    source->unavailable = unavailable;
    report_audio_status(source->loopback, !unavailable);
}

static HRESULT open_recording_input(IMMDeviceEnumerator *enumerator, RecordingInput *source) {
    Input *input = source->input;
    HRESULT result = open_input(enumerator, input, source->loopback, source->id,
                                source->id ? NULL : &source->current, NULL);
    if (SUCCEEDED(result)) result = start_input(input);
    if (FAILED(result)) close_input(input);
    // A new endpoint clock must not extend the last packet from the old stream.
    else input->timeline.has_packet = false;
    return result;
}

static void read_recording_input(IMMDeviceEnumerator *enumerator, RecordingInput *source, int64_t written,
                                 int64_t start, int64_t elapsed, bool stopping) {
    Input *input = source->input;
    if (!input->started) {
        if (stopping || elapsed < source->check_at) return;
        source->check_at = elapsed + CAPTURE_RATE;
        if (FAILED(open_recording_input(enumerator, source))) return;
        source->first_frame = elapsed;
    }
    int64_t first = source->first_frame > written ? source->first_frame : written;
    InputWatch watch = stopping ? WATCH_NONE : (source->loopback ? WATCH_LOOPBACK : WATCH_MICROPHONE);
    if (FAILED(read_input(input, first, start, elapsed, watch))) {
        close_input(input);
        source->check_at = elapsed + CAPTURE_RATE;
        set_input_unavailable(source, true);
        return;
    }
    // Opening the microphone does not prove it can deliver packets yet.
    if (source->loopback || input->timeline.has_packet) set_input_unavailable(source, false);
    if (!source->id && !stopping && elapsed >= source->check_at) {
        source->check_at = elapsed + CAPTURE_RATE;
        if (refresh_default_input(enumerator, input, source->loopback, &source->current))
            source->first_frame = elapsed;
    }
}

static int64_t tick_time(int64_t frequency) {
    LARGE_INTEGER counter;
    QueryPerformanceCounter(&counter);
    return (counter.QuadPart / frequency) * 10000000
        + (counter.QuadPart % frequency) * 10000000 / frequency;
}

static DWORD WINAPI wait_for_stop(void *context) {
    char byte;
    DWORD bytes_read;
    ReadFile((HANDLE)context, &byte, sizeof(byte), &bytes_read, NULL);
    return 0;
}

static bool write_frames(Input *mic, Input *system, Output *outputs, OutputTail *tail, int64_t *written, int64_t target,
                         bool loopback, bool dual) {
    int16_t samples[OUTPUT_BLOCK * 2];
    while (*written < target) {
        int64_t count = target - *written;
        if (count > OUTPUT_BLOCK) count = OUTPUT_BLOCK;
        size_t length = 0;
        for (int64_t frame = *written; frame < *written + count; ++frame) {
            samples[length++] = loopback ? take_system(system, outputs, tail, frame) : capture_take(&mic->timeline, frame);
            if (dual) samples[length++] = take_system(system, outputs, tail, frame);
        }
        if (fwrite(samples, sizeof(samples[0]), length, stdout) != length || fflush(stdout) != 0) return false;
        *written += count;
    }
    return true;
}

static HRESULT list_audio_devices(IMMDeviceEnumerator *enumerator, EDataFlow direction) {
    IMMDeviceCollection *devices = NULL;
    HRESULT result = IMMDeviceEnumerator_EnumAudioEndpoints(enumerator, direction, DEVICE_STATE_ACTIVE, &devices);
    if (FAILED(result)) return result;
    IMMDevice *default_device = NULL;
    wchar_t *default_id = NULL;
    if (SUCCEEDED(IMMDeviceEnumerator_GetDefaultAudioEndpoint(enumerator, direction, eMultimedia, &default_device))) {
        IMMDevice_GetId(default_device, &default_id);
        IMMDevice_Release(default_device);
    }
    UINT count = 0;
    result = IMMDeviceCollection_GetCount(devices, &count);
    for (UINT index = 0; SUCCEEDED(result) && index < count; ++index) {
        IMMDevice *device = NULL;
        if (FAILED(IMMDeviceCollection_Item(devices, index, &device))) continue;
        wchar_t *id = NULL;
        char identifier[4097], label[1025] = "";
        if (SUCCEEDED(IMMDevice_GetId(device, &id)) &&
            WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, id, -1, identifier, sizeof(identifier), NULL, NULL)) {
            IPropertyStore *properties = NULL;
            if (SUCCEEDED(IMMDevice_OpenPropertyStore(device, STGM_READ, &properties))) {
                PROPVARIANT name = {0};
                if (SUCCEEDED(IPropertyStore_GetValue(properties, &PKEY_Device_FriendlyName, &name)) &&
                    name.vt == VT_LPWSTR && name.pwszVal) {
                    if (!WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, name.pwszVal, -1, label, sizeof(label), NULL, NULL))
                        label[0] = '\0';
                }
                PropVariantClear(&name);
                IPropertyStore_Release(properties);
            }
            for (char *p = label; *p; ++p) if ((unsigned char)*p < 32) *p = ' ';
            if (fprintf(stdout, "%d\t%s\t%s\n", default_id && wcscmp(default_id, id) == 0,
                        identifier, label[0] ? label : identifier) < 0) result = E_FAIL;
        }
        CoTaskMemFree(id);
        IMMDevice_Release(device);
    }
    CoTaskMemFree(default_id);
    IMMDeviceCollection_Release(devices);
    return fflush(stdout) == 0 ? result : E_FAIL;
}

static const wchar_t *process_name(DWORD pid, wchar_t *path, DWORD capacity) {
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!process) return NULL;
    BOOL found = QueryFullProcessImageNameW(process, 0, path, &capacity);
    CloseHandle(process);
    if (!found) return NULL;
    const wchar_t *base = wcsrchr(path, L'\\');
    return base ? base + 1 : path;
}

static HRESULT active_session_pid(IAudioSessionControl *session, DWORD *pid) {
    *pid = 0;
    AudioSessionState state;
    HRESULT result = IAudioSessionControl_GetState(session, &state);
    if (FAILED(result) || state != AudioSessionStateActive) return result;
    IAudioSessionControl2 *owner = NULL;
    result = IAudioSessionControl_QueryInterface(session, &IID_IAudioSessionControl2, (void **)&owner);
    if (FAILED(result)) return result;
    result = IAudioSessionControl2_GetProcessId(owner, pid);
    IAudioSessionControl2_Release(owner);
    // A shared audio session has no authoritative owning process.
    if (result != S_OK) *pid = 0;
    return result;
}

typedef HRESULT (*SessionVisitor)(DWORD, void *);
typedef HRESULT (*EndpointVisitor)(IMMDevice *, void *);

static HRESULT visit_sessions(IMMDevice *device, SessionVisitor visit, void *context) {
    IAudioSessionManager2 *manager = NULL;
    HRESULT result = IMMDevice_Activate(device, &IID_IAudioSessionManager2, CLSCTX_ALL, NULL, (void **)&manager);
    if (FAILED(result)) return result;
    IAudioSessionEnumerator *sessions = NULL;
    result = IAudioSessionManager2_GetSessionEnumerator(manager, &sessions);
    IAudioSessionManager2_Release(manager);
    if (FAILED(result)) return result;
    int length = 0;
    result = IAudioSessionEnumerator_GetCount(sessions, &length);
    bool complete = SUCCEEDED(result);
    for (int at = 0; at < length && SUCCEEDED(result); ++at) {
        IAudioSessionControl *session = NULL;
        if (FAILED(IAudioSessionEnumerator_GetSession(sessions, at, &session))) {
            complete = false;
            continue;
        }
        DWORD pid;
        HRESULT read = active_session_pid(session, &pid);
        IAudioSessionControl_Release(session);
        if (FAILED(read) || (pid && FAILED(visit(pid, context)))) complete = false;
    }
    IAudioSessionEnumerator_Release(sessions);
    return complete ? S_OK : E_FAIL;
}

static HRESULT visit_endpoints(IMMDeviceEnumerator *enumerator, EDataFlow direction, EndpointVisitor visit, void *context) {
    IMMDeviceCollection *devices = NULL;
    HRESULT result = IMMDeviceEnumerator_EnumAudioEndpoints(enumerator, direction, DEVICE_STATE_ACTIVE, &devices);
    if (FAILED(result)) return result;
    UINT count = 0;
    result = IMMDeviceCollection_GetCount(devices, &count);
    bool complete = SUCCEEDED(result);
    for (UINT index = 0; index < count && SUCCEEDED(result); ++index) {
        IMMDevice *device = NULL;
        if (FAILED(IMMDeviceCollection_Item(devices, index, &device))) {
            complete = false;
            continue;
        }
        if (FAILED(visit(device, context))) complete = false;
        IMMDevice_Release(device);
    }
    IMMDeviceCollection_Release(devices);
    return complete ? S_OK : E_FAIL;
}

static HRESULT report_audio_user(DWORD pid, void *unused) {
    (void)unused;
    wchar_t path[4096];
    const wchar_t *base = process_name(pid, path, ARRAYSIZE(path));
    char binary[512];
    if (base && WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, base, -1, binary, sizeof(binary), NULL, NULL)
        && puts(binary) == EOF) return E_FAIL;
    return S_OK;
}

static HRESULT report_endpoint_users(IMMDevice *device, void *unused) {
    return visit_sessions(device, report_audio_user, unused);
}

typedef struct {
    PROCESSENTRY32W entry;
    uint64_t started;
    bool checked;
} AppProcess;

typedef struct {
    AppProcess *processes;
    size_t count;
} AppProcesses;

static bool read_app_processes(AppProcesses *apps) {
    HANDLE snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snapshot == INVALID_HANDLE_VALUE) return false;
    PROCESSENTRY32W entry = {.dwSize = sizeof(entry)};
    BOOL found = Process32FirstW(snapshot, &entry);
    bool complete = found;
    size_t capacity = 0;
    while (found) {
        if (apps->count == capacity) {
            capacity = capacity ? capacity * 2 : 128;
            AppProcess *expanded = realloc(apps->processes, capacity * sizeof(*expanded));
            if (!expanded) {
                complete = false;
                break;
            }
            apps->processes = expanded;
        }
        apps->processes[apps->count++] = (AppProcess){.entry = entry};
        found = Process32NextW(snapshot, &entry);
        if (!found && GetLastError() != ERROR_NO_MORE_FILES) complete = false;
    }
    CloseHandle(snapshot);
    return complete;
}

static AppProcess *find_app_process(AppProcesses *apps, DWORD pid) {
    for (size_t i = 0; i < apps->count; ++i)
        if (apps->processes[i].entry.th32ProcessID == pid) return &apps->processes[i];
    return NULL;
}

static uint64_t process_started(HANDLE process) {
    FILETIME creation, exit_time, kernel, user;
    if (!GetProcessTimes(process, &creation, &exit_time, &kernel, &user)) return 0;
    return ((uint64_t)creation.dwHighDateTime << 32) | creation.dwLowDateTime;
}

static uint64_t app_process_started(AppProcess *app) {
    if (!app->checked) {
        HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, app->entry.th32ProcessID);
        if (process) {
            app->started = process_started(process);
            CloseHandle(process);
        }
        app->checked = true;
    }
    return app->started;
}

static bool same_executable(const wchar_t *left, const wchar_t *right) {
    return CompareStringOrdinal(left, -1, right, -1, TRUE) == CSTR_EQUAL;
}

static bool webview_helper(const AppProcess *app) {
    return same_executable(app->entry.szExeFile, L"msedgewebview2.exe");
}

static bool capturable_app(const AppProcess *app) {
    const wchar_t *name = app->entry.szExeFile;
    static const wchar_t *const ignored[] = {L"explorer.exe", L"svchost.exe", L"services.exe", L"wininit.exe",
                                            L"jaro.exe", L"jaro-capture.exe", L"jaro-dictation.exe"};
    if (app->entry.th32ProcessID <= 4 || app->entry.th32ProcessID == GetCurrentProcessId() ||
        !name[0] || webview_helper(app)) return false;
    for (size_t i = 0; i < ARRAYSIZE(ignored); ++i)
        if (same_executable(name, ignored[i])) return false;
    return true;
}

static AppProcess *app_root(AppProcesses *apps, AppProcess *child) {
    AppProcess *original = child;
    for (size_t left = apps->count; child && left; --left) {
        AppProcess *parent = find_app_process(apps, child->entry.th32ParentProcessID);
        if (!parent || (!webview_helper(parent) && !capturable_app(parent))) return child;
        if (parent == child || parent == original) return original;
        if (!webview_helper(child) && !same_executable(child->entry.szExeFile, parent->entry.szExeFile)) return child;
        uint64_t started = app_process_started(parent);
        if (!started || started > app_process_started(child)) return child;
        child = parent;
    }
    return original;
}

typedef HRESULT (WINAPI *AppActivator)(LPCWSTR, REFIID, PROPVARIANT *,
                                       IActivateAudioInterfaceCompletionHandler *, IActivateAudioInterfaceAsyncOperation **);

static AppActivator process_loopback_api(void) {
    typedef LONG (WINAPI *ReadVersion)(OSVERSIONINFOW *);
    OSVERSIONINFOW version = {.dwOSVersionInfoSize = sizeof(version)};
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    ReadVersion read_version = ntdll ? (ReadVersion)(void *)GetProcAddress(ntdll, "RtlGetVersion") : NULL;
    if (!read_version || read_version(&version) != 0 || version.dwBuildNumber < 20348) return NULL;
    HMODULE audio = GetModuleHandleW(L"mmdevapi.dll");
    return audio ? (AppActivator)(void *)GetProcAddress(audio, "ActivateAudioInterfaceAsync") : NULL;
}

static HRESULT report_playing_app(DWORD pid, void *context) {
    AppProcess *app = app_root(context, find_app_process(context, pid));
    if (!app || !capturable_app(app) || !app_process_started(app)) return S_OK;
    const wchar_t *name = app->entry.szExeFile;
    wchar_t id[MAX_PATH], label[MAX_PATH];
    if (!LCMapStringEx(LOCALE_NAME_INVARIANT, LCMAP_LOWERCASE, name, -1, id, ARRAYSIZE(id), NULL, NULL, 0))
        return S_OK;
    wcscpy(label, name);
    wchar_t *suffix = wcsrchr(label, L'.');
    if (suffix && suffix != label && same_executable(suffix, L".exe")) *suffix = L'\0';
    char key[MAX_PATH * 4], text[MAX_PATH * 4];
    if (!WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, id, -1, key, sizeof(key), NULL, NULL) ||
        !WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, label, -1, text, sizeof(text), NULL, NULL)) return S_OK;
    return fprintf(stdout, "0\tapp:%s\t%s\n", key, text) < 0 ? E_FAIL : S_OK;
}

static HRESULT report_endpoint_apps(IMMDevice *device, void *context) {
    return visit_sessions(device, report_playing_app, context);
}

static HRESULT list_playing_apps(IMMDeviceEnumerator *enumerator) {
    if (!process_loopback_api()) return E_NOTIMPL;
    AppProcesses apps = {0};
    HRESULT result = read_app_processes(&apps) ? visit_endpoints(enumerator, eRender, report_endpoint_apps, &apps) : E_FAIL;
    free(apps.processes);
    return fflush(stdout) == EOF ? E_FAIL : result;
}

static void clear_route(Route *route) {
    for (unsigned i = 0; i < route->count; ++i) CoTaskMemFree((void *)route->ids[i]);
    *route = (Route){0};
}

typedef struct {
    const RouteProbe *probe;
    DWORD holders[128];
    unsigned holder_count;
    Route by_app, by_holder;
    bool matches_app, matches_holder;
} RouteInventory;

static bool belongs_to_call(const RouteProbe *probe, DWORD pid) {
    wchar_t path[4096];
    const wchar_t *base = process_name(pid, path, ARRAYSIZE(path));
    if (base) {
        for (int i = 0; i < probe->binaries_count; ++i) {
            if (!_wcsicmp(base, probe->binaries[i])) return true;
        }
    }
    return false;
}

static bool is_holder(const RouteInventory *inventory, DWORD pid) {
    for (unsigned i = 0; i < inventory->holder_count; ++i) {
        if (inventory->holders[i] == pid) return true;
    }
    return false;
}

static HRESULT capture_owner(DWORD pid, void *context) {
    RouteInventory *inventory = context;
    if (inventory->holder_count < ARRAYSIZE(inventory->holders) && !is_holder(inventory, pid)
        && belongs_to_call(inventory->probe, pid)) inventory->holders[inventory->holder_count++] = pid;
    return S_OK;
}

static HRESULT render_owner(DWORD pid, void *context) {
    RouteInventory *inventory = context;
    if (is_holder(inventory, pid)) inventory->matches_holder = true;
    if (inventory->matches_holder || belongs_to_call(inventory->probe, pid)) inventory->matches_app = true;
    return S_OK;
}

static HRESULT collect_holders(IMMDevice *device, void *context) {
    return visit_sessions(device, capture_owner, context);
}

static HRESULT append_endpoint(IMMDevice *device, Route *route) {
    if (route->count == ARRAYSIZE(route->ids)) return S_OK;
    wchar_t *id = NULL;
    HRESULT result = IMMDevice_GetId(device, &id);
    if (SUCCEEDED(result)) route->ids[route->count++] = id;
    return result;
}

static HRESULT collect_render(IMMDevice *device, void *context) {
    RouteInventory *inventory = context;
    inventory->matches_app = inventory->matches_holder = false;
    HRESULT result = visit_sessions(device, render_owner, inventory);
    if (SUCCEEDED(result) && inventory->matches_app) result = append_endpoint(device, &inventory->by_app);
    if (SUCCEEDED(result) && inventory->matches_holder) result = append_endpoint(device, &inventory->by_holder);
    return result;
}

static DWORD WINAPI watch_route(void *context) {
    RouteProbe *probe = context;
    HRESULT initialized = CoInitializeEx(NULL, COINIT_MULTITHREADED);
    IMMDeviceEnumerator *enumerator = NULL;
    if (SUCCEEDED(initialized)) CoCreateInstance(&CLSID_MMDeviceEnumerator, NULL, CLSCTX_ALL,
                                                 &IID_IMMDeviceEnumerator, (void **)&enumerator);
    if (enumerator) {
        do {
            RouteInventory inventory = {.probe = probe, .by_app.scope = CALL_APP, .by_holder.scope = MIC_HOLDER};
            if (SUCCEEDED(visit_endpoints(enumerator, eCapture, collect_holders, &inventory))
                && SUCCEEDED(visit_endpoints(enumerator, eRender, collect_render, &inventory))) {
                Route *chosen = inventory.by_holder.count ? &inventory.by_holder : &inventory.by_app;
                AcquireSRWLockExclusive(&probe->lock);
                clear_route(&probe->latest);
                if (chosen->count) probe->latest = *chosen;
                *chosen = (Route){0};
                ReleaseSRWLockExclusive(&probe->lock);
            }
            clear_route(&inventory.by_holder);
            clear_route(&inventory.by_app);
            SetEvent(probe->ready);
        } while (WaitForSingleObject(probe->stop, 1500) == WAIT_TIMEOUT);
        IMMDeviceEnumerator_Release(enumerator);
    }
    SetEvent(probe->ready);
    if (SUCCEEDED(initialized)) CoUninitialize();
    return 0;
}

static bool keep_current_route(const Route *preferred, const Route *current) {
    if (preferred->scope == ALL_OUTPUTS) return true;
    if (current->scope != MIC_HOLDER || preferred->scope != CALL_APP) return false;
    for (unsigned i = 0; i < current->count; ++i) {
        if (!route_contains(preferred, current->ids[i])) return false;
    }
    return true;
}

static void refresh_meeting_outputs(IMMDeviceEnumerator *enumerator, Output **outputs, RouteProbe *probe,
                                    RouteScope *scope, OutputTail *tail, int64_t written, int64_t elapsed) {
    // Release the probe lock before opening any audio clients.
    Route preferred = {0};
    if (probe) {
        AcquireSRWLockShared(&probe->lock);
        preferred.scope = probe->latest.scope;
        for (unsigned i = 0; i < probe->latest.count; ++i) {
            const wchar_t *id = probe->latest.ids[i];
            size_t size = (wcslen(id) + 1) * sizeof(*id);
            wchar_t *copy = CoTaskMemAlloc(size);
            if (!copy) {
                clear_route(&preferred);
                break;
            }
            memcpy(copy, id, size);
            preferred.ids[preferred.count++] = copy;
        }
        ReleaseSRWLockShared(&probe->lock);
    }
    Route current = {.scope = *scope};
    for (Output *out = *outputs; out && current.count < ARRAYSIZE(current.ids); out = out->next) {
        if (out->input.started) current.ids[current.count++] = out->id;
    }
    if (current.scope != ALL_OUTPUTS && !current.count) current.scope = ALL_OUTPUTS;
    const Route *wanted = keep_current_route(&preferred, &current) ? &current : &preferred;
    tail->written = written;
    tail->cutover = elapsed;
    if (refresh_outputs(enumerator, outputs, wanted, tail)) {
        *scope = wanted->scope;
    } else if (wanted->scope != ALL_OUTPUTS && current.scope == ALL_OUTPUTS) {
        // Fall back only when there is no working call route to keep.
        *scope = ALL_OUTPUTS;
        refresh_outputs(enumerator, outputs, &(Route){0}, tail);
    }
    clear_route(&preferred);
}

static void read_output_choice(const wchar_t *path, OutputChoice *choice) {
    if (!path) return;
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    // The engine publishes this file by replacement. Retain the last complete choice on a read failure.
    if (file == INVALID_HANDLE_VALUE) return;
    char raw[8193];
    DWORD bytes = 0;
    BOOL ok = ReadFile(file, raw, sizeof(raw) - 1, &bytes, NULL);
    CloseHandle(file);
    if (!ok || bytes < 4 || (raw[0] != '0' && raw[0] != '1') || raw[1] != '\n' || raw[bytes - 1] != '\n') return;
    const char *separator = memchr(raw + 2, '\n', bytes - 2);
    if (!separator || separator == raw + bytes - 1) return;
    int length = (int)(separator - raw - 2);
    OutputChoice next = {.enabled = raw[0] == '1'};
    if (length) {
        int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, raw + 2, length,
                                        next.id, ARRAYSIZE(next.id) - 1);
        if (!count || memchr(raw + 2, '\0', length)) return;
    }
    *choice = next;
}

struct AppActivation {
    IActivateAudioInterfaceCompletionHandler handler;
    LONG references;
    HANDLE ready;
    IAudioClient *client;
    int64_t deadline;
    // AUDIOCLIENT_ACTIVATION_PARAMS with PROCESS_LOOPBACK on the wire.
    // The MinGW headers shipped with Zig do not define this payload.
    struct { DWORD type, pid, mode; } parameters;
};

static ULONG STDMETHODCALLTYPE activation_add_ref(IActivateAudioInterfaceCompletionHandler *handler) {
    return (ULONG)InterlockedIncrement(&((AppActivation *)handler)->references);
}

static ULONG STDMETHODCALLTYPE activation_release(IActivateAudioInterfaceCompletionHandler *handler) {
    AppActivation *activation = (AppActivation *)handler;
    ULONG references = (ULONG)InterlockedDecrement(&activation->references);
    if (!references) {
        if (activation->client) IAudioClient_Release(activation->client);
        CloseHandle(activation->ready);
        free(activation);
    }
    return references;
}

static HRESULT STDMETHODCALLTYPE activation_query(IActivateAudioInterfaceCompletionHandler *handler,
                                                  REFIID iid, void **object) {
    *object = NULL;
    if (!IsEqualIID(iid, &IID_IUnknown) && !IsEqualIID(iid, &IID_IActivateAudioInterfaceCompletionHandler) &&
        !IsEqualIID(iid, &IID_IAgileObject)) return E_NOINTERFACE;
    *object = handler;
    activation_add_ref(handler);
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE activation_completed(IActivateAudioInterfaceCompletionHandler *handler,
                                                      IActivateAudioInterfaceAsyncOperation *operation) {
    AppActivation *activation = (AppActivation *)handler;
    HRESULT activated = E_FAIL;
    IUnknown *client = NULL;
    if (SUCCEEDED(IActivateAudioInterfaceAsyncOperation_GetActivateResult(operation, &activated, &client)) &&
        SUCCEEDED(activated) && client)
        IUnknown_QueryInterface(client, &IID_IAudioClient, (void **)&activation->client);
    if (client) IUnknown_Release(client);
    SetEvent(activation->ready);
    return S_OK;
}

static IActivateAudioInterfaceCompletionHandlerVtbl activation_methods = {
    .QueryInterface = activation_query, .AddRef = activation_add_ref, .Release = activation_release,
    .ActivateCompleted = activation_completed,
};

static void cancel_app_activation(Output *output) {
    if (output->operation) IActivateAudioInterfaceAsyncOperation_Release(output->operation);
    if (output->activation) activation_release(&output->activation->handler);
    output->operation = NULL;
    output->activation = NULL;
}

static void start_app_activation(Output *output, AppActivator activate, int64_t elapsed) {
    // Keep the microphone and recording clock moving while WASAPI starts.
    output->app_retry_at = elapsed + CAPTURE_RATE;
    AppActivation *activation = calloc(1, sizeof(*activation));
    if (!activation) return;
    activation->handler.lpVtbl = &activation_methods;
    activation->deadline = elapsed + APP_ACTIVATION_TIMEOUT;
    activation->references = 1;
    activation->ready = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (!activation->ready) {
        free(activation);
        return;
    }
    activation->parameters.type = 1;  // AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
    activation->parameters.pid = output->pid;
    activation->parameters.mode = 0;  // PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE
    PROPVARIANT parameters = {.vt = VT_BLOB, .blob = {
        .cbSize = sizeof(activation->parameters), .pBlobData = (BYTE *)&activation->parameters,
    }};
    output->activation = activation;
    if (FAILED(activate(L"VAD\\Process_Loopback", &IID_IAudioClient, &parameters,
                        &activation->handler, &output->operation))) cancel_app_activation(output);
}

static bool app_process_alive(const Output *output) {
    return output->process && WaitForSingleObject(output->process, 0) == WAIT_TIMEOUT;
}

static void finish_app_activation(Output *output, int64_t elapsed) {
    AppActivation *activation = output->activation;
    if (!activation) return;
    bool alive = app_process_alive(output);
    if (alive && WaitForSingleObject(activation->ready, 0) != WAIT_OBJECT_0) {
        if (elapsed < activation->deadline) return;
        ++output->app_activation_timeouts;
        cancel_app_activation(output);
        output->app_retry_at = elapsed + CAPTURE_RATE;
        return;
    }
    if (alive) {
        Input *input = &output->input;
        input->client = activation->client;
        activation->client = NULL;
        if (input->client && !output->packet_event) output->packet_event = CreateEventW(NULL, FALSE, FALSE, NULL);
        // The Windows virtual loopback endpoint takes ordinary stereo PCM.
        unsigned rate = 48000;
        HRESULT opened = input->client && output->packet_event
            ? initialize_input(input, AUDCLNT_STREAMFLAGS_LOOPBACK, rate, 2, output->packet_event) : E_FAIL;
        if (opened == AUDCLNT_E_UNSUPPORTED_FORMAT) {
            rate = 44100;
            opened = initialize_input(input, AUDCLNT_STREAMFLAGS_LOOPBACK, rate, 2, output->packet_event);
        }
        if (SUCCEEDED(opened) && SUCCEEDED(start_input(input))) {
            input->app_pcm = (AppPCM){.rate = rate};
            input->timeline.has_packet = false;
            output->first_frame = elapsed;
            output->app_activation_timeouts = 0;
        } else close_input(input);
    }
    cancel_app_activation(output);
    output->app_retry_at = elapsed + CAPTURE_RATE;
}

static Output *new_app_output(AppProcess *app, const wchar_t *id, int64_t elapsed) {
    DWORD pid = app->entry.th32ProcessID;
    uint64_t started = app_process_started(app);
    if (!started) return NULL;
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid);
    if (!process) return NULL;
    wchar_t path[4096];
    DWORD capacity = ARRAYSIZE(path);
    if (process_started(process) != started || !QueryFullProcessImageNameW(process, 0, path, &capacity)) {
        CloseHandle(process);
        return NULL;
    }
    const wchar_t *base = wcsrchr(path, L'\\');
    if (!same_executable(base ? base + 1 : path, id)) {
        CloseHandle(process);
        return NULL;
    }
    Output *output = calloc(1, sizeof(*output));
    if (!output) {
        CloseHandle(process);
        return NULL;
    }
    output->pid = pid;
    output->process = process;
    output->first_frame = elapsed;
    output->app_retry_at = elapsed;
    size_t bytes = (wcslen(id) + 1) * sizeof(*id);
    output->id = CoTaskMemAlloc(bytes);
    if (!output->id) {
        free_output(output);
        return NULL;
    }
    memcpy(output->id, id, bytes);
    return output;
}

static void refresh_app_outputs(Output **outputs, OutputTail *tail, const wchar_t *id, AppActivator activate) {
    AppProcesses apps = {0};
    bool listed = activate && read_app_processes(&apps);
    unsigned tracked = 0;
    for (Output **cursor = outputs; *cursor;) {
        Output *out = *cursor;
        AppProcess *process = listed ? find_app_process(&apps, out->pid) : NULL;
        bool still_root = !listed || (process && app_root(&apps, process) == process);
        if (out->pid && activate && same_executable(out->id, id) && app_process_alive(out) && still_root) {
            ++tracked;
            cursor = &out->next;
        } else retire_output(cursor, tail);
    }
    for (size_t i = 0; listed && i < apps.count && tracked < MAX_MEETING_OUTPUTS; ++i) {
        AppProcess *app = &apps.processes[i];
        if (!same_executable(app->entry.szExeFile, id) || !capturable_app(app) || app_root(&apps, app) != app)
            continue;
        Output *out = *outputs;
        while (out && out->pid != app->entry.th32ProcessID) out = out->next;
        if (out) continue;
        out = new_app_output(app, id, tail->cutover);
        if (out) {
            out->next = *outputs;
            *outputs = out;
            ++tracked;
        }
    }
    free(apps.processes);
    for (Output *out = *outputs; out; out = out->next)
        if (!out->input.started && !out->activation && out->app_activation_timeouts < MAX_APP_ACTIVATION_TIMEOUTS
                && tail->cutover >= out->app_retry_at)
            start_app_activation(out, activate, tail->cutover);
}

static void apply_meeting_output_choice(IMMDeviceEnumerator *enumerator, Output **outputs, RouteProbe *probe,
                                        RouteScope *scope, OutputTail *tail, int64_t written, int64_t elapsed,
                                        const OutputChoice *choice, AppActivator activate) {
    tail->written = written;
    tail->cutover = elapsed;
    if (choice->enabled && !wcsncmp(choice->id, L"app:", 4)) {
        *scope = SELECTED_APP;
        refresh_app_outputs(outputs, tail, choice->id + 4, activate);
        return;
    }
    if (*scope == SELECTED_APP) {
        while (*outputs) retire_output(outputs, tail);
        *scope = ALL_OUTPUTS;
    }
    if (!choice->enabled) {
        if (*scope == SELECTED_OUTPUT) *scope = ALL_OUTPUTS;
        refresh_meeting_outputs(enumerator, outputs, probe, scope, tail, written, elapsed);
        return;
    }
    Route route = {0};
    if (choice->id[0]) {
        route = (Route){.scope = SELECTED_OUTPUT, .count = 1, .ids = {choice->id}};
        // Drop other routes even if enumerating or opening the selected endpoint fails.
        for (Output **cursor = outputs; *cursor;) {
            if (route_contains(&route, (*cursor)->id)) cursor = &(*cursor)->next;
            else retire_output(cursor, tail);
        }
    }
    *scope = route.scope;
    refresh_outputs(enumerator, outputs, &route, tail);
}

static bool meeting_output_available(const Output *outputs, bool scoped_app) {
    for (const Output *out = outputs; out; out = out->next) {
        if (out->input.started || (scoped_app && out->activation)) return true;
    }
    // A selected app that is not running plays no audio until it returns.
    return scoped_app && !outputs;
}

static HRESULT capture(IMMDeviceEnumerator *enumerator, bool loopback, bool dual, int64_t limit, HANDLE control,
                       bool write_clock, const wchar_t *microphone, bool meeting, RouteProbe *probe, bool dictation,
                       const wchar_t *output_settings) {
    Input mic = {0}, system = {0};
    RecordingInput record_mic = {.input = &mic, .id = microphone, .check_at = CAPTURE_RATE};
    RecordingInput record_system = {.input = &system, .loopback = true, .check_at = CAPTURE_RATE};
    Output *outputs = NULL;
    OutputTail tail = {0};
    RouteScope route_scope = ALL_OUTPUTS;
    OutputChoice output_choice = {0};
    AppActivator app_activator = meeting && output_settings ? process_loopback_api() : NULL;
    bool meeting_system_available = false;
    bool dictation_bluetooth = false;
    HRESULT result = dictation ? open_input(enumerator, &mic, false, microphone, NULL, &dictation_bluetooth) : S_OK;

    LARGE_INTEGER frequency;
    if (!QueryPerformanceFrequency(&frequency)) result = E_FAIL;
    int64_t start = 0;
    if (SUCCEEDED(result)) {
        start = tick_time(frequency.QuadPart);
        if (meeting) {
            open_recording_input(enumerator, &record_mic);
            read_output_choice(output_settings, &output_choice);
            apply_meeting_output_choice(enumerator, &outputs, probe, &route_scope, &tail, 0, 0, &output_choice, app_activator);
            meeting_system_available = meeting_output_available(outputs, route_scope == SELECTED_APP && app_activator);
            if (!mic.started) set_input_unavailable(&record_mic, true);
            if (!meeting_system_available) report_audio_status(true, false);
            if (!meeting_system_available && !mic.started && (route_scope != SELECTED_APP || !app_activator))
                result = AUDCLNT_E_DEVICE_INVALIDATED;
        } else if (!dictation) {
            // A working source can record while the other retries on the same clock.
            HRESULT mic_result = loopback ? S_OK : open_recording_input(enumerator, &record_mic);
            HRESULT system_result = dual || loopback ? open_recording_input(enumerator, &record_system) : S_OK;
            if (FAILED(mic_result)) set_input_unavailable(&record_mic, true);
            if (FAILED(system_result)) set_input_unavailable(&record_system, true);
            if (!mic.started && !system.started) result = FAILED(mic_result) ? mic_result : system_result;
        } else {
            result = start_input(&mic);
            if (SUCCEEDED(result) && dictation_bluetooth) {
                fprintf(stderr, "jaro-audio-source mic bluetooth\n");
                fflush(stderr);
            }
        }
    }
    if (SUCCEEDED(result) && write_clock && (fwrite(&start, sizeof(start), 1, stdout) != 1 || fflush(stdout)))
        result = E_FAIL;

    int64_t written = 0;
    int64_t refresh_at = CAPTURE_RATE;
    while (SUCCEEDED(result) && written < limit) {
        int64_t elapsed = capture_frame(tick_time(frequency.QuadPart) - start);
        bool stopping = WaitForSingleObject(control, 0) == WAIT_OBJECT_0;
        if (stopping && elapsed < limit) limit = elapsed;
        bool finishing = stopping || elapsed >= limit;
        if (!meeting && !dictation) {
            if (!loopback) read_recording_input(enumerator, &record_mic, written, start, elapsed, finishing);
            if (loopback || dual) read_recording_input(enumerator, &record_system, written, start, elapsed, finishing);
        } else if (meeting) {
            read_recording_input(enumerator, &record_mic, written, start, elapsed, finishing);
            for (Output *out = outputs; out; out = out->next) {
                if (out->pid) {
                    finish_app_activation(out, elapsed);
                    if (out->input.started && !app_process_alive(out)) close_input(&out->input);
                }
                int64_t first = out->first_frame > written ? out->first_frame : written;
                if (FAILED(read_input(&out->input, first, start, elapsed, finishing ? WATCH_NONE : WATCH_LOOPBACK))) {
                    close_input(&out->input);
                    out->app_retry_at = elapsed + CAPTURE_RATE;
                }
            }
            if (elapsed >= refresh_at && elapsed < limit) {
                read_output_choice(output_settings, &output_choice);
                apply_meeting_output_choice(enumerator, &outputs, probe, &route_scope, &tail, written, elapsed,
                                            &output_choice, app_activator);
                refresh_at = elapsed + CAPTURE_RATE;
            }
            bool system_available = meeting_output_available(outputs, route_scope == SELECTED_APP && app_activator);
            if (system_available != meeting_system_available) {
                report_audio_status(true, system_available);
                meeting_system_available = system_available;
            }
        } else {
            result = read_input(&mic, written, start, elapsed, WATCH_NONE);
        }
        if (FAILED(result)) break;
        // Let both devices deliver packets before filling gaps with silence.
        int64_t target = elapsed - CAPTURE_LAG;
        if (dictation) {
            // Only commit through the last actual packet so a stalled microphone
            // cannot look like continuous input to the dictation watchdog.
            target = mic.timeline.through < elapsed ? mic.timeline.through : elapsed;
            if (stopping && target < limit) limit = target;
        }
        if (target > limit) target = limit;
        if (!write_frames(&mic, meeting ? NULL : &system, outputs, &tail, &written, target, loopback, dual)) break;
        if (written < limit) Sleep(5);
    }
    close_input(&system);
    close_input(&mic);
    CoTaskMemFree(record_mic.current);
    CoTaskMemFree(record_system.current);
    while (outputs) {
        Output *next = outputs->next;
        free_output(outputs);
        outputs = next;
    }
    return result;
}

static void close_route_probe(RouteProbe *probe, HANDLE worker) {
    if (!probe) return;
    if (worker) {
        SetEvent(probe->stop);
        DWORD stopped = WaitForSingleObject(worker, 250);
        CloseHandle(worker);
        // If a driver is stuck, leave its storage valid until the helper exits.
        if (stopped != WAIT_OBJECT_0) return;
    }
    if (probe->stop) CloseHandle(probe->stop);
    if (probe->ready) CloseHandle(probe->ready);
    clear_route(&probe->latest);
    free(probe);
}

static RouteProbe *start_route_probe(int count, wchar_t **binaries, HANDLE *worker) {
    RouteProbe *probe = calloc(1, sizeof(*probe));
    if (!probe) return NULL;
    probe->binaries_count = count;
    probe->binaries = binaries;
    InitializeSRWLock(&probe->lock);
    probe->stop = CreateEventW(NULL, TRUE, FALSE, NULL);
    probe->ready = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (probe->stop && probe->ready) *worker = CreateThread(NULL, 0, watch_route, probe, 0, NULL);
    if (!*worker) {
        close_route_probe(probe, NULL);
        return NULL;
    }
    WaitForSingleObject(probe->ready, 350);
    return probe;
}

int wmain(int argc, wchar_t **argv) {
    if (argc < 2) return 2;
    if (!wcscmp(argv[1], L"browser-pages")) {
        if (_setmode(_fileno(stdout), _O_BINARY) < 0) return 2;
        return jaro_browser_pages(argc - 2, argv + 2);
    }
    if (argc == 4 && !wcscmp(argv[1], L"foreground-page")) {
        if (_setmode(_fileno(stdout), _O_BINARY) < 0) return 2;
        return jaro_foreground_page(argv[2], argv[3]);
    }
    bool list = argc == 2 && wcscmp(argv[1], L"microphones") == 0;
    bool list_outputs = argc == 2 && wcscmp(argv[1], L"outputs") == 0;
    bool list_apps = argc == 2 && wcscmp(argv[1], L"playing-apps") == 0;
    bool users = argc == 2 && wcscmp(argv[1], L"microphone-users") == 0;
    bool playback = argc == 2 && wcscmp(argv[1], L"playback-users") == 0;
    bool dictation = wcscmp(argv[1], L"dictation") == 0;
    bool mic = dictation || wcscmp(argv[1], L"mic") == 0;
    bool loopback = wcscmp(argv[1], L"system") == 0;
    bool meeting = wcscmp(argv[1], L"meeting") == 0;
    bool dual = meeting || wcscmp(argv[1], L"both") == 0;
    int meeting_arg = 3;
    const wchar_t *output_settings = NULL;
    if (meeting && argc >= 5 && !wcscmp(argv[3], L"output-settings") && argv[4][0]) {
        output_settings = argv[4];
        meeting_arg = 5;
    }
    bool call = meeting && argc >= meeting_arg + 2 && argc <= meeting_arg + 13 &&
        wcscmp(argv[meeting_arg], L"call") == 0;
    bool clock = !dictation && !meeting && argc >= 4 && wcscmp(argv[3], L"clock") == 0;
    int device_arg = clock ? 4 : 3;
    const wchar_t *microphone = !meeting && (mic || dual) && argc == device_arg + 2 &&
        wcscmp(argv[device_arg], L"device") == 0 && argv[device_arg + 1][0] ? argv[device_arg + 1] : NULL;
    long seconds = 0;
    if (!list && !list_outputs && !list_apps && !users && !playback) {
        if ((!mic && !loopback && !dual) ||
            (argc != 3 && !(meeting ? argc == meeting_arg || call : microphone || (clock && argc == 4)))) return 2;
        wchar_t *end;
        seconds = wcstol(argv[2], &end, 10);
        if (*end || seconds < 1 || seconds > MAX_SECONDS) return 2;
    }
    if (_setmode(_fileno(stdout), _O_BINARY) < 0) return 2;
    HRESULT result = CoInitializeEx(NULL, COINIT_MULTITHREADED);
    if (SUCCEEDED(result)) {
        IMMDeviceEnumerator *enumerator = NULL;
        result = CoCreateInstance(&CLSID_MMDeviceEnumerator, NULL, CLSCTX_ALL,
                                  &IID_IMMDeviceEnumerator, (void **)&enumerator);
        if (SUCCEEDED(result)) {
            if (list || list_outputs) {
                result = list_audio_devices(enumerator, list ? eCapture : eRender);
            } else if (list_apps) {
                result = list_playing_apps(enumerator);
            } else if (users || playback) {
                result = visit_endpoints(enumerator, playback ? eRender : eCapture, report_endpoint_users, NULL);
                if (fflush(stdout) == EOF) result = E_FAIL;
            } else {
                HANDLE control = CreateThread(NULL, 0, wait_for_stop, GetStdHandle(STD_INPUT_HANDLE), 0, NULL);
                if (control) {
                    HANDLE route_worker = NULL;
                    RouteProbe *probe = call ? start_route_probe(argc - meeting_arg - 1, argv + meeting_arg + 1, &route_worker) : NULL;
                    result = capture(enumerator, loopback, dual, (int64_t)seconds * CAPTURE_RATE, control,
                                     dictation || clock, microphone, meeting, probe, dictation, output_settings);
                    close_route_probe(probe, route_worker);
                    CancelSynchronousIo(control);
                    CloseHandle(control);
                } else {
                    result = HRESULT_FROM_WIN32(GetLastError());
                }
            }
            IMMDeviceEnumerator_Release(enumerator);
        }
        CoUninitialize();
    }
    if (FAILED(result)) fprintf(stderr, "WASAPI capture failed (0x%08lx).\n", (unsigned long)(uint32_t)result);
    return FAILED(result) ? 1 : 0;
}
