#!/bin/sh
# Set lv up on Linux. Without --install it only says what is missing. See SETUP.md.
set -u
here=$(cd "$(dirname "$0")" && pwd)
native=$here/vendor/labview-mcp/scripts/aixml-pylabview/native
install= ; [ "${1:-}" = --install ] && install=1
bad=0
ok() { echo "ok       $1"; }
missing() { echo "missing  $1"; bad=1; }

if python3 -c 'import sys, PIL; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then ok "python3 with Pillow"
else missing "python3, 3.12 or newer, with Pillow (Ubuntu: apt install python3-pil)"; fi

labview=${LABVIEW_ROOT:-$(ls -d /usr/local/natinst/LabVIEW-20*-64 2>/dev/null | tail -1)}
if [ -x "$labview/labview" ]; then ok "LabVIEW in $labview"
else missing "LabVIEW 2026 Q3 or newer"; fi

if [ -n "$install" ] && [ ! -e "$native/viread.so" -o "$native/viread.c" -nt "$native/viread.so" ]; then
    sh "$native/build.sh" || echo "         a C compiler and zlib's headers are needed: apt install gcc zlib1g-dev"
fi
if [ -e "$native/viread.so" ] && [ -e "$native/heapenc.so" ]; then ok "the C libraries"
else missing "the C libraries: lv works without them, but takes longer"; fi

for agent in claude codex; do
    [ -d "$HOME/.$agent" ] || continue
    link=$HOME/.$agent/skills/labview
    if [ -n "$install" ] && [ ! -e "$link" ] && [ ! -L "$link" ]; then mkdir -p "${link%/*}" && ln -s "$here" "$link"; fi
    if [ "$(readlink -f "$link")" = "$here" ]; then ok "the skill for $agent"
    elif [ -e "$link" ]; then missing "the skill for $agent: $link is something else, look at it"
    else missing "the skill for $agent"; fi
done

if [ -n "$install" ] && [ -x "$labview/labview" ]; then
    test=$(mktemp -d)
    if "$here/lv" write "$here/examples/scale.xml" "$test/scale.vi" && "$here/lv" run "$test/scale.vi" "in=[1.5,4]" > "$test/said" \
        && grep -q '"out": \[3.0, 8.0\]' "$test/said" && "$here/lv" see "$test/scale.vi" --diagram -o "$test/diagram.png"; then
        ok "self-test, look at $test/diagram.png"
    else
        cat "$test/said" 2>/dev/null; missing "self-test failed. Start LabVIEW by hand once and look whether it is activated"
    fi
fi
exit $bad
