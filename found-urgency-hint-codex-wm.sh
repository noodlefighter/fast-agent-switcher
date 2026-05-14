#!/usr/bin/env bash
set -euo pipefail

match_proc_tree() {
    local root_pid="$1"

    ps -e -o pid= -o ppid= -o args= | awk -v root="$root_pid" '
    BEGIN {
        IGNORECASE = 1
        found = 0
    }

    {
        pid = $1
        ppid = $2

        $1 = ""
        $2 = ""
        sub(/^ +/, "", $0)

        args[pid] = $0
        children[ppid] = children[ppid] " " pid
    }

    function walk(p,    n, i, arr, c) {
        n = split(children[p], arr, " ")
        for (i = 1; i <= n; i++) {
            c = arr[i]
            if (c == "")
                continue

            if (args[c] ~ /(^|[\/ ])codex(-cli)?([ ]|$)/) {
                print c " " args[c]
                found = 1
            }

            walk(c)
        }
    }

    END {
        walk(root)
        exit(found ? 0 : 1)
    }'
}

# 枚举所有 top-level client windows
xprop -root _NET_CLIENT_LIST |
    grep -o '0x[0-9a-fA-F]\+' |
while read -r wid; do
    hints="$(xprop -id "$wid" WM_HINTS 2>/dev/null || true)"

    # 是否有 urgency hint
    if ! grep -q 'UrgencyHint' <<< "$hints"; then
        continue
    fi

    pid="$(
        xprop -id "$wid" _NET_WM_PID 2>/dev/null |
        awk -F'= ' '/_NET_WM_PID/ {print $2}'
    )"

    if [[ -z "${pid:-}" ]]; then
        continue
    fi

    if procs="$(match_proc_tree "$pid")"; then
        title="$(
            xprop -id "$wid" _NET_WM_NAME WM_NAME 2>/dev/null |
            sed -n 's/.*= "\(.*\)"/\1/p' |
            head -n1
        )"

        echo "WINDOW_ID=$wid"
        echo "WINDOW_PID=$pid"
        echo "TITLE=$title"
        echo "MATCHED_PROCESS:"
        echo "$procs"
        echo
    fi
done
