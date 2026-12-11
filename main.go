// loe-power: power-outage schedule for a Lviv (LOE / Lvivoblenergo) group, straight
// from the official source behind https://poweron.loe.lviv.ua/.
//
// The site is a React app that loads its data from
//
//	https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic
//
// That JSON contains, besides the schedule picture, the same schedule as text:
//
//	"Група 2.1. Електроенергії немає з 16:00 до 17:30, з 20:00 до 22:00."
//	"Група 2.1. Електроенергія є."
//
// for "Today", "Tomorrow" (empty until published) and an archive with every
// revision. For each date the revision with the latest "станом на" time wins.
// The API sits behind a Cloudflare cache (up to 2 h), so every request carries
// a unique query parameter to get the current data from the origin.
package main

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"html"
	"io"
	"math"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	_ "time/tzdata" // embed the tz database: Windows has none usable by Go
)

var version = "dev" // set with -ldflags "-X main.version=v1.2.3"

const (
	apiURL       = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"
	siteURL      = "https://poweron.loe.lviv.ua/"
	defaultGroup = "2.1"
)

var kyiv = func() *time.Location {
	for _, name := range []string{"Europe/Kyiv", "Europe/Kiev"} {
		if l, err := time.LoadLocation(name); err == nil {
			return l
		}
	}
	panic("no Europe/Kyiv time zone")
}()

var (
	reDate     = regexp.MustCompile(`Графік погодинних відключень на (\d{2})\.(\d{2})\.(\d{4})`)
	reAsOf     = regexp.MustCompile(`станом на (\d{1,2}):(\d{2}) (\d{2})\.(\d{2})\.(\d{4})`)
	reGroup    = regexp.MustCompile(`^Група\s+(\d+\.\d+)\.\s*(.*)$`)
	reInterval = regexp.MustCompile(`з\s*(\d{1,2}):(\d{2})\s*до\s*(\d{1,2}):(\d{2})`)
	reBreak    = regexp.MustCompile(`(?i)<\s*br\s*/?>|</p>|</div>`)
	reTag      = regexp.MustCompile(`<[^>]+>`)
)

// ---------------------------------------------------------------- API types

type menuItem struct {
	Name          string     `json:"name"`
	RawHTML       string     `json:"rawHtml"`
	RawMobileHTML string     `json:"rawMobileHtml"`
	Children      []menuItem `json:"children"`
}

type apiResponse struct {
	Member *[]struct {
		MenuItems []menuItem `json:"menuItems"`
	} `json:"hydra:member"`
}

type cacheFile struct {
	FetchedAt time.Time       `json:"fetched_at"`
	Data      json.RawMessage `json:"data"`
}

// ---------------------------------------------------------------- schedule

type interval struct{ start, end time.Time }

type daySchedule struct {
	day    time.Time // midnight, Kyiv
	asOf   time.Time
	source string
	groups map[string][]interval
}

func dayKey(t time.Time) string { return t.In(kyiv).Format("2006-01-02") }

func midnight(t time.Time) time.Time {
	t = t.In(kyiv)
	return time.Date(t.Year(), t.Month(), t.Day(), 0, 0, 0, 0, kyiv)
}

// local returns Kyiv wall-clock time `minutes` after midnight of day (24:00 = next midnight).
func local(day time.Time, minutes int) time.Time {
	extra, m := minutes/1440, minutes%1440
	return time.Date(day.Year(), day.Month(), day.Day()+extra, m/60, m%60, 0, 0, kyiv)
}

func atoi(s string) int { n, _ := strconv.Atoi(s); return n }

func htmlLines(raw string) []string {
	raw = reBreak.ReplaceAllString(raw, "\n")
	text := html.UnescapeString(reTag.ReplaceAllString(raw, ""))
	text = strings.ReplaceAll(text, "\u00a0", " ")
	var out []string
	for _, ln := range strings.Split(text, "\n") {
		if ln = strings.TrimSpace(ln); ln != "" {
			out = append(out, ln)
		}
	}
	return out
}

