#define WIN32_LEAN_AND_MEAN
#define OEMRESOURCE
#include <windows.h>
#include <shellscalingapi.h>
#include <errno.h>
#include <stdint.h>
#include <string.h>
#include <wchar.h>
#include <wctype.h>

enum { OFFER, OFFER_OPTIONS, RECORDING, AUTOMATIC, ENDING, SWITCHING, SAVING, SCREEN,
       ANNOTATION_SEND, ANNOTATION_UNDO, ANNOTATION_RESULT, FINISHED };
enum { CARD_WIDTH = 328, LIVE_HEIGHT = 145, LIVE_WARNING_HEIGHT = 169, AUDIO_NOTICE = 5 };
enum { FINISHED_STAY_MS = 15000 };
enum { LEVEL_FIRST = '!', LEVEL_LAST = '/' };
static int mode, seconds;
static int audio_level;
static const wchar_t *provider;
static const char *result;
static ULONGLONG started;
static UINT dpi = 96;
static HFONT title_font, body_font;
static BOOL allow_always;
static BOOL allow_pen;
static BOOL annotation_held;
static ULONGLONG annotation_remaining;
static ULONGLONG annotation_changed;

static BOOL announce(const char *message);

static BOOL annotation_visible(HWND window) {
    if (!IsWindowVisible(window) || IsIconic(window)) return FALSE;
    HDESK desktop = OpenInputDesktop(0, FALSE, DESKTOP_READOBJECTS);
    if (!desktop) return FALSE;
    wchar_t name[64];
    BOOL visible = GetUserObjectInformationW(desktop, UOI_NAME, name, sizeof(name), NULL) && !wcscmp(name, L"Default");
    CloseDesktop(desktop);
    return visible;
}

static void annotation_pointer(HWND window) {
    POINT point;
    if (!GetCursorPos(&point)) return;
    HWND hit = WindowFromPoint(point);
    BOOL held = hit == window || IsChild(window, hit);
    if (held == annotation_held) return;
    ULONGLONG now = GetTickCount64(), elapsed = now - annotation_changed;
    if (held) annotation_remaining = elapsed < annotation_remaining ? annotation_remaining - elapsed : 0;
    else if (annotation_remaining < 1000) annotation_remaining = 1000;
    annotation_changed = now;
    annotation_held = held;
    if (mode == ANNOTATION_SEND) announce(held ? "hold\n" : "resume\n");
}

static BOOL countdown(void) {
    return mode == ENDING || mode == SWITCHING;
}

static BOOL meeting_live(void) {
    return mode == RECORDING || mode == AUTOMATIC;
}

static int scale(int px) {
    return MulDiv(px, dpi, 96);
}

static ULONGLONG panel_remaining(ULONGLONG now) {
    ULONGLONG elapsed = annotation_held ? 0 : now - annotation_changed;
    return elapsed < annotation_remaining ? annotation_remaining - elapsed : 0;
}

static RECT finished_track(void) {
    return (RECT){scale(15), scale(98), scale(CARD_WIDTH - 15), scale(101)};
}

static void round_card(HWND window, int width, int height) {
    HRGN region = CreateRoundRectRgn(0, 0, width + 1, height + 1, scale(28), scale(28));
    if (region && !SetWindowRgn(window, region, FALSE)) DeleteObject(region);
}

static void show_audio_notice(HWND window, unsigned int missing) {
    static const wchar_t *const notices[] = {
        L"", L"Microphone reconnecting…", L"Computer audio reconnecting…", L"Both audio inputs reconnecting…",
    };
    HWND label = GetDlgItem(window, AUDIO_NOTICE);
    SetWindowTextW(label, notices[missing]);
    BOOL show = missing != 0;
    if (IsWindowVisible(label) != show) {
        int width = scale(CARD_WIDTH), height = scale(show ? LIVE_WARNING_HEIGHT : LIVE_HEIGHT);
        ShowWindow(label, show ? SW_SHOWNOACTIVATE : SW_HIDE);
        round_card(window, width, height);
        SetWindowPos(window, NULL, 0, 0, width, height, SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE);
        InvalidateRect(window, NULL, FALSE);
    }
}

