/* lv.exe: the `lv` command on Windows. It gives the command to the Python of src/lvwarm.py that waits for it with lv
   loaded, and prints what comes back. When there is none, it runs lvstart.py on the bundled Python inside this one
   process, which then starts one for the next command. LV_COLD=1 always runs it here, and so does `lv mcp`, which
   serves commands until stdin ends (src/lvmcp.py).

   Python is set up as python.exe sets itself up, and sys.executable names that python.exe: lv starts helpers with it.

   Build, with the gcc of MSYS2's UCRT64, in the folder above this one:
       gcc -O2 -Wall -municode -s -o lv.exe src/lv.c -Wl,--no-insert-timestamp */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>
#include <windows.h>

#define RUNTIME L"vendor\\labview-mcp\\tools\\pylabview\\runtime\\"

typedef struct PyInitConfig PyInitConfig;

static int fail(const wchar_t *what, const wchar_t *detail) {
    fwprintf(stderr, L"lv: %ls%ls\n", what, detail);
    return 2;
}

/* UTF-8, which is what Python's configuration takes */
static char *utf8(const wchar_t *s) {
    int n = WideCharToMultiByte(CP_UTF8, 0, s, -1, NULL, 0, NULL, NULL);
    char *out = malloc(n);
    WideCharToMultiByte(CP_UTF8, 0, s, -1, out, n, NULL, NULL);
    return out;
}

/* Write to a handle of this process. A console takes UTF-16. */
static void put(HANDLE h, const char *data, DWORD n) {
    DWORD mode, done;
    if (GetConsoleMode(h, &mode)) {
        int w = MultiByteToWideChar(CP_UTF8, 0, data, n, NULL, 0);
        wchar_t *text = malloc((w + 1) * sizeof(wchar_t));
        MultiByteToWideChar(CP_UTF8, 0, data, n, text, w);
        WriteConsoleW(h, text, w, &done, NULL);
        free(text);
        return;
    }
    while (n && WriteFile(h, data, n, &done, NULL) && done) {
        data += done;
        n -= done;
    }
}

/* Read exactly n bytes. */
static int get(HANDLE pipe, void *to, DWORD n) {
    DWORD done;
    for (char *at = to; n; at += done, n -= done)
        if (!ReadFile(pipe, at, n, &done, NULL) || !done)
            return 0;
    return 1;
}

/* Is the other end of the pipe a process of this user? It gets the environment, which can hold secrets. */
static int ours(HANDLE pipe) {
    ULONG pid;
    HANDLE token[2] = {0, 0};
    union { TOKEN_USER user; char room[256]; } who[2];
    DWORD n;
    int same = 0;
    if (!GetNamedPipeServerProcessId(pipe, &pid))
        return 0;
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (process && OpenProcessToken(process, TOKEN_QUERY, &token[0]) && OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token[1])
            && GetTokenInformation(token[0], TokenUser, &who[0], sizeof who[0], &n) && GetTokenInformation(token[1], TokenUser, &who[1], sizeof who[1], &n))
        same = EqualSid(who[0].user.User.Sid, who[1].user.User.Sid);
    for (int i = 0; i < 2; i++)
        if (token[i])
            CloseHandle(token[i]);
    if (process)
        CloseHandle(process);
    return same;
}

/* Is one of the SLOTS of lvwarm.py free, so that one more Python can load lv and wait? Each holds one, from its start
   until a command comes. */
static int room(uint64_t hash) {
    for (int i = 0; i < 2; i++) {
        wchar_t slot[64];
        swprintf(slot, 64, L"Local\\lv-agent-%016llx-slot%d", (unsigned long long)hash, i);
        HANDLE m = OpenMutexW(SYNCHRONIZE | MUTEX_MODIFY_STATE, FALSE, slot);
        if (!m)
            return 1;
        DWORD got = WaitForSingleObject(m, 0);
        if (got == WAIT_OBJECT_0 || got == WAIT_ABANDONED)
            ReleaseMutex(m);
        CloseHandle(m);
        if (got != WAIT_TIMEOUT)
            return 1;
    }
    return 0;
}

/* Run the command in the Python that waits for it, see src/lvwarm.py. Returns its exit code, or -1 when none ran it:
   then this process runs it. The pipe's name is the same for each lv.exe of this user in this folder. */
