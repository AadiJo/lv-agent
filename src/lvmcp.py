"""`lv mcp`: lv as an MCP server on stdin and stdout, for an agent that calls the tool `lv` instead of a shell. A command
then starts no process: the server gives it to a warm Python of lvwarm, as lv.exe does, and that saves the some 20 ms
that Windows takes to start lv.exe. Each command still runs in a Python of its own, so nothing that one leaves in
memory reaches the next. When none waits, or the one that waits cannot run it, lv.exe runs it as from a shell, and
starts the next one.

Messages are JSON-RPC, one on each line. Calls run in threads of their own, so an agent can make several at once.
"""
import json
import os
import struct
import subprocess
import sys
import threading

import lvkept

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")    # of MCP, the newest first
TOOL = {
    "name": "lv",
    "description": "Run one lv command: what follows `lv` on a shell's command line, one argument for each item. "
                   "The commands and how to use them are in the labview skill (SKILL.md beside lv). Example: "
                   "[\"write\", \"edit.xml\", \"Main.vi\", \"--replace\"]",
    "inputSchema": {
        "type": "object",
        "properties": {
            "args": {"type": "array", "items": {"type": "string"}, "description": "the arguments, without `lv`"},
            "cwd": {"type": "string", "description": "folder that relative paths start from; the server's own by default"},
        },
        "required": ["args"],
    },
}
_out = threading.Lock()


def serve() -> None:
    """Answer messages until stdin ends, then wait for the commands that still run and end."""
    calls: list[threading.Thread] = []
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except ValueError:
            _say({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not JSON"}})
            continue
        if not isinstance(message, dict) or "id" not in message or "method" not in message:
            continue    # a notification, or an answer to a question that we never ask
        if message["method"] == "tools/call":
            call = threading.Thread(target=_call, args=(message,))
            call.start()
            calls.append(call)
        else:
            _answer(message)
    for call in calls:
        call.join()
    sys.stdout.flush()
    os._exit(0)


def _say(message: dict) -> None:
    data = json.dumps(message, ensure_ascii=False).encode("utf8") + b"\n"
    with _out:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def _answer(message: dict) -> None:
    """Every method but tools/call."""
    method, params = message["method"], message.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "lv", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "ping":
        result = {}
    else:
        _say({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": f"no method {method}"}})
        return
    _say({"jsonrpc": "2.0", "id": message["id"], "result": result})


def _call(message: dict) -> None:
    params = message.get("params") or {}
    args, cwd = (params.get("arguments") or {}).get("args"), (params.get("arguments") or {}).get("cwd") or os.getcwd()
    if params.get("name") != "lv" or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        _say({"jsonrpc": "2.0", "id": message["id"],
              "error": {"code": -32602, "message": "the tool is lv, and args a list of strings"}})
        return
    try:
        code, out, err = _warm(args, cwd) or _cold(args, cwd)
    except OSError as e:
        code, out, err = 1, "", f"lv: {e}\n"
    text = (out + (("\n" if out and not out.endswith("\n") else "") + err if err else "")).replace("\r\n", "\n")
    if code:
        text += f"(exit code {code})\n"
    _say({"jsonrpc": "2.0", "id": message["id"],
          "result": {"content": [{"type": "text", "text": text}], "isError": code != 0}})


def _cold(args: list[str], cwd: str) -> tuple[int, str, str]:
    """Run the command as a shell would: in a process of its own, which starts a warm one for the next command."""
    if sys.platform == "win32":
        line = [os.path.join(lvkept.ROOT, "lv.exe"), *args]
    else:
        line = [sys.executable, os.path.join(lvkept.ROOT, "lvstart.py"), *args]
    done = subprocess.run(line, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return done.returncode, done.stdout.decode("utf8", "replace"), done.stderr.decode("utf8", "replace")


def _pipe_name() -> str:
    """The pipe of lvwarm for this folder and user, the name that lv.exe works out (lv.c, warm)."""
    import getpass
    h = 14695981039346656037    # FNV-1a over the folder of lv.exe, lowercased, and the user name, by UTF-16 code unit
    for c in (lvkept.ROOT.rstrip("\\") + "\\").lower() + getpass.getuser():
        h = ((h ^ ord(c)) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return f"\\\\.\\pipe\\lv-agent-{h:016x}"


def _warm(args: list[str], cwd: str) -> tuple[int, str, str] | None:
    """Run the command in the Python of lvwarm that waits for one. None when none ran it."""
    if sys.platform != "win32":
        return None
    import _winapi
    try:
        pipe = _winapi.CreateFile(_pipe_name(), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0, _winapi.NULL,
                                  _winapi.OPEN_EXISTING, 0x00100000 | 0x00010000, _winapi.NULL)  # identification only
    except OSError:
        return None     # none waits: busy, or none started yet
    try:
        if not _ours(pipe):
            return None
        env = "".join(f"{k}={v}\0" for k, v in os.environ.items()) + "\0"
        ask = "\0".join([str(os.getpid()), cwd, str(len(args)), *args, ""]) + env
        data = ask.encode("utf-16-le")
        _winapi.WriteFile(pipe, struct.pack("<I", len(data)) + data)
        out, err = bytearray(), bytearray()
        # frames of kind and length: 1 stdout, 2 stderr, 0 the end with the exit code, 3 it ran nothing
        while (head := _get(pipe, 5)) is not None:
            kind, n = struct.unpack("<BI", head)
            if kind == 3:
                return None
            if kind == 0:
                return n & 0x7FFFFFFF, out.decode("utf8", "replace"), err.decode("utf8", "replace")
            if (part := _get(pipe, n)) is None:
                break
            (out if kind == 1 else err).extend(part)
        if not out and not err:
            return None     # it ended before it began, as one does when lv's code changed
        return 1, out.decode("utf8", "replace"), err.decode("utf8", "replace") + "lv: the Python that ran this command stopped\n"
    finally:
        _winapi.CloseHandle(pipe)


def _get(pipe: int, n: int) -> bytes | None:
    """Exactly n bytes, or None when the pipe ends first."""
    import _winapi
    got = b""
    while len(got) < n:
        try:
            part, _ = _winapi.ReadFile(pipe, n - len(got))
        except OSError:
            return None
        if not part:
            return None
        got += part
    return got


def _ours(pipe: int) -> bool:
    """Is the other end of the pipe a process of this user? It gets the environment, which can hold secrets."""
    import ctypes
    from ctypes import wintypes
    k32, adv = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("advapi32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    pid = wintypes.ULONG()
    if not k32.GetNamedPipeServerProcessId(wintypes.HANDLE(pipe), ctypes.byref(pid)):
        return False
    users = []
    process = k32.OpenProcess(0x1000, False, pid.value)    # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        for p in (process, k32.GetCurrentProcess()):
            token, room, n = wintypes.HANDLE(), ctypes.create_string_buffer(256), wintypes.DWORD()
            if not p or not adv.OpenProcessToken(wintypes.HANDLE(p), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
                return False
            ok = adv.GetTokenInformation(token, 1, room, 256, ctypes.byref(n))     # TokenUser: the SID's pointer first
            k32.CloseHandle(token)
            if not ok:
                return False
            users.append(room)
        sids = [ctypes.c_void_p.from_buffer(u).value for u in users]
        return bool(adv.EqualSid(ctypes.c_void_p(sids[0]), ctypes.c_void_p(sids[1])))
    finally:
        if process:
            k32.CloseHandle(wintypes.HANDLE(process))