static const wchar_t *summary(void) {
    switch (mode) {
    case OFFER: return L"Call detected";
    case OFFER_OPTIONS: return L"Change anytime in Settings";
    case AUTOMATIC: return L"Recording automatically";
    case ENDING: return L"Call ended";
    case SWITCHING: return L"Call changed";
    case SAVING: return L"Saving meeting";
    case FINISHED: return L"Meeting transcript is ready";
    case SCREEN: return L"Recording screen";
    case ANNOTATION_SEND: return L"Send annotation to OpenCode";
    case ANNOTATION_UNDO: return L"Queued in OpenCode";
    case ANNOTATION_RESULT: return L"Annotation saved in Sessions";
    default: return L"Recording meeting";
    }
}

static void write_text(HDC dc, RECT area, const wchar_t *content, HFONT font, COLORREF color, UINT style) {
    HGDIOBJ previous = SelectObject(dc, font);
    SetBkMode(dc, TRANSPARENT);
    SetTextColor(dc, color);
    DrawTextW(dc, content, -1, &area, style | DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_END_ELLIPSIS);
    SelectObject(dc, previous);
}

static void panel_paint(HWND window) {
    PAINTSTRUCT paint;
    HDC dc = BeginPaint(window, &paint);
    RECT area;
    GetClientRect(window, &area);
    HBRUSH background = CreateSolidBrush(RGB(32, 32, 41));
    FillRect(dc, &paint.rcPaint, background);
    DeleteObject(background);
    RECT title = {scale(15), scale(11), area.right - scale(mode == FINISHED ? 76 : 15), scale(33)};
    write_text(dc, title, provider, title_font, RGB(240, 238, 246), DT_LEFT);
    wchar_t status[112];
    ULONGLONG now = GetTickCount64();
    int time = (int)((now - started) / 1000);
    const wchar_t *subtitle = summary();
    if (mode == ANNOTATION_SEND && !annotation_held) {
        time = (int)((panel_remaining(now) + 999) / 1000);
        if (time) swprintf(status, ARRAYSIZE(status), L"Sending to OpenCode in %d…", time);
        else swprintf(status, ARRAYSIZE(status), L"Verifying the OpenCode destination…");
        subtitle = status;
    } else if (mode == ANNOTATION_SEND) {
        subtitle = L"Automatic send paused";
    } else if (countdown()) {
        time = seconds > time ? seconds - time : 1;
        swprintf(status, ARRAYSIZE(status), L"%ls · Stops in %d seconds", summary(), time);
        subtitle = status;
    } else if (mode == RECORDING || mode == AUTOMATIC || mode == SCREEN || mode == FINISHED) {
        time = seconds + (mode == FINISHED ? 0 : time);
        swprintf(status, ARRAYSIZE(status), L"%ls · %d:%02d", summary(), time / 60, time % 60);
        subtitle = status;
    }
    RECT detail = {title.left, title.bottom, area.right - scale(meeting_live() ? 85 : 15), scale(54)};
    write_text(dc, detail, subtitle, body_font, mode == SCREEN ? RGB(255, 167, 171) : RGB(181, 177, 193), DT_LEFT);
    if (meeting_live() || mode == FINISHED) {
        RECT track = meeting_live() ? (RECT){area.right - scale(75), scale(41), area.right - scale(15), scale(45)}
                                   : finished_track();
        HBRUSH brush = (HBRUSH)GetStockObject(DC_BRUSH);
        SetDCBrushColor(dc, RGB(73, 72, 88));
        FillRect(dc, &track, brush);
        int level = meeting_live() ? audio_level : (int)panel_remaining(now);
        int maximum = meeting_live() ? LEVEL_LAST - LEVEL_FIRST : FINISHED_STAY_MS;
        track.right = track.left + MulDiv(track.right - track.left, level, maximum);
        SetDCBrushColor(dc, RGB(191, 179, 238));
        FillRect(dc, &track, brush);
    }
    EndPaint(window, &paint);
}

