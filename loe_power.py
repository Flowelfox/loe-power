#!/usr/bin/env python3
"""Power-outage schedule for a Lviv (LOE / Lvivoblenergo) group, straight from the
official source behind https://poweron.loe.lviv.ua/.

The site is a React app that loads its data from
    https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic
That JSON contains, besides the schedule picture, the same schedule as text:
    "Група 2.1. Електроенергії немає з 16:00 до 17:30, з 20:00 до 22:00."
    "Група 2.1. Електроенергія є."
for "Today", "Tomorrow" (empty until published) and an archive with every
revision. For each date the revision with the latest "станом на" time wins.
The API sits behind a Cloudflare cache (up to 2 h), so every request carries a
unique query parameter to get the current data from the origin.

Usage:
    loe_power.py                    # human-readable status for group 2.1
    loe_power.py -g 3.2 -f json     # machine-readable (also: --json)
    loe_power.py -f kv              # flat key=value lines (Rainmeter friendly)
    loe_power.py -f kv -o FILE      # write output atomically to FILE (UTF-8)
    loe_power.py --all              # all groups
    loe_power.py --state FILE       # print only if the schedule changed (exit 3 = unchanged)
    loe_power.py --ics              # iCalendar with the outages

Works on Linux and Windows with only the Python standard library (3.9+).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import html
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

API_URL = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"
SITE_URL = "https://poweron.loe.lviv.ua/"
DEFAULT_GROUP = "2.1"
VERSION = "1.1"


# --- time zone ---------------------------------------------------------------
class _KyivFallback(tzinfo):
    """Europe/Kyiv without a tz database (plain Windows Python has none):
    UTC+2, summer time UTC+3 from the last Sunday of March to the last Sunday
    of October, switching at 01:00 UTC (EU rules). `pip install tzdata` makes
    the real zone available and this class unused."""

    @staticmethod
    def _last_sunday(y: int, m: int) -> datetime:
        d = datetime(y, m + 1, 1) - timedelta(days=1)
        return d - timedelta(days=(d.weekday() + 1) % 7)

    def _dst_utc(self, y: int):
        return (self._last_sunday(y, 3).replace(hour=1), self._last_sunday(y, 10).replace(hour=1))

    def utcoffset(self, dt):
        if dt is None:
            return timedelta(hours=2)
        s, e = self._dst_utc(dt.year)
        # interpret naive local time: summer if (local - 2h) in [start, end) in UTC terms
        u = dt.replace(tzinfo=None) - timedelta(hours=2)
        return timedelta(hours=3) if s <= u < e else timedelta(hours=2)

    def dst(self, dt):
        return self.utcoffset(dt) - timedelta(hours=2)

    def tzname(self, dt):
        return "EEST" if self.dst(dt) else "EET"

    def fromutc(self, dt):
        u = dt.replace(tzinfo=None)
        s, e = self._dst_utc(u.year)
        return (u + timedelta(hours=3 if s <= u < e else 2)).replace(tzinfo=self)


def _kyiv() -> tzinfo:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Europe/Kyiv")
    except Exception:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo("Europe/Kiev")
        except Exception:
            return _KyivFallback()


KYIV = _kyiv()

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
    groups: dict = field(default_factory=dict)    # group -> [(start, end), ...]


# --- fetching ----------------------------------------------------------------
def default_cache_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "loe-power" / "last.json"


def fetch(retries: int = 3, timeout: int = 20) -> dict:
    last = None
    for attempt in range(retries):
        try:
            url = f"{API_URL}&_={uuid.uuid4().hex}"     # bypass the Cloudflare cache
            req = urllib.request.Request(url, headers={
                "User-Agent": f"Mozilla/5.0 (loe-power/{VERSION})",
                "Accept": "application/ld+json, application/json",
                "Accept-Encoding": "gzip",
                "Cache-Control": "no-cache",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.headers.get("Content-Encoding", "").lower() == "gzip":
                    body = gzip.decompress(body)
            data = json.loads(body.decode("utf-8"))
            if "hydra:member" not in data:
                raise ValueError("unexpected JSON (no hydra:member)")
            return data
        except Exception as e:  # network / JSON errors: retry with backoff
            last = e
            if attempt + 1 < retries:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"cannot fetch schedule: {last}")


def atomic_write(path: Path, text: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_data(cache: Path | None):
    """Return (data, fetched_at, stale, error). Falls back to the last good copy."""
    try:
        data = fetch()
        now = datetime.now(KYIV)
        if cache:
            try:
                atomic_write(cache, json.dumps({"fetched_at": now.isoformat(), "data": data}, ensure_ascii=False))
            except OSError as e:
                print(f"warning: cannot write cache {cache}: {e}", file=sys.stderr)
        return data, now, False, None
    except Exception as e:
        if cache and cache.exists():
            c = json.loads(cache.read_text(encoding="utf-8"))
            return c["data"], datetime.fromisoformat(c["fetched_at"]), True, str(e)
        raise


# --- parsing -----------------------------------------------------------------
def html_lines(raw: str) -> list:
    raw = re.sub(r"<\s*br\s*/?>|</p>|</div>", "\n", raw, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", raw))
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def local(d: date, minutes: int) -> datetime:
    """Kyiv wall-clock time `minutes` after midnight of day d (24:00 = next midnight)."""
    extra, minutes = divmod(minutes, 24 * 60)
    dd = d + timedelta(days=extra)
    return datetime(dd.year, dd.month, dd.day, minutes // 60, minutes % 60, tzinfo=KYIV)


def parse(raw: str, source: str) -> DaySchedule:
    lines = html_lines(raw)
    text = "\n".join(lines)
    m = RE_DATE.search(text)
    if not m:
        raise ParseError(f"{source}: no schedule date")
    day = date(int(m[3]), int(m[2]), int(m[1]))
    a = RE_ASOF.search(text)
    as_of = (datetime(int(a[5]), int(a[4]), int(a[3]), int(a[1]), int(a[2]), tzinfo=KYIV)
             if a else local(day, 0))
    sched = DaySchedule(day, as_of, source)
    for ln in lines:
        g = RE_GROUP.match(ln)
        if not g:
            continue
        name, rest = g[1], g[2]
        intervals = []
        for h1, m1, h2, m2 in RE_INTERVAL.findall(rest):
            s, e = int(h1) * 60 + int(m1), int(h2) * 60 + int(m2)
            if e == s:                # placeholder "з 00:00 до 00:00" -> nothing
                continue
            if e < s:
                e += 24 * 60
            intervals.append((local(day, s), local(day, e)))
        if not intervals and not RE_INTERVAL.search(rest) and "є" not in rest.replace("немає", ""):
            raise ParseError(f"{source}: unrecognised line {ln!r}")
        sched.groups[name] = sorted(intervals)
    if not sched.groups:
        raise ParseError(f"{source}: no groups found")
    return sched


def collect(data: dict) -> dict:
    """Latest revision per date from Today, Tomorrow and the archive."""
    items = []
    for menu in data.get("hydra:member", []):
        for it in menu.get("menuItems", []):
            items.append(it)
            items.extend(it.get("children") or [])
    best = {}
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


# --- status ------------------------------------------------------------------
def merged_outages(days: list, group: str):
    ivs = sorted(iv for d in days for iv in d.groups.get(group, []))
    out = []
    for s, e in ivs:
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def hhmm(dt: datetime, day: date) -> str:
    return "24:00" if dt.date() > day and dt.hour == 0 and dt.minute == 0 else dt.strftime("%H:%M")


def slots(s: DaySchedule | None, group: str) -> str:
    """48 half-hour slots for the day: 1 = power, 0 = outage (outage if any part of the slot is off)."""
    if s is None:
        return ""
    res = []
    for i in range(48):
        a, b = local(s.day, i * 30), local(s.day, i * 30 + 30)
        res.append("0" if any(x < b and y > a for x, y in s.groups.get(group, [])) else "1")
    return "".join(res)


def status(sched: dict, group: str, now: datetime) -> dict:
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    known = [sched[d] for d in sorted(sched) if today - timedelta(days=1) <= d <= tomorrow]
    outs = merged_outages(known, group)
    last_day = max((d.day for d in known if d.day >= today), default=None)
    on, next_change = True, None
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
            "group_listed": group in s.groups,
            "outages": [[hhmm(a, d), hhmm(b, d)] for a, b in s.groups.get(group, [])],
            "slots": slots(s, group),
        }

    return {
        "group": group,
        "now": now.isoformat(timespec="minutes"),
        "power_on": on if today in sched else None,
        "next_change": next_change.isoformat() if next_change else None,
        "next_change_is_power_on": (not on) if next_change else None,
        "minutes_to_change": int((next_change - now).total_seconds() // 60) if next_change else None,
        "schedule_known_until": local(last_day, 24 * 60).isoformat() if last_day else None,
        "today": day_info(today),
        "tomorrow": day_info(tomorrow),
    }


# --- output ------------------------------------------------------------------
def fmt_delta(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h} год {m:02d} хв" if h else f"{m} хв"


def outages_text(d: dict | None, group: str) -> str:
    if not d:
        return "графік ще не опубліковано"
    if not d["group_listed"]:
        return f"групи {group} немає в графіку"
    if not d["outages"]:
        return "світло є весь день"
    return "без світла " + ", ".join(f"{a}–{b}" for a, b in d["outages"])


def change_text(st: dict, now: datetime) -> str:
    if st["power_on"] is None:
        return "Графік на сьогодні ще не опубліковано"
    if not st["next_change"]:
        until = st["schedule_known_until"]
        return "Відключень не заплановано" + (f" (графік відомий до {datetime.fromisoformat(until):%d.%m %H:%M})" if until else "")
    nc = datetime.fromisoformat(st["next_change"])
    what = "Увімкнуть" if st["next_change_is_power_on"] else "Вимкнуть"
    when = nc.strftime("%H:%M") if nc.date() == now.date() else nc.strftime("%d.%m %H:%M")
    return f"{what} о {when} (через {fmt_delta(st['minutes_to_change'])})"


def human(st: dict, now: datetime) -> str:
    out = [f"Група {st['group']} — {now:%d.%m.%Y %H:%M} (Київ)"]
    if st.get("stale"):
        out.append(f"⚠ Немає зв'язку з LOE, дані з кешу від {datetime.fromisoformat(st['fetched_at']):%d.%m %H:%M}: {st['error']}")
    if st["power_on"] is not None:
        out.append("💡 Зараз світло Є" if st["power_on"] else "🔌 Зараз світла НЕМАЄ")
    out.append("   " + change_text(st, now))
    for label, key in (("Сьогодні", "today"), ("Завтра", "tomorrow")):
        d = st[key]
        dd = f" ({d['date'][8:10]}.{d['date'][5:7]})" if d else ""
        asof = f"  [станом на {datetime.fromisoformat(d['as_of']):%H:%M %d.%m}]" if d else ""
        out.append(f"{label}{dd}: {outages_text(d, st['group'])}{asof}")
    return "\n".join(out)


def kv(st: dict, now: datetime) -> str:
    """Flat key=value lines; every key is always present (empty if unknown)."""
    def flag(v):
        return "" if v is None else ("1" if v else "0")

    nc = datetime.fromisoformat(st["next_change"]) if st["next_change"] else None
    rows = {
        "ok": "1",
        "version": VERSION,
        "group": st["group"],
        "now": now.strftime("%Y-%m-%d %H:%M"),
        "fetched_at": datetime.fromisoformat(st["fetched_at"]).strftime("%Y-%m-%d %H:%M"),
        "stale": flag(st["stale"]),
        "error": (st.get("error") or "").replace("\n", " "),
        "power_on": flag(st["power_on"]),          # 1 / 0 / empty = today's schedule unknown
        "status_text": "" if st["power_on"] is None else ("Світло є" if st["power_on"] else "Світла немає"),
        "next_change_kind": "" if nc is None else ("on" if st["next_change_is_power_on"] else "off"),
        "next_change_time": nc.strftime("%H:%M") if nc else "",
        "next_change_date": nc.strftime("%d.%m") if nc else "",
        "next_change_unix": str(int(nc.timestamp())) if nc else "",
        "minutes_to_change": "" if st["minutes_to_change"] is None else str(st["minutes_to_change"]),
        "change_text": change_text(st, now),
    }
    for key in ("today", "tomorrow"):
        d = st[key]
        rows[f"{key}_published"] = "1" if d else "0"
        rows[f"{key}_date"] = datetime.fromisoformat(d["date"]).strftime("%d.%m.%Y") if d else ""
        rows[f"{key}_as_of"] = datetime.fromisoformat(d["as_of"]).strftime("%H:%M %d.%m") if d else ""
        rows[f"{key}_outages"] = ", ".join(f"{a}-{b}" for a, b in d["outages"]) if d else ""
        rows[f"{key}_text"] = outages_text(d, st["group"])
        rows[f"{key}_slots"] = d["slots"] if d else ""
    return "\n".join(f"{k}={v}" for k, v in rows.items()) + "\n"


def ics(sched: dict, group: str) -> str:
    def z(dt):
        return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stamp = z(datetime.now(KYIV))
    cutoff = datetime.now(KYIV).date() - timedelta(days=14)
    ev = []
    for d in sorted(x for x in sched if x >= cutoff):
        s = sched[d]
        for a, b in s.groups.get(group, []):
            ev += ["BEGIN:VEVENT", f"UID:loe-{group}-{a:%Y%m%dT%H%M}@poweron.loe.lviv.ua", f"DTSTAMP:{stamp}",
                   f"DTSTART:{z(a)}", f"DTEND:{z(b)}", f"SUMMARY:Без світла (група {group})",
                   f"DESCRIPTION:Графік LOE станом на {s.as_of:%H:%M %d.%m.%Y}",
                   f"URL:{SITE_URL}", "TRANSP:OPAQUE", "END:VEVENT"]
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//loe-power//UA",
                        f"X-WR-CALNAME:Світло LOE {group}", "X-WR-TIMEZONE:Europe/Kyiv", *ev,
                        "END:VCALENDAR"]) + "\r\n"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):        # Windows consoles default to cp1251/cp437
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-g", "--group", default=DEFAULT_GROUP)
    ap.add_argument("-f", "--format", choices=("text", "json", "kv"), default="text")
    ap.add_argument("--json", action="store_true", help="same as -f json")
    ap.add_argument("-o", "--out", type=Path, help="write the output to this file (UTF-8, atomic) instead of stdout")
    ap.add_argument("--bom", action="store_true", help="with --out: write a UTF-8 BOM (some Windows readers want it)")
    ap.add_argument("--all", action="store_true", help="show every group for today/tomorrow")
    ap.add_argument("--ics", action="store_true", help="print an iCalendar of the outages")
    ap.add_argument("--state", type=Path, help="state file: output only when the today/tomorrow schedule changed")
    ap.add_argument("--cache", type=Path, default=default_cache_path(), help="last good API response (default: %(default)s)")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--now", help="override current time (YYYY-MM-DDTHH:MM, Kyiv) for testing")
    ap.add_argument("--file", type=Path, help="read API JSON from a file instead of the network")
    a = ap.parse_args()
    fmt = "json" if a.json else a.format

    def emit(text: str) -> None:
        if a.out:
            atomic_write(a.out, ("﻿" if a.bom else "") + text)
        else:
            sys.stdout.write(text if text.endswith("\n") else text + "\n")

    now = (datetime.fromisoformat(a.now).replace(tzinfo=KYIV) if a.now
           else datetime.now(KYIV).replace(second=0, microsecond=0))
    try:
        if a.file:
            data, fetched, stale, err = json.loads(a.file.read_text(encoding="utf-8")), now, False, None
        else:
            data, fetched, stale, err = load_data(None if a.no_cache else a.cache)
        sched = collect(data)
    except Exception as e:
        msg = str(e).replace("\n", " ")
        if fmt == "kv":
            emit(f"ok=0\nversion={VERSION}\ngroup={a.group}\nnow={now:%Y-%m-%d %H:%M}\nerror={msg}\n"
                 "change_text=Немає даних від LOE\n")
        elif fmt == "json":
            emit(json.dumps({"ok": False, "group": a.group, "error": msg}, ensure_ascii=False))
        print(f"error: {msg}", file=sys.stderr)
        return 1

    if a.ics:
        emit(ics(sched, a.group))
        return 0
    if a.all:
        out = []
        for d in (now.date(), now.date() + timedelta(days=1)):
            s = sched.get(d)
            out.append(f"== {d:%d.%m.%Y}: " + (f"станом на {s.as_of:%H:%M %d.%m}" if s else "не опубліковано"))
            if s:
                for g, ivs in sorted(s.groups.items()):
                    out.append(f"  {g}: " + (", ".join(f"{hhmm(x, d)}–{hhmm(y, d)}" for x, y in ivs) or "світло є"))
        emit("\n".join(out))
        return 0

    st = status(sched, a.group, now)
    st.update(ok=True, fetched_at=fetched.isoformat(), stale=stale, error=err, api=API_URL)
    if a.state:
        key = json.dumps([st["today"] and st["today"]["outages"], st["tomorrow"] and st["tomorrow"]["outages"],
                          st["today"] and st["today"]["date"]], ensure_ascii=False)
        digest = hashlib.sha256(key.encode()).hexdigest()
        if a.state.exists() and a.state.read_text().strip() == digest:
            return 3
        atomic_write(a.state, digest + "\n")
    if fmt == "json":
        emit(json.dumps(st, ensure_ascii=False, indent=2))
    elif fmt == "kv":
        emit(kv(st, now))
    else:
        emit(human(st, now))
    return 0


if __name__ == "__main__":
    sys.exit(main())