func parse(raw, source string) (*daySchedule, error) {
	lines := htmlLines(raw)
	text := strings.Join(lines, "\n")
	m := reDate.FindStringSubmatch(text)
	if m == nil {
		return nil, fmt.Errorf("%s: no schedule date", source)
	}
	day := time.Date(atoi(m[3]), time.Month(atoi(m[2])), atoi(m[1]), 0, 0, 0, 0, kyiv)
	s := &daySchedule{day: day, asOf: day, source: source, groups: map[string][]interval{}}
	if a := reAsOf.FindStringSubmatch(text); a != nil {
		s.asOf = time.Date(atoi(a[5]), time.Month(atoi(a[4])), atoi(a[3]), atoi(a[1]), atoi(a[2]), 0, 0, kyiv)
	}
	for _, ln := range lines {
		g := reGroup.FindStringSubmatch(ln)
		if g == nil {
			continue
		}
		name, rest := g[1], g[2]
		ivs := []interval{}
		matches := reInterval.FindAllStringSubmatch(rest, -1)
		for _, iv := range matches {
			a, b := atoi(iv[1])*60+atoi(iv[2]), atoi(iv[3])*60+atoi(iv[4])
			if a == b { // placeholder "з 00:00 до 00:00" -> nothing
				continue
			}
			if b < a {
				b += 1440
			}
			ivs = append(ivs, interval{local(day, a), local(day, b)})
		}
		if len(matches) == 0 && !strings.Contains(strings.ReplaceAll(rest, "немає", ""), "є") {
			return nil, fmt.Errorf("%s: unrecognised line %q", source, ln)
		}
		sort.Slice(ivs, func(i, j int) bool { return ivs[i].start.Before(ivs[j].start) })
		s.groups[name] = ivs
	}
	if len(s.groups) == 0 {
		return nil, fmt.Errorf("%s: no groups found", source)
	}
	return s, nil
}

// collect returns the latest revision per date from Today, Tomorrow and the archive.
func collect(data []byte) (map[string]*daySchedule, error) {
	var r apiResponse
	if err := json.Unmarshal(data, &r); err != nil {
		return nil, fmt.Errorf("bad JSON from API: %w", err)
	}
	if r.Member == nil {
		return nil, errors.New("unexpected JSON from API (no hydra:member)")
	}
	var items []menuItem
	for _, menu := range *r.Member {
		for _, it := range menu.MenuItems {
			items = append(items, it)
			items = append(items, it.Children...)
		}
	}
	best := map[string]*daySchedule{}
	for _, it := range items {
		raw := it.RawHTML
		if raw == "" {
			raw = it.RawMobileHTML
		}
		if raw == "" {
			continue
		}
		s, err := parse(raw, it.Name)
		if err != nil {
			fmt.Fprintln(os.Stderr, "warning:", err)
			continue
		}
		k := dayKey(s.day)
		cur := best[k]
		live := it.Name == "Today" || it.Name == "Tomorrow"
		if cur == nil || s.asOf.After(cur.asOf) || (s.asOf.Equal(cur.asOf) && live) {
			best[k] = s
		}
	}
	if len(best) == 0 {
		return nil, errors.New("API answered but no schedule could be parsed (format changed?)")
	}
	return best, nil
}

// ---------------------------------------------------------------- fetching

func defaultCachePath() string {
	dir, err := os.UserCacheDir() // %LocalAppData% on Windows, ~/.cache on Linux
	if err != nil {
		dir = os.TempDir()
	}
	return filepath.Join(dir, "loe-power", "last.json")
}

func fetch() ([]byte, error) {
	client := &http.Client{Timeout: 25 * time.Second}
	var last error
	for attempt := 0; attempt < 3; attempt++ {
		if attempt > 0 {
			time.Sleep(time.Duration(1<<(attempt-1)) * time.Second)
		}
		nonce := make([]byte, 8)
		_, _ = rand.Read(nonce)
		req, _ := http.NewRequest("GET", apiURL+"&_="+hex.EncodeToString(nonce), nil) // bypass Cloudflare cache
		req.Header.Set("User-Agent", "Mozilla/5.0 (loe-power/"+version+")")
		req.Header.Set("Accept", "application/ld+json, application/json")
		req.Header.Set("Cache-Control", "no-cache")
		resp, err := client.Do(req) // Go handles gzip transparently
		if err != nil {
			var ue *url.Error
			if errors.As(err, &ue) {
				err = ue.Err // drop the long URL from the message
			}
			last = err
			continue
		}
		body, err := io.ReadAll(resp.Body)
		resp.Body.Close()
		if err != nil {
			last = err
			continue
		}
		if resp.StatusCode != 200 {
			last = fmt.Errorf("HTTP %d", resp.StatusCode)
			continue
		}
		var probe apiResponse
		if err := json.Unmarshal(body, &probe); err != nil || probe.Member == nil {
			last = errors.New("unexpected response (not the schedule JSON)")
			continue
		}
		return body, nil
	}
	return nil, fmt.Errorf("cannot fetch schedule: %v", last)
}

