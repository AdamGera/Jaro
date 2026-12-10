#undef NDEBUG
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <wchar.h>
#include "../windows_dictation.h"

static DictationTarget frontend;
static HWND external_owner, shell_window;
static bool block_input, copy_during_input, elevate_target;
static unsigned input_attempts, integrity_checks;

static void put_text(HWND owner, const WCHAR *value) {
    SIZE_T size = (wcslen(value) + 1) * sizeof(WCHAR);
    HGLOBAL data = GlobalAlloc(GMEM_MOVEABLE, size);
    assert(data);
    WCHAR *text = GlobalLock(data);
    assert(text);
    memcpy(text, value, size);
    GlobalUnlock(data);
    assert(OpenClipboard(owner) && EmptyClipboard());
    assert(SetClipboardData(CF_UNICODETEXT, data));
    assert(CloseClipboard());
}

static void expect_text(HWND owner, const WCHAR *expected) {
    assert(OpenClipboard(owner));
    HGLOBAL data = GetClipboardData(CF_UNICODETEXT);
    assert(data);
    const WCHAR *text = GlobalLock(data);
    assert(text && !wcscmp(text, expected));
    GlobalUnlock(data);
    assert(CloseClipboard());
}

static UINT WINAPI fixture_send_input(UINT count, LPINPUT input, int size) {
    assert(input && size == sizeof(INPUT));
    ++input_attempts;
    if (copy_during_input) put_text(external_owner, L"newer copy");
    return block_input ? 0 : count;
}

static SHORT WINAPI fixture_key_state(int key) {
    (void)key;
    return 0;
}

static PDWORD WINAPI fixture_integrity(PSID sid, DWORD index) {
    static DWORD elevated = MAXDWORD;
    if (elevate_target && ++integrity_checks == 2) return &elevated;
    return GetSidSubAuthority(sid, index);
}

static HWND WINAPI fixture_shell_window(void) {
    return shell_window;
}

#define SendInput fixture_send_input
#define GetAsyncKeyState fixture_key_state
#define GetSidSubAuthority fixture_integrity
#define GetShellWindow fixture_shell_window
#include "../windows_clipboard.c"
#undef SendInput
#undef GetAsyncKeyState
#undef GetSidSubAuthority
#undef GetShellWindow

DictationTarget active_target(void) {
    return frontend;
}

bool same_target(DictationTarget left, DictationTarget right) {
    return left.window && left.process && left.window == right.window && left.process == right.process
        && (!left.focus || !right.focus || left.focus == right.focus);
}

INPUT keyboard_input(WORD key, DWORD flags, HKL layout) {
    (void)layout;
    return (INPUT){.type = INPUT_KEYBOARD, .ki = {.wVk = key, .dwFlags = flags}};
}

bool dictation_activity_name(const char *token, char name[64]) {
    if (strcmp(token, "00112233445566778899aabbccddeeff")) return false;
    snprintf(name, 64, "Local\\JaroPasteFixture-%lu", (unsigned long)GetCurrentProcessId());
    return true;
}

static int attempt_with_activity(PasteClipboard *clipboard, DictationTarget target, const volatile LONG *activity) {
    size_t chars = 0;
    WCHAR *text = decode_transcript("fixture dictation", sizeof("fixture dictation") - 1, &chars);
    assert(text);
    int result = paste_dictation(clipboard, &text, chars, target, false, activity, 0);
    free(text);
    return result;
}

static int attempt(PasteClipboard *clipboard, DictationTarget target) {
    return attempt_with_activity(clipboard, target, NULL);
}

static void assert_private_copy(HWND owner, const WCHAR *label) {
    assert(OpenClipboard(owner));
    UINT format = RegisterClipboardFormatW(label);
    HGLOBAL handle = GetClipboardData(format);
    assert(handle && GlobalSize(handle) >= sizeof(DWORD));
    const DWORD *policy = GlobalLock(handle);
    assert(policy && *policy == 0);
    GlobalUnlock(handle);
    assert(CloseClipboard());
}

static void put_large_clipboard(HWND owner, UINT format) {
    HGLOBAL data = GlobalAlloc(GMEM_MOVEABLE, MAX_CLIPBOARD_BYTES + 1);
    assert(format && data);
    assert(OpenClipboard(owner) && EmptyClipboard());
    assert(SetClipboardData(format, data));
    assert(CloseClipboard());
}

