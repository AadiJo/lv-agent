# lv

A command line for LabVIEW, made for coding agents. It reads, writes, checks, runs, probes, lays out, pictures, compares and
merges `.vi` files.

![The diagram of one example, written by lv and drawn by LabVIEW](docs/example.png)

## Set it up

Give your agent this line:

> Read https://github.com/AadiJo/lv-agent/blob/main/SETUP.md and set this up on my PC.

Requires 64-bit LabVIEW 2026 Q3 or newer, on Windows on x64 or on Linux on x64.

On Windows `lv` gives each command to a Python that already has lv loaded, and starts the next one for the command after.
A waiting one quits after 10 minutes. `LV_COLD=1` runs a command without it.

`lv mcp` is the same command as an MCP server on stdin and stdout, with one tool, `lv`. A call starts no process, which
saves some 20 ms a command. [SETUP.md](SETUP.md#the-mcp-server) says how to add it to an agent.

On Linux `./lv` uses the system's `python3`, 3.12 or newer with Pillow, and `./setup.sh` sets it up, see
[SETUP.md](SETUP.md#on-linux). What needs no LabVIEW should also run on macOS, which is not tested: `lv read`, `find`, `grep`,
`diff`, and `write --no-check`.

## License

[MIT](LICENSE) for the code of this project. The bundled software has its own licenses, see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

This project is not made, endorsed or supported by NI or Emerson.
