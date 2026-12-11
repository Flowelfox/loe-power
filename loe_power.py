#!/usr/bin/env python3
"""Power-outage schedule for a Lviv (LOE / Lvivoblenergo) group, straight from the
official source behind https://poweron.loe.lviv.ua/.

The site is a React app that loads its data from
    https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic
That JSON contains, besides the schedule picture, the same schedule as text:
    "Група 2.1. Електроенергії немає з 16:00 до 17:30, з 20:00 до 22:00."
    "Група 2.1. Електроенергія є."
for "Today", "Tomorrow" (empty until published) and an archive with every
revision ("Графік передано HH:MM DD.MM.YYYY"). For each date we take the
revision with the latest "Інформація станом на" timestamp.

Usage:
    loe_power.py                 # human-readable status for group 2.1
    loe_power.py -g 3.2 --json   # machine-readable
    loe_power.py --all           # all groups
    loe_power.py --state FILE    # print only if the schedule changed since last run
                                 # (exit 0 = changed/printed, 3 = unchanged)
    loe_power.py --ics           # iCalendar with the outages
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

API_URL = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"
SITE_URL = "https://poweron.loe.lviv.ua/"
KYIV = ZoneInfo("Europe/Kyiv")
DEFAULT_GROUP = "2.1"

RE_DATE = re.compile(r"Графік погодинних відключень на (\d{2})\.(\d{2})\.(\d{4})")
RE_ASOF = re.compile(r"станом на (\d{1,2}):(\d{2}) (\d{2})\.(\d{2})\.(\d{4})")
RE_GROUP = re.compile(r"Група\s+(\d+\.\d+)\.\s*(.*)")
RE_INTERVAL = re.compile(r"з\s*(\d{1,2}):(\d{2})\s*до\s*(\d{1,2}):(\d{2})")


class ParseError(Exception):
    pass


@dataclass
class DaySchedule:
    day: date
    as_of: datetime
    source: str                                   # which API item it came from
    groups: dict[str, list[tuple[datetime, datetime]]] = field(default_factory=dict)


def fetch(url: str = API_URL, retries: int = 4, timeout: int = 20) -> dict:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (loe-power schedule reader)",
                "Accept": "application/ld+json, application/json",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except Exception as e:  # network / JSON errors: retry with backoff
            last = e
            time.sleep(2 ** attempt)
    raise RuntimeError(f"cannot fetch {url}: {last}")


def html_lines(raw: str) -> list[str]:
    raw = re.sub(r"<\s*br\s*/?>|</p>|</div>", "\n", raw, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", raw))
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def parse(raw: str, source: str) -> DaySchedule:
    lines = html_lines(raw)
    text = "\n".join(lines)
    m = RE_DATE.search(text)
    if not m:
        raise ParseError(f"{source}: no schedule date")
    day = date(int(m[3]), int(m[2]), int(m[1]))
    a = RE_ASOF.search(text)
    as_of = (datetime(int(a[5]), int(a[4]), int(a[3]), int(a[1]), int(a[2]), tzinfo=KYIV)
             if a else datetime.combine(day, datetime.min.time(), KYIV))
    sched = DaySchedule(day, as_of, source)
    midnight = datetime.combine(day, datetime.min.time(), KYIV)
    for ln in lines:
        g = RE_GROUP.match(ln)
        if not g:
            continue
        name, rest = g[1], g[2]
        intervals = []
        for h1, m1, h2, m2 in RE_INTERVAL.findall(rest):
            start = midnight + timedelta(hours=int(h1), minutes=int(m1))
            end = midnight + timedelta(hours=int(h2), minutes=int(m2))  # 24:00 -> next midnight
            if end == start:          # placeholder "з 00:00 до 00:00" -> nothing
                continue
            if end < start:
                end += timedelta(days=1)
            intervals.append((start, end))
        if not intervals and not RE_INTERVAL.search(rest) and "є" not in rest.replace("немає", ""):
            raise ParseError(f"{source}: unrecognised line {ln!r}")
        sched.groups[name] = sorted(intervals)
    if not sched.groups:
        raise ParseError(f"{source}: no groups found")
    return sched


def collect(data: dict) -> dict[date, DaySchedule]:
    """Latest revision per date from Today, Tomorrow and the archive."""
    items = []
    for menu in data.get("hydra:member", []):
        for it in menu.get("menuItems", []):
            items.append(it)
            items.extend(it.get("children") or [])
    best: dict[date, DaySchedule] = {}
    for it in items:
        raw = it.get("rawHtml") or it.get("rawMobileHtml")
        if not raw:
            continue
        try:
            s = parse(raw, it.get("name", "?"))
        except ParseError as e:
            print(f"warning: {e}", file=sys.stderr)
            continue
        cur = best.get(s.day)
        # newest "as of" wins; on a tie prefer the live Today/Tomorrow item
        if cur is None or s.as_of > cur.as_of or (s.as_of == cur.as_of and it.get("name") in ("Today", "Tomorrow")):
            best[s.day] = s
    if not best:
        raise RuntimeError("API answered but no schedule could be parsed (format changed?)")
    return best


def merged_outages(days: list[DaySchedule], group: str):
    ivs = sorted(iv for d in days for iv in d.groups.get(group, []))
    out: list[list[datetime]] = []
    for s, e in ivs:
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def status(sched: dict[date, DaySchedule], group: str, now: datetime) -> dict:
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    known = [sched[d] for d in sorted(sched) if d >= today - timedelta(days=1) and d <= tomorrow]
    outs = merged_outages(known, group)
    known_until = datetime.combine(max((d.day for d in known), default=today) + timedelta(days=1),
                                   datetime.min.time(), KYIV)
    on = True
    next_change = None
    for s, e in outs:
        if s <= now < e:
            on, next_change = False, e
            break
        if s > now:
            next_change = s
            break

    def day_info(d: date):
        s = sched.get(d)
        if not s:
            return None
        return {
            "date": d.isoformat(),
            "as_of": s.as_of.isoformat(),
            "source": s.source,
            "outages": [[a.strftime("%H:%M"), "24:00" if b.date() > d and b.time() == datetime.min.time() else b.strftime("%H:%M")]
                        for a, b in s.groups.get(group, [])],
            "group_listed": group in s.groups,
        }

    return {
        "group": group,
        "now": now.isoformat(timespec="minutes"),
        "power_on": on if today in sched else None,
        "next_change": next_change.isoformat() if next_change else None,
        "next_change_is_power_on": (not on) if next_change else None,
        "schedule_known_until": known_until.isoformat(),
        "today": day_info(today),
        "tomorrow": day_info(tomorrow),
        "api": API_URL,
    }


def fmt_delta(td: timedelta) -> str:
    mins = int(td.total_seconds() // 60)
    h, m = divmod(mins, 60)
    return f"{h} год {m:02d} хв" if h else f"{m} хв"


def human(st: dict, now: datetime) -> str:
    out = [f"Група {st['group']} — {now:%d.%m.%Y %H:%M} (Київ)"]
    if st["power_on"] is None:
        out.append("⚠ Графік на сьогодні ще не опубліковано.")
    else:
        out.append("💡 Зараз світло Є" if st["power_on"] else "🔌 Зараз світла НЕМАЄ")
    if st["next_change"]:
        nc = datetime.fromisoformat(st["next_change"])
        what = "увімкнуть" if st["next_change_is_power_on"] else "вимкнуть"
        when = nc.strftime("%H:%M") if nc.date() == now.date() else nc.strftime("%d.%m %H:%M")
        out.append(f"   {what.capitalize()} о {when} (через {fmt_delta(nc - now)})")
    elif st["power_on"] is not None:
        out.append(f"   Відключень не заплановано (графік відомий до {datetime.fromisoformat(st['schedule_known_until']):%d.%m %H:%M})")
    for label, key in (("Сьогодні", "today"), ("Завтра", "tomorrow")):
        d = st[key]
        if not d:
            out.append(f"{label}: графік ще не опубліковано")
            continue
        asof = datetime.fromisoformat(d["as_of"]).strftime("%H:%M %d.%m")
        if not d["group_listed"]:
            body = f"групи {st['group']} немає в графіку"
        elif d["outages"]:
            body = "без світла " + ", ".join(f"{a}–{b}" for a, b in d["outages"])
        else:
            body = "світло є весь день"
        out.append(f"{label} ({d['date'][8:10]}.{d['date'][5:7]}): {body}  [станом на {asof}]")
    return "\n".join(out)


def ics(sched: dict[date, DaySchedule], group: str) -> str:
    def z(dt): return dt.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
    stamp = z(datetime.now(KYIV))
    ev = []
    cutoff = datetime.now(KYIV).date() - timedelta(days=14)
    for d in sorted(x for x in sched if x >= cutoff):
        s = sched[d]
        for a, b in s.groups.get(group, []):
            uid = f"loe-{group}-{a:%Y%m%dT%H%M}@poweron.loe.lviv.ua"
            ev += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp}", f"DTSTART:{z(a)}", f"DTEND:{z(b)}",
                   f"SUMMARY:Без світла (група {group})",
                   f"DESCRIPTION:Графік LOE станом на {s.as_of:%H:%M %d.%m.%Y}",
                   f"URL:{SITE_URL}", "TRANSP:OPAQUE", "END:VEVENT"]
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//loe-power//UA",
                        f"X-WR-CALNAME:Світло LOE {group}", "X-WR-TIMEZONE:Europe/Kyiv", *ev,
                        "END:VCALENDAR"]) + "\r\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-g", "--group", default=DEFAULT_GROUP)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all", action="store_true", help="show every group for today/tomorrow")
    ap.add_argument("--ics", action="store_true", help="print an iCalendar of the outages")
    ap.add_argument("--state", type=Path, help="state file: print only when today/tomorrow schedule changed")
    ap.add_argument("--now", help="override current time (YYYY-MM-DDTHH:MM, Kyiv) for testing")
    ap.add_argument("--file", type=Path, help="read API JSON from a file instead of the network")
    a = ap.parse_args()

    now = datetime.fromisoformat(a.now).replace(tzinfo=KYIV) if a.now else datetime.now(KYIV).replace(second=0, microsecond=0)
    data = json.loads(a.file.read_text()) if a.file else fetch()
    sched = collect(data)

    if a.ics:
        sys.stdout.write(ics(sched, a.group))
        return 0
    if a.all:
        for d in (now.date(), now.date() + timedelta(days=1)):
            s = sched.get(d)
            print(f"== {d:%d.%m.%Y}: " + (f"станом на {s.as_of:%H:%M %d.%m}" if s else "не опубліковано"))
            if s:
                for g, ivs in sorted(s.groups.items()):
                    print(f"  {g}: " + (", ".join(f"{x:%H:%M}–{y:%H:%M}" for x, y in ivs) or "світло є"))
        return 0

    st = status(sched, a.group, now)
    if a.state:
        key = json.dumps([st["today"] and st["today"]["outages"], st["tomorrow"] and st["tomorrow"]["outages"],
                          st["today"] and st["today"]["date"]], ensure_ascii=False)
        digest = hashlib.sha256(key.encode()).hexdigest()
        if a.state.exists() and a.state.read_text().strip() == digest:
            return 3
        a.state.parent.mkdir(parents=True, exist_ok=True)
        a.state.write_text(digest + "\n")
    print(json.dumps(st, ensure_ascii=False, indent=2) if a.json else human(st, now))
    return 0


if __name__ == "__main__":
    sys.exit(main())
