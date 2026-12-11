# loe-power

Power-outage schedule for Lviv (LOE / Lvivoblenergo) groups, read from the official source
behind https://poweron.loe.lviv.ua/. One self-contained program with no runtime or
dependencies: download the file for your system from Releases and run it.

| File | For |
|---|---|
| `loe-power-windows-amd64.exe` | Windows 10/11 (normal PCs) |
| `loe-power-windows-arm64.exe` | Windows on ARM |
| `loe-power-darwin-arm64` | macOS on Apple Silicon (M1 and newer) |
| `loe-power-darwin-amd64` | macOS on Intel |
| `loe-power-linux-amd64` / `-arm64` | Linux |

**Windows:** double-clicking the `.exe` shows the status for group 2.1 and waits for Enter.
The program is not code-signed, so SmartScreen may warn on first run ("More info" → "Run anyway").

**macOS / Linux:** make it executable and run it from Terminal:

    chmod +x loe-power-darwin-arm64
    xattr -d com.apple.quarantine loe-power-darwin-arm64   # macOS only: allow an unsigned download
    ./loe-power-darwin-arm64

Rename it to `loe-power` and move it to a folder in your `PATH` (e.g. `/usr/local/bin`) to use it as a command.

## Usage

    loe-power                     # group 2.1, human-readable
    loe-power -g 3.2 -f json      # other group, JSON
    loe-power -f kv               # flat key=value lines (for Rainmeter etc.)
    loe-power -f kv -o out.txt    # write to a file (UTF-8, atomic; --bom adds a BOM)
    loe-power --all               # all groups, today and tomorrow
    loe-power --state F           # output only if the schedule changed (exit 3 = unchanged)
    loe-power --ics > f.ics       # iCalendar of outages (last 14 days + published future)
    loe-power --help

Exit codes: 0 ok, 1 no data (with `-f kv` it still writes `ok=0` and `error=`),
2 bad arguments, 3 unchanged (`--state`).

```
Група 2.1 — 11.12.2026 16:05 (Київ)
🔌 Зараз світла НЕМАЄ
   Увімкнуть о 17:30 (через 1 год 25 хв)
Сьогодні (11.12): без світла 16:00–17:30  [станом на 15:40 11.12]
Завтра: графік ще не опубліковано
```

## Where the data comes from

The site loads `https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic`. Besides the
schedule picture, that JSON has the same schedule as text per group (`rawHtml`):
`Група 2.1. Електроенергії немає з 16:00 до 17:30.` / `Група 2.1. Електроенергія є.`,
for "Today", "Tomorrow" (empty until published) and an archive of every revision.
For each date the revision with the newest "станом на" time wins.

The API is behind Cloudflare with `s-maxage=7200`, so a plain request can return a copy
up to 2 hours old. Every request adds a unique query parameter and `Cache-Control: no-cache`
to get the current data from LOE's server. Please poll no more often than every 5 minutes.

## Reliability

- The last good response is cached (`%LOCALAPPDATA%\loe-power\last.json` on Windows,
  `~/Library/Caches/loe-power/last.json` on macOS, `~/.cache/loe-power/last.json` on Linux). If LOE can't be reached, that copy is used and
  the output says `stale=1` plus the `error`.
- The time-zone database is built into the program, so Kyiv time and DST are always correct.
- Outages crossing midnight (`22:00–24:00` then `00:00–01:30`) are merged.
- Lines in a format the parser doesn't know are reported on stderr, not silently skipped.

## `-f kv` keys

| key | example | meaning |
|---|---|---|
| `ok` | `1` | `0` = no data at all (see `error`) |
| `stale` | `0` | `1` = LOE unreachable, cached copy from `fetched_at` used |
| `power_on` | `0` | `1` on, `0` off, empty = today's schedule not published |
| `status_text` | `Світла немає` | |
| `next_change_kind` | `on` | what happens next: `on` / `off` / empty (no change known) |
| `next_change_time` / `_date` | `17:30` / `11.12` | Kyiv time |
| `next_change_unix` | `1797003000` | Unix seconds, for a live countdown |
| `minutes_to_change` | `82` | at the time the program ran |
| `change_text` | `Увімкнуть о 17:30 (через 1 год 22 хв)` | |
| `today_*` / `tomorrow_*` | | `_published` (1/0), `_date`, `_as_of`, `_outages` (`16:00-17:30, …`), `_text`, `_slots` |
| `*_slots` | `1111…0001111…` | 48 half-hour slots 00:00–24:00, `1` = power, `0` = outage |

## Rainmeter sketch

Run the program every 5 minutes with the RunCommand plugin and read the file it writes:

```ini
[MeasureRun]
Measure=Plugin
Plugin=RunCommand
Program=C:\Tools\loe-power\loe-power-windows-amd64.exe
Parameter=-f kv -o "#CURRENTPATH#loe.txt"
State=Hide
UpdateDivider=300
OnUpdateAction=[!CommandMeasure MeasureRun "Run"]
FinishAction=[!CommandMeasure MeasureFile "Update"]

[MeasureFile]
Measure=WebParser
URL=file://#CURRENTPATH#loe.txt
CodePage=65001
RegExp=(?siU)power_on=(.*)\n.*change_text=(.*)\n
```

## Building

Go 1.22+: `./build.sh v1.2.3` puts all binaries and `SHA256SUMS` in `dist/`.
Pushing a `v*` tag builds them on GitHub Actions and publishes a release.
