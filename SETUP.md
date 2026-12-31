# Set this up on a PC

This page is for an agent that was given a link to this repository. It ends with the same setup as the PC the tool was
built on: LabVIEW 2026 Q3 64-bit, NI's FRC add-ons, compact control terminals, and the `lv` command as a skill.

You need Windows on x64, git, about 15 GB of free disk, and the user for three things: the license agreements of NI, the
administrator prompt of Windows, and signing in to LabVIEW. Python is not needed, the tool brings its own.

## 1. Clone

Clone to a folder that stays, the skill links point to it. From Windows, not from inside WSL's own file system:

```
git clone https://github.com/AadiJo/lv-agent "%USERPROFILE%\Documents\lv-agent"
```

While the repository is private, `gh auth login` with an account that may read it comes first.

## 2. Look at what is missing

```
powershell -ExecutionPolicy Bypass -File setup.ps1
```

This changes nothing. It prints each thing that differs from the setup above.

Look also for an older LabVIEW tool: an MCP server with LabVIEW in its name (`claude mcp list`, `codex mcp list`), or
another LabVIEW skill. Two tools that write the same VIs confuse an agent. Tell the user what you found and ask before you
turn it off. Do not delete it.

## 3. Ask the user once

Ask for all of this in one message:

- "May I accept the license agreements of NI's installers for you?" Only when LabVIEW is missing or older than 2026 Q3.
- "Do you want NI's FRC add-ons, and compact control terminals?" Skip this question when the user asked for the same setup
  as the original. Otherwise `-NoWpilib` and `-NoCompactTerminals` leave them out.
- "Please save and close LabVIEW", when it is open.

When the check says that another version of `systemcore-deploy` is there, the setup replaces it. Tell the user. The old one
moves to `%ProgramData%\lv-agent`, and moving that folder back undoes it. If it is newer than NI's release
v2027.0.0-alpha-8.3, or has the user's own changes, ask first. `-NoWpilib` leaves it as it is.

Other LabVIEW versions stay installed. `lv` uses the LabVIEW that Windows starts for other programs, and the setup makes
that the newest one.

## 4. Install

```
powershell -ExecutionPolicy Bypass -File setup.ps1 -Install -AcceptNILicense
```

Tell the user that Windows will ask for permission. The LabVIEW download is several GB, so let it run in the background with
a limit of two hours.

Exit code 3 means that LabVIEW is installed and the user has to do two things: restart Windows, then start LabVIEW once, sign
in with an NI account and activate it (Community Edition for non-commercial and non-academic use, a license, or the trial), and close it. Then
run `setup.ps1 -Install` again. Everything that is done already is skipped.

## 5. Check the result

The last run ends with a self-test. It writes a VI, has LabVIEW run it, checks the numbers, and leaves the VI and two
pictures in `%LOCALAPPDATA%\lv-agent\selftest`. Open both pictures and look at them, then show the diagram to the user.
`setup.ps1 -SelfTest` repeats it.

Now read [SKILL.md](SKILL.md), it is the manual of the tool. Start a new session, so that the agent loads the skill.

## The MCP server

An agent on Windows can also call `lv` as a tool of an MCP server. Each command then starts no process, some 20 ms less
for each. Ask the user first, then add it with the full path of the clone:

```powershell
claude mcp add --scope user lv -- <clone>\lv.exe mcp
codex mcp add lv -- <clone>\lv.exe mcp
```

The tool `lv` takes the arguments of the command as a list, and `cwd` for relative paths. The skill stays: it is the
manual, and it tells the agent to use the tool when it is there. This server is not one of the older LabVIEW tools of
step 2.

## On Linux

Tested on Ubuntu 26.04 with LabVIEW 2026 Q3 Community. LabVIEW has to be installed and activated already: start it once by
hand. Then:

```sh
./setup.sh            # says what is missing, changes nothing
./setup.sh --install  # builds the two C libraries, links the skill for Claude Code and Codex, runs a self-test
```

- `lv` starts a LabVIEW of its own with `--headless`: it has no window, needs no screen, and quits 10 minutes after the last
  command. A VI of lv's runs in it, takes orders on a port of this computer only, and wants a token that only your user can read.
- A LabVIEW that the user has open is another process that `lv` cannot reach. So `lv` does not see unsaved changes there, and
  an edit shows only after the user opens the VI again. Ask the user to save and close a VI before you write it.
- NI's FRC add-ons go to `/usr/local/natinst/share/lvaddons`, from the release for Linux of
  https://github.com/ni/wpilib-labview. LabVIEW finds their libraries only when the system's loader does: put the
  `1/resource` folder of `wpilib`, `REVlib` and `CTRELib` in a file in `/etc/ld.so.conf.d` and run `ldconfig`.
- The MCP server is `<clone>/lv mcp`.

A VI made on one system can be read, edited and run on the other. Both need the same version of the FRC add-ons.

## Agents in WSL

The setup links the skill for Claude Code and Codex on Windows. In WSL, link the Windows clone once more:

```sh
repo=$(wslpath "$(cmd.exe /c 'echo %USERPROFILE%' 2>/dev/null | tr -d '\r')")/Documents/lv-agent
mkdir -p ~/.claude/skills && ln -s "$repo" ~/.claude/skills/labview
```

For another agent, put this line in its instructions file: "For LabVIEW `.vi` files, read and follow
`<clone>\SKILL.md`."

## Update and remove

`git pull` in the clone updates the tool. Close the agent sessions that use the MCP server first: Windows does not let git
replace an `lv.exe` that runs. To remove it, delete the `labview` links in the agents' `skills` folders (the link,
not what it points to), the MCP server if you added it (`claude mcp remove --scope user lv`, `codex mcp remove lv`), the
clone, and `%LOCALAPPDATA%\lv-agent`. LabVIEW and the add-ons are ordinary installs of their own.

## When something fails

| message | do |
|---|---|
| `LabVIEW gave no answer`, usually behind a dialog | start LabVIEW by hand, finish the license or first-start dialogs, close it |
| `nipkg could not install LabVIEW (-125081)` | NI Package Manager is too old. The setup updates it first; look in `admin.log` for why that failed |
| `LabVIEW did not start` | run `setup.ps1` again. It tells which LabVIEW Windows starts for other programs |
| a VI of a robot project is broken | check that the add-ons are there and that the project's LabVIEW version matches: `lv check X.vi` gives LabVIEW's own reasons |
