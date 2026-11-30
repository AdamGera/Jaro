#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellscalingapi.h>
#include <uiautomationclient.h>
#include <uiautomationcoreapi.h>
#include <wchar.h>
#include "dictation_meter.h"

static int processing;
static BOOL paste_copied;
static double level;
static ULONGLONG started;
static UINT dpi = 96;
static HMONITOR dock_monitor;
static RECT anchor;
static int work_bottom;
static const WCHAR paste_message[] = L"Paste blocked. Dictation copied.";
static const WCHAR *status_name, *announced_status;
static HWND status_window;
// The one provider lives for the lifetime of this helper process.
static LONG status_references = 1;
#define METER_FRAME (WM_APP + 1)
enum { DRAW_TIMER = 1, DOCK_TIMER = 2, NOTICE_TIMER = 3 };
enum { LIVE_REGION_START_DELAY_MS = 100 };

static ULONG STDMETHODCALLTYPE status_add_ref(IRawElementProviderSimple *self) {
    (void)self;
    return InterlockedIncrement(&status_references);
}

static ULONG STDMETHODCALLTYPE status_release(IRawElementProviderSimple *self) {
    (void)self;
    return InterlockedDecrement(&status_references);
}

static HRESULT STDMETHODCALLTYPE status_query(IRawElementProviderSimple *self, REFIID iid, void **object) {
    *object = NULL;
    if (!IsEqualIID(iid, &IID_IUnknown) && !IsEqualIID(iid, &IID_IRawElementProviderSimple)) return E_NOINTERFACE;
    *object = self;
    status_add_ref(self);
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE status_options(IRawElementProviderSimple *self, enum ProviderOptions *options) {
    (void)self;
    *options = ProviderOptions_ServerSideProvider | ProviderOptions_UseComThreading;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE status_pattern(IRawElementProviderSimple *self, PATTERNID pattern, IUnknown **object) {
    (void)self; (void)pattern;
    *object = NULL;
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE status_property(IRawElementProviderSimple *self, PROPERTYID property, VARIANT *value) {
    (void)self;
    VariantInit(value);
    if (!status_window) return UIA_E_ELEMENTNOTAVAILABLE;
    switch (property) {
    case UIA_NamePropertyId:
    case UIA_HelpTextPropertyId:
        value->bstrVal = SysAllocString(property == UIA_NamePropertyId && status_name ? status_name : L"Dictation");
        if (!value->bstrVal) return E_OUTOFMEMORY;
        value->vt = VT_BSTR;
        break;
    case UIA_ControlTypePropertyId:
        value->vt = VT_I4;
        value->lVal = UIA_TextControlTypeId;
        break;
    case UIA_LiveSettingPropertyId:
        value->vt = VT_I4;
        value->lVal = Polite;
        break;
    case UIA_IsControlElementPropertyId:
    case UIA_IsContentElementPropertyId:
    case UIA_IsKeyboardFocusablePropertyId:
        value->vt = VT_BOOL;
        value->boolVal = property == UIA_IsKeyboardFocusablePropertyId ? VARIANT_FALSE : VARIANT_TRUE;
        break;
    }
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE status_host(IRawElementProviderSimple *self, IRawElementProviderSimple **host) {
    (void)self;
    *host = NULL;
    return status_window ? UiaHostProviderFromHwnd(status_window, host) : UIA_E_ELEMENTNOTAVAILABLE;
}

static IRawElementProviderSimpleVtbl status_methods = {
    status_query, status_add_ref, status_release, status_options, status_pattern, status_property, status_host,
};
static IRawElementProviderSimple status_provider = {&status_methods};

static void announce_status(void) {
    if (!status_window || status_name == announced_status) return;
    // Let the nonactivating window enter the accessibility tree before its first event.
    if (!announced_status && GetTickCount64() - started < LIVE_REGION_START_DELAY_MS) return;
    announced_status = status_name;
    UiaRaiseAutomationEvent(&status_provider, UIA_LiveRegionChangedEventId);
}

static int scaled(int value) {
    return MulDiv(value, dpi, 96);
}

static int clear_capture_cards(void) {
    int y = anchor.top, previous;
    int gap = scaled(8), height = anchor.bottom - anchor.top;
    do {
        previous = y;
        // Meeting and Annotate cards share this class and keep their positions.
        for (HWND card = NULL; (card = FindWindowExW(NULL, card, L"JaroMeetingControls", NULL));) {
            RECT box;
            if (!IsWindowVisible(card) || IsIconic(card) ||
                MonitorFromWindow(card, MONITOR_DEFAULTTONULL) != dock_monitor || !GetWindowRect(card, &box)) continue;
            if (anchor.left >= box.right + gap || anchor.right + gap <= box.left ||
                y >= box.bottom + gap || y + height + gap <= box.top) continue;
            if (box.bottom + gap + height <= work_bottom) y = box.bottom + gap;
        }
    } while (y != previous);
    return y;
}

static void paint(HWND window) {
    PAINTSTRUCT paint;
    HDC destination = BeginPaint(window, &paint);
    RECT rect;
    GetClientRect(window, &rect);
    HDC buffer = CreateCompatibleDC(destination);
    HBITMAP bitmap = buffer ? CreateCompatibleBitmap(destination, rect.right, rect.bottom) : NULL;
    HGDIOBJ old_bitmap = bitmap ? SelectObject(buffer, bitmap) : NULL;
    HDC dc = bitmap ? buffer : destination;
    HBRUSH background = CreateSolidBrush(RGB(23, 24, 36));
    FillRect(dc, &rect, background);
    DeleteObject(background);
    HPEN border = CreatePen(PS_SOLID, 1, RGB(68, 68, 88));
    HGDIOBJ old_pen = SelectObject(dc, border);
    HGDIOBJ old_brush = SelectObject(dc, GetStockObject(NULL_BRUSH));
    RoundRect(dc, 0, 0, rect.right, rect.bottom, rect.bottom, rect.bottom);
    HBRUSH signal = NULL;
    if (paste_copied) {
        HFONT font = CreateFontW(-scaled(16), 0, 0, 0, FW_MEDIUM, FALSE, FALSE, FALSE,
                                 DEFAULT_CHARSET, 0, 0, 0, 0, L"Segoe UI");
        HGDIOBJ old_font = font ? SelectObject(dc, font) : NULL;
        RECT label = {scaled(16), 0, rect.right - scaled(16), rect.bottom};
        SetTextColor(dc, RGB(242, 239, 254));
        SetBkMode(dc, TRANSPARENT);
        DrawTextW(dc, paste_message, -1, &label,
                  DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX);
        if (font) {
            SelectObject(dc, old_font);
            DeleteObject(font);
        }
    } else {
        signal = CreateSolidBrush(processing ? RGB(144, 199, 190) : RGB(204, 195, 255));
        SelectObject(dc, GetStockObject(NULL_PEN));
        SelectObject(dc, signal);
        double elapsed = (GetTickCount64() - started) / 1000.0;
        int width = scaled(METER_BAR_WIDTH);
        for (int i = 0; i < METER_BARS; i++) {
            int height = (int)(meter_height(i, elapsed, level, processing) * dpi / 96 + 0.5);
            int x = (rect.right - width) / 2 + scaled((i - 2) * METER_GAP);
            int y = (rect.bottom - height) / 2;
            RoundRect(dc, x, y, x + width, y + height, width, width);
        }
    }
    SelectObject(dc, old_brush);
    SelectObject(dc, old_pen);
    if (signal) DeleteObject(signal);
    DeleteObject(border);
    if (bitmap) {
        BitBlt(destination, 0, 0, rect.right, rect.bottom, buffer, 0, 0, SRCCOPY);
        SelectObject(buffer, old_bitmap);
        DeleteObject(bitmap);
    }
    if (buffer) DeleteDC(buffer);
    EndPaint(window, &paint);
}

static DWORD WINAPI receive(void *context) {
    HWND window = context;
    HANDLE input = GetStdHandle(STD_INPUT_HANDLE);
    char data[256];
    DWORD length;
    Meter meter = {0};
    while (ReadFile(input, data, sizeof(data), &length, NULL) && length) {
        if (meter_read(&meter, data, length))
            PostMessageW(window, METER_FRAME, meter.processing, (LPARAM)(meter.level * 100 + .5));
    }
    PostMessageW(window, WM_CLOSE, 0, 0);
    return 0;
}

static LRESULT CALLBACK indicator(HWND window, UINT message, WPARAM w, LPARAM l) {
    switch (message) {
    case WM_PAINT: paint(window); return 0;
    case WM_NCHITTEST: return HTTRANSPARENT;
    case WM_MOUSEACTIVATE: return MA_NOACTIVATE;
    case WM_GETOBJECT:
        if (status_window && (LONG)l == UiaRootObjectId)
            return UiaReturnRawElementProvider(window, w, l, &status_provider);
        break;
    case METER_FRAME:
        processing = (int)w;
        status_name = processing ? L"Transcribing" : L"Recording";
        level = l / 100.0;
        return 0;
    case WM_TIMER:
        if (w == DOCK_TIMER) {
            int y = clear_capture_cards();
            RECT current;
            if (GetWindowRect(window, &current) && current.top != y) {
                SetWindowPos(window, NULL, anchor.left, y, 0, 0, SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOSIZE);
            }
        } else if (w == NOTICE_TIMER) {
            DestroyWindow(window);
        } else if (w == DRAW_TIMER) {
            announce_status();
            if (paste_copied) {
                if (announced_status) KillTimer(window, DRAW_TIMER);
            } else {
                InvalidateRect(window, NULL, FALSE);
            }
        }
        return 0;
    case WM_DESTROY:
        if (status_window) {
            status_window = NULL;
            UiaReturnRawElementProvider(window, 0, 0, NULL);
        }
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(window, message, w, l);
}

int wmain(int argc, wchar_t **argv) {
    paste_copied = argc == 3 && !wcscmp(argv[2], L"paste-copied");
    if ((argc != 2 && !paste_copied) || (wcscmp(argv[1], L"top") && wcscmp(argv[1], L"bottom"))) return 2;
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    HINSTANCE instance = GetModuleHandleW(NULL);
    WNDCLASSW kind = {.lpfnWndProc = indicator, .hInstance = instance, .lpszClassName = L"JaroDictationIndicator"};
    if (!RegisterClassW(&kind)) return 2;
    HWND window = CreateWindowExW(WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE |
        WS_EX_TRANSPARENT | WS_EX_LAYERED, kind.lpszClassName,
        paste_copied ? paste_message : L"Jaro Dictation Indicator",
        WS_POPUP, 0, 0, METER_WIDTH, METER_HEIGHT, NULL, NULL, instance, NULL);
    if (!window) return 2;

    HWND target = GetForegroundWindow();
    HMONITOR monitor = MonitorFromWindow(target, MONITOR_DEFAULTTOPRIMARY);
    MONITORINFO bounds = {.cbSize = sizeof(bounds)};
    if (!GetMonitorInfoW(monitor, &bounds)) return 2;
    UINT vertical_dpi;
    if (GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, &dpi, &vertical_dpi) != S_OK) dpi = 96;
    RECT work = bounds.rcWork;
    int width = min(scaled(paste_copied ? 290 : METER_WIDTH), work.right - work.left);
    int height = scaled(paste_copied ? 44 : METER_HEIGHT);
    int inset = scaled(METER_MARGIN + (paste_copied ? METER_HEIGHT + 8 : 0));
    int x = (work.left + work.right - width) / 2;
    BOOL top = wcscmp(argv[1], L"bottom") != 0;
    int y = top ? work.top + inset : work.bottom - height - inset;
    dock_monitor = monitor;
    anchor = (RECT){x, y, x + width, y + height};
    work_bottom = work.bottom;
    if (top) y = clear_capture_cards();
    HRGN outline = CreateRoundRectRgn(0, 0, width + 1, height + 1, height, height);
    if (outline && !SetWindowRgn(window, outline, FALSE)) DeleteObject(outline);
    if (!SetLayeredWindowAttributes(window, 0, 255, LWA_ALPHA)) return 3;
    HANDLE control = paste_copied ? NULL : CreateThread(NULL, 0, receive, window, 0, NULL);
    if ((!paste_copied && (!control || !SetTimer(window, DRAW_TIMER, 17, NULL))) ||
        (paste_copied && !SetTimer(window, NOTICE_TIMER, 3500, NULL))) return 3;
    BOOL automation = SUCCEEDED(CoInitializeEx(NULL, COINIT_APARTMENTTHREADED));
    if (automation) status_window = window;
    if (paste_copied) status_name = paste_message;
    if (!SetWindowPos(window, HWND_TOPMOST, x, y, width, height, SWP_NOACTIVATE | SWP_SHOWWINDOW)) {
        DestroyWindow(window);
        if (automation) CoUninitialize();
        return 3;
    }
    started = GetTickCount64();
    if (paste_copied && automation) SetTimer(window, DRAW_TIMER, LIVE_REGION_START_DELAY_MS, NULL);
    if (top) SetTimer(window, DOCK_TIMER, 125, NULL);
    MSG message;
    while (GetMessageW(&message, NULL, 0, 0) > 0) DispatchMessageW(&message);
    if (control) {
        CancelSynchronousIo(control);
        CloseHandle(control);
    }
    if (automation) CoUninitialize();
    return 0;
}