static void button_paint(const DRAWITEMSTRUCT *item) {
    BOOL primary = item->CtlID == 1 && (mode == OFFER || mode == OFFER_OPTIONS || mode == ANNOTATION_UNDO ||
                                       mode == FINISHED || countdown());
    BOOL pressed = (item->itemState & ODS_SELECTED) != 0;
    HBRUSH fill = CreateSolidBrush(primary ? (pressed ? RGB(193, 180, 238) : RGB(222, 214, 255)) :
                                           (pressed ? RGB(68, 66, 82) : RGB(49, 48, 63)));
    HPEN border = CreatePen(PS_SOLID, 1, primary ? RGB(222, 214, 255) : RGB(73, 72, 88));
    HGDIOBJ old_brush = SelectObject(item->hDC, fill), old_pen = SelectObject(item->hDC, border);
    RECT area = item->rcItem;
    RoundRect(item->hDC, area.left, area.top, area.right, area.bottom, scale(16), scale(16));
    SelectObject(item->hDC, old_pen);
    SelectObject(item->hDC, old_brush);
    DeleteObject(fill);
    DeleteObject(border);
    wchar_t label[32];
    GetWindowTextW(item->hwndItem, label, ARRAYSIZE(label));
    write_text(item->hDC, area, label, body_font, primary ? RGB(37, 34, 56) : RGB(240, 238, 246), DT_CENTER);
}

static LRESULT CALLBACK panel(HWND window, UINT message, WPARAM w, LPARAM l) {
    switch (message) {
    case WM_MOUSEACTIVATE: return MA_NOACTIVATE;
    case WM_PAINT: panel_paint(window); return 0;
    case WM_DRAWITEM: button_paint((DRAWITEMSTRUCT *)l); return TRUE;
    case WM_CTLCOLORSTATIC:
        if (GetDlgCtrlID((HWND)l) == AUDIO_NOTICE) {
            HDC dc = (HDC)w;
            SetTextColor(dc, RGB(255, 209, 147));
            SetBkColor(dc, RGB(32, 32, 41));
            SetDCBrushColor(dc, RGB(32, 32, 41));
            return (LRESULT)GetStockObject(DC_BRUSH);
        }
        break;
    case WM_APP + 1:
        if (mode == ANNOTATION_SEND) {
            annotation_pointer(window);
            char reply[64];
            wsprintfA(reply, "confirm %s %s\n", (const char *)l,
                !annotation_visible(window) ? "unavailable" : annotation_held ? "held" : "ready");
            announce(reply);
        }
        return 0;
    case WM_APP + 2:
        if (meeting_live() && w >= '0' && w <= '3') {
            show_audio_notice(window, (unsigned int)(w - '0'));
        } else if (meeting_live() && w >= LEVEL_FIRST && w <= LEVEL_LAST) {
            audio_level = (int)w - LEVEL_FIRST;
            RECT client;
            GetClientRect(window, &client);
            RECT change = {client.right - scale(75), scale(41), client.right - scale(15), scale(45)};
            InvalidateRect(window, &change, FALSE);
        } else if ((mode == FINISHED || meeting_live()) && (w == 'c' || w == 'C' || w == 'p' || w == 'P')) {
            HWND button = GetDlgItem(window, w == 'p' || w == 'P' ? 3 : 2);
            SetWindowTextW(button, w == 'c' || w == 'p' ? L"Copied" : L"Copy failed");
            EnableWindow(button, TRUE);
            InvalidateRect(button, NULL, TRUE);
        }
        return 0;
    case WM_TIMER: {
        if (mode == ANNOTATION_SEND || mode == ANNOTATION_UNDO || mode == FINISHED) annotation_pointer(window);
        if ((mode == ANNOTATION_UNDO || mode == FINISHED) && !annotation_held && !panel_remaining(GetTickCount64())) {
            DestroyWindow(window);
            return 0;
        }
        RECT change = mode == FINISHED ? finished_track() : (RECT){0, scale(33), scale(CARD_WIDTH), scale(54)};
        InvalidateRect(window, &change, FALSE);
        return 0;
    }
    case WM_COMMAND:
        if (HIWORD(w) != BN_CLICKED || !l) break;
        if (mode == OFFER) {
            if (LOWORD(w) == 1) result = "record";
            else if (LOWORD(w) == 2) result = "dismiss";
            else if (LOWORD(w) == 3) result = "more";
        } else if (mode == OFFER_OPTIONS) {
            if (LOWORD(w) == 1 && allow_always) result = "always";
            else if (LOWORD(w) == 2) result = "never";
            else if (LOWORD(w) == 3) result = "back";
        } else if (mode == SCREEN && LOWORD(w) == 2 && allow_pen) {
            if (!announce("pen\n")) DestroyWindow(window);
        } else if (mode == ANNOTATION_SEND && LOWORD(w) == 1) {
            result = "cancel";
        } else if (mode == ANNOTATION_UNDO && LOWORD(w) == 1) {
            result = "undo";
        } else if (mode == FINISHED || meeting_live()) {
            if (LOWORD(w) == 2 || LOWORD(w) == 3) {
                EnableWindow((HWND)l, FALSE);
                SetWindowTextW((HWND)l, L"Copying…");
                InvalidateRect((HWND)l, NULL, TRUE);
                if (!announce(LOWORD(w) == 2 ? "copy\n" : "prompt\n")) DestroyWindow(window);
            } else if (LOWORD(w) == 1) result = mode == FINISHED ? "open" : "stop";
            else if (mode == FINISHED && LOWORD(w) == 4) result = "dismiss";
            else if (meeting_live() && LOWORD(w) == 4 && !announce("open\n")) DestroyWindow(window);
        } else if (LOWORD(w) == 1) {
            result = countdown() ? "keep" : "stop";
        } else if (LOWORD(w) == 2) result = "stop";
        if (result) DestroyWindow(window);
        return 0;
    case WM_DESTROY: PostQuitMessage(0); return 0;
    }
    return DefWindowProcW(window, message, w, l);
}

