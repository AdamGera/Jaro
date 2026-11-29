#include <windows.h>
#include <stdio.h>
#include <wchar.h>

#define PATH_CAPACITY 32768

static BOOL same_folder(const wchar_t *start, const wchar_t *end, const wchar_t *folder, BOOL expand)
{
    while (start < end && (*start == L' ' || *start == L'\t'))
        start++;
    while (start < end && (end[-1] == L' ' || end[-1] == L'\t'))
        end--;
    if (end - start >= 2 && *start == L'"' && end[-1] == L'"') {
        start++;
        end--;
    }
    static wchar_t expanded[PATH_CAPACITY];
    if (expand && wmemchr(start, L'%', end - start)) {
        static wchar_t entry[PATH_CAPACITY];
        size_t length = end - start;
        wmemcpy(entry, start, length);
        entry[length] = 0;
        DWORD size = ExpandEnvironmentStringsW(entry, expanded, ARRAYSIZE(expanded));
        if (!size || size > ARRAYSIZE(expanded))
            return FALSE;
        start = expanded;
        end = expanded + size - 1;
    }
    while (start < end && end[-1] == L'\\')
        end--;
    return start < end && CompareStringOrdinal(start, (int)(end - start), folder, -1, TRUE) == CSTR_EQUAL;
}

BOOL update_cli_path(const wchar_t *install, BOOL add)
{
    static wchar_t folder[PATH_CAPACITY];
    int length = swprintf(folder, ARRAYSIZE(folder), L"%ls\\bin", install);
    if (length < 0 || (size_t)length >= ARRAYSIZE(folder))
        return FALSE;

    HKEY environment;
    REGSAM permissions = KEY_QUERY_VALUE | KEY_SET_VALUE;
    LSTATUS status = add ? RegCreateKeyExW(HKEY_CURRENT_USER, L"Environment", 0, NULL, 0,
                                          permissions, NULL, &environment, NULL) :
                           RegOpenKeyExW(HKEY_CURRENT_USER, L"Environment", 0, permissions, &environment);
    if (status != ERROR_SUCCESS)
        return !add && status == ERROR_FILE_NOT_FOUND;

    static wchar_t current[PATH_CAPACITY], updated[PATH_CAPACITY];
    DWORD bytes = sizeof(current), kind = REG_EXPAND_SZ;
    status = RegGetValueW(environment, NULL, L"Path", RRF_RT_REG_SZ | RRF_RT_REG_EXPAND_SZ | RRF_NOEXPAND,
                         &kind, current, &bytes);
    BOOL result = FALSE;
    if (status == ERROR_FILE_NOT_FOUND) {
        current[0] = 0;
        kind = REG_EXPAND_SZ;
    } else if (status != ERROR_SUCCESS) {
        goto done;
    }

    const wchar_t *start = current, *end = current;
    wchar_t *output = updated;
    BOOL quoted = FALSE, found = FALSE, kept = FALSE;
    for (;;) {
        if (*end == L'"')
            quoted = !quoted;
        if (!*end || (*end == L';' && !quoted)) {
            if (same_folder(start, end, folder, kind == REG_EXPAND_SZ)) {
                if (add) {
                    result = TRUE;
                    goto done;
                }
                found = TRUE;
            } else {
                if (kept)
                    *output++ = L';';
                wmemcpy(output, start, end - start);
                output += end - start;
                kept = TRUE;
            }
            if (!*end)
                break;
            start = end + 1;
        }
        end++;
    }
    if (add) {
        const wchar_t *quote = wcschr(folder, L';') ? L"\"" : L"";
        BOOL trailing_separator = output > updated && output[-1] == L';';
        const wchar_t *separator = output == updated ? L"" : L";";
        if (trailing_separator)
            output--;
        size_t remaining = ARRAYSIZE(updated) - (output - updated);
        int appended = swprintf(output, remaining, L"%ls%ls%ls%ls%ls", separator,
                                quote, folder, quote, trailing_separator ? L";" : L"");
        if (quoted || appended < 0 || (size_t)appended >= remaining)
            goto done;
        output += appended;
    } else if (!found) {
        result = TRUE;
        goto done;
    } else if (output == updated) {
        result = RegDeleteValueW(environment, L"Path") == ERROR_SUCCESS;
        goto done;
    }
    *output = 0;
    result = RegSetValueExW(environment, L"Path", 0, kind, (const BYTE *)updated,
                           (DWORD)((output - updated + 1) * sizeof(wchar_t))) == ERROR_SUCCESS;

done:
    RegCloseKey(environment);
    return result;
}
