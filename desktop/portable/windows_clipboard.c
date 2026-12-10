#include "windows_dictation.h"
#include <ole2.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum {
    MAX_TRANSCRIPT_BYTES = 128 * 1024,
    MAX_CLIPBOARD_BYTES = 32 * 1024 * 1024,
    MAX_FORMATS = 64,
    SETTLE_MS = 100,
    MIN_RESTORE_MS = 500,
    POST_RENDER_GRACE_MS = 250,
    MAX_RESTORE_MS = 2000,
    RESTORE_RETRY_MS = 50,
    QUEUED_READ_WAIT_MS = 400,
    PASTE_TARGET_LOST = 3,
    PASTE_CLIPBOARD_UNAVAILABLE = 4,
    PASTE_INPUT_UNAVAILABLE = 5,
    PASTE_TARGET_ELEVATED = 7,
    PASTE_COPIED = 8,
    PASTE_SHUTDOWN_RESTORING = 9
};

typedef struct {
    UINT format;
    HANDLE data;
} Format;

typedef struct {
    Format entries[MAX_FORMATS];
    size_t length;
} Clipboard;

typedef struct {
    HWND owner;
    Clipboard original;
    DWORD sequence;
    WCHAR *pending_text;
    size_t pending_chars;
    bool delayed;
    bool rendered;
    bool updating;
    bool lost_ownership;
    ULONGLONG min_restore_at;
    ULONGLONG restore_at;
    ULONGLONG max_restore_at;
} PasteClipboard;

// The Python controller encodes this fixed-width header in little-endian order.
typedef struct {
    uint64_t window, focus;
    uint32_t process, terminal, revision, length;
    char channel[32];
} PasteRequest;
_Static_assert(sizeof(PasteRequest) == 64, "Windows paste request layout");

typedef struct {
    HANDLE request_ready, reply_ready;
    PasteRequest request;
    char payload[MAX_TRANSCRIPT_BYTES];
    BYTE status;
} PasteWorker;

static void release_data(Format entry) {
    if (entry.format == CF_BITMAP || entry.format == CF_PALETTE) DeleteObject(entry.data);
    else if (entry.format == CF_ENHMETAFILE) DeleteEnhMetaFile(entry.data);
    else GlobalFree(entry.data);
}

static void release_clipboard(Clipboard *clipboard) {
    for (size_t index = 0; index < clipboard->length; ++index) {
        Format entry = clipboard->entries[index];
        if (entry.data) release_data(entry);
    }
    clipboard->length = 0;
}

static bool duplicate_clipboard(Clipboard *clipboard) {
    size_t remaining = MAX_CLIPBOARD_BYTES;
    for (UINT previous = 0;;) {
        SetLastError(ERROR_SUCCESS);
        UINT format = EnumClipboardFormats(previous);
        if (!format) return GetLastError() == ERROR_SUCCESS;
        previous = format;
        if (clipboard->length == MAX_FORMATS) return false;
        if (format == CF_OWNERDISPLAY || format == CF_METAFILEPICT
            || format == CF_DSPBITMAP || format == CF_DSPMETAFILEPICT || format == CF_DSPENHMETAFILE
            || (format >= CF_PRIVATEFIRST && format <= CF_GDIOBJLAST)) return false;
        HANDLE original = GetClipboardData(format);
        if (!original) return false;

        size_t bytes = 0;
        if (format == CF_BITMAP) {
            BITMAP bitmap;
            if (GetObjectW(original, sizeof(bitmap), &bitmap) != sizeof(bitmap)
                || bitmap.bmHeight <= 0 || bitmap.bmWidthBytes <= 0) return false;
            bytes = (size_t)bitmap.bmHeight * (size_t)bitmap.bmWidthBytes;
        } else if (format == CF_ENHMETAFILE) {
            bytes = GetEnhMetaFileBits(original, 0, NULL);
        } else if (format == CF_PALETTE) {
            bytes = GetPaletteEntries(original, 0, 0, NULL) * sizeof(PALETTEENTRY);
        } else {
            bytes = GlobalSize(original);
        }
        if (!bytes || bytes > remaining) return false;
        HANDLE copy = OleDuplicateData(original, (CLIPFORMAT)format, GMEM_MOVEABLE);
        if (!copy) return false;
        clipboard->entries[clipboard->length++] = (Format){format, copy};
        remaining -= bytes;
    }
}