func atomicWrite(path string, data []byte) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(path), ".tmp-*")
	if err != nil {
		return err
	}
	tmp := f.Name()
	if _, err = f.Write(data); err == nil {
		err = f.Close()
	} else {
		f.Close()
	}
	if err == nil {
		// on Windows the target may be briefly open by a reader (e.g. Rainmeter): retry
		for i := 0; i < 10; i++ {
			if err = os.Rename(tmp, path); err == nil {
				return nil
			}
			time.Sleep(100 * time.Millisecond)
		}
	}
	os.Remove(tmp)
	return err
}

// loadData fetches the API, falling back to the last good copy.
func loadData(cache string) (data []byte, fetchedAt time.Time, stale bool, ferr error, err error) {
	data, ferr = fetch()
	if ferr == nil {
		fetchedAt = time.Now().In(kyiv)
		if cache != "" {
			b, _ := json.Marshal(cacheFile{fetchedAt, data})
			if werr := atomicWrite(cache, b); werr != nil {
				fmt.Fprintln(os.Stderr, "warning: cannot write cache:", werr)
			}
		}
		return data, fetchedAt, false, nil, nil
	}
	if cache != "" {
		if b, rerr := os.ReadFile(cache); rerr == nil {
			var c cacheFile
			if json.Unmarshal(b, &c) == nil && len(c.Data) > 0 {
				return c.Data, c.FetchedAt.In(kyiv), true, ferr, nil
			}
		}
	}
	return nil, time.Time{}, false, ferr, ferr
}

// ---------------------------------------------------------------- status

type dayInfo struct {
	Date        string      `json:"date"`
	AsOf        string      `json:"as_of"`
	Source      string      `json:"source"`
	GroupListed bool        `json:"group_listed"`
	Outages     [][2]string `json:"outages"`
	Slots       string      `json:"slots"`
}

type status struct {
	OK                  bool     `json:"ok"`
	Version             string   `json:"version"`
	Group               string   `json:"group"`
	Now                 string   `json:"now"`
	FetchedAt           string   `json:"fetched_at"`
	Stale               bool     `json:"stale"`
	Error               *string  `json:"error"`
	PowerOn             *bool    `json:"power_on"`
	NextChange          *string  `json:"next_change"`
	NextChangeIsPowerOn *bool    `json:"next_change_is_power_on"`
	MinutesToChange     *int     `json:"minutes_to_change"`
	ScheduleKnownUntil  *string  `json:"schedule_known_until"`
	Today               *dayInfo `json:"today"`
	Tomorrow            *dayInfo `json:"tomorrow"`
	API                 string   `json:"api"`

	now, nextChange, knownUntil time.Time
}

func hhmm(t, day time.Time) string {
	if dayKey(t) > dayKey(day) && t.Hour() == 0 && t.Minute() == 0 {
		return "24:00"
	}
	return t.Format("15:04")
}

func slots(s *daySchedule, group string) string {
	var b strings.Builder
	for i := 0; i < 48; i++ {
		a, e := local(s.day, i*30), local(s.day, i*30+30)
		c := byte('1')
		for _, iv := range s.groups[group] {
			if iv.start.Before(e) && iv.end.After(a) {
				c = '0'
				break
			}
		}
		b.WriteByte(c)
	}
	return b.String()
}

