# Build viread.dll and heapenc.dll. Needs gcc and zlib of MSYS2 (pacman -S mingw-w64-ucrt-x86_64-gcc mingw-w64-ucrt-x86_64-zlib).
# Run it again after a change here or in pylabview's tables.
param([string]$Gcc = 'C:\msys64\ucrt64\bin\gcc.exe')
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '..\..\..\tools\pylabview\runtime\python.exe'
$env:PATH = "$(Split-Path $Gcc);$env:PATH"
Push-Location $PSScriptRoot
try {
    & $python -W ignore gen_tables.py viread_tables.h
    if ($LASTEXITCODE) { throw 'gen_tables.py failed' }
    & $Gcc -O2 -Wall -shared -static -s -o viread.dll viread.c -lz '-Wl,--no-insert-timestamp'
    if ($LASTEXITCODE) { throw 'gcc failed' }
    & $Gcc -O2 -Wall -shared -static-libgcc -s -o heapenc.dll heapenc.c (Join-Path (Split-Path $python) 'python314.dll') '-Wl,--no-insert-timestamp'
    if ($LASTEXITCODE) { throw 'gcc failed' }
} finally { Pop-Location }