static void serve_clipboard(DWORD duration) {
    if (MsgWaitForMultipleObjectsEx(0, NULL, duration, QS_ALLINPUT, MWMO_INPUTAVAILABLE) == WAIT_OBJECT_0) {
        MSG message;
        while (PeekMessageW(&message, NULL, 0, 0, PM_REMOVE)) DispatchMessageW(&message);
    }
}

static bool open_clipboard(HWND owner) {
    ULONGLONG deadline = GetTickCount64() + 135;
    for (;;) {
        if (OpenClipboard(owner)) return true;
        ULONGLONG now = GetTickCount64();
        if (now >= deadline) return false;
        DWORD step = (DWORD)(deadline - now);
        if (step > 15) step = 15;
        serve_clipboard(step);
    }
}

static bool owns_clipboard(const PasteClipboard *clipboard) {
    if (!clipboard->restore_at || clipboard->lost_ownership || GetClipboardOwner() != clipboard->owner)
        return false;
    return clipboard->rendered || GetClipboardSequenceNumber() == clipboard->sequence;
}

static void clear_pending_text(PasteClipboard *clipboard) {
    free(clipboard->pending_text);
    clipboard->pending_text = NULL;
    clipboard->pending_chars = 0;
    clipboard->delayed = false;
    clipboard->rendered = false;
}

static void forget_restore(PasteClipboard *clipboard) {
    clipboard->min_restore_at = 0;
    clipboard->restore_at = 0;
    clipboard->max_restore_at = 0;
    clear_pending_text(clipboard);
    release_clipboard(&clipboard->original);
}

static HGLOBAL copy_wide_text(const WCHAR *text, size_t chars) {
    HGLOBAL handle = GlobalAlloc(GMEM_MOVEABLE, chars * sizeof(WCHAR));
    if (!handle) return NULL;
    WCHAR *buffer = GlobalLock(handle);
    if (!buffer) {
        GlobalFree(handle);
        return NULL;
    }
    memcpy(buffer, text, chars * sizeof(WCHAR));
    GlobalUnlock(handle);
    return handle;
}

static WCHAR *decode_transcript(const char *utf8, size_t length, size_t *chars) {
    if (memchr(utf8, 0, length)) return NULL;
    int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8, (int)length, NULL, 0);
    if (count <= 0) return NULL;
    WCHAR *text = malloc(((size_t)count + 1) * sizeof(WCHAR));
    if (!text) return NULL;
    int converted = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8, (int)length, text, count);
    if (converted != count) {
        free(text);
        return NULL;
    }
    text[count] = 0;
    *chars = (size_t)count + 1;
    return text;
}

static bool materialize_clipboard(PasteClipboard *clipboard) {
    if (!clipboard->delayed || clipboard->rendered) return true;
    if (!clipboard->pending_text || !clipboard->pending_chars) return false;
    if (!owns_clipboard(clipboard) || !open_clipboard(clipboard->owner)) return false;
    bool ok = false;
    if (owns_clipboard(clipboard)) {
        HGLOBAL copy = copy_wide_text(clipboard->pending_text, clipboard->pending_chars);
        if (copy) {
            if (SetClipboardData(CF_UNICODETEXT, copy)) {
                clipboard->rendered = true;
                clipboard->sequence = GetClipboardSequenceNumber();
                ok = true;
            } else {
                GlobalFree(copy);
            }
        }
    }
    CloseClipboard();
    return ok;
}

