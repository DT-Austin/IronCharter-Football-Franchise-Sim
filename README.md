<div align="center">

<img src="assets/icon/iron-charter.png" alt="Iron Charter Football League logo" width="160">

# Iron Charter Football League

### Two charters. One champion.

**A fictional football franchise simulator with a full front office, a living
league, and two animated studio shows that talk about *your* season every week.**

[![Version](https://img.shields.io/badge/version-v0.1%20pre--release-orange)](../../releases)
[![Platform](https://img.shields.io/badge/platform-Windows-blue)](#download-and-play-windows)
[![Offline](https://img.shields.io/badge/plays-100%25%20offline-green)](#whats-in-the-game)
[![Moddable](https://img.shields.io/badge/moddable-no%20code%20needed-purple)](docs/MODDING.md)

**[⬇ Download the game](../../releases)** · [Report a bug](../../issues) · [Modding guide](docs/MODDING.md) · [Voice pack](docs/VOICES.md)

![The Drive Chart and Bring Receipts studio shows](docs/screenshots/studio-shows.png)

</div>

> **v0.1 is a pre-release.** This is the first public build — expect rough
> edges, and please tell us what breaks. Feedback is how it gets better.

---

## Download and play (Windows)

1. Go to the **[Releases](../../releases)** page of this repository.
2. Download **`IronCharter-v0.1-windows.zip`** from the v0.1 release.
   *(Don't download the "Source code" zip unless you want to build it
   yourself — see [Build from source](#build-from-source).)*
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

> **Windows SmartScreen:** the EXE is unsigned (code signing costs money),
> so Windows may warn on first run. Click **"More info" → "Run anyway"**.
> If you'd rather not trust a prebuilt EXE, build it yourself from source —
> instructions below.

---

## What's in the game

| 🏈 Franchise | 📺 Television | 🧠 A league that remembers |
|---|---|---|
| 32 fictional teams, 53-man rosters | Watch your game drive-by-drive | History, records, awards |
| 17-game schedule formula, byes | 12 broadcast score-bug packages | Hall of Legends |
| Full tiebreaker chains, explained | Skippable pregame & halftime shows | Power rankings every week |
| The Cut playoffs, The Charter Final | 14 network hosts, each with a voice | Fictional sportsbooks, moving lines |
| Charter Final MVP | Two weekly studio shows (below) | Storylines that carry week to week |

- **Front office** — salary cap, contracts, extensions you actually
  negotiate, free agency with interested teams, trades with pick ownership,
  scouting, a pick-by-pick draft room, mock drafts, practice squads,
  injured reserve, coaches and schemes.
- **Playoffs are weeks, not a button** — Wild Card, Divisional, Conference
  Championship, and the Charter Final each get their own week. Watch or sim
  your game, game-plan the next opponent, one round at a time.
- **Players with lives** — morale, relationships, gripes, and conversations
  that match the situation (an injured player talks rehab, not leadership
  speeches). Injuries, discipline, suspensions, and arrests that actually
  resolve.
- **Calibrated, not vibes** — scoring sits at ~23 points per team-game,
  matched against real league numbers.
- **Moddable without code** — teams, rosters, logos, networks, hosts,
  coaches, draft classes, and settings are all spreadsheets and pictures
  in drop-in folders. See [docs/MODDING.md](docs/MODDING.md).

Everything runs **locally and offline**. No accounts, no API keys, no
telemetry.

### The shows

Two animated studio shows are generated from your actual franchise, every
week — with captions, chapters, seek, and a spoiler-safe cut:

- **The Drive Chart** — Mara Voss and Theo Larkin break down the week,
  with stadium reporter Wren Delgado on injuries and drama. Rundown
  sidebar, graded predictions, storylines with memory.
- **Bring Receipts** — Marcus Vale, Silas Grant, and June Callahan argue
  about it. Their predictions get graded next week; grudges and callbacks
  live in your save.

Plus a pregame and halftime show for your game, hosted by whichever
fictional network is carrying it — seven networks, fourteen hosts, each
with their own personality and voice.

---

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
  can't corrupt your save. Start with [docs/MODDING.md](docs/MODDING.md).
- Updating the game never touches `saves\`, `mods\`, or `voices\`.

---

## Feedback

This is a pre-release and it needs playtesters more than it needs praise.

- **Found a bug?** [Open an issue](../../issues) — say what screen you were
  on, what you clicked, and what happened. A screenshot helps; your save
  file from `saves\` helps even more.
- **Have an idea?** Open an issue for that too, or come talk about it:
  <!-- TODO: replace with the real Discord invite link -->
  **Discord:** *(invite link coming soon)*

Known issues in v0.1:

- Later seasons sim slower as league history grows.
- The EXE is unsigned, hence the SmartScreen warning above.

---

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

---

## About this game

Iron Charter was built with **AI assistance for coding and writing**.
The ideas, design, league, teams, and shows are original.

It is a work of fiction: the league, teams, players, networks, hosts, and
sportsbooks are invented. There is **no NFL branding** and no real league,
team, network, or player assets are included — any resemblance to real
football broadcasts is structural (football is football), not branding.
If you mod in files you supplied yourself, those files are your
responsibility — don't redistribute assets you don't have the right to
share.

No license file yet means all rights reserved by default. Mods you create
are yours.

<div align="center">

*Two charters. One champion. Go win the Iron Plate.*

</div>