typedef struct {
    HANDLE opened;
    DWORD hold_ms;
    bool read_text;
    WCHAR received[64];
} ContentionReader;

static DWORD WINAPI hold_clipboard_reader(void *context) {
    ContentionReader *reader = context;
    assert(OpenClipboard(NULL));
    SetEvent(reader->opened);
    Sleep(reader->hold_ms);
    if (reader->read_text) {
        HGLOBAL data = GetClipboardData(CF_UNICODETEXT);
        assert(data);
        const WCHAR *text = GlobalLock(data);
        assert(text);
        wcsncpy(reader->received, text, ARRAYSIZE(reader->received) - 1);
        reader->received[ARRAYSIZE(reader->received) - 1] = 0;
        GlobalUnlock(data);
    }
    assert(CloseClipboard());
    return 0;
}

static void test_delayed_render_and_restore_contention(PasteClipboard *clipboard) {
    // 1. Late reader triggers WM_RENDERFORMAT while try_restore_clipboard is waiting to open the clipboard.
    put_text(external_owner, L"previous clipboard");
    assert(attempt(clipboard, frontend) == 0);
    assert(clipboard->delayed && !clipboard->rendered && clipboard->pending_text != NULL);

    ContentionReader late_reader = {
        .opened = CreateEventW(NULL, TRUE, FALSE, NULL),
        .hold_ms = 25,
        .read_text = true,
    };
    assert(late_reader.opened);
    HANDLE thread = CreateThread(NULL, 0, hold_clipboard_reader, &late_reader, 0, NULL);
    assert(thread);
    assert(WaitForSingleObject(late_reader.opened, 2000) == WAIT_OBJECT_0);
    // Must pump WM_RENDERFORMAT during OpenClipboard contention and preserve the original clipboard.
    assert(!try_restore_clipboard(clipboard));
    assert(WaitForSingleObject(thread, 2000) == WAIT_OBJECT_0);
    CloseHandle(thread);
    CloseHandle(late_reader.opened);
    assert(!wcscmp(late_reader.received, L"fixture dictation"));
    assert(clipboard->rendered && clipboard->original.length > 0 && clipboard->restore_at > 0);
    clipboard->restore_at = 1;
    assert(try_restore_clipboard(clipboard));
    expect_text(external_owner, L"previous clipboard");

    // 2. Contention longer than open_clipboard retries preserves both pending text and original clipboard.
    put_text(external_owner, L"keep across contention");
    assert(attempt(clipboard, frontend) == 0);
    assert(clipboard->delayed && !clipboard->rendered && clipboard->pending_text != NULL);

    ContentionReader holder = {
        .opened = CreateEventW(NULL, TRUE, FALSE, NULL),
        .hold_ms = 220,
        .read_text = false,
    };
    assert(holder.opened);
    thread = CreateThread(NULL, 0, hold_clipboard_reader, &holder, 0, NULL);
    assert(thread);
    assert(WaitForSingleObject(holder.opened, 2000) == WAIT_OBJECT_0);
    assert(!try_restore_clipboard(clipboard));
    assert(clipboard->original.length > 0 && clipboard->pending_text != NULL && clipboard->restore_at > 0);
    assert(WaitForSingleObject(thread, 2000) == WAIT_OBJECT_0);
    CloseHandle(thread);
    CloseHandle(holder.opened);
    expect_text(external_owner, L"fixture dictation");
    assert(clipboard->rendered);
    clipboard->restore_at = 1;
    assert(try_restore_clipboard(clipboard));
    expect_text(external_owner, L"keep across contention");

    // 3. Worker shutdown while a reader holds the clipboard past 500 ms and reads delayed text.
    put_text(external_owner, L"saved across reader quit");
    assert(attempt(clipboard, frontend) == 0);
    assert(clipboard->delayed && !clipboard->rendered && clipboard->pending_text != NULL);
    ContentionReader shutdown_reader = {
        .opened = CreateEventW(NULL, TRUE, FALSE, NULL),
        .hold_ms = 700,
        .read_text = true,
    };
    assert(shutdown_reader.opened);
    thread = CreateThread(NULL, 0, hold_clipboard_reader, &shutdown_reader, 0, NULL);
    assert(thread);
    assert(WaitForSingleObject(shutdown_reader.opened, 2000) == WAIT_OBJECT_0);
    finish_clipboard_shutdown(clipboard);
    assert(WaitForSingleObject(thread, 2000) == WAIT_OBJECT_0);
    CloseHandle(thread);
    CloseHandle(shutdown_reader.opened);
    assert(!wcscmp(shutdown_reader.received, L"fixture dictation"));
    assert(!clipboard->restore_at && !clipboard->original.length && !clipboard->pending_text);
    expect_text(external_owner, L"saved across reader quit");

    // 4. Worker shutdown while another app holds the clipboard past 500 ms without reading.
    put_text(external_owner, L"saved across silent quit");
    assert(attempt(clipboard, frontend) == 0);
    ContentionReader shutdown_holder = {
        .opened = CreateEventW(NULL, TRUE, FALSE, NULL),
        .hold_ms = 700,
        .read_text = false,
    };
    assert(shutdown_holder.opened);
    thread = CreateThread(NULL, 0, hold_clipboard_reader, &shutdown_holder, 0, NULL);
    assert(thread);
    assert(WaitForSingleObject(shutdown_holder.opened, 2000) == WAIT_OBJECT_0);
    finish_clipboard_shutdown(clipboard);
    assert(WaitForSingleObject(thread, 2000) == WAIT_OBJECT_0);
    CloseHandle(thread);
    CloseHandle(shutdown_holder.opened);
    assert(!clipboard->restore_at && !clipboard->original.length && !clipboard->pending_text);
    expect_text(external_owner, L"saved across silent quit");
}