static bool try_restore_clipboard(PasteClipboard *clipboard) {
    if (!owns_clipboard(clipboard)) {
        forget_restore(clipboard);
        return true;
    }
    bool was_rendered = clipboard->rendered;
    if (!open_clipboard(clipboard->owner)) {
        if (!owns_clipboard(clipboard)) {
            forget_restore(clipboard);
            return true;
        }
        // Keep both buffers intact while another app holds the clipboard.
        ULONGLONG now = GetTickCount64();
        if (!clipboard->restore_at || clipboard->restore_at <= now)
            clipboard->restore_at = now + RESTORE_RETRY_MS;
        return false;
    }
    // If a late reader triggered WM_RENDERFORMAT while we waited to open the
    // clipboard, honor the post-render grace window before restoring.
    ULONGLONG now = GetTickCount64();
    if (!was_rendered && clipboard->rendered && clipboard->restore_at > now) {
        CloseClipboard();
        return false;
    }
    // Check again while the clipboard is locked. A newer copy always wins.
    clipboard->updating = true;
    bool emptied = owns_clipboard(clipboard) && EmptyClipboard();
    clipboard->updating = false;
    if (emptied) {
        for (size_t index = 0; index < clipboard->original.length; ++index) {
            Format *entry = &clipboard->original.entries[index];
            if (SetClipboardData(entry->format, entry->data)) entry->data = NULL;
        }
    }
    CloseClipboard();
    if (emptied || !owns_clipboard(clipboard)) {
        forget_restore(clipboard);
        return true;
    }
    clipboard->restore_at = GetTickCount64() + RESTORE_RETRY_MS;
    return false;
}

static void finish_clipboard_shutdown(PasteClipboard *clipboard) {
    if (!clipboard->restore_at) return;
    if (!clipboard->rendered && clipboard->min_restore_at
        && clipboard->restore_at > clipboard->min_restore_at) {
        clipboard->restore_at = clipboard->min_restore_at;
    }
    while (clipboard->restore_at) {
        ULONGLONG now = GetTickCount64();
        if (now < clipboard->restore_at) {
            DWORD step = (DWORD)(clipboard->restore_at - now);
            if (step > 15) step = 15;
            serve_clipboard(step);
            continue;
        }
        if (try_restore_clipboard(clipboard)) break;
        serve_clipboard(15);
    }
    forget_restore(clipboard);
}

static void restore_clipboard(PasteClipboard *clipboard) {
    if (!try_restore_clipboard(clipboard)) forget_restore(clipboard);
}

static LRESULT CALLBACK clipboard_window_proc(HWND hwnd, UINT message, WPARAM wparam, LPARAM lparam) {
    if (message == WM_NCCREATE) {
        const CREATESTRUCTW *created = (const CREATESTRUCTW *)lparam;
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, (LONG_PTR)created->lpCreateParams);
        return DefWindowProcW(hwnd, message, wparam, lparam);
    }
    PasteClipboard *clipboard = (PasteClipboard *)(LONG_PTR)GetWindowLongPtrW(hwnd, GWLP_USERDATA);
    if (clipboard && message == WM_RENDERFORMAT && wparam == CF_UNICODETEXT
        && clipboard->pending_text && clipboard->pending_chars) {
        HGLOBAL copy = copy_wide_text(clipboard->pending_text, clipboard->pending_chars);
        if (copy) {
            if (SetClipboardData(CF_UNICODETEXT, copy)) {
                clipboard->sequence = GetClipboardSequenceNumber();
                if (!clipboard->rendered) {
                    clipboard->rendered = true;
                    ULONGLONG now = GetTickCount64();
                    ULONGLONG due = now + POST_RENDER_GRACE_MS;
                    if (due < clipboard->min_restore_at) due = clipboard->min_restore_at;
                    clipboard->restore_at = due;
                }
            } else {
                GlobalFree(copy);
            }
        }
        return 0;
    }
    if (clipboard && message == WM_DESTROYCLIPBOARD && !clipboard->updating) {
        clipboard->lost_ownership = true;
        forget_restore(clipboard);
        return 0;
    }
    return DefWindowProcW(hwnd, message, wparam, lparam);
}

static void disable_clipboard_persistence(const WCHAR *label) {
    UINT format = RegisterClipboardFormatW(label);
    if (!format) return;
    HGLOBAL data = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, sizeof(DWORD));
    if (data && !SetClipboardData(format, data)) GlobalFree(data);
}