func mergedOutages(days []*daySchedule, group string) []interval {
	var ivs []interval
	for _, d := range days {
		ivs = append(ivs, d.groups[group]...)
	}
	sort.Slice(ivs, func(i, j int) bool { return ivs[i].start.Before(ivs[j].start) })
	var out []interval
	for _, iv := range ivs {
		if n := len(out); n > 0 && !iv.start.After(out[n-1].end) {
			if iv.end.After(out[n-1].end) {
				out[n-1].end = iv.end
			}
		} else {
			out = append(out, iv)
		}
	}
	return out
}

func computeStatus(sched map[string]*daySchedule, group string, now time.Time) *status {
	today := midnight(now)
	tomorrow := local(today, 1440)
	yesterday := time.Date(today.Year(), today.Month(), today.Day()-1, 0, 0, 0, 0, kyiv)
	var known []*daySchedule
	var lastDay time.Time
	for _, d := range []time.Time{yesterday, today, tomorrow} {
		if s := sched[dayKey(d)]; s != nil {
			known = append(known, s)
			if !d.Before(today) {
				lastDay = d
			}
		}
	}
	st := &status{OK: true, Version: version, Group: group, Now: now.Format(time.RFC3339), API: apiURL, now: now}
	on := true
	for _, iv := range mergedOutages(known, group) {
		if !now.Before(iv.start) && now.Before(iv.end) {
			on, st.nextChange = false, iv.end
			break
		}
		if iv.start.After(now) {
			st.nextChange = iv.start
			break
		}
	}
	if sched[dayKey(today)] != nil {
		st.PowerOn = &on
	}
	if !st.nextChange.IsZero() {
		nc := st.nextChange.Format(time.RFC3339)
		isOn := !on
		mins := int(math.Floor(st.nextChange.Sub(now).Minutes()))
		st.NextChange, st.NextChangeIsPowerOn, st.MinutesToChange = &nc, &isOn, &mins
	}
	if !lastDay.IsZero() {
		st.knownUntil = local(lastDay, 1440)
		ku := st.knownUntil.Format(time.RFC3339)
		st.ScheduleKnownUntil = &ku
	}
	info := func(d time.Time) *dayInfo {
		s := sched[dayKey(d)]
		if s == nil {
			return nil
		}
		ivs, listed := s.groups[group]
		di := &dayInfo{Date: dayKey(d), AsOf: s.asOf.Format(time.RFC3339), Source: s.source,
			GroupListed: listed, Outages: [][2]string{}, Slots: slots(s, group)}
		for _, iv := range ivs {
			di.Outages = append(di.Outages, [2]string{hhmm(iv.start, d), hhmm(iv.end, d)})
		}
		return di
	}
	st.Today, st.Tomorrow = info(today), info(tomorrow)
	return st
}

// ---------------------------------------------------------------- output

func fmtDelta(minutes int) string {
	if h, m := minutes/60, minutes%60; h > 0 {
		return fmt.Sprintf("%d год %02d хв", h, m)
	}
	return fmt.Sprintf("%d хв", minutes)
}

func ddmm(isoDate string) string { return isoDate[8:10] + "." + isoDate[5:7] }

func outagesText(d *dayInfo, group string) string {
	switch {
	case d == nil:
		return "графік ще не опубліковано"
	case !d.GroupListed:
		return "групи " + group + " немає в графіку"
	case len(d.Outages) == 0:
		return "світло є весь день"
	}
	parts := make([]string, len(d.Outages))
	for i, o := range d.Outages {
		parts[i] = o[0] + "–" + o[1]
	}
	return "без світла " + strings.Join(parts, ", ")
}

func changeText(st *status) string {
	if st.PowerOn == nil {
		return "Графік на сьогодні ще не опубліковано"
	}
	if st.NextChange == nil {
		if st.knownUntil.IsZero() {
			return "Відключень не заплановано"
		}
		return "Відключень не заплановано (графік відомий до " + st.knownUntil.Format("02.01 15:04") + ")"
	}
	what := "Вимкнуть"
	if *st.NextChangeIsPowerOn {
		what = "Увімкнуть"
	}
	when := st.nextChange.Format("02.01 15:04")
	if dayKey(st.nextChange) == dayKey(st.now) {
		when = st.nextChange.Format("15:04")
	}
	return fmt.Sprintf("%s о %s (через %s)", what, when, fmtDelta(*st.MinutesToChange))
}