int main(void) {
    assert(SUCCEEDED(OleInitialize(NULL)));
    const HINSTANCE instance = GetModuleHandleW(NULL);
    PasteClipboard clipboard = {0};
    HWND owner = clipboard.owner = create_clipboard_owner(&clipboard);
    external_owner = CreateWindowExW(0, L"STATIC", L"", 0, 0, 0, 0, 0, HWND_MESSAGE, NULL, instance, NULL);
    assert(owner && external_owner);
    frontend = (DictationTarget){owner, owner, GetCurrentProcessId()};

    put_text(external_owner, L"previous clipboard");
    assert(attempt(&clipboard, frontend) == 0);
    assert(clipboard.delayed && !clipboard.rendered && clipboard.pending_text != NULL);
    expect_text(external_owner, L"fixture dictation");
    assert(clipboard.rendered && clipboard.restore_at);
    restore_clipboard(&clipboard);
    expect_text(owner, L"previous clipboard");

    test_delayed_render_and_restore_contention(&clipboard);

    block_input = true;
    assert(attempt(&clipboard, frontend) == PASTE_COPIED);
    assert(!clipboard.restore_at && !clipboard.original.length && !clipboard.pending_text);
    restore_clipboard(&clipboard);
    expect_text(owner, L"fixture dictation");

    elevate_target = true;
    unsigned previous_attempts = input_attempts;
    assert(attempt(&clipboard, frontend) == PASTE_COPIED);
    assert(input_attempts == previous_attempts && !clipboard.restore_at);
    expect_text(owner, L"fixture dictation");
    elevate_target = false;

    UINT large_format = RegisterClipboardFormatW(L"Jaro fixture: oversized clipboard data");
    put_large_clipboard(external_owner, large_format);
    assert(attempt(&clipboard, frontend) == PASTE_CLIPBOARD_UNAVAILABLE);
    assert(IsClipboardFormatAvailable(large_format));

    elevate_target = true;
    integrity_checks = 0;
    assert(attempt(&clipboard, frontend) == PASTE_COPIED);
    assert(input_attempts == previous_attempts && !clipboard.restore_at && !clipboard.original.length);
    expect_text(owner, L"fixture dictation");
    assert(!IsClipboardFormatAvailable(large_format));
    elevate_target = false;

    copy_during_input = true;
    assert(attempt(&clipboard, frontend) == PASTE_INPUT_UNAVAILABLE);
    restore_clipboard(&clipboard);
    expect_text(owner, L"newer copy");

    DictationTarget stale = {external_owner, external_owner, GetCurrentProcessId()};
    assert(attempt(&clipboard, stale) == PASTE_TARGET_LOST);
    expect_text(owner, L"newer copy");

    const WCHAR *surfaces[] = {
        L"Progman", L"WorkerW", L"Shell_TrayWnd", L"Shell_SecondaryTrayWnd", L"TopLevelWindowForOverflowXamlIsland"
    };
    block_input = copy_during_input = false;
    for (size_t i = 0; i < sizeof(surfaces) / sizeof(surfaces[0]); ++i) {
        WNDCLASSW surface = {.lpfnWndProc = DefWindowProcW, .hInstance = instance, .lpszClassName = surfaces[i]};
        assert(RegisterClassW(&surface));
        shell_window = CreateWindowExW(0, surfaces[i], L"", WS_OVERLAPPED, 0, 0, 20, 20, NULL, NULL, instance, NULL);
        assert(shell_window);
        frontend = (DictationTarget){shell_window, NULL, GetCurrentProcessId()};
        previous_attempts = input_attempts;
        put_text(external_owner, L"clipboard before dictating");
        const volatile LONG unchanged = 0;
        assert(attempt_with_activity(&clipboard, frontend, &unchanged) == PASTE_CONTINUATION_CHANGED);
        expect_text(owner, L"clipboard before dictating");
        put_large_clipboard(external_owner, large_format);
        assert(attempt(&clipboard, frontend) == PASTE_COPIED);
        assert(input_attempts == previous_attempts && !clipboard.restore_at && !clipboard.original.length);
        expect_text(owner, L"fixture dictation");
        assert(!IsClipboardFormatAvailable(large_format));
        assert_private_copy(owner, L"CanIncludeInClipboardHistory");
        assert_private_copy(owner, L"CanUploadToCloudClipboard");
        assert_private_copy(owner, L"ExcludeClipboardContentFromMonitorProcessing");

        HWND editor = CreateWindowExW(0, L"Edit", L"", WS_CHILD, 0, 0, 10, 10, shell_window, NULL, instance, NULL);
        assert(editor);
        DictationTarget before_editor = frontend;
        frontend.focus = editor;
        put_text(external_owner, L"normal clipboard");
        assert(attempt(&clipboard, before_editor) == PASTE_TARGET_LOST);
        expect_text(owner, L"normal clipboard");
        assert(attempt(&clipboard, frontend) == 0 && input_attempts == previous_attempts + 1);
        restore_clipboard(&clipboard);
        expect_text(owner, L"normal clipboard");
        DestroyWindow(shell_window);
        shell_window = NULL;
    }

    const char payload[] = "take without a window";
    PasteRequest request = {.revision = 10, .length = sizeof(payload) - 1};
    frontend = (DictationTarget){0};
    previous_attempts = input_attempts;
    put_text(external_owner, L"original copy");
    assert(paste_request(&clipboard, &request, payload) == 2);
    memcpy(request.channel, "00112233445566778899aabbccddeeff", sizeof(request.channel));
    assert(paste_request(&clipboard, &request, payload) == PASTE_CONTINUATION_CHANGED);
    char name[64];
    assert(dictation_activity_name("00112233445566778899aabbccddeeff", name));
    HANDLE activity_mapping = CreateFileMappingA(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE, 0, sizeof(LONG), name);
    assert(activity_mapping);
    LONG *activity = MapViewOfFile(activity_mapping, FILE_MAP_WRITE, 0, 0, sizeof(LONG));
    assert(activity);
    *activity = 11;
    assert(paste_request(&clipboard, &request, payload) == PASTE_CONTINUATION_CHANGED);
    *activity = 10;
    frontend = (DictationTarget){owner, owner, GetCurrentProcessId()};
    assert(paste_request(&clipboard, &request, payload) == PASTE_TARGET_LOST);
    expect_text(owner, L"original copy");
    frontend = (DictationTarget){0};
    assert(paste_request(&clipboard, &request, payload) == PASTE_COPIED);
    assert(input_attempts == previous_attempts && !clipboard.restore_at);
    expect_text(owner, L"take without a window");
    assert_private_copy(owner, L"CanIncludeInClipboardHistory");
    assert_private_copy(owner, L"CanUploadToCloudClipboard");
    assert_private_copy(owner, L"ExcludeClipboardContentFromMonitorProcessing");
    UnmapViewOfFile(activity);
    CloseHandle(activity_mapping);

    DestroyWindow(external_owner);
    DestroyWindow(owner);
    OleUninitialize();
    puts("Windows paste supports delayed rendering, survives restore contention, and copies privately for blocked targets.");
    return 0;
}