static int warm(int argc, wchar_t **argv, const wchar_t *here) {
    wchar_t user[256], name[64];
    DWORD size = 256;
    uint64_t hash = 14695981039346656037ull;   /* FNV-1a */
    for (const wchar_t *c = here; *c; c++)
        hash = (hash ^ towlower(*c)) * 1099511628211ull;
    if (GetUserNameW(user, &size))
        for (const wchar_t *c = user; *c; c++)
            hash = (hash ^ *c) * 1099511628211ull;
    swprintf(name, 64, L"\\\\.\\pipe\\lv-agent-%016llx", (unsigned long long)hash);

    /* None waits: busy, each serves a command and starts the next; none, maybe some are loading. A command then runs
       here, which is faster than waiting for one, and starts one when a slot is free. */
    HANDLE pipe = CreateFileW(name, GENERIC_READ | GENERIC_WRITE, 0, NULL, OPEN_EXISTING, SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, NULL);
    if (pipe == INVALID_HANDLE_VALUE) {
        if (GetLastError() == ERROR_FILE_NOT_FOUND && room(hash))
            _wputenv_s(L"LV_PIPE", name);              /* Python reads the C runtime's copy of the environment */
        return -1;
    }
    if (!ours(pipe)) {
        CloseHandle(pipe);
        return -1;
    }

    /* process id, folder, how many arguments, the arguments, then the environment block */
    wchar_t pid[16], count[16], cwd[32768];
    swprintf(pid, 16, L"%lu", GetCurrentProcessId());
    swprintf(count, 16, L"%d", argc - 1);
    GetCurrentDirectoryW(32768, cwd);
    wchar_t *env = GetEnvironmentStringsW(), *end = env;
    while (*end)
        end += wcslen(end) + 1;
    size_t units = wcslen(pid) + wcslen(cwd) + wcslen(count) + 3 + (end - env + 1);
    for (int i = 1; i < argc; i++)
        units += wcslen(argv[i]) + 1;
    char *ask = malloc(4 + units * sizeof(wchar_t));
    uint32_t bytes = units * sizeof(wchar_t);
    memcpy(ask, &bytes, 4);
    wchar_t *at = (wchar_t *)(ask + 4);
    const wchar_t *head[3] = {pid, cwd, count};
    for (int i = 0; i < 3 + argc - 1; i++) {
        const wchar_t *s = i < 3 ? head[i] : argv[i - 2];
        wcscpy(at, s);
        at += wcslen(s) + 1;
    }
    memcpy(at, env, (end - env + 1) * sizeof(wchar_t));
    FreeEnvironmentStringsW(env);
    DWORD done;
    if (!WriteFile(pipe, ask, 4 + bytes, &done, NULL)) {
        CloseHandle(pipe);
        return -1;
    }

    /* frames of kind and length: 1 stdout, 2 stderr, 0 the end with the exit code, 3 it ran nothing */
    HANDLE out = GetStdHandle(STD_OUTPUT_HANDLE), err = GetStdHandle(STD_ERROR_HANDLE);
    char *data = NULL;
    for (int frames = 0;; frames++) {
        unsigned char frame[5];
        if (!get(pipe, frame, 5)) {
            CloseHandle(pipe);
            if (!frames)
                return -1;
            fwprintf(stderr, L"lv: the Python that ran this command stopped\n");
            return 1;
        }
        uint32_t n;
        memcpy(&n, frame + 1, 4);
        if (frame[0] == 0 || frame[0] == 3) {
            CloseHandle(pipe);
            return frame[0] == 0 ? (int)(n & 0x7fffffff) : -1;
        }
        data = realloc(data, n ? n : 1);
        if (!get(pipe, data, n)) {
            CloseHandle(pipe);
            fwprintf(stderr, L"lv: the Python that ran this command stopped\n");
            return 1;
        }
        put(frame[0] == 1 ? out : err, data, n);
    }
}

/* `folder` + `name` */
static wchar_t *in(const wchar_t *folder, const wchar_t *name) {
    wchar_t *out = malloc((wcslen(folder) + wcslen(name) + 1) * sizeof(wchar_t));
    wcscpy(out, folder);
    return wcscat(out, name);
}

int wmain(int argc, wchar_t **argv) {
    static wchar_t here[32768];
    DWORD n = GetModuleFileNameW(NULL, here, 32768);
    while (n && here[n - 1] != L'\\')
        n--;
    here[n] = 0;

    wchar_t cold[2] = {0};
    if ((!GetEnvironmentVariableW(L"LV_COLD", cold, 2) || cold[0] != L'1') && !(argc == 2 && !wcscmp(argv[1], L"mcp"))) {
        int code = warm(argc, argv, here);
        if (code >= 0)
            return code;
    }

    wchar_t *dll = in(here, RUNTIME L"python314.dll");
    HMODULE py = LoadLibraryExW(dll, NULL, LOAD_WITH_ALTERED_SEARCH_PATH);   /* its vcruntime140.dll lies beside it */
    if (!py)
        return fail(L"cannot load ", dll);
#define PY(type, name, ...) type (*name)(__VA_ARGS__) = (void *)GetProcAddress(py, #name); if (!name) return fail(L"an old python314.dll: ", dll)
    PY(PyInitConfig *, PyInitConfig_Create, void);
    PY(int, PyInitConfig_SetInt, PyInitConfig *, const char *, int64_t);
    PY(int, PyInitConfig_SetStr, PyInitConfig *, const char *, const char *);
    PY(int, PyInitConfig_SetStrList, PyInitConfig *, const char *, size_t, char *const *);
    PY(int, PyInitConfig_GetError, PyInitConfig *, const char **);
    PY(int, Py_InitializeFromInitConfig, PyInitConfig *);
    PY(int, Py_RunMain, void);

    /* sys.argv: the script, then what this command got */
    char **args = malloc(argc * sizeof(char *));
    args[0] = utf8(in(here, L"lvstart.py"));
    for (int i = 1; i < argc; i++)
        args[i] = utf8(argv[i]);

    /* A new configuration ignores the environment and the user's own packages, as the bundled Python does. These are
       the rest of what python.exe sets: without them Ctrl+C does not stop a command, and a line end is written as
       two carriage returns and a line feed. */
    PyInitConfig *config = PyInitConfig_Create();
    if (!config
            || PyInitConfig_SetInt(config, "configure_locale", 1) < 0
            || PyInitConfig_SetInt(config, "configure_c_stdio", 1) < 0
            || PyInitConfig_SetInt(config, "install_signal_handlers", 1) < 0
            || PyInitConfig_SetStr(config, "executable", utf8(in(here, RUNTIME L"python.exe"))) < 0
            || PyInitConfig_SetStr(config, "run_filename", args[0]) < 0
            || PyInitConfig_SetStrList(config, "argv", argc, args) < 0
            || Py_InitializeFromInitConfig(config) < 0) {
        const char *why = "out of memory";
        if (config)
            PyInitConfig_GetError(config, &why);
        fprintf(stderr, "lv: Python did not start: %s\n", why);
        return 2;
    }
    return Py_RunMain();
}
