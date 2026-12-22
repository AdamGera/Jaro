#!/bin/bash
# rustc's windows-gnu driver targets GCC. Use the link libraries supplied by
# the pinned Zig toolchain when building the std-only helpers from Unix.
set -eu
args=()
for arg in "$@"; do
    case "$arg" in
        -Wl,*.def) args+=("${arg#-Wl,}") ;;
        -lsynchronization) args+=(-lapi-ms-win-core-synch-l1-2-0) ;;
        -lgcc_eh|-l:libpthread.a|-lgcc|-lmingwex|-lmingw32|-lmsvcrt|-nodefaultlibs|-fno-use-linker-plugin) ;;
        *) args+=("$arg") ;;
    esac
done
exec zig cc -target x86_64-windows-gnu "${args[@]}" -lc -lunwind
