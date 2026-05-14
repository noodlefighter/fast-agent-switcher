xprop -root _NET_CLIENT_LIST |
grep -o '0x[0-9a-fA-F]\+' |
while read -r wid; do
    if xprop -id "$wid" WM_HINTS 2>/dev/null | grep -q UrgencyHint; then
        echo "$wid"
        xprop -id "$wid" _NET_WM_NAME WM_NAME _NET_WM_PID 2>/dev/null
        echo
    fi
done
