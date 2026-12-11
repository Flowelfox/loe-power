# loe-power

Reads the Lviv power-outage schedule from the official source behind
https://poweron.loe.lviv.ua/: `https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic`.
The JSON has the schedule as text per group (`rawHtml`): "Today", "Tomorrow" (empty until
published) and an archive with every revision. For each date the newest "станом на" revision wins.

    ./loe_power.py                # group 2.1, human-readable
    ./loe_power.py -g 3.2 --json  # other group, JSON
    ./loe_power.py --all          # all groups today/tomorrow
    ./loe_power.py --state F      # print only if the schedule changed (exit 3 = unchanged)
    ./loe_power.py --ics > f.ics  # iCalendar of outages (last 14 days + published future)

Stdlib only (Python 3.9+). Unknown line formats are reported as warnings on stderr.