static bool shell_without_editor(DictationTarget target) {
    HWND shell = GetShellWindow();
    DWORD shell_process = 0;
    if (!shell || !GetWindowThreadProcessId(shell, &shell_process) || shell_process != target.process) return false;
    WCHAR window_class[64];
    if (!GetClassNameW(target.window, window_class, sizeof(window_class) / sizeof(window_class[0]))) return true;
    if (_wcsicmp(window_class, L"Progman") && _wcsicmp(window_class, L"WorkerW")
        && _wcsicmp(window_class, L"Shell_TrayWnd") && _wcsicmp(window_class, L"Shell_SecondaryTrayWnd")
        && _wcsicmp(window_class, L"TopLevelWindowForOverflowXamlIsland")) return false;
    if (!target.focus) return true;
    WCHAR focused_class[64];
    if (!GetClassNameW(target.focus, focused_class, sizeof(focused_class) / sizeof(focused_class[0]))) return true;
    return _wcsicmp(focused_class, L"Edit") && _wcsnicmp(focused_class, L"RichEdit", 8);
}

static bool can_send(DictationTarget target, bool exact_focus) {
    DictationTarget current = active_target();
    if (!target.window) return !current.window;
    if (!same_target(target, current) || (exact_focus && target.focus != current.focus)) return false;
    const int keys[] = {VK_MENU, VK_SHIFT, VK_CONTROL, VK_LWIN, VK_RWIN};
    for (size_t index = 0; index < sizeof(keys) / sizeof(keys[0]); ++index) {
        if (GetAsyncKeyState(keys[index]) & 0x8000) return false;
    }
    return true;
}

static bool process_integrity(HANDLE process, DWORD *integrity) {
    HANDLE token;
    if (!OpenProcessToken(process, TOKEN_QUERY, &token)) return false;
    union {
        TOKEN_MANDATORY_LABEL label;
        BYTE data[sizeof(TOKEN_MANDATORY_LABEL) + SECURITY_MAX_SID_SIZE];
    } buffer;
    DWORD size;
    bool available = GetTokenInformation(token, TokenIntegrityLevel, &buffer, sizeof(buffer), &size);
    CloseHandle(token);
    if (!available || !IsValidSid(buffer.label.Label.Sid)) return false;
    BYTE count = *GetSidSubAuthorityCount(buffer.label.Label.Sid);
    if (!count) return false;
    *integrity = *GetSidSubAuthority(buffer.label.Label.Sid, count - 1);
    return true;
}

static bool higher_integrity(DWORD process_id, DWORD own_integrity) {
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, process_id);
    if (!process) return false;
    DWORD integrity;
    bool higher = process_integrity(process, &integrity) && integrity > own_integrity;
    CloseHandle(process);
    return higher;
}

static bool target_is_elevated(DictationTarget target) {
    DWORD own_integrity;
    if (!process_integrity(GetCurrentProcess(), &own_integrity)) return false;
    if (higher_integrity(target.process, own_integrity)) return true;
    DWORD focus_process = 0;
    if (target.focus) GetWindowThreadProcessId(target.focus, &focus_process);
    return focus_process && focus_process != target.process && higher_integrity(focus_process, own_integrity);
}

static bool send_paste(DictationTarget target, bool terminal) {
    DWORD thread = GetWindowThreadProcessId(target.window, NULL);
    HKL layout = GetKeyboardLayout(thread);
    INPUT stroke[6];
    size_t count = 0;
    stroke[count++] = keyboard_input(VK_LCONTROL, 0, layout);
    if (terminal) stroke[count++] = keyboard_input(VK_LSHIFT, 0, layout);
    stroke[count++] = keyboard_input('V', 0, layout);
    const unsigned int pressed = (unsigned int)count;
    for (size_t index = pressed; index > 0; --index) {
        stroke[count] = stroke[index - 1];
        stroke[count++].ki.dwFlags = KEYEVENTF_KEYUP;
    }
    UINT sent = SendInput((UINT)count, stroke, sizeof(INPUT));
    if (sent == count) return true;
    if (sent) SendInput(pressed, stroke + pressed, sizeof(INPUT));
    return false;
}