static DWORD WINAPI watch_parent(void *window) {
    HANDLE input = GetStdHandle(STD_INPUT_HANDLE);
    if (mode == ANNOTATION_SEND) {
        char line[45], byte;
        DWORD count;
        size_t size = 0;
        while (ReadFile(input, &byte, 1, &count, NULL) && count) {
            if (byte == '\n') {
                if (size == 44 && !memcmp(line, "confirm ", 8)) {
                    line[size] = '\0';
                    SendMessageW(window, WM_APP + 1, 0, (LPARAM)(line + 8));
                }
                size = 0;
            } else if (size < sizeof(line)) line[size++] = byte;
        }
        PostMessageW(window, WM_CLOSE, 0, 0);
        return 0;
    }
    char ignored;
    DWORD count;
    if (mode == FINISHED || meeting_live()) {
        while (ReadFile(input, &ignored, 1, &count, NULL) && count)
            PostMessageW(window, WM_APP + 2, (WPARAM)ignored, 0);
    } else ReadFile(input, &ignored, 1, &count, NULL);
    PostMessageW(window, WM_CLOSE, 0, 0);
    return 0;
}

static BOOL button(HWND window, HINSTANCE instance, const wchar_t *label, int id, int x, int width) {
    BOOL close = mode == FINISHED && id == 4;
    int y = close ? 8 : meeting_live() && (id == 1 || id == 4) ? 103 : 64;
    return CreateWindowExW(0, L"BUTTON", label, WS_CHILD | WS_VISIBLE | BS_OWNERDRAW,
        scale(x), scale(y), scale(width), scale(close ? 25 : 29),
        window, (HMENU)(INT_PTR)id, instance, NULL) != NULL;
}

static BOOL announce(const char *message) {
    DWORD count, size = (DWORD)lstrlenA(message);
    return WriteFile(GetStdHandle(STD_OUTPUT_HANDLE), message, size, &count, NULL) && count == size;
}

