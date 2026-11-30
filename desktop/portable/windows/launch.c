#include <windows.h>
#include <shlobj.h>
#include <stdio.h>
#include <string.h>
#include <wchar.h>

#define PATH_CAPACITY 32768

// The launch path is single-threaded. Keep its long-path scratch buffers
// out of the default Windows thread stack.

#ifndef JARO_CONSOLE
static BOOL background_launch;
static BOOL update_probe;
static BOOL repair_shortcuts;
static enum { CLI_PATH_NONE, CLI_PATH_ADD, CLI_PATH_REMOVE } cli_path;
void repair_versioned_shortcuts(const wchar_t *install);
BOOL update_cli_path(const wchar_t *install, BOOL add);

static int missing_runtime(const wchar_t *message, const wchar_t *download)
{
    if (background_launch || update_probe)
        return 1;
    if (MessageBoxW(NULL, message, L"Jaro", MB_YESNO | MB_ICONWARNING) == IDYES &&
        (INT_PTR)ShellExecuteW(NULL, L"open", download, NULL, NULL, SW_SHOWNORMAL) <= 32)
        MessageBoxW(NULL, L"Your browser could not open. Search Microsoft Learn for the runtime download.",
                    L"Jaro", MB_OK | MB_ICONERROR);
    return 1;
}

static BOOL own_update_probe(void)
{
    HANDLE job = CreateJobObjectW(NULL, NULL);
    if (!job)
        return FALSE;
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits = {0};
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
    if (SetInformationJobObject(job, JobObjectExtendedLimitInformation, &limits, sizeof(limits)) &&
        AssignProcessToJobObject(job, GetCurrentProcess()))
        return TRUE;  // The non-inheritable job handle stays open for the launcher's lifetime.
    CloseHandle(job);
    return FALSE;
}
#endif

static int fail(const wchar_t *message)
{
#ifdef JARO_CONSOLE
    fputws(message, stderr);
    fputws(L"\n", stderr);
#else
    if (!background_launch && !update_probe)
        MessageBoxW(NULL, message, L"Jaro", MB_OK | MB_ICONERROR);
#endif
    return 1;
}

static HANDLE application_lock(BOOL exclusive)
{
    wchar_t folder[MAX_PATH];
    wchar_t path[MAX_PATH];
    if (FAILED(SHGetFolderPathW(NULL, CSIDL_LOCAL_APPDATA, NULL, SHGFP_TYPE_CURRENT, folder)))
        return INVALID_HANDLE_VALUE;
    int length = swprintf(path, MAX_PATH, L"%ls\\Jaro", folder);
    if (length < 0 || length >= MAX_PATH)
        return INVALID_HANDLE_VALUE;
    if (!CreateDirectoryW(path, NULL) && GetLastError() != ERROR_ALREADY_EXISTS)
        return INVALID_HANDLE_VALUE;
    length = swprintf(path, MAX_PATH, L"%ls\\Jaro\\.installer-lock", folder);
    if (length < 0 || length >= MAX_PATH)
        return INVALID_HANDLE_VALUE;
    return CreateFileW(path, GENERIC_READ | GENERIC_WRITE, exclusive ? 0 : FILE_SHARE_READ | FILE_SHARE_WRITE,
                       NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
}

static int read_record(const wchar_t *path, char *data, DWORD capacity)
{
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE, NULL,
                              OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE)
        return GetLastError() == ERROR_FILE_NOT_FOUND ? 0 : -1;
    DWORD size;
    BOOL read = ReadFile(file, data, capacity, &size, NULL);
    CloseHandle(file);
    if (!read || !size || size == capacity || memchr(data, 0, size))
        return -1;
    data[size] = 0;
    return (int)size;
}

static BOOL version_name(const char *data, wchar_t *version)
{
    unsigned dots = 0;
    BOOL digits = FALSE;
    size_t size = strlen(data);
    if (size > 17)
        return FALSE;
    for (size_t index = 0; index < size; index++) {
        char ch = data[index];
        if (ch >= '0' && ch <= '9') {
            digits = TRUE;
        } else if (ch == '.' && digits && dots < 2) {
            dots++;
            digits = FALSE;
        } else {
            return FALSE;
        }
        version[index] = ch;
    }
    version[size] = L'\0';
    return digits && dots == 2;
}