static int paste_dictation(PasteClipboard *clipboard, WCHAR **wide_text, size_t chars, DictationTarget target,
                           bool terminal, const volatile LONG *activity, DWORD expected) {
    bool no_foreground = !target.window;
    if (no_foreground && !activity) return PASTE_TARGET_LOST;
    // Give a slow editor a bounded window to read the previous delayed paste
    // before replacing the clipboard with a back-to-back dictation.
    if (owns_clipboard(clipboard) && clipboard->delayed && !clipboard->rendered) {
        ULONGLONG wait_until = GetTickCount64() + QUEUED_READ_WAIT_MS;
        if (clipboard->max_restore_at && wait_until > clipboard->max_restore_at)
            wait_until = clipboard->max_restore_at;
        for (ULONGLONG now = GetTickCount64();
             now < wait_until && owns_clipboard(clipboard) && !clipboard->rendered;
             now = GetTickCount64()) {
            if (!no_foreground && !same_target(target, active_target())) break;
            serve_clipboard((DWORD)(wait_until - now));
        }
    }
    for (int attempt = 0; attempt < 25 && !can_send(target, false); ++attempt) {
        if (!same_target(target, active_target())) break;
        serve_clipboard(12);
    }
    if (!can_send(target, false)) return PASTE_TARGET_LOST;
    if (activity && (DWORD)*activity != expected) return PASTE_CONTINUATION_CHANGED;
    bool elevated = !no_foreground && target_is_elevated(target);
    bool shell = !no_foreground && shell_without_editor(target);
    bool copy_only = no_foreground || elevated || shell;
    // A shell window can acquire an editor without changing its top-level handle.
    if (!can_send(target, shell)) return PASTE_TARGET_LOST;
    // Copy the current take by itself. A guarded request may include the previous take.
    if (copy_only && activity && !no_foreground) return PASTE_CONTINUATION_CHANGED;
    int unavailable = elevated ? PASTE_TARGET_ELEVATED : PASTE_CLIPBOARD_UNAVAILABLE;
    if (!open_clipboard(clipboard->owner)) return unavailable;
    bool retain = owns_clipboard(clipboard);
    if (!retain) forget_restore(clipboard);
    // A manual paste needs the transcript to stay on the clipboard.
    bool can_restore = retain || (!copy_only && duplicate_clipboard(&clipboard->original));
    bool focused = can_send(target, shell);
    bool current = !activity || (DWORD)*activity == expected;
    clipboard->updating = true;
    bool emptied = (can_restore || copy_only) && focused && current && EmptyClipboard();
    clipboard->updating = false;
    bool placed = false;
    bool delayed = false;
    if (emptied) {
        clipboard->lost_ownership = false;
        clear_pending_text(clipboard);
        if (!copy_only) {
            SetLastError(ERROR_SUCCESS);
            SetClipboardData(CF_UNICODETEXT, NULL);
            if (GetLastError() == ERROR_SUCCESS && IsClipboardFormatAvailable(CF_UNICODETEXT)) {
                clipboard->pending_text = *wide_text;
                clipboard->pending_chars = chars;
                *wide_text = NULL;
                clipboard->delayed = true;
                clipboard->rendered = false;
                delayed = true;
                placed = true;
            }
        }
        if (!placed) {
            HGLOBAL eager = copy_wide_text(*wide_text, chars);
            if (eager) {
                if (SetClipboardData(CF_UNICODETEXT, eager)) {
                    placed = true;
                } else {
                    GlobalFree(eager);
                }
            }
        }
        if (placed) {
            disable_clipboard_persistence(L"CanIncludeInClipboardHistory");
            disable_clipboard_persistence(L"CanUploadToCloudClipboard");
            disable_clipboard_persistence(L"ExcludeClipboardContentFromMonitorProcessing");
        }
    }
    CloseClipboard();
    if (!emptied) {
        if (!retain) forget_restore(clipboard);
        if (!focused) return PASTE_TARGET_LOST;
        if (!current) return PASTE_CONTINUATION_CHANGED;
        return unavailable;
    }
    // Closing can add synthesized formats and advance the sequence number.
    clipboard->sequence = GetClipboardSequenceNumber();
    ULONGLONG now = GetTickCount64();
    clipboard->min_restore_at = now + MIN_RESTORE_MS;
    clipboard->max_restore_at = now + MAX_RESTORE_MS;
    clipboard->restore_at = delayed ? clipboard->max_restore_at : clipboard->min_restore_at;
    int result = unavailable;
    if (placed) {
        if (copy_only && !can_restore) {
            result = owns_clipboard(clipboard) ? PASTE_COPIED : PASTE_INPUT_UNAVAILABLE;
            forget_restore(clipboard);
            return result;
        }
        if (!owns_clipboard(clipboard) || !can_send(target, shell)) result = PASTE_TARGET_LOST;
        else if (activity && (DWORD)*activity != expected) result = PASTE_CONTINUATION_CHANGED;
        else if (copy_only || !send_paste(target, terminal)) {
            // Keep the text eagerly for a manual paste, unless a newer copy already won.
            bool materialized = materialize_clipboard(clipboard);
            if (materialized && owns_clipboard(clipboard)) {
                forget_restore(clipboard);
                return PASTE_COPIED;
            }
            try_restore_clipboard(clipboard);
            return PASTE_INPUT_UNAVAILABLE;
        } else result = 0;
    }
    if (result) {
        try_restore_clipboard(clipboard);
        return result;
    }
    ULONGLONG sent_at = GetTickCount64();
    ULONGLONG deadline = sent_at + SETTLE_MS;
    if (owns_clipboard(clipboard)) {
        clipboard->min_restore_at = sent_at + MIN_RESTORE_MS;
        clipboard->max_restore_at = sent_at + MAX_RESTORE_MS;
        clipboard->restore_at = (delayed && !clipboard->rendered) ? clipboard->max_restore_at : clipboard->min_restore_at;
    }
    for (ULONGLONG tick = GetTickCount64(); tick < deadline; tick = GetTickCount64())
        serve_clipboard((DWORD)(deadline - tick));
    return 0;
}