func asOfShort(iso string) string {
	t, _ := time.Parse(time.RFC3339, iso)
	return t.In(kyiv).Format("15:04 02.01")
}

func human(st *status) string {
	var b strings.Builder
	fmt.Fprintf(&b, "Група %s — %s (Київ)\n", st.Group, st.now.Format("02.01.2006 15:04"))
	if st.Stale {
		ft, _ := time.Parse(time.RFC3339, st.FetchedAt)
		fmt.Fprintf(&b, "⚠ Немає зв'язку з LOE, дані з кешу від %s: %s\n", ft.In(kyiv).Format("02.01 15:04"), *st.Error)
	}
	if st.PowerOn != nil {
		if *st.PowerOn {
			b.WriteString("💡 Зараз світло Є\n")
		} else {
			b.WriteString("🔌 Зараз світла НЕМАЄ\n")
		}
	}
	b.WriteString("   " + changeText(st) + "\n")
	for _, x := range []struct {
		label string
		d     *dayInfo
	}{{"Сьогодні", st.Today}, {"Завтра", st.Tomorrow}} {
		dd, asof := "", ""
		if x.d != nil {
			dd = " (" + ddmm(x.d.Date) + ")"
			asof = "  [станом на " + asOfShort(x.d.AsOf) + "]"
		}
		fmt.Fprintf(&b, "%s%s: %s%s\n", x.label, dd, outagesText(x.d, st.Group), asof)
	}
	return b.String()
}

func kv(st *status) string {
	type row struct{ k, v string }
	flag := func(p *bool) string {
		if p == nil {
			return ""
		}
		if *p {
			return "1"
		}
		return "0"
	}
	ft, _ := time.Parse(time.RFC3339, st.FetchedAt)
	errStr := ""
	if st.Error != nil {
		errStr = strings.ReplaceAll(*st.Error, "\n", " ")
	}
	statusText, kind, ncTime, ncDate, ncUnix, mins := "", "", "", "", "", ""
	if st.PowerOn != nil {
		statusText = map[bool]string{true: "Світло є", false: "Світла немає"}[*st.PowerOn]
	}
	if st.NextChange != nil {
		kind = map[bool]string{true: "on", false: "off"}[*st.NextChangeIsPowerOn]
		ncTime, ncDate = st.nextChange.Format("15:04"), st.nextChange.Format("02.01")
		ncUnix, mins = strconv.FormatInt(st.nextChange.Unix(), 10), strconv.Itoa(*st.MinutesToChange)
	}
	rows := []row{
		{"ok", "1"}, {"version", version}, {"group", st.Group},
		{"now", st.now.Format("2006-01-02 15:04")},
		{"fetched_at", ft.In(kyiv).Format("2006-01-02 15:04")},
		{"stale", flag(&st.Stale)},
		{"error", errStr},
		{"power_on", flag(st.PowerOn)}, // 1 / 0 / empty = today's schedule unknown
		{"status_text", statusText},
		{"next_change_kind", kind}, {"next_change_time", ncTime}, {"next_change_date", ncDate},
		{"next_change_unix", ncUnix}, {"minutes_to_change", mins},
		{"change_text", changeText(st)},
	}
	for _, x := range []struct {
		key string
		d   *dayInfo
	}{{"today", st.Today}, {"tomorrow", st.Tomorrow}} {
		pub, date, asof, outs, sl := "0", "", "", "", ""
		if d := x.d; d != nil {
			pub, date, asof, sl = "1", ddmm(d.Date)+"."+d.Date[:4], asOfShort(d.AsOf), d.Slots
			parts := make([]string, len(d.Outages))
			for i, o := range d.Outages {
				parts[i] = o[0] + "-" + o[1]
			}
			outs = strings.Join(parts, ", ")
		}
		rows = append(rows, row{x.key + "_published", pub}, row{x.key + "_date", date},
			row{x.key + "_as_of", asof}, row{x.key + "_outages", outs},
			row{x.key + "_text", outagesText(x.d, st.Group)}, row{x.key + "_slots", sl})
	}
	var b strings.Builder
	for _, r := range rows {
		b.WriteString(r.k + "=" + r.v + "\n")
	}
	return b.String()
}

func toJSON(v any) string {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	_ = enc.Encode(v)
	return buf.String()
}

