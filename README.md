# Iron Charter Football League

A fictional football franchise simulator with a full front office, a living
league, and two animated studio shows that talk about *your* season every
week. No real league, teams, players, or networks — the Iron Charter
Football League is its own world: 32 teams, the Liberty and Union Charters,
The Cut playoffs, and The Charter Final.

![The Drive Chart and Bring Receipts studio shows](docs/screenshots/studio-shows.png)

## Download and play (Windows)

1. Go to the **[Releases](../../releases)** page of this repository.
2. Download the latest `IronCharter-…-windows.zip` from the newest release.
   (Don't download the "Source code" zip unless you want to build it
   yourself — see below.)
3. Unzip it anywhere you like.
4. Open the **IronCharter** folder.
5. Double-click **`IronCharter.exe`**. That's it — no installer, no Python.

The folder looks like this:

```text
IronCharter\
  IronCharter.exe   <- double-click to play (only loose file in the folder)
  game-data\        <- engine internals, don't touch
  saves\            <- your franchises
  mods\             <- your mods
  voices\           <- optional voice model files (see Voices below)
  docs\             <- guides
```

Keep the whole folder together — the EXE needs `game-data\` next to it.
A desktop shortcut to the EXE is fine.

**Windows SmartScreen:** the EXE is unsigned (code signing costs money), so
Windows may warn on first run. Click **"More info" → "Run anyway"**. If
you'd rather not trust a prebuilt EXE, build it yourself from source —
instructions below.

## What's in the game

- **Full franchise mode** — 32 fictional teams, 53-man rosters, real
  17-game schedule formula, byes, standings with full NFL-style tiebreaker
  chains (explained in plain English), The Cut playoffs, The Charter Final,
  and a Charter Final MVP.
- **Front office** — salary cap, contracts, extensions you actually
  negotiate, free agency with interested teams, trades with pick ownership,
  scouting, a pick-by-pick draft room, mock drafts, practice squads,
  injured reserve, coaches and schemes.
- **Players with lives** — morale, relationships, gripes, and conversations
  that match the situation (an injured player talks rehab, not leadership
  speeches). Injuries, discipline, suspensions, and arrests that actually
  resolve.
- **Watch your game** — drive-by-drive replay with broadcast score bugs
  (12 network packages, including retro), a skippable pregame show and a
  halftime show from your game's network, each with its own hosts.
- **Two weekly studio shows**, generated from your actual franchise:
  - **The Drive Chart** — Mara Voss and Theo Larkin break down the week,
    with stadium reporter Wren Delgado on injuries and drama. Rundown
    sidebar, chapters, seek, captions, spoiler-safe cut.
  - **Bring Receipts** — Marcus Vale, Silas Grant, and June Callahan argue
    about it. Their predictions get graded next week, grudges and callbacks
    live in your save.
- **A league that remembers** — history, records, awards, Hall of Legends,
  power rankings, fictional sportsbooks with lines that move for stated
  reasons.
- **Calibrated, not vibes** — scoring sits at ~23 points per team-game,
  matched against real league numbers.
- **Moddable without code** — teams, rosters, logos, networks, hosts,
  coaches, draft classes, and settings are all spreadsheets and pictures
  in drop-in folders. See [docs/MODDING.md](docs/MODDING.md).

Everything runs locally and offline. No accounts, no API keys, no
telemetry.

## Voices (optional)

The shows always work with captions. By default they use your PC's local
system voices — zero download.

For the real cast voices, download the free Kokoro model files once and
put them in the `voices\` folder:

- `kokoro-v1.0.fp32.onnx` (~326 MB)
- `voices-v1.0.bin` (~28 MB)

Exact download links and steps are in [docs/VOICES.md](docs/VOICES.md).
Synthesis is local and offline; lines are cached after first play.

## Saves and mods

- Franchises live in `saves\`. Back up that folder and you've backed up
  your league. Old saves keep working across versions.
- Mods live in `mods\` as plain folders — no coding, no binary formats.
  A bad mod is rejected with the file and line that caused the problem; it
  can't corrupt your save. Start with
  [docs/MODDING.md](docs/MODDING.md).
- Updating the game never touches `saves\`, `mods\`, or `voices\`.

## Build from source

You need Python 3.13 on Windows (the voice engine doesn't support 3.14 yet).

```powershell
py -3.13 game.py          # run the game from source
```

To build the EXE yourself: double-click **`build-exe.bat`**. It installs
PyInstaller, pywebview, and kokoro-onnx into Python 3.13 and produces the
clean `IronCharter\` folder described above, right beside the bat file.
Details in [docs/BUILD-EXE.md](docs/BUILD-EXE.md).

There's also a headless CLI sim:

```powershell
py -3.13 main.py --seasons 5 --seed 12345
```

## Docs

- [docs/MODDING.md](docs/MODDING.md) — make your own teams, rosters,
  networks, and hosts
- [docs/VOICES.md](docs/VOICES.md) — optional real-cast voice pack
- [docs/BUILD-EXE.md](docs/BUILD-EXE.md) — build the Windows EXE
- [docs/RELEASE-NOTES.md](docs/RELEASE-NOTES.md) — what's in each release
- [CONTRIBUTING.md](CONTRIBUTING.md) — bug reports and contributions

## License and the fictional-league note

Iron Charter is a work of fiction. The league, teams, players, networks,
hosts, and sportsbooks are invented; any resemblance to real leagues or
broadcasts is structural (football is football), not branding. No real
league, team, network, or player assets are included. If you mod in files
you supplied yourself, those files are your responsibility — don't
redistribute assets you don't have the right to share.

No license file yet means all rights reserved by default. Mods you create
are yours.
