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
    HGLOBAL text = transcript_data("fixture dictation", sizeof("fixture dictation") - 1);
    assert(text);
    int result = paste_dictation(clipboard, &text, target, false, activity, 0);
    if (text) GlobalFree(text);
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

int main(void) {
    assert(SUCCEEDED(OleInitialize(NULL)));
    const HINSTANCE instance = GetModuleHandleW(NULL);
    HWND owner = CreateWindowExW(0, L"STATIC", L"", 0, 0, 0, 0, 0, HWND_MESSAGE, NULL, instance, NULL);
    external_owner = CreateWindowExW(0, L"STATIC", L"", 0, 0, 0, 0, 0, HWND_MESSAGE, NULL, instance, NULL);
    assert(owner && external_owner);
    frontend = (DictationTarget){owner, owner, GetCurrentProcessId()};
    PasteClipboard clipboard = {.owner = owner};

    put_text(external_owner, L"previous clipboard");
    assert(attempt(&clipboard, frontend) == 0);
    expect_text(owner, L"fixture dictation");
    assert(clipboard.restore_at);
    restore_clipboard(&clipboard);
    expect_text(owner, L"previous clipboard");

    block_input = true;
    assert(attempt(&clipboard, frontend) == PASTE_COPIED);
    assert(!clipboard.restore_at && !clipboard.original.length);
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
    UnmapViewOfFile(activity);
    CloseHandle(activity_mapping);

    DestroyWindow(external_owner);
    DestroyWindow(owner);
    OleUninitialize();
    puts("Windows paste restores the prior clipboard and copies privately for blocked targets and shell surfaces.");
    return 0;
}
