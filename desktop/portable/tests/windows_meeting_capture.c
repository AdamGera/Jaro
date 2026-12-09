#undef NDEBUG
#define wmain capture_main
#include "../windows_capture.c"
#undef wmain

#include <assert.h>

typedef struct {
    IMMDevice device;
    IAudioClient client;
    IPropertyStore properties;
    const wchar_t *id;
    const wchar_t *enumerator_name;
    const wchar_t *friendly_name;
    HRESULT start_result;
    unsigned open_count, stop_count;
} FixtureEndpoint;

static HRESULT packet_status = S_OK;
static unsigned invalidate_after;
static UINT32 buffered_frames, following_frames;
static bool empty_delivery;
static int16_t *packet_samples, *following_samples;

static HRESULT STDMETHODCALLTYPE next_packet(IAudioCaptureClient *capture, UINT32 *frames) {
    (void)capture;
    *frames = buffered_frames;
    if (invalidate_after && --invalidate_after == 0) return AUDCLNT_E_DEVICE_INVALIDATED;
    return packet_status;
}

static HRESULT STDMETHODCALLTYPE get_packet(IAudioCaptureClient *capture, BYTE **data, UINT32 *frames, DWORD *flags,
                                            UINT64 *position, UINT64 *clock) {
    (void)capture;
    *data = (BYTE *)packet_samples;
    *frames = empty_delivery ? 0 : buffered_frames;
    *flags = packet_samples ? 0 : AUDCLNT_BUFFERFLAGS_SILENT;
    *position = *clock = 0;
    buffered_frames = following_frames;
    following_frames = 0;
    if (following_samples) {
        packet_samples = following_samples;
        following_samples = NULL;
    }
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE release_packet(IAudioCaptureClient *capture, UINT32 frames) {
    (void)capture; (void)frames;
    return S_OK;
}

static ULONG STDMETHODCALLTYPE release_capture(IAudioCaptureClient *capture) {
    (void)capture;
    return 1;
}

static IAudioCaptureClientVtbl capture_methods = {
    .GetNextPacketSize = next_packet, .Release = release_capture,
    .GetBuffer = get_packet, .ReleaseBuffer = release_packet,
};
static IAudioCaptureClient packet_source = {&capture_methods};
static bool reject_48k;

static HRESULT STDMETHODCALLTYPE initialize(IAudioClient *client, AUDCLNT_SHAREMODE mode, DWORD flags,
                                            REFERENCE_TIME duration, REFERENCE_TIME period,
                                            const WAVEFORMATEX *format, LPCGUID guid) {
    (void)client; (void)mode; (void)flags; (void)duration; (void)period; (void)guid;
    if (reject_48k && format->nSamplesPerSec == 48000) return AUDCLNT_E_UNSUPPORTED_FORMAT;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE get_service(IAudioClient *client, REFIID iid, void **service) {
    (void)client; (void)iid;
    *service = &packet_source;
    return S_OK;
}

static ULONG STDMETHODCALLTYPE release_client(IAudioClient *client) {
    (void)client;
    return 1;
}

static HRESULT STDMETHODCALLTYPE query_client(IAudioClient *client, REFIID iid, void **value) {
    *value = NULL;
    if (!IsEqualIID(iid, &IID_IAudioClient)) return E_NOINTERFACE;
    *value = client;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE set_client_event(IAudioClient *client, HANDLE event) {
    (void)client;
    assert(event);
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE start_client(IAudioClient *client) {
    return CONTAINING_RECORD(client, FixtureEndpoint, client)->start_result;
}

static HRESULT STDMETHODCALLTYPE stop_client(IAudioClient *client) {
    ++CONTAINING_RECORD(client, FixtureEndpoint, client)->stop_count;
    return S_OK;
}

static IAudioClientVtbl client_methods = {
    .Initialize = initialize, .GetService = get_service, .Release = release_client,
    .Start = start_client, .Stop = stop_client, .QueryInterface = query_client, .SetEventHandle = set_client_event,
};

static HRESULT STDMETHODCALLTYPE activate(IMMDevice *device, REFIID iid, DWORD context,
                                           PROPVARIANT *options, void **value) {
    (void)iid; (void)context; (void)options;
    FixtureEndpoint *endpoint = CONTAINING_RECORD(device, FixtureEndpoint, device);
    ++endpoint->open_count;
    *value = &endpoint->client;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE device_id(IMMDevice *device, LPWSTR *id) {
    const wchar_t *value = CONTAINING_RECORD(device, FixtureEndpoint, device)->id;
    size_t size = (wcslen(value) + 1) * sizeof(*value);
    *id = CoTaskMemAlloc(size);
    if (!*id) return E_OUTOFMEMORY;
    memcpy(*id, value, size);
    return S_OK;
}

static ULONG STDMETHODCALLTYPE release_device(IMMDevice *device) {
    (void)device;
    return 1;
}

static HRESULT STDMETHODCALLTYPE device_state(IMMDevice *device, DWORD *state) {
    (void)device;
    *state = DEVICE_STATE_ACTIVE;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE endpoint_flow(IMMEndpoint *endpoint, EDataFlow *flow) {
    (void)endpoint;
    *flow = eCapture;
    return S_OK;
}

static ULONG STDMETHODCALLTYPE release_endpoint(IMMEndpoint *endpoint) {
    (void)endpoint;
    return 1;
}

static IMMEndpointVtbl endpoint_methods = {.GetDataFlow = endpoint_flow, .Release = release_endpoint};
static IMMEndpoint microphone_endpoint = {&endpoint_methods};

static HRESULT STDMETHODCALLTYPE device_query(IMMDevice *device, REFIID iid, void **value) {
    (void)device;
    if (!IsEqualGUID(iid, &IID_IMMEndpoint)) return E_NOINTERFACE;
    *value = &microphone_endpoint;
    return S_OK;
}

static ULONG STDMETHODCALLTYPE release_properties(IPropertyStore *store) {
    (void)store;
    return 1;
}

static HRESULT STDMETHODCALLTYPE property_value(IPropertyStore *store, REFPROPERTYKEY key, PROPVARIANT *value) {
    FixtureEndpoint *endpoint = CONTAINING_RECORD(store, FixtureEndpoint, properties);
    const wchar_t *text = NULL;
    if (IsEqualGUID(&key->fmtid, &JARO_PKEY_DEVICE_ENUMERATOR.fmtid) && key->pid == JARO_PKEY_DEVICE_ENUMERATOR.pid)
        text = endpoint->enumerator_name;
    else if (IsEqualGUID(&key->fmtid, &PKEY_Device_FriendlyName.fmtid) && key->pid == PKEY_Device_FriendlyName.pid)
        text = endpoint->friendly_name;
    if (!text) return E_FAIL;
    size_t bytes = (wcslen(text) + 1) * sizeof(*text);
    wchar_t *copy = CoTaskMemAlloc(bytes);
    if (!copy) return E_OUTOFMEMORY;
    memcpy(copy, text, bytes);
    value->vt = VT_LPWSTR;
    value->pwszVal = copy;
    return S_OK;
}

static IPropertyStoreVtbl property_methods = {
    .Release = release_properties, .GetValue = property_value,
};

static HRESULT STDMETHODCALLTYPE open_property_store(IMMDevice *device, DWORD access, IPropertyStore **store) {
    (void)access;
    FixtureEndpoint *endpoint = CONTAINING_RECORD(device, FixtureEndpoint, device);
    if (!endpoint->enumerator_name && !endpoint->friendly_name) return E_NOTIMPL;
    endpoint->properties.lpVtbl = &property_methods;
    *store = &endpoint->properties;
    return S_OK;
}

static IMMDeviceVtbl device_methods = {
    .Activate = activate, .OpenPropertyStore = open_property_store, .GetId = device_id,
    .Release = release_device, .GetState = device_state, .QueryInterface = device_query,
};
static FixtureEndpoint internal = {.device = {&device_methods}, .client = {&client_methods}, .id = L"Internal", .start_result = E_ACCESSDENIED};
static FixtureEndpoint headset = {.device = {&device_methods}, .client = {&client_methods}, .id = L"Headset", .start_result = E_ACCESSDENIED};
static FixtureEndpoint playback = {.device = {&device_methods}, .client = {&client_methods}, .id = L"Playback", .start_result = S_OK};
static FixtureEndpoint headset_output = {.device = {&device_methods}, .client = {&client_methods}, .id = L"Headset output", .start_result = S_OK};
static FixtureEndpoint unrelated_output = {.device = {&device_methods}, .client = {&client_methods}, .id = L"Unrelated output", .start_result = S_OK};
static FixtureEndpoint *default_mic = &internal;
static FixtureEndpoint *default_output = &playback;
static FixtureEndpoint *render_endpoints[] = {&playback, &headset_output, &unrelated_output};
static UINT render_count = 1;

static HRESULT STDMETHODCALLTYPE endpoint_count(IMMDeviceCollection *collection, UINT *count) {
    (void)collection;
    *count = render_count;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE endpoint_item(IMMDeviceCollection *collection, UINT index, IMMDevice **device) {
    (void)collection;
    assert(index < render_count);
    *device = &render_endpoints[index]->device;
    return S_OK;
}

static ULONG STDMETHODCALLTYPE release_collection(IMMDeviceCollection *collection) {
    (void)collection;
    return 1;
}

static IMMDeviceCollectionVtbl collection_methods = {
    .GetCount = endpoint_count, .Item = endpoint_item, .Release = release_collection,
};
static IMMDeviceCollection endpoints = {&collection_methods};

static HRESULT STDMETHODCALLTYPE enum_endpoints(IMMDeviceEnumerator *enumerator, EDataFlow flow, DWORD mask,
                                                IMMDeviceCollection **collection) {
    (void)enumerator; (void)mask;
    assert(flow == eRender);
    *collection = &endpoints;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE default_endpoint(IMMDeviceEnumerator *enumerator, EDataFlow direction,
                                                  ERole role, IMMDevice **device) {
    (void)enumerator;
    assert(role == eMultimedia);
    if (direction == eCapture && !default_mic) return E_NOTFOUND;
    *device = direction == eCapture ? &default_mic->device : &default_output->device;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE get_endpoint(IMMDeviceEnumerator *enumerator, LPCWSTR id, IMMDevice **device) {
    (void)enumerator;
    FixtureEndpoint *known[] = {&internal, &headset, &playback, &headset_output};
    for (size_t index = 0; index < ARRAYSIZE(known); ++index) {
        if (!wcscmp(id, known[index]->id)) {
            *device = &known[index]->device;
            return S_OK;
        }
    }
    return E_NOTFOUND;
}

static IMMDeviceEnumeratorVtbl enumerator_methods = {
    .EnumAudioEndpoints = enum_endpoints, .GetDefaultAudioEndpoint = default_endpoint, .GetDevice = get_endpoint,
};

int jaro_browser_pages(int count, wchar_t **binaries) {
    (void)count; (void)binaries;
    return 0;
}

int jaro_foreground_page(const wchar_t *window, const wchar_t *process) {
    (void)window; (void)process;
    return 0;
}

static void test_screen_input_reconnect(IMMDeviceEnumerator *enumerator) {
    Input mic = {0}, system = {0};
    RecordingInput screen_mic = {.input = &mic};
    RecordingInput screen_system = {.input = &system, .loopback = true};
    default_mic = &internal;
    assert(SUCCEEDED(open_recording_input(enumerator, &screen_mic)));
    assert(SUCCEEDED(open_recording_input(enumerator, &screen_system)));

    mic.timeline.samples[17] = 523;
    mic.timeline.has_packet = true;
    unsigned system_stops = playback.stop_count;
    packet_status = AUDCLNT_E_DEVICE_INVALIDATED;
    read_recording_input(enumerator, &screen_mic, 0, 0, 50, false);
    assert(!mic.started && capture_take(&mic.timeline, 17) == 523);
    packet_status = S_OK;
    read_recording_input(enumerator, &screen_system, 0, 0, 50, false);
    assert(system.started && playback.stop_count == system_stops);

    unsigned microphone_opens = internal.open_count;
    read_recording_input(enumerator, &screen_mic, 0, 0, 51, false);
    read_recording_input(enumerator, &screen_mic, 0, 0, 50 + CAPTURE_RATE, true);
    assert(!mic.started && internal.open_count == microphone_opens);
    read_recording_input(enumerator, &screen_mic, 0, 0, 50 + CAPTURE_RATE, false);
    assert(mic.started && !mic.timeline.has_packet && internal.open_count == microphone_opens + 1);
    assert(system.started && playback.stop_count == system_stops);
    close_input(&mic);
    close_input(&system);
    CoTaskMemFree(screen_mic.current);
    CoTaskMemFree(screen_system.current);
    puts("Windows screen audio held its playback stream open while the microphone reconnected.");
}

static void test_stalled_microphone_reopens(IMMDeviceEnumerator *enumerator) {
    Input mic = {0}, system = {0};
    RecordingInput record_mic = {.input = &mic, .id = internal.id};
    RecordingInput record_system = {.input = &system, .loopback = true};
    FILE *status = tmpfile();
    int saved_stderr = _dup(_fileno(stderr));
    assert(status && saved_stderr >= 0);
    assert(fflush(stderr) == 0 && _dup2(_fileno(status), _fileno(stderr)) == 0);
    default_mic = &internal;
    default_output = &playback;
    assert(SUCCEEDED(open_recording_input(enumerator, &record_mic)));
    assert(SUCCEEDED(open_recording_input(enumerator, &record_system)));
    unsigned mic_opens = internal.open_count, system_opens = playback.open_count;
    int64_t opened = 10 * CAPTURE_RATE;
    read_recording_input(enumerator, &record_mic, opened, 0, opened, false);
    read_recording_input(enumerator, &record_system, opened, 0, opened, false);
    assert(mic.started && system.started);

    int64_t silent_packet = opened + 3 * CAPTURE_RATE - 1;
    buffered_frames = OUTPUT_BLOCK;
    read_recording_input(enumerator, &record_mic, silent_packet - OUTPUT_BLOCK, 0, silent_packet, false);
    assert(mic.started && mic.timeline.has_packet);
    read_recording_input(enumerator, &record_mic, silent_packet, 0, silent_packet + 3 * CAPTURE_RATE - 1, false);
    assert(mic.started);
    int64_t stalled = silent_packet + 3 * CAPTURE_RATE;
    read_recording_input(enumerator, &record_mic, stalled, 0, stalled, true);
    assert(mic.started);
    read_recording_input(enumerator, &record_mic, stalled, 0, stalled, false);
    assert(!mic.started && internal.open_count == mic_opens);
    read_recording_input(enumerator, &record_system, stalled, 0, stalled, false);
    assert(system.started && playback.open_count == system_opens);

    int64_t reopened = stalled + CAPTURE_RATE;
    read_recording_input(enumerator, &record_mic, reopened, 0, reopened, false);
    assert(mic.started && internal.open_count == mic_opens + 1 && !mic.timeline.has_packet);
    assert(record_mic.first_frame == reopened);

    buffered_frames = OUTPUT_BLOCK;
    empty_delivery = true;
    read_recording_input(enumerator, &record_mic, reopened, 0, reopened + OUTPUT_BLOCK, false);
    empty_delivery = false;
    assert(mic.started && !mic.timeline.has_packet);
    int64_t still_stalled = reopened + MIC_PACKET_TIMEOUT;
    read_recording_input(enumerator, &record_mic, still_stalled, 0, still_stalled, false);
    assert(!mic.started && internal.open_count == mic_opens + 1);
    int64_t recovered = still_stalled + CAPTURE_RATE;
    read_recording_input(enumerator, &record_mic, recovered, 0, recovered, false);
    buffered_frames = OUTPUT_BLOCK;
    read_recording_input(enumerator, &record_mic, recovered, 0, recovered + OUTPUT_BLOCK, false);
    assert(mic.started && internal.open_count == mic_opens + 2 && mic.timeline.has_packet);

    assert(fflush(stderr) == 0 && _dup2(saved_stderr, _fileno(stderr)) == 0);
    _close(saved_stderr);
    rewind(status);
    char line[96];
    assert(fgets(line, sizeof(line), status) && strstr(line, "mic unavailable"));
    assert(fgets(line, sizeof(line), status) && strstr(line, "mic ready"));
    assert(!fgets(line, sizeof(line), status));
    fclose(status);
    close_input(&mic);
    close_input(&system);
    CoTaskMemFree(record_system.current);
    puts("The microphone warning stayed visible through a silent reopen and cleared on a received packet.");
}

static void test_session_audio_reconnect(IMMDeviceEnumerator *enumerator) {
    HANDLE control = CreateEventW(NULL, TRUE, FALSE, NULL);
    FILE *sink = fopen("NUL", "wb");
    int saved = _dup(_fileno(stdout));
    assert(control && sink && saved >= 0);
    assert(fflush(stdout) == 0 && _dup2(_fileno(sink), _fileno(stdout)) == 0);
    for (unsigned failed = 1; failed <= 2; ++failed) {
        unsigned mic_opens = internal.open_count, playback_opens = playback.open_count;
        invalidate_after = failed;
        assert(capture(enumerator, false, true, CAPTURE_RATE * 5 / 4, control, false, NULL, false, NULL, false, NULL) == S_OK);
        assert(internal.open_count == mic_opens + 1 + (failed == 1));
        assert(playback.open_count == playback_opens + 1 + (failed == 2));
    }
    assert(_dup2(saved, _fileno(stdout)) == 0);
    _close(saved);
    fclose(sink);
    CloseHandle(control);
    puts("Windows dual-source Sessions reconnected either input without reopening the other.");
}

static void test_bluetooth_microphone_detection(IMMDeviceEnumerator *enumerator) {
    Input mic = {0};
    bool bluetooth = true;
    default_mic = &internal;
    internal.enumerator_name = L"HDAUDIO";
    internal.friendly_name = L"Internal Microphone";
    assert(SUCCEEDED(open_input(enumerator, &mic, false, NULL, NULL, &bluetooth)));
    assert(!bluetooth);
    close_input(&mic);

    internal.enumerator_name = L"BTHHFENUM";
    internal.friendly_name = L"Office Headset";
    assert(SUCCEEDED(open_input(enumerator, &mic, false, NULL, NULL, &bluetooth)));
    assert(bluetooth);
    close_input(&mic);

    internal.enumerator_name = L"USB";
    internal.friendly_name = L"AirPods Hands-Free";
    assert(SUCCEEDED(open_input(enumerator, &mic, false, NULL, NULL, &bluetooth)));
    assert(bluetooth);
    close_input(&mic);

    internal.enumerator_name = NULL;
    internal.friendly_name = NULL;
    puts("Windows dictation Bluetooth microphone detection passed.");
}

static void test_silent_loopback_reopens(IMMDeviceEnumerator *enumerator) {
    Input mic = {0}, system = {0};
    RecordingInput source = {.input = &system, .loopback = true};
    default_mic = &internal;
    default_output = &playback;
    assert(SUCCEEDED(open_input(enumerator, &mic, false, NULL, NULL, NULL)));
    assert(SUCCEEDED(start_input(&mic)));
    assert(SUCCEEDED(open_recording_input(enumerator, &source)));
    unsigned mic_stops = internal.stop_count;
    unsigned system_opens = playback.open_count;
    const int64_t silence_limit = SYSTEM_SILENCE_SECONDS * CAPTURE_RATE;

    buffered_frames = (UINT32)silence_limit;
    read_recording_input(enumerator, &source, 0, 0, silence_limit, false);
    assert(system.started && !system.heard_audio);

    int16_t speech[OUTPUT_BLOCK] = {0};
    speech[OUTPUT_BLOCK - 1] = 1; // Even the quietest nonzero sample counts.
    packet_samples = speech;
    buffered_frames = OUTPUT_BLOCK;
    int64_t frame = silence_limit + OUTPUT_BLOCK;
    read_recording_input(enumerator, &source, frame - OUTPUT_BLOCK, 0, frame, false);
    assert(system.started && system.heard_audio);
    assert(capture_take(&system.timeline, frame - 1) == 1);

    packet_samples = NULL;
    frame += silence_limit;
    read_recording_input(enumerator, &source, frame, 0, frame, false);
    assert(system.started && system.silent_frames == 0); // A gap isn't received silence.

    buffered_frames = (UINT32)silence_limit;
    following_frames = OUTPUT_BLOCK;
    following_samples = speech;
    int64_t resumed = frame + silence_limit + OUTPUT_BLOCK;
    read_recording_input(enumerator, &source, resumed - OUTPUT_BLOCK, 0, resumed, false);
    assert(system.started && system.silent_frames == 0);
    assert(capture_take(&system.timeline, resumed - 1) == 1);
    packet_samples = NULL;
    frame = resumed;

    buffered_frames = (UINT32)silence_limit - 1;
    int64_t stalled = frame + silence_limit;
    read_recording_input(enumerator, &source, frame, 0, stalled - 1, false);
    assert(system.started);
    buffered_frames = 1;
    read_recording_input(enumerator, &source, stalled - 1, 0, stalled, true);
    assert(system.started && buffered_frames == 0); // Stop still drains the final packet.
    ++stalled;
    buffered_frames = 1;
    read_recording_input(enumerator, &source, stalled - 1, 0, stalled, false);
    assert(!system.started && source.unavailable && playback.open_count == system_opens);
    assert(mic.started && internal.stop_count == mic_stops);

    int64_t reopened = stalled + CAPTURE_RATE;
    read_recording_input(enumerator, &source, reopened - 1, 0, reopened, false);
    assert(system.started && !system.heard_audio && source.first_frame == reopened);
    assert(playback.open_count == system_opens + 1 && mic.started && internal.stop_count == mic_stops);

    buffered_frames = (UINT32)silence_limit;
    read_recording_input(enumerator, &source, reopened, 0, reopened + silence_limit, false);
    assert(system.started && playback.open_count == system_opens + 1);
    packet_samples = speech;
    buffered_frames = OUTPUT_BLOCK;
    frame = reopened + silence_limit + OUTPUT_BLOCK;
    read_recording_input(enumerator, &source, frame - OUTPUT_BLOCK, 0, frame, false);
    assert(capture_take(&system.timeline, frame - 1) == 1);
    packet_samples = NULL;

    close_input(&mic);
    close_input(&system);
    CoTaskMemFree(source.current);
    puts("Windows loopback reopens only after actual digital silence and preserves the microphone and timeline.");
}

static void test_app_loopback_silence() {
    Input input = {.app_pcm = {.rate = 48000}};
    const int16_t stereo[] = {1, -1, 0, 0};
    const UINT32 silence_limit = SYSTEM_SILENCE_SECONDS * input.app_pcm.rate;
    assert(!loopback_stalled(&input, NULL, silence_limit, false));
    assert(!loopback_stalled(&input, stereo, 2, false));
    assert(input.heard_audio && input.silent_frames == 1);
    assert(!loopback_stalled(&input, NULL, silence_limit - 2, false));
    assert(!loopback_stalled(&input, stereo, 2, false));
    assert(!loopback_stalled(&input, NULL, silence_limit - 2, false));
    assert(!loopback_stalled(&input, NULL, silence_limit - 1, true));
    assert(loopback_stalled(&input, NULL, 1, false));
}

static void test_session_starts_with_one_available_source(IMMDeviceEnumerator *enumerator) {
    HANDLE control = CreateEventW(NULL, TRUE, FALSE, NULL);
    assert(control);
    default_mic = &internal;
    default_output = &playback;

    unsigned playback_stops = playback.stop_count;
    internal.start_result = E_ACCESSDENIED;
    assert(capture(enumerator, false, true, 0, control, false, internal.id, false, NULL, false, NULL) == S_OK);
    assert(playback.stop_count == playback_stops + 1);
    assert(capture(enumerator, false, false, 0, control, false, internal.id, false, NULL, false, NULL) == E_ACCESSDENIED);

    playback.start_result = E_ACCESSDENIED;
    assert(capture(enumerator, false, true, 0, control, false, NULL, false, NULL, false, NULL) == E_ACCESSDENIED);
    assert(capture(enumerator, true, false, 0, control, false, NULL, false, NULL, false, NULL) == E_ACCESSDENIED);

    unsigned mic_stops = internal.stop_count;
    internal.start_result = S_OK;
    assert(capture(enumerator, false, true, 0, control, false, NULL, false, NULL, false, NULL) == S_OK);
    assert(internal.stop_count == mic_stops + 1);
    assert(capture(enumerator, false, false, 0, control, false, internal.id, false, NULL, true, NULL) == S_OK);
    assert(internal.stop_count == mic_stops + 2);
    playback.start_result = S_OK;

    CloseHandle(control);
    puts("Windows dual-source Sessions started with either input and failed cleanly when neither was available.");
}

static void test_meeting_audio_status(IMMDeviceEnumerator *enumerator) {
    HANDLE control = CreateEventW(NULL, TRUE, FALSE, NULL);
    FILE *sink = fopen("NUL", "wb"), *status = tmpfile();
    int saved_stdout = _dup(_fileno(stdout)), saved_stderr = _dup(_fileno(stderr));
    assert(control && sink && status && saved_stdout >= 0 && saved_stderr >= 0);
    assert(fflush(stdout) == 0 && _dup2(_fileno(sink), _fileno(stdout)) == 0);
    assert(fflush(stderr) == 0 && _dup2(_fileno(status), _fileno(stderr)) == 0);

    for (unsigned failed = 1; failed <= 2; ++failed) {
        unsigned mic_opens = internal.open_count, playback_opens = playback.open_count;
        invalidate_after = failed;
        assert(capture(enumerator, false, true, CAPTURE_RATE * 5 / 4, control, false, NULL, true, NULL, false, NULL) == S_OK);
        assert(internal.open_count == mic_opens + 1 + (failed == 1));
        assert(playback.open_count == playback_opens + 1 + (failed == 2));
    }
    default_mic = NULL;
    assert(capture(enumerator, false, true, 0, control, false, NULL, true, NULL, false, NULL) == S_OK);
    default_mic = &internal;

    assert(fflush(stderr) == 0 && _dup2(saved_stderr, _fileno(stderr)) == 0);
    assert(_dup2(saved_stdout, _fileno(stdout)) == 0);
    rewind(status);
    char line[96];
    const char *expected[] = {"mic unavailable", "system unavailable", "system ready", "mic unavailable"};
    for (unsigned index = 0; index < ARRAYSIZE(expected); ++index) {
        assert(fgets(line, sizeof(line), status));
        assert(strstr(line, expected[index]));
    }
    assert(!fgets(line, sizeof(line), status));
    _close(saved_stdout);
    _close(saved_stderr);
    fclose(sink);
    fclose(status);
    CloseHandle(control);
    puts("Windows Meetings reported source loss and recovery while the other track stayed open.");
}

static void test_recording_follows_default_devices(IMMDeviceEnumerator *enumerator) {
    Input mic = {0}, system = {0};
    RecordingInput record_mic = {.input = &mic, .check_at = CAPTURE_RATE};
    RecordingInput record_system = {.input = &system, .loopback = true, .check_at = CAPTURE_RATE};
    assert(SUCCEEDED(open_recording_input(enumerator, &record_mic)));
    assert(SUCCEEDED(open_recording_input(enumerator, &record_system)));
    unsigned mic_stops = internal.stop_count, output_stops = playback.stop_count;

    mic.timeline.samples[17] = 404;
    system.timeline.samples[17] = 505;
    default_mic = &headset;
    default_output = &headset_output;
    headset.start_result = E_ACCESSDENIED;
    read_recording_input(enumerator, &record_mic, 0, 0, CAPTURE_RATE, false);
    read_recording_input(enumerator, &record_system, 0, 0, CAPTURE_RATE, false);
    assert(mic.client == &internal.client && internal.stop_count == mic_stops);
    assert(system.client == &headset_output.client && playback.stop_count == output_stops + 1);
    assert(record_system.first_frame == CAPTURE_RATE && capture_take(&system.timeline, 17) == 505);

    headset.start_result = S_OK;
    read_recording_input(enumerator, &record_mic, 0, 0, 2 * CAPTURE_RATE, false);
    assert(mic.client == &headset.client && internal.stop_count == mic_stops + 1);
    assert(record_mic.first_frame == 2 * CAPTURE_RATE && capture_take(&mic.timeline, 17) == 404);
    close_input(&mic);
    close_input(&system);
    CoTaskMemFree(record_mic.current);
    CoTaskMemFree(record_system.current);

    record_mic = (RecordingInput){.input = &mic, .id = internal.id, .check_at = CAPTURE_RATE};
    assert(SUCCEEDED(open_recording_input(enumerator, &record_mic)));
    read_recording_input(enumerator, &record_mic, 0, 0, CAPTURE_RATE, false);
    assert(mic.client == &internal.client && !record_mic.first_frame);
    close_input(&mic);
    puts("Default microphone and playback switched independently. The named microphone stayed selected.");
}

static void test_meeting_keeps_route_until_replacement_starts(IMMDeviceEnumerator *enumerator) {
    Output *outputs = NULL;
    OutputTail tail = {0};
    RouteScope scope = ALL_OUTPUTS;
    RouteProbe probe = {.latest = {.scope = MIC_HOLDER, .count = 1, .ids = {playback.id}}};
    render_count = ARRAYSIZE(render_endpoints);

    refresh_meeting_outputs(enumerator, &outputs, &probe, &scope, &tail, 0, 0);
    assert(scope == MIC_HOLDER && outputs && !outputs->next);
    assert(outputs->input.client == &playback.client && outputs->input.started);
    unsigned stops = playback.stop_count;
    outputs->input.timeline.samples[17] = 713;
    outputs->input.timeline.through = 18;
    probe.latest.ids[0] = headset_output.id;
    headset_output.start_result = E_ACCESSDENIED;
    refresh_meeting_outputs(enumerator, &outputs, &probe, &scope, &tail, 0, 25);
    refresh_meeting_outputs(enumerator, &outputs, &probe, &scope, &tail, 0, 31);
    assert(scope == MIC_HOLDER && outputs && !outputs->next);
    assert(outputs->input.client == &playback.client && outputs->input.started && playback.stop_count == stops);
    assert(!unrelated_output.open_count);

    headset_output.start_result = S_OK;
    refresh_meeting_outputs(enumerator, &outputs, &probe, &scope, &tail, 0, 38);
    assert(scope == MIC_HOLDER && outputs && !outputs->next);
    assert(outputs->input.client == &headset_output.client && outputs->first_frame == 38);
    assert(playback.stop_count == stops + 1 && !unrelated_output.open_count);
    assert(take_system(NULL, outputs, &tail, 17) == 713);

    outputs->input.timeline.samples[42] = 350;
    outputs->input.timeline.through = 43;
    outputs->input.timeline.has_packet = true;
    close_input(&outputs->input);
    refresh_meeting_outputs(enumerator, &outputs, &probe, &scope, &tail, 39, 50);
    assert(scope == MIC_HOLDER && outputs->input.started && !outputs->input.timeline.has_packet);
    assert(take_system(NULL, outputs, &tail, 42) == 350);

    close_input(&outputs->input);
    headset_output.start_result = E_ACCESSDENIED;
    refresh_meeting_outputs(enumerator, &outputs, &probe, &scope, &tail, 50, 66);
    assert(scope == ALL_OUTPUTS && unrelated_output.open_count == 1);
    while (outputs) {
        Output *next = outputs->next;
        free_output(outputs);
        outputs = next;
    }
    puts("Detected meetings kept their working output through a failed handoff and fell back only after losing it.");
}

static void test_meeting_selected_output_never_falls_back(IMMDeviceEnumerator *enumerator) {
    Output *outputs = NULL;
    OutputTail tail = {0};
    RouteScope scope = ALL_OUTPUTS;
    OutputChoice choice = {.enabled = true};
    RouteProbe probe = {.latest = {.scope = MIC_HOLDER, .count = 1, .ids = {playback.id}}};
    wcscpy(choice.id, headset_output.id);
    unsigned unrelated_opens = unrelated_output.open_count;
    unsigned default_opens = playback.open_count;
    render_count = ARRAYSIZE(render_endpoints);
    headset_output.start_result = S_OK;

    apply_meeting_output_choice(enumerator, &outputs, &probe, &scope, &tail, 0, 0, &choice, NULL);
    assert(scope == SELECTED_OUTPUT && outputs && !outputs->next && outputs->input.client == &headset_output.client);
    outputs->input.timeline.samples[17] = 751;
    outputs->input.timeline.through = 18;
    render_count = 1;
    apply_meeting_output_choice(enumerator, &outputs, &probe, &scope, &tail, 0, 22, &choice, NULL);
    assert(scope == SELECTED_OUTPUT && !outputs && take_system(NULL, outputs, &tail, 17) == 751);
    assert(take_system(NULL, outputs, &tail, 22) == 0);
    assert(unrelated_output.open_count == unrelated_opens && playback.open_count == default_opens);

    render_count = ARRAYSIZE(render_endpoints);
    apply_meeting_output_choice(enumerator, &outputs, &probe, &scope, &tail, 22, 27, &choice, NULL);
    assert(outputs && !outputs->next && outputs->input.client == &headset_output.client && outputs->first_frame == 27);
    wcscpy(choice.id, playback.id);
    playback.start_result = E_ACCESSDENIED;
    apply_meeting_output_choice(enumerator, &outputs, &probe, &scope, &tail, 27, 35, &choice, NULL);
    assert(!outputs && unrelated_output.open_count == unrelated_opens);
    playback.start_result = S_OK;

    choice.enabled = false;
    apply_meeting_output_choice(enumerator, &outputs, &probe, &scope, &tail, 35, 40, &choice, NULL);
    assert(scope == MIC_HOLDER && outputs && !outputs->next && outputs->input.client == &playback.client);
    free_output(outputs);
    puts("An explicitly selected Meeting output stayed scoped through disconnect, reconnect and failed replacement.");
}

static void test_app_identity(void) {
    AppProcess entries[] = {
        {.entry = {.th32ProcessID = 90, .th32ParentProcessID = 15, .szExeFile = L"Meeting.exe"}, .checked = true, .started = 32},
        {.entry = {.th32ProcessID = 91, .th32ParentProcessID = 90, .szExeFile = L"msedgewebview2.exe"}, .checked = true, .started = 32},
        {.entry = {.th32ProcessID = 92, .th32ParentProcessID = 91, .szExeFile = L"msedgewebview2.exe"}, .checked = true, .started = 34},
        {.entry = {.th32ProcessID = 93, .th32ParentProcessID = 90, .szExeFile = L"Player.exe"}, .checked = true, .started = 34},
        {.entry = {.th32ProcessID = 94, .th32ParentProcessID = 90, .szExeFile = L"mEEting.exe"}, .checked = true, .started = 36},
        {.entry = {.th32ProcessID = 95, .th32ParentProcessID = 90, .szExeFile = L"msedgewebview2.exe"}, .checked = true, .started = 28},
    };
    AppProcesses apps = {.processes = entries, .count = ARRAYSIZE(entries)};
    assert(app_root(&apps, &entries[2]) == &entries[0]);
    assert(app_root(&apps, &entries[3]) == &entries[3]);
    assert(app_root(&apps, &entries[4]) == &entries[0]);
    assert(app_root(&apps, &entries[5]) == &entries[5] && !capturable_app(&entries[5]));
    entries[0].entry.th32ParentProcessID = 90;
    assert(app_root(&apps, &entries[0]) == &entries[0]);
}

typedef struct {
    IActivateAudioInterfaceAsyncOperation operation;
    IActivateAudioInterfaceCompletionHandler *handler;
    unsigned releases;
} FixtureActivation;

static ULONG STDMETHODCALLTYPE release_operation(IActivateAudioInterfaceAsyncOperation *operation) {
    ++((FixtureActivation *)operation)->releases;
    return 1;
}

static HRESULT STDMETHODCALLTYPE get_activation_result(IActivateAudioInterfaceAsyncOperation *operation,
                                                        HRESULT *result, IUnknown **client) {
    (void)operation;
    *result = S_OK;
    *client = (IUnknown *)&headset_output.client;
    return S_OK;
}

static IActivateAudioInterfaceAsyncOperationVtbl operation_methods = {
    .Release = release_operation, .GetActivateResult = get_activation_result,
};
static FixtureActivation requests[3];
static DWORD app_pid;
static unsigned requested;

static HRESULT WINAPI activate_app(LPCWSTR device, REFIID iid, PROPVARIANT *args,
                                   IActivateAudioInterfaceCompletionHandler *handler,
                                   IActivateAudioInterfaceAsyncOperation **operation) {
    assert(!wcscmp(device, L"VAD\\Process_Loopback") && IsEqualIID(iid, &IID_IAudioClient));
    assert(args->vt == VT_BLOB && args->blob.cbSize == 3 * sizeof(DWORD));
    const DWORD *params = (const DWORD *)args->blob.pBlobData;
    assert(params[0] == 1 && params[1] == app_pid && params[2] == 0);
    assert(requested < ARRAYSIZE(requests));
    FixtureActivation *request = &requests[requested++];
    request->operation.lpVtbl = &operation_methods;
    request->handler = handler;
    void *agile = NULL;
    assert(SUCCEEDED(IActivateAudioInterfaceCompletionHandler_QueryInterface(handler, &IID_IAgileObject, &agile)));
    assert(agile == handler); // The driver retains this reference until its callback returns.
    *operation = &request->operation;
    return S_OK;
}

static void complete_request(unsigned index) {
    FixtureActivation *request = &requests[index];
    assert(SUCCEEDED(IActivateAudioInterfaceCompletionHandler_ActivateCompleted(request->handler, &request->operation)));
    IActivateAudioInterfaceCompletionHandler_Release(request->handler);
    request->handler = NULL;
}

static PROCESS_INFORMATION start_test_player(const wchar_t *path) {
    STARTUPINFOW startup = {.cb = sizeof(startup)};
    PROCESS_INFORMATION child;
    wchar_t command[] = L"fixture-player --wait";
    assert(CreateProcessW(path, command, NULL, NULL, FALSE, 0, NULL, NULL, &startup, &child));
    CloseHandle(child.hThread);
    app_pid = child.dwProcessId;
    return child;
}

static void stop_test_player(PROCESS_INFORMATION child) {
    assert(TerminateProcess(child.hProcess, 0));
    assert(WaitForSingleObject(child.hProcess, 3000) == WAIT_OBJECT_0);
    CloseHandle(child.hProcess);
}

static void test_meeting_scopes_to_app_process(IMMDeviceEnumerator *enumerator) {
    wchar_t directory[MAX_PATH], executable[MAX_PATH], player[MAX_PATH];
    DWORD length = GetTempPathW(ARRAYSIZE(directory), directory);
    assert(length && length < ARRAYSIZE(directory));
    assert(GetModuleFileNameW(NULL, executable, ARRAYSIZE(executable)));
    wchar_t name[75];
    swprintf(name, ARRAYSIZE(name), L"jaro-fixture-app-%lu.exe", (unsigned long)GetCurrentProcessId());
    assert(swprintf(player, ARRAYSIZE(player), L"%ls%ls", directory, name) > 0);
    assert(CopyFileW(executable, player, TRUE));
    PROCESS_INFORMATION child = start_test_player(player);

    Output *outputs = NULL;
    OutputTail tail = {0};
    RouteScope scope = ALL_OUTPUTS;
    OutputChoice choice = {.enabled = true};
    swprintf(choice.id, ARRAYSIZE(choice.id), L"app:%ls", name);
    unsigned endpoint_opens = playback.open_count + headset_output.open_count + unrelated_output.open_count;
    apply_meeting_output_choice(enumerator, &outputs, NULL, &scope, &tail, 0, 0, &choice, activate_app);
    assert(scope == SELECTED_APP && outputs && !outputs->next && outputs->pid == child.dwProcessId && requested == 1);
    const int64_t base = 4 * CAPTURE_RATE;
    assert(meeting_output_available(outputs, true));
    finish_app_activation(outputs, base);
    apply_meeting_output_choice(enumerator, &outputs, NULL, &scope, &tail, base, base, &choice, activate_app);
    assert(outputs->activation && !outputs->input.started && requested == 1);
    complete_request(0);
    reject_48k = true;
    finish_app_activation(outputs, base + 8);
    reject_48k = false;
    assert(outputs->input.started && outputs->first_frame == base + 8 && !outputs->activation && requests[0].releases == 1);
    assert(outputs->input.app_pcm.rate == 44100);

    // Fractional conversion retains the same 16 kHz clock across arbitrary packet splits.
    int16_t stereo[882];
    for (unsigned i = 0; i < ARRAYSIZE(stereo); i += 2) {
        stereo[i] = 1500;
        stereo[i+1] = 500;
    }
    read_app_packet(&outputs->input, base, base + 8, 0, stereo, 212, true, false);
    read_app_packet(&outputs->input, base, base + 85, 212, stereo + 424, 229, true, false);
    assert(outputs->input.timeline.through == base + 168);
    for (int64_t frame = base + 8; frame < base + 100; ++frame)
        assert(take_system(NULL, outputs, &tail, frame) == 1000);
    stop_test_player(child);
    apply_meeting_output_choice(enumerator, &outputs, NULL, &scope, &tail, base + 100, base + 168, &choice, activate_app);
    assert(scope == SELECTED_APP && !outputs);
    for (int64_t frame = base + 100; frame < base + 168; ++frame)
        assert(take_system(NULL, outputs, &tail, frame) == 1000);
    assert(take_system(NULL, outputs, &tail, base + 168) == 0);

    child = start_test_player(player);
    apply_meeting_output_choice(enumerator, &outputs, NULL, &scope, &tail, base + 168, base + 16000, &choice, activate_app);
    assert(outputs && outputs->pid == child.dwProcessId && requested == 2);
    int64_t timeout = base + 16000 + APP_ACTIVATION_TIMEOUT;
    finish_app_activation(outputs, timeout);
    assert(!outputs->activation && !meeting_output_available(outputs, true) && requests[1].releases == 1);
    complete_request(1);
    apply_meeting_output_choice(enumerator, &outputs, NULL, &scope, &tail, timeout, timeout + CAPTURE_RATE,
                                &choice, activate_app);
    assert(outputs->activation && requested == 3 && meeting_output_available(outputs, true));
    wcscpy(choice.id, L"app:no-fixture-is-playing.exe");
    apply_meeting_output_choice(enumerator, &outputs, NULL, &scope, &tail, timeout, timeout + CAPTURE_RATE + 1,
                                &choice, activate_app);
    assert(!outputs && scope == SELECTED_APP && meeting_output_available(outputs, true) && requests[2].releases == 1);
    complete_request(2); // It can complete after the user switches and drops the original route.
    assert(playback.open_count + headset_output.open_count + unrelated_output.open_count == endpoint_opens);
    stop_test_player(child);
    assert(DeleteFileW(player));

    choice.enabled = false;
    apply_meeting_output_choice(enumerator, &outputs, NULL, &scope, &tail, base + 168, base + 16002, &choice, activate_app);
    assert(scope == ALL_OUTPUTS && outputs);
    while (outputs) retire_output(&outputs, &tail);
    puts("Windows app activation, clocked PCM, relaunch, and late completion stayed scoped to the selected process.");
}

int main(int argc, char **argv) {
    if (argc == 2 && !strcmp(argv[1], "--wait")) {
        Sleep(15000);
        return 0;
    }
    IMMDeviceEnumerator enumerator = {&enumerator_methods};
    HANDLE control = CreateEventW(NULL, TRUE, FALSE, NULL);
    assert(control);
    assert(capture(&enumerator, false, true, 0, control, false, NULL, true, NULL, false, NULL) == S_OK);
    assert(playback.open_count == 1 && playback.stop_count == 1);
    assert(capture(&enumerator, false, false, 0, control, false, NULL, false, NULL, false, NULL) == E_ACCESSDENIED);
    default_mic = NULL;
    assert(capture(&enumerator, false, true, 0, control, false, NULL, true, NULL, false, NULL) == S_OK);
    playback.start_result = E_ACCESSDENIED;
    assert(FAILED(capture(&enumerator, false, true, 0, control, false, NULL, true, NULL, false, NULL)));
    default_mic = &internal;
    internal.start_result = S_OK;
    assert(capture(&enumerator, false, true, 0, control, false, NULL, true, NULL, false, NULL) == S_OK);
    internal.stop_count = 0;
    playback.start_result = S_OK;
    CloseHandle(control);

    Input mic = {0};
    wchar_t *current = NULL;
    assert(refresh_default_input(&enumerator, &mic, false, &current));
    assert(!refresh_default_input(&enumerator, &mic, false, &current));
    assert(mic.started && !wcscmp(current, internal.id));
    mic.timeline.samples[17] = 523;
    mic.timeline.has_packet = true;
    default_mic = &headset;
    assert(!refresh_default_input(&enumerator, &mic, false, &current));
    assert(mic.client == &internal.client && mic.timeline.has_packet && internal.stop_count == 0);
    headset.start_result = S_OK;
    assert(refresh_default_input(&enumerator, &mic, false, &current));
    assert(mic.started && !wcscmp(current, headset.id) && internal.stop_count == 1);
    assert(!mic.timeline.has_packet && capture_take(&mic.timeline, 17) == 523);
    close_input(&mic);
    CoTaskMemFree(current);
    puts("Windows meeting microphone fallback and make-before-break handoff passed.");
    test_screen_input_reconnect(&enumerator);
    test_stalled_microphone_reopens(&enumerator);
    test_session_audio_reconnect(&enumerator);
    test_silent_loopback_reopens(&enumerator);
    test_app_loopback_silence();
    test_session_starts_with_one_available_source(&enumerator);
    test_meeting_audio_status(&enumerator);
    test_recording_follows_default_devices(&enumerator);
    test_meeting_keeps_route_until_replacement_starts(&enumerator);
    test_meeting_selected_output_never_falls_back(&enumerator);
    test_app_identity();
    test_meeting_scopes_to_app_process(&enumerator);
    test_bluetooth_microphone_detection(&enumerator);
    return 0;
}