func ics(sched map[string]*daySchedule, group string) string {
	z := func(t time.Time) string { return t.UTC().Format("20060102T150405Z") }
	now := time.Now().In(kyiv)
	cutoff := dayKey(now.AddDate(0, 0, -14))
	keys := make([]string, 0, len(sched))
	for k := range sched {
		if k >= cutoff {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	lines := []string{"BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//loe-power//UA",
		"X-WR-CALNAME:Світло LOE " + group, "X-WR-TIMEZONE:Europe/Kyiv"}
	for _, k := range keys {
		s := sched[k]
		for _, iv := range s.groups[group] {
			lines = append(lines, "BEGIN:VEVENT",
				"UID:loe-"+group+"-"+iv.start.Format("20060102T1504")+"@poweron.loe.lviv.ua",
				"DTSTAMP:"+z(now), "DTSTART:"+z(iv.start), "DTEND:"+z(iv.end),
				"SUMMARY:Без світла (група "+group+")",
				"DESCRIPTION:Графік LOE станом на "+s.asOf.Format("15:04 02.01.2006"),
				"URL:"+siteURL, "TRANSP:OPAQUE", "END:VEVENT")
		}
	}
	lines = append(lines, "END:VCALENDAR")
	return strings.Join(lines, "\r\n") + "\r\n"
}

func allGroups(sched map[string]*daySchedule, now time.Time) string {
	var b strings.Builder
	today := midnight(now)
	for _, d := range []time.Time{today, local(today, 1440)} {
		s := sched[dayKey(d)]
		if s == nil {
			fmt.Fprintf(&b, "== %s: не опубліковано\n", d.Format("02.01.2006"))
			continue
		}
		fmt.Fprintf(&b, "== %s: станом на %s\n", d.Format("02.01.2006"), s.asOf.Format("15:04 02.01"))
		names := make([]string, 0, len(s.groups))
		for g := range s.groups {
			names = append(names, g)
		}
		sort.Strings(names)
		for _, g := range names {
			parts := []string{}
			for _, iv := range s.groups[g] {
				parts = append(parts, hhmm(iv.start, d)+"–"+hhmm(iv.end, d))
			}
			txt := strings.Join(parts, ", ")
			if txt == "" {
				txt = "світло є"
			}
			fmt.Fprintf(&b, "  %s: %s\n", g, txt)
		}
	}
	return b.String()
}

// ---------------------------------------------------------------- main

const usage = `loe-power %s — графік відключень світла LOE (Львівобленерго)
Дані: офіційний API сайту https://poweron.loe.lviv.ua/

Usage: loe-power [options]

  -g, --group G     group (default 2.1)
  -f, --format F    text | json | kv   (kv = flat key=value lines, for Rainmeter)
      --json        same as -f json
  -o, --out FILE    write output to FILE (UTF-8, atomic) instead of stdout
      --bom         with --out: start the file with a UTF-8 BOM
      --all         every group, today and tomorrow
      --ics         iCalendar with the group's outages
      --state FILE  output only if the schedule changed since last run (exit 3 = unchanged)
      --cache FILE  last good API response (default %s)
      --no-cache    don't read or write the cache
      --now TIME    pretend it is TIME (YYYY-MM-DDTHH:MM, Kyiv) — for testing
      --file FILE   read API JSON from FILE instead of the network
  -v, --version

Exit codes: 0 ok, 1 no data (with -f kv still writes ok=0 and error=), 2 bad arguments, 3 unchanged (--state).
`

func main() { os.Exit(run()) }

func run() int {
	var (
		group, format, out, state, cache, nowStr, file string
		asJSON, bom, all, icsOut, noCache, showVer     bool
	)
	fs := flag.NewFlagSet("loe-power", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	for _, n := range []string{"g", "group"} {
		fs.StringVar(&group, n, defaultGroup, "")
	}
	for _, n := range []string{"f", "format"} {
		fs.StringVar(&format, n, "text", "")
	}
	for _, n := range []string{"o", "out"} {
		fs.StringVar(&out, n, "", "")
	}
	for _, n := range []string{"v", "version"} {
		fs.BoolVar(&showVer, n, false, "")
	}
	fs.BoolVar(&asJSON, "json", false, "")
	fs.BoolVar(&bom, "bom", false, "")
	fs.BoolVar(&all, "all", false, "")
	fs.BoolVar(&icsOut, "ics", false, "")
	fs.BoolVar(&noCache, "no-cache", false, "")
	fs.StringVar(&state, "state", "", "")
	fs.StringVar(&cache, "cache", defaultCachePath(), "")
	fs.StringVar(&nowStr, "now", "", "")
	fs.StringVar(&file, "file", "", "")
	help := func(w io.Writer) { fmt.Fprintf(w, usage, version, defaultCachePath()) }
	if err := fs.Parse(os.Args[1:]); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			help(os.Stdout)
			return 0
		}
		fmt.Fprintln(os.Stderr, "error:", err)
		help(os.Stderr)
		return 2
	}
	if showVer {
		fmt.Println("loe-power", version)
		return 0
	}
	if asJSON {
		format = "json"
	}
	if format != "text" && format != "json" && format != "kv" {
		fmt.Fprintln(os.Stderr, "error: --format must be text, json or kv")
		return 2
	}
	if noCache {
		cache = ""
	}
	pause := len(os.Args) == 1 && startedFromExplorer() // double-clicked: keep the window open
	defer func() {
		if pause {
			fmt.Print("\nНатисніть Enter, щоб закрити…")
			_, _ = fmt.Scanln()
		}
	}()

	emit := func(text string) int {
		if out == "" {
			fmt.Print(text)
			return 0
		}
		if bom {
			text = "\ufeff" + text
		}
		if err := atomicWrite(out, []byte(text)); err != nil {
			fmt.Fprintln(os.Stderr, "error: cannot write", out+":", err)
			return 1
		}
		return 0
	}

	now := time.Now().In(kyiv).Truncate(time.Minute)
	if nowStr != "" {
		t, err := time.ParseInLocation("2006-01-02T15:04", nowStr, kyiv)
		if err != nil {
			fmt.Fprintln(os.Stderr, "error: --now must look like 2026-12-11T16:30")
			return 2
		}
		now = t
	}

	var (
		data      []byte
		fetchedAt = now
		stale     bool
		ferr, err error
	)
	if file != "" {
		data, err = os.ReadFile(file)
	} else {
		data, fetchedAt, stale, ferr, err = loadData(cache)
	}
	var sched map[string]*daySchedule
	if err == nil {
		sched, err = collect(data)
	}
	if err != nil {
		msg := strings.ReplaceAll(err.Error(), "\n", " ")
		switch format {
		case "kv":
			emit(fmt.Sprintf("ok=0\nversion=%s\ngroup=%s\nnow=%s\nerror=%s\nchange_text=Немає даних від LOE\n",
				version, group, now.Format("2006-01-02 15:04"), msg))
		case "json":
			emit(toJSON(map[string]any{"ok": false, "version": version, "group": group, "error": msg}))
		}
		fmt.Fprintln(os.Stderr, "error:", msg)
		return 1
	}

	if icsOut {
		return emit(ics(sched, group))
	}
	if all {
		return emit(allGroups(sched, now))
	}

	st := computeStatus(sched, group, now)
	st.FetchedAt, st.Stale = fetchedAt.Format(time.RFC3339), stale
	if ferr != nil {
		e := ferr.Error()
		st.Error = &e
	}
	if state != "" {
		key := []any{nil, nil, nil}
		if st.Today != nil {
			key[0], key[2] = st.Today.Outages, st.Today.Date
		}
		if st.Tomorrow != nil {
			key[1] = st.Tomorrow.Outages
		}
		kb, _ := json.Marshal(key)
		sum := sha256.Sum256(kb)
		digest := hex.EncodeToString(sum[:])
		if prev, err := os.ReadFile(state); err == nil && strings.TrimSpace(string(prev)) == digest {
			return 3
		}
		if err := atomicWrite(state, []byte(digest+"\n")); err != nil {
			fmt.Fprintln(os.Stderr, "warning: cannot write state:", err)
		}
	}
	switch format {
	case "json":
		return emit(toJSON(st))
	case "kv":
		return emit(kv(st))
	}
	return emit(human(st))
}
