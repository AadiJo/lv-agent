#!/bin/sh
# Build viread.so and heapenc.so for this computer, as build.ps1 builds the DLLs for Windows. Needs a C compiler and
# zlib's headers (Ubuntu: apt install gcc zlib1g-dev). lv works without them, but takes longer. viread_tables.h is not made
# again here: gen_tables.py gives other DCO_TYPES where a C long has 8 bytes. Make it on Windows, with build.ps1.
set -eu
cd "$(dirname "$0")"
cc=${CC:-cc}
build() { # name, libraries
    "$cc" -O2 -Wall -Wno-format-truncation -shared -fPIC -fvisibility=hidden -s -o "$1.so.new" "$1.c" $2
    mv -f "$1.so.new" "$1.so"   # one that is in use keeps the old file
}
build viread -lz
build heapenc ""