static HMONITOR screen_monitor(const wchar_t *target) {
    wchar_t *end;
    errno = 0;
    unsigned long long handle = wcstoull(target, &end, 16);
    if (!iswxdigit(*target) || errno || !handle || handle > UINTPTR_MAX) return NULL;
    if (!*end) return (HMONITOR)(uintptr_t)handle;
    if (*end != L':' || !iswdigit(end[1])) return NULL;
    unsigned long expected = wcstoul(end + 1, &end, 10);
    if (errno || *end) return NULL;
    if (!expected) return (HMONITOR)(uintptr_t)handle;

    HWND window = (HWND)(uintptr_t)handle;
    DWORD process = 0;
    if (!GetWindowThreadProcessId(window, &process) || process != expected ||
        !IsWindowVisible(window) || IsIconic(window) || GetAncestor(window, GA_ROOT) != window) return NULL;
    return MonitorFromWindow(window, MONITOR_DEFAULTTONEAREST);
}

int wmain(int argc, wchar_t **argv) {
    if (argc < 4 || argc > 6) return 2;
    const wchar_t *const modes[] = {L"offer", L"offer-options", L"recording", L"automatic", L"ending", L"switching",
        L"saving", L"screen", L"annotation-send", L"annotation-undo", L"annotation-result", L"finished"};
    while (mode < (int)ARRAYSIZE(modes) && wcscmp(modes[mode], argv[1])) mode++;
    wchar_t *end;
    long parsed = wcstol(argv[3], &end, 10);
    if (mode == (int)ARRAYSIZE(modes) || end == argv[3] || *end || parsed < 0 || parsed > 86400) return 2;
    allow_always = argc == 5 && mode == OFFER_OPTIONS && !wcscmp(argv[4], L"always");
    allow_pen = argc == 6 && mode == SCREEN && !wcscmp(argv[5], L"pen");
    if ((mode == SCREEN && argc < 5) || (argc == 5 && !allow_always && mode != SCREEN) ||
        (argc == 6 && !allow_pen)) return 2;
    provider = argv[2];
    seconds = (int)parsed;
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    HMONITOR monitor = mode == SCREEN ? screen_monitor(argv[4]) :
        MonitorFromWindow(GetForegroundWindow(), MONITOR_DEFAULTTOPRIMARY);
    MONITORINFO screen = {.cbSize = sizeof(screen)};
    if (!monitor || !GetMonitorInfoW(monitor, &screen)) return 3;
    UINT vertical_dpi;
    if (GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, &dpi, &vertical_dpi) != S_OK) dpi = 96;
    HINSTANCE instance = GetModuleHandleW(NULL);
    WNDCLASSW kind = {.lpfnWndProc = panel, .hInstance = instance,
        .hCursor = LoadCursorW(NULL, MAKEINTRESOURCEW(OCR_NORMAL)), .lpszClassName = L"JaroMeetingControls"};
    if (!RegisterClassW(&kind)) return 3;
    title_font = CreateFontW(-scale(17), 0, 0, 0, FW_SEMIBOLD, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
        OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Segoe UI");
    body_font = CreateFontW(-scale(14), 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
        OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Segoe UI");
    const wchar_t *title = mode == FINISHED ? L"Jaro Finished Meeting" : mode == SCREEN ? L"Jaro Screen Recording" :
        mode == ANNOTATION_SEND ? L"Jaro Automatic Send" :
        mode == ANNOTATION_UNDO || mode == ANNOTATION_RESULT ? L"Jaro Annotation Delivery" : L"Jaro Meeting Controls";
    HWND window = CreateWindowExW(WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
        kind.lpszClassName, title,
        WS_POPUP | WS_CLIPCHILDREN, 0, 0, 0, 0, NULL, NULL, instance, NULL);
    if (!window || !title_font || !body_font) return 3;
    if (mode == SCREEN) SetWindowDisplayAffinity(window, 0x11); // WDA_EXCLUDEFROMCAPTURE
    BOOL controls;
    switch (mode) {
    case OFFER: controls = button(window, instance, L"Options", 3, 59, 78) &&
                           button(window, instance, L"Not now", 2, 145, 78) &&
                           button(window, instance, L"Record", 1, 231, 82); break;
    case OFFER_OPTIONS:
        controls = button(window, instance, L"Cancel", 3, allow_always ? 29 : 128, 70) &&
                   button(window, instance, L"Never offer", 2, allow_always ? 107 : 206, 92) &&
                   (!allow_always || button(window, instance, L"Always record", 1, 207, 106));
        break;
    case ENDING:
    case SWITCHING: controls = button(window, instance, L"Keep recording", 1, 80, 116) &&
                            button(window, instance, L"Stop & Save", 2, 204, 109); break;
    case SAVING:
    case ANNOTATION_RESULT: controls = TRUE; break;
    case ANNOTATION_SEND: controls = button(window, instance, L"Cancel send", 1, 204, 109); break;
    case ANNOTATION_UNDO: controls = button(window, instance, L"Undo send", 1, 204, 109); break;
    case FINISHED: controls = button(window, instance, L"Open", 1, 15, 56) &&
                             button(window, instance, L"Copy transcript", 2, 78, 107) &&
                             button(window, instance, L"Copy agent prompt", 3, 192, 121) &&
                             button(window, instance, L"Close", 4, 260, 53); break;
    case RECORDING:
    case AUTOMATIC: controls = button(window, instance, L"Copy transcript", 2, 78, 107) &&
                               button(window, instance, L"Copy agent prompt", 3, 192, 121) &&
                               button(window, instance, L"Open in Jaro", 4, 91, 106) &&
                               button(window, instance, L"Stop & Save", 1, 204, 109); break;
    case SCREEN: controls = button(window, instance, L"Stop & Save", 1, 204, 109) &&
                            (!allow_pen || button(window, instance, L"Toggle pen", 2, 96, 100)); break;
    default: controls = button(window, instance, L"Stop & Save", 1, 204, 109); break;
    }
    if (!controls) return 3;
    if (meeting_live()) {
        HWND label = CreateWindowExW(0, L"STATIC", L"", WS_CHILD | SS_LEFT | SS_ENDELLIPSIS | SS_NOPREFIX,
            scale(15), scale(140), scale(CARD_WIDTH - 30), scale(22),
            window, (HMENU)(INT_PTR)AUDIO_NOTICE, instance, NULL);
        if (!label) return 3;
        SendMessageW(label, WM_SETFONT, (WPARAM)body_font, FALSE);
    }
    int width = scale(CARD_WIDTH), height = scale(mode == SAVING || mode == ANNOTATION_RESULT ? 66 : meeting_live() ? LIVE_HEIGHT : 106);
    round_card(window, width, height);
    started = GetTickCount64();
    annotation_changed = started;
    annotation_remaining = mode == FINISHED ? FINISHED_STAY_MS : seconds * 1000ULL;
    HANDLE parent = CreateThread(NULL, 0, watch_parent, window, 0, NULL);
    if (!parent || !SetTimer(window, 1, mode == ANNOTATION_SEND || mode == FINISHED ? 100 : 250, NULL) ||
        !SetWindowPos(window, HWND_TOPMOST, screen.rcWork.right - width - scale(24), screen.rcWork.top + scale(38),
                      width, height, SWP_SHOWWINDOW | SWP_NOACTIVATE)) return 3;
    if (mode == SCREEN && !announce("ready\n")) return 3;
    if (mode == ANNOTATION_SEND) {
        if (!annotation_visible(window) || !announce("shown\n")) return 3;
        annotation_pointer(window);
    }
    MSG message;
    while (GetMessageW(&message, NULL, 0, 0) > 0) DispatchMessageW(&message);
    CancelSynchronousIo(parent);
    CloseHandle(parent);
    DeleteObject(title_font);
    DeleteObject(body_font);
    if (result) {
        announce(result);
        announce("\n");
    }
    return 0;
}