static BOOL active_version(const wchar_t *root, wchar_t *version)
{
    static wchar_t path[PATH_CAPACITY];
    int length = swprintf(path, PATH_CAPACITY, L"%ls\\current-version", root);
    if (length < 0 || length >= PATH_CAPACITY)
        return FALSE;
    char data[49];
    int size = read_record(path, data, 48);
    if (size <= 0)
        return FALSE;
    while (size && (data[size - 1] == '\n' || data[size - 1] == '\r'))
        data[--size] = 0;
    return version_name(data, version);
}

static BOOL write_record(const wchar_t *root, const wchar_t *name, const char *data)
{
    static wchar_t path[PATH_CAPACITY], partial[PATH_CAPACITY];
    int length = swprintf(path, PATH_CAPACITY, L"%ls\\%ls", root, name);
    if (length < 0 || length >= PATH_CAPACITY - 9)
        return FALSE;
    swprintf(partial, PATH_CAPACITY, L"%ls.partial", path);
    HANDLE file = CreateFileW(partial, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE)
        return FALSE;
    DWORD size = (DWORD)strlen(data), written;
    BOOL saved = WriteFile(file, data, size, &written, NULL) && written == size && FlushFileBuffers(file);
    CloseHandle(file);
    if (saved && MoveFileExW(partial, path, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
        return TRUE;
    DeleteFileW(partial);
    return FALSE;
}

static BOOL read_startup_receipt(wchar_t *receipt, size_t length)
{
    const wchar_t suffix[] = L"\\startup.ready";
    if (!length || length + ARRAYSIZE(suffix) > PATH_CAPACITY)
        return FALSE;
    memcpy(receipt + length, suffix, sizeof(suffix));
    char bytes[7];
    return read_record(receipt, bytes, sizeof(bytes)) == 6 && !strcmp(bytes, "ready\n");
}

static BOOL startup_ready(const char *stage)
{
    static wchar_t receipt[PATH_CAPACITY];
    int size = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, stage, -1, receipt, PATH_CAPACITY);
    return size > 0 && read_startup_receipt(receipt, (size_t)(size - 1));
}

static BOOL probe_confirmed(const wchar_t *trial)
{
    // The update worker's owned startup directory backs a trial whose
    // marker may still be locked by another Windows process.
    static wchar_t receipt[PATH_CAPACITY];
    DWORD length = GetEnvironmentVariableW(L"JARO_UPDATE_STARTUP", receipt, PATH_CAPACITY);
    if (read_startup_receipt(receipt, length))
        return TRUE;
    // Trial cleanup removes the marker before removing its receipt.
    return GetFileAttributesW(trial) == INVALID_FILE_ATTRIBUTES && GetLastError() == ERROR_FILE_NOT_FOUND;
}

static void discard_update_stage(const char *stage, const char *name)
{
    static wchar_t folder[PATH_CAPACITY], temporary[PATH_CAPACITY];
    DWORD temp_size = GetTempPathW(PATH_CAPACITY, temporary);
    if (!temp_size || temp_size >= PATH_CAPACITY)
        return;
    DWORD long_size = GetLongPathNameW(temporary, temporary, PATH_CAPACITY);
    if (long_size >= PATH_CAPACITY - 1)
        return;
    if (long_size) {
        temp_size = long_size;
        if (temporary[temp_size - 1] != L'\\')
            temporary[temp_size++] = L'\\';
        temporary[temp_size] = 0;
    }
    int size = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, stage, -1, folder, PATH_CAPACITY);
    if (size <= 0 ||
        (size_t)size != temp_size + strlen(name) + 1 ||
        CompareStringOrdinal(folder, (int)temp_size, temporary, (int)temp_size, TRUE) != CSTR_EQUAL)
        return;

    // Leave redirected folders and unknown contents alone. Keep the directory
    // from being replaced while removing the updater's own files.
    HANDLE directory = CreateFileW(folder, FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE,
        NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    if (directory == INVALID_HANDLE_VALUE)
        return;
    BY_HANDLE_FILE_INFORMATION info;
    BOOL owned = GetFileInformationByHandle(directory, &info) &&
        (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) && !(info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT);
    if (owned) {
        const wchar_t *files[] = {L"installer.exe", L"restart.json", L"startup.ready"};
        static wchar_t path[PATH_CAPACITY];
        for (size_t index = 0; index < ARRAYSIZE(files); index++) {
            int length = swprintf(path, PATH_CAPACITY, L"%ls\\%ls", folder, files[index]);
            if (length > 0 && length < PATH_CAPACITY)
                DeleteFileW(path);
        }
    }
    CloseHandle(directory);
    if (owned)
        RemoveDirectoryW(folder);
}

static BOOL installed_runtime(const wchar_t *root, const wchar_t *version)
{
    static wchar_t path[PATH_CAPACITY];
    int size = swprintf(path, PATH_CAPACITY, L"%ls\\versions\\%ls\\python\\python.exe", root, version);
    if (size < 0 || size >= PATH_CAPACITY)
        return FALSE;
    DWORD attributes = GetFileAttributesW(path);
    return attributes != INVALID_FILE_ATTRIBUTES && !(attributes & FILE_ATTRIBUTE_DIRECTORY);
}

static void sync_installed_version(const wchar_t *root, const wchar_t *version)
{
    // Inno Setup writes Installed Apps metadata before the workspace has
    // confirmed startup. On the next normal launch the active payload wins.
    const wchar_t key[] = L"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{630E71AE-1043-4DEE-B63A-3F337F1DBA4D}_is1";
    HKEY entry;
    if (RegOpenKeyExW(HKEY_CURRENT_USER, key, 0, KEY_QUERY_VALUE | KEY_SET_VALUE, &entry) != ERROR_SUCCESS)
        return;
    wchar_t displayed[48];
    DWORD bytes = sizeof(displayed);
    if (RegGetValueW(entry, NULL, L"DisplayVersion", RRF_RT_REG_SZ, NULL, displayed, &bytes) != ERROR_SUCCESS ||
        wcscmp(displayed, version)) {
        static wchar_t location[PATH_CAPACITY], installed[PATH_CAPACITY];
        bytes = sizeof(location);
        if (RegGetValueW(entry, NULL, L"InstallLocation", RRF_RT_REG_SZ, NULL, location, &bytes) == ERROR_SUCCESS) {
            size_t end = wcslen(location);
            if (end && location[end - 1] == L'\\')
                location[end - 1] = L'\0';
            DWORD registered = GetLongPathNameW(location, location, PATH_CAPACITY);
            DWORD running = GetLongPathNameW(root, installed, PATH_CAPACITY);
            if (registered && registered < PATH_CAPACITY && running && running < PATH_CAPACITY &&
                CompareStringOrdinal(location, -1, installed, -1, TRUE) == CSTR_EQUAL && installed_runtime(root, version))
                RegSetValueExW(entry, L"DisplayVersion", 0, REG_SZ, (const BYTE *)version,
                               (DWORD)((wcslen(version) + 1) * sizeof(wchar_t)));
        }
    }
    RegCloseKey(entry);
}

static BOOL recover_startup(const wchar_t *root, HANDLE *lock)
{
    static wchar_t path[PATH_CAPACITY];
    wchar_t selected[48], candidate[48], previous[48];
    int size = swprintf(path, PATH_CAPACITY, L"%ls\\windows-startup-trial", root);
    if (size < 0 || size >= PATH_CAPACITY)
        return FALSE;
    static char record[PATH_CAPACITY * 3 + 128];
    size = read_record(path, record, sizeof(record));
    if (!size)
        return TRUE;
    if (size < 0)
        return FALSE;
    char *fields[4], *line = record;
    for (int index = 0; index < 4; index++) {
        fields[index] = line;
        char *newline = strchr(line, '\n');
        if (!newline)
            return FALSE;
        *newline = 0;
        line = newline + 1;
    }
    const char *stage = fields[3], *digest = fields[2];
    const char *name = strrchr(stage, '\\');
    BOOL absolute = (stage[0] == '\\' && stage[1] == '\\') ||
        (strspn(stage, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz") == 1 &&
         stage[1] == ':' && stage[2] == '\\');
    if (*line || !version_name(fields[0], previous) || !version_name(fields[1], candidate) ||
        !wcscmp(previous, candidate) || strlen(digest) != 64 || strspn(digest, "0123456789abcdef") != 64 ||
        !name || !absolute)
        return FALSE;
    name++;
    if (strncmp(name, "jaro-update-", 12) || strlen(name) <= 12 || strlen(name) > 60 ||
        name[strspn(name, "abcdefghijklmnopqrstuvwxyz0123456789_-")])
        return FALSE;

    BOOL confirmed = startup_ready(stage);
    if (!active_version(root, selected) || !installed_runtime(root, selected) ||
        (!wcscmp(selected, candidate) && !confirmed)) {
        CloseHandle(*lock);
        *lock = application_lock(TRUE);
        if (*lock == INVALID_HANDLE_VALUE)
            return FALSE;
        BOOL use_candidate = confirmed && installed_runtime(root, candidate);
        if (!use_candidate && !installed_runtime(root, previous))
            return FALSE;
        char pointer[49];
        snprintf(pointer, sizeof(pointer), "%s\n", fields[use_candidate ? 1 : 0]);
        if (!use_candidate) {
            char rejected[66];
            snprintf(rejected, sizeof(rejected), "%s\n", digest);
            write_record(root, L"rejected-update.sha256", rejected);
        }
        if (!write_record(root, L"current-version", pointer))
            return FALSE;
        if (!use_candidate)
            SetEnvironmentVariableW(L"JARO_UPDATE_ERROR", L"rejected");
        CloseHandle(*lock);
        *lock = application_lock(FALSE);
        if (*lock == INVALID_HANDLE_VALUE)
            return FALSE;
    }
    // A file scanner can delay removing the marker. Keep its receipt for the next
    // launch and let the recovered version start now.
    if (DeleteFileW(path))
        discard_update_stage(stage, name);
    return TRUE;
}

static const wchar_t *argument_tail(void)
{
    const wchar_t *text = GetCommandLineW();
    if (*text == L'"') {
        text++;
        while (*text && *text != L'"')
            text++;
        if (*text)
            text++;
    } else {
        while (*text && *text != L' ' && *text != L'\t')
            text++;
    }
    return text;
}

#ifndef JARO_CONSOLE
static BOOL webview_installed(const wchar_t *payload)
{
    static wchar_t path[PATH_CAPACITY];
    int length = swprintf(path, PATH_CAPACITY, L"%ls\\bin\\WebView2Loader.dll", payload);
    if (length < 0 || length >= PATH_CAPACITY)
        return FALSE;
    HMODULE loader = LoadLibraryExW(path, NULL, LOAD_WITH_ALTERED_SEARCH_PATH);
    if (!loader)
        return FALSE;
    typedef HRESULT (WINAPI *CheckVersion)(PCWSTR, LPWSTR *);
    CheckVersion check = (CheckVersion)GetProcAddress(loader, "GetAvailableCoreWebView2BrowserVersionString");
    LPWSTR version = NULL;
    BOOL available = check && SUCCEEDED(check(NULL, &version)) && version && *version;
    CoTaskMemFree(version);
    FreeLibrary(loader);
    return available;
}

static BOOL visual_cpp_installed(void)
{
    HMODULE threads = LoadLibraryExW(L"vcruntime140_threads.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    HMODULE atomic = LoadLibraryExW(L"msvcp140_atomic_wait.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (threads)
        FreeLibrary(threads);
    if (atomic)
        FreeLibrary(atomic);
    return threads != NULL && atomic != NULL;
}
#endif

static int run_version(const wchar_t *payload, HANDLE worker, const wchar_t *trial)
{
    static wchar_t python[PATH_CAPACITY], command[PATH_CAPACITY];
    int length = swprintf(python, PATH_CAPACITY, L"%ls\\python\\python.exe", payload);
    if (length < 0 || length >= PATH_CAPACITY)
        return fail(L"The Jaro installation path is too long.");
#ifdef JARO_CONSOLE
    length = swprintf(command, PATH_CAPACITY, L"\"%ls\" -B -X utf8 \"%ls\\engine\\jardctl.py\"%ls",
                      python, payload, argument_tail());
    DWORD flags = 0;
#else
    if (!webview_installed(payload))
        return missing_runtime(L"Jaro needs the Microsoft Edge WebView2 Runtime. Install or repair it, then reopen Jaro.\n\n"
                               L"Open Microsoft's download page?",
                               L"https://developer.microsoft.com/en-us/microsoft-edge/webview2/#download-section");
    if (!visual_cpp_installed())
        return missing_runtime(L"Jaro needs the Microsoft Visual C++ x64 Redistributable. Install it, then reopen Jaro.\n\n"
                               L"Open Microsoft's download page?",
                               L"https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist#latest-supported-redistributable-version");
    length = swprintf(command, PATH_CAPACITY, L"\"%ls\" -B -X utf8 \"%ls\\desktop\\portable\\open_workspace.py\" --installed \"%ls\\bin\\jaro.exe\"%ls",
                      python, payload, payload, argument_tail());
    DWORD flags = CREATE_NO_WINDOW;
    // Keep redirected log files, but never hold a caller's standard pipes open for the workspace lifetime.
    const DWORD streams[] = {STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE};
    for (size_t i = 0; i < sizeof(streams) / sizeof(streams[0]); i++) {
        HANDLE stream = GetStdHandle(streams[i]);
        if (stream && stream != INVALID_HANDLE_VALUE && GetFileType(stream) == FILE_TYPE_PIPE)
            SetHandleInformation(stream, HANDLE_FLAG_INHERIT, 0);
    }
#endif
    if (length < 0 || length >= PATH_CAPACITY)
        return fail(L"The Jaro command is too long.");
    STARTUPINFOW startup = {.cb = sizeof(startup)};
    PROCESS_INFORMATION child = {0};
    if (!CreateProcessW(python, command, NULL, NULL, TRUE, flags, NULL, NULL, &startup, &child))
        return fail(L"Jaro could not start its local Python runtime. Repair the installation and try again.");
    CloseHandle(child.hThread);
    DWORD result = 1;
    DWORD finished;
    if (worker) {
        HANDLE processes[] = {child.hProcess, worker};
        finished = WaitForMultipleObjects(2, processes, FALSE, INFINITE);
        // If the worker died before confirmation, closing this launcher's
        // job also closes its provisional app.
        if (finished == WAIT_OBJECT_0 + 1 && probe_confirmed(trial))
            finished = WaitForSingleObject(child.hProcess, INFINITE);
    } else {
        finished = WaitForSingleObject(child.hProcess, INFINITE);
    }
    if (finished == WAIT_OBJECT_0)
        GetExitCodeProcess(child.hProcess, &result);
    CloseHandle(child.hProcess);
#ifndef JARO_CONSOLE
    if (result != 0 && !update_probe)
        return fail(L"Jaro could not open its workspace. Close any open Jaro windows and try again.");
#endif
    return (int)result;
}

static HANDLE open_update_gate(const wchar_t *path, BOOL exclusive)
{
    for (int attempt = 0;; ++attempt) {
        HANDLE gate = CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
            exclusive ? 0 : FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
        if (gate != INVALID_HANDLE_VALUE || !exclusive || attempt == 8 || GetLastError() != ERROR_SHARING_VIOLATION)
            return gate;
        Sleep(25);
    }
}

static int launch(void)
{
    static wchar_t root[PATH_CAPACITY];
    DWORD length = GetModuleFileNameW(NULL, root, PATH_CAPACITY);
    if (!length || length == PATH_CAPACITY)
        return fail(L"Jaro could not locate its installation.");
    wchar_t *separator = wcsrchr(root, L'\\');
    if (separator)
        *separator = L'\0';
    separator = wcsrchr(root, L'\\');
    if (!separator)
        return fail(L"Jaro could not locate its installation.");
    *separator = L'\0';
    wchar_t version[48];
#ifndef JARO_CONSOLE
    if (cli_path != CLI_PATH_NONE)
        return update_cli_path(root, cli_path == CLI_PATH_ADD) ? 0 : 1;
    if (repair_shortcuts) {
        // Setup already holds the exclusive installation lock.
        if (!active_version(root, version))
            return 1;
        repair_versioned_shortcuts(root);
        return 0;
    }
#endif
    BOOL probing = FALSE;
    HANDLE worker = NULL;
#ifndef JARO_CONSOLE
    probing = update_probe;
    wchar_t owner[16];
    DWORD owner_size = probing ? GetEnvironmentVariableW(L"JARO_UPDATE_WORKER", owner, ARRAYSIZE(owner)) : 0;
    if (owner_size) {
        if (owner_size >= ARRAYSIZE(owner))
            return 1;
        wchar_t *end;
        unsigned long pid = wcstoul(owner, &end, 10);
        if (!pid || *end || !(worker = OpenProcess(SYNCHRONIZE, FALSE, (DWORD)pid)))
            return 1;
    }
#endif
    static wchar_t trial[PATH_CAPACITY];
    int size = swprintf(trial, PATH_CAPACITY, L"%ls\\windows-startup-trial", root);
    if (size < 0 || size >= PATH_CAPACITY)
        return fail(L"The Jaro installation path is too long.");
    HANDLE gate = NULL;
    BOOL recover = FALSE;
    if (!probing) {
        static wchar_t path[PATH_CAPACITY];
        size = swprintf(path, PATH_CAPACITY, L"%ls\\.update-lock", root);
        if (size < 0 || size >= PATH_CAPACITY)
            return fail(L"The Jaro installation path is too long.");
        gate = open_update_gate(path, FALSE);
        if (gate != INVALID_HANDLE_VALUE) {
            recover = GetFileAttributesW(trial) != INVALID_FILE_ATTRIBUTES || GetLastError() != ERROR_FILE_NOT_FOUND;
            if (recover) {
                // Only a recovery can change the active pointer or trial record.
                CloseHandle(gate);
                gate = open_update_gate(path, TRUE);
            }
        }
        if (gate == INVALID_HANDLE_VALUE)
            return fail(L"Jaro is finishing an update. Try opening it again after the update finishes.");
    }
    HANDLE lock = application_lock(FALSE);
    BOOL ready = lock != INVALID_HANDLE_VALUE && (!recover || recover_startup(root, &lock));
    static wchar_t payload[PATH_CAPACITY];
    size = ready && active_version(root, version) ?
        swprintf(payload, PATH_CAPACITY, L"%ls\\versions\\%ls", root, version) : -1;
    if (!probing && size >= 0 && size < PATH_CAPACITY)
        sync_installed_version(root, version);
    if (gate)
        CloseHandle(gate);
    int result = !ready ? fail(L"Jaro could not finish update recovery. If Setup or Jaro is open, close it and try again.") :
        size >= 0 && size < PATH_CAPACITY ? run_version(payload, worker, trial) :
            fail(L"Jaro could not read the installed version. Run Setup to repair the installation.");
    if (lock != INVALID_HANDLE_VALUE)
        CloseHandle(lock);
    if (worker)
        CloseHandle(worker);
    return result;
}

#ifdef JARO_CONSOLE
int wmain(void)
{
    return launch();
}
#else
int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, LPWSTR command, int show)
{
    (void)instance;
    (void)previous;
    (void)show;
    repair_shortcuts = wcscmp(command, L"--repair-shortcuts") == 0;
    if (!wcscmp(command, L"--register-cli"))
        cli_path = CLI_PATH_ADD;
    else if (!wcscmp(command, L"--unregister-cli"))
        cli_path = CLI_PATH_REMOVE;
    background_launch = repair_shortcuts || cli_path != CLI_PATH_NONE || wcscmp(command, L"--background") == 0;
    if (repair_shortcuts || cli_path != CLI_PATH_NONE)
        return launch();
    wchar_t probe[2];
    update_probe = GetEnvironmentVariableW(L"JARO_UPDATE_PROBE", probe, 2) == 1 && probe[0] == L'1';
    if (update_probe && !own_update_probe())
        return fail(L"Jaro could not own the update startup processes.");
    return launch();
}
#endif
