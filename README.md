# loe-power

Reads the Lviv power-outage schedule from the official source behind
https://poweron.loe.lviv.ua/: `https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic`.
The JSON has the schedule as text per group (`rawHtml`): "Today", "Tomorrow" (empty until
published) and an archive with every revision. For each date the newest "станом на" revision wins.

The API is behind Cloudflare with `s-maxage=7200`, so a plain request can return a copy up to
2 hours old. The script adds a unique query parameter and `Cache-Control: no-cache` to get
the current data from LOE's server.

Single file, Python 3.9+ standard library only, Linux and Windows.

    loe_power.py                    # group 2.1, human-readable
    loe_power.py -g 3.2 -f json     # other group, JSON
    loe_power.py -f kv              # flat key=value lines (for Rainmeter etc.)
    loe_power.py -f kv -o out.txt   # write to a file (UTF-8, atomic; --bom adds a BOM)
    loe_power.py --all              # all groups today/tomorrow
    loe_power.py --state F          # output only if the schedule changed (exit 3 = unchanged)
    loe_power.py --ics > f.ics      # iCalendar of outages (last 14 days + published future)

Exit code 1 = no data at all (with `-f kv` it still writes `ok=0` and `error=`).

## Reliability

- The last good response is cached (`%LOCALAPPDATA%\loe-power\last.json` on Windows,
  `~/.cache/loe-power/last.json` on Linux). If LOE can't be reached, that copy is used
  and the output says `stale=1` plus the `error`.
- Windows Python has no time-zone database; without `pip install tzdata` a built-in
  Europe/Kyiv rule is used (UTC+2/+3, EU DST dates). Tested equal to tzdata for 2025–2027.
- Output is always UTF-8.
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
| `minutes_to_change` | `82` | at the time the script ran |
| `change_text` | `Увімкнуть о 17:30 (через 1 год 22 хв)` | |
| `today_*` / `tomorrow_*` | | `_published` (1/0), `_date`, `_as_of`, `_outages` (`16:00-17:30, …`), `_text`, `_slots` |
| `*_slots` | `1111…0001111…` | 48 half-hour slots 00:00–24:00, `1` = power, `0` = outage |

## Rainmeter sketch

Run the script every few minutes with the RunCommand plugin and read the file it writes:

```ini
[MeasureRun]
Measure=Plugin
Plugin=RunCommand
Program=pythonw
Parameter=""C:\Tools\loe-power\loe_power.py" -f kv -o "#CURRENTPATH#loe.txt""
UpdateDivider=300
OnUpdateAction=[!CommandMeasure MeasureRun "Run"]
FinishAction=[!CommandMeasure MeasureFile "Update"]

[MeasureFile]
Measure=WebParser
URL=file://#CURRENTPATH#loe.txt
CodePage=65001
RegExp=(?siU)power_on=(.*)\n.*change_text=(.*)\n
```