static int paste_request(PasteClipboard *clipboard, const PasteRequest *request, const char *payload) {
    bool valid_target = request->window ? request->process != 0
        : !request->focus && !request->process && request->channel[0];
    if (!valid_target || request->terminal > 1) return 2;
    char token[33] = {0}, name[64];
    HANDLE mapping = NULL;
    const volatile LONG *activity = NULL;
    if (request->channel[0]) {
        memcpy(token, request->channel, sizeof(request->channel));
        if (!dictation_activity_name(token, name)) return 2;
        mapping = OpenFileMappingA(FILE_MAP_READ, FALSE, name);
        if (mapping) activity = MapViewOfFile(mapping, FILE_MAP_READ, 0, 0, sizeof(LONG));
        if (!activity) {
            if (mapping) CloseHandle(mapping);
            return PASTE_CONTINUATION_CHANGED;
        }
    }
    size_t chars = 0;
    WCHAR *wide_text = decode_transcript(payload, request->length, &chars);
    DictationTarget target = {(HWND)(uintptr_t)request->window, (HWND)(uintptr_t)request->focus, request->process};
    int result = wide_text
        ? paste_dictation(clipboard, &wide_text, chars, target, request->terminal, activity, request->revision) : 2;
    free(wide_text);
    if (activity) UnmapViewOfFile((const void *)activity);
    if (mapping) CloseHandle(mapping);
    return result;
}

static bool read_request_bytes(HANDLE pipe, void *destination, DWORD length) {
    char *data = destination;
    while (length) {
        DWORD received;
        if (!ReadFile(pipe, data, length, &received, NULL) || !received) return false;
        data += received;
        length -= received;
    }
    return true;
}

static DWORD WINAPI read_paste_requests(void *context) {
    PasteWorker *worker = context;
    HANDLE input = GetStdHandle(STD_INPUT_HANDLE), output = GetStdHandle(STD_OUTPUT_HANDLE);
    while (read_request_bytes(input, &worker->request, sizeof(worker->request))) {
        DWORD length = worker->request.length;
        if (!length || length > sizeof(worker->payload)
            || !read_request_bytes(input, worker->payload, length)) break;
        SetEvent(worker->request_ready);
        if (WaitForSingleObject(worker->reply_ready, INFINITE) != WAIT_OBJECT_0) break;
        DWORD sent;
        if (!WriteFile(output, &worker->status, sizeof(worker->status), &sent, NULL)
            || sent != sizeof(worker->status)) break;
    }
    return 0;
}

static HWND create_clipboard_owner(PasteClipboard *clipboard) {
    static const WCHAR class_name[] = L"JaroPasteClipboardOwner";
    WNDCLASSW klass = {
        .lpfnWndProc = clipboard_window_proc,
        .hInstance = GetModuleHandleW(NULL),
        .lpszClassName = class_name,
    };
    if (!RegisterClassW(&klass) && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) return NULL;
    return CreateWindowExW(0, class_name, L"", 0, 0, 0, 0, 0, HWND_MESSAGE, NULL, klass.hInstance, clipboard);
}

int serve_dictation_pastes(void) {
    if (FAILED(OleInitialize(NULL))) return PASTE_CLIPBOARD_UNAVAILABLE;
    PasteClipboard clipboard = {0};
    clipboard.owner = create_clipboard_owner(&clipboard);
    PasteWorker worker = {
        .request_ready = CreateEventW(NULL, FALSE, FALSE, NULL),
        .reply_ready = CreateEventW(NULL, FALSE, FALSE, NULL)
    };
    HANDLE reader = clipboard.owner && worker.request_ready && worker.reply_ready
        ? CreateThread(NULL, 0, read_paste_requests, &worker, 0, NULL) : NULL;
    if (reader) {
        // Pipe reads can block while idle. Keep the clipboard timer and messages
        // on its owning thread, with just one request in flight.
        HANDLE signal[] = {reader, worker.request_ready};
        for (;;) {
            ULONGLONG now = GetTickCount64();
            if (clipboard.restore_at && now >= clipboard.restore_at) {
                try_restore_clipboard(&clipboard);
                now = GetTickCount64();
            }
            DWORD wait = !clipboard.restore_at ? INFINITE
                : (clipboard.restore_at > now ? (DWORD)(clipboard.restore_at - now) : 0);
            DWORD result = MsgWaitForMultipleObjectsEx(2, signal, wait, QS_ALLINPUT, MWMO_INPUTAVAILABLE);
            if (result == WAIT_OBJECT_0) break;
            if (result == WAIT_OBJECT_0 + 1) {
                worker.status = (BYTE)paste_request(&clipboard, &worker.request, worker.payload);
                SetEvent(worker.reply_ready);
            } else if (result == WAIT_OBJECT_0 + 2) {
                serve_clipboard(0);
            } else if (result == WAIT_FAILED) {
                restore_clipboard(&clipboard);
                ExitProcess(PASTE_CLIPBOARD_UNAVAILABLE);
            }
        }
        CloseHandle(reader);
    }
    if (clipboard.restore_at) {
        HANDLE output = GetStdHandle(STD_OUTPUT_HANDLE);
        if (output && output != INVALID_HANDLE_VALUE) {
            BYTE handoff = PASTE_SHUTDOWN_RESTORING;
            DWORD sent = 0;
            WriteFile(output, &handoff, sizeof(handoff), &sent, NULL);
            CloseHandle(output);
        }
    }
    finish_clipboard_shutdown(&clipboard);
    if (worker.reply_ready) CloseHandle(worker.reply_ready);
    if (worker.request_ready) CloseHandle(worker.request_ready);
    if (clipboard.owner) DestroyWindow(clipboard.owner);
    OleUninitialize();
    return reader ? 0 : PASTE_CLIPBOARD_UNAVAILABLE;
}
