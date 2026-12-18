import os, json, smtplib, ssl
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
import requests

# ---------- SETTINGS ----------
ODDS_MAX = 1.05          # leader odds this or lower
MIN_LEAD = 2             # goals lead (2-0, 3-0, 0-2 ...)
FIRST_HALF_MIN = 30      # path 1: first half after this minute
SECOND_HALF_MIN = 70     # path 1: second half after this minute
MAX_EMAILS_PER_DAY = 15
DAILY_REQUEST_LIMIT = 95  # free plan = 100/day, keep a small safety gap
ONLY_LOW_RISK = True     # True = send only "LOW" comeback-risk matches
# ------------------------------

API = "https://v3.football.api-sports.io"
KEY = os.environ["API_FOOTBALL_KEY"]
GMAIL_USER = os.environ["GMAIL_USER"]
GMAIL_PASS = os.environ["GMAIL_APP_PASSWORD"]
MAIL_TO = os.environ.get("MAIL_TO") or GMAIL_USER
STATE_FILE = "state.json"

IST = timezone(timedelta(hours=5, minutes=30))
today_ist = datetime.now(IST).date().isoformat()
today_utc = datetime.now(timezone.utc).date().isoformat()


class OutOfBudget(Exception):
    pass


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    if st.get("mail_date") != today_ist:
        st["mail_date"], st["sent"], st["alerted"] = today_ist, 0, []
    if st.get("req_date") != today_utc:
        st["req_date"], st["req"] = today_utc, 0
    return st


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f)


def get(st, path, params):
    if st["req"] >= DAILY_REQUEST_LIMIT:
        raise OutOfBudget()
    st["req"] += 1
    r = requests.get(API + path, params=params,
                     headers={"x-apisports-key": KEY}, timeout=30)
    r.raise_for_status()
    return r.json().get("response") or []


def send_mail(subject, body):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, GMAIL_USER, MAIL_TO
    with smtplib.SMTP_SSL("smtp.gmail.com", 465,
                          context=ssl.create_default_context()) as s:
        s.login(GMAIL_USER, GMAIL_PASS)
        s.send_message(msg)


def leader_odds(item):
    out = {}
    for bet in item.get("odds", []):
        if bet.get("id") == 59 or bet.get("name") in ("Fulltime Result", "Match Winner"):
            for v in bet.get("values", []):
                if v.get("suspended"):
                    continue
                try:
                    out[v["value"]] = float(v["odd"])
                except Exception:
                    pass
    return out


def last5(st, team_id):
    games = get(st, "/fixtures", {"team": team_id, "last": 5})
    form, gf, ga = [], 0, 0
    for g in games:
        h, a = g["goals"]["home"], g["goals"]["away"]
        if h is None or a is None:
            continue
        mine, theirs = (h, a) if g["teams"]["home"]["id"] == team_id else (a, h)
        gf, ga = gf + mine, ga + theirs
        form.append("W" if mine > theirs else "D" if mine == theirs else "L")
    n = max(len(form), 1)
    return {"form": "".join(form) or "-", "gf": gf, "ga": ga,
            "gf_avg": gf / n, "ga_avg": ga / n}


def top_players(st, team_id, season):
    res = get(st, "/players", {"team": team_id, "season": season})
    rows = []
    for p in res:
        goals = apps = 0
        rating = None
        for s in p.get("statistics", []):
            goals += (s.get("goals") or {}).get("total") or 0
            apps += (s.get("games") or {}).get("appearences") or 0
            rating = rating or (s.get("games") or {}).get("rating")
        rows.append((p["player"]["name"], goals, apps, rating))
    rows.sort(key=lambda x: x[1], reverse=True)
    return rows[:3]


def num(v):
    try:
        return int(str(v).replace("%", ""))
    except Exception:
        return 0


def analyze(st, fid, side, elapsed, path):
    fx = get(st, "/fixtures", {"id": fid})[0]
    home, away = fx["teams"]["home"], fx["teams"]["away"]
    lead_t, trail_t = (home, away) if side == "Home" else (away, home)
    season = fx["league"]["season"]

    stats = {}
    for ts in fx.get("statistics", []):
        stats[ts["team"]["id"]] = {x["type"]: x["value"] for x in ts["statistics"]}
    reds = {home["id"]: 0, away["id"]: 0}
    for e in fx.get("events", []):
        if e.get("type") == "Card" and "Red" in (e.get("detail") or ""):
            reds[e["team"]["id"]] = reds.get(e["team"]["id"], 0) + 1

    lf, tf = last5(st, lead_t["id"]), last5(st, trail_t["id"])
    lp, tp = top_players(st, lead_t["id"], season), top_players(st, trail_t["id"], season)
    inj = get(st, "/injuries", {"fixture": fid})

    ts_ = stats.get(trail_t["id"], {})
    t_sot, t_poss = num(ts_.get("Shots on Goal")), num(ts_.get("Ball Possession"))
    t_shots = num(ts_.get("Total Shots"))

    # ---- risk points (higher = trailing team can come back) ----
    pts, why = 0, []
    remaining = 90 - elapsed
    if remaining > 30: pts += 2; why.append("lot of time left (+2)")
    elif remaining > 15: pts += 1; why.append("some time left (+1)")
    if t_sot >= 5: pts += 2; why.append(f"trailing team {t_sot} shots on target (+2)")
    elif t_sot >= 3: pts += 1; why.append(f"trailing team {t_sot} shots on target (+1)")
    if t_poss >= 60: pts += 1; why.append(f"trailing team possession {t_poss}% (+1)")
    if tf["gf_avg"] >= 2: pts += 2; why.append("trailing team scores 2+/game recently (+2)")
    elif tf["gf_avg"] >= 1.3: pts += 1; why.append("trailing team scores ok recently (+1)")
    if lf["ga_avg"] >= 2: pts += 2; why.append("leader concedes 2+/game recently (+2)")
    elif lf["ga_avg"] >= 1.3: pts += 1; why.append("leader concedes often recently (+1)")
    if reds.get(lead_t["id"], 0) > 0: pts += 3; why.append("leader has red card (+3)")
    if reds.get(trail_t["id"], 0) > 0: pts -= 2; why.append("trailing team has red card (-2)")
    level = "LOW" if pts <= 2 else "MEDIUM" if pts <= 5 else "HIGH"

    v = fx["fixture"].get("venue") or {}
    ht = fx["score"]["halftime"]
    goals = fx["goals"]
    lines = [
        f"PATH: {path}",
        f"MATCH: {home['name']} vs {away['name']}  ({fx['league']['name']}, {fx['league']['country']})",
        f"GROUND: {v.get('name')}, {v.get('city')}",
        f"SCORE: {goals['home']}-{goals['away']} at {elapsed}'   HALF-TIME: {ht['home']}-{ht['away']}",
        f"LEADER: {lead_t['name']}  |  ODDS: {odds_val}",
        f"COMEBACK RISK: {level} (points {pts})",
        "REASONS: " + ("; ".join(why) or "none"),
        "",
        f"LAST 5 - {lead_t['name']}: {lf['form']}  scored {lf['gf']}, conceded {lf['ga']}",
        f"LAST 5 - {trail_t['name']}: {tf['form']}  scored {tf['gf']}, conceded {tf['ga']}",
        "",
        f"THIS MATCH - {trail_t['name']}: shots {t_shots}, on target {t_sot}, possession {t_poss}%",
        f"RED CARDS: {home['name']} {reds.get(home['id'], 0)}, {away['name']} {reds.get(away['id'], 0)}",
        "",
        f"KEY PLAYERS (season stats, top scorers) - {lead_t['name']}:",
    ]
    lines += [f"  {n}: {g} goals in {a} apps, rating {r}" for n, g, a, r in lp] or ["  no data"]
    lines.append(f"KEY PLAYERS (season stats, top scorers) - {trail_t['name']}:")
    lines += [f"  {n}: {g} goals in {a} apps, rating {r}" for n, g, a, r in tp] or ["  no data"]
    lines.append("")
    lines.append("INJURIES / ABSENT:")
    lines += [f"  {i['player']['name']} ({i['team']['name']}): {i['player'].get('reason')}"
              for i in inj[:10]] or ["  none listed"]
    lines += ["", "Note: statistical estimate only, not a guarantee. Always verify odds on your site."]
    return level, "\n".join(lines), f"{home['name']} {goals['home']}-{goals['away']} {away['name']}"


odds_val = None


def main():
    global odds_val
    st = load_state()

    if os.environ.get("SEND_TEST") == "1":
        send_mail("Football alert - TEST", "Setup works. Gmail is connected.")
        print("Test mail sent")
        save_state(st)
        return

    if st["sent"] >= MAX_EMAILS_PER_DAY:
        print("Daily email limit reached")
        save_state(st)
        return

    try:
        live = get(st, "/odds/live", {})
        print(f"Live matches with odds: {len(live)}")
        goals_map = None
        for item in live:
            if st["sent"] >= MAX_EMAILS_PER_DAY:
                break
            fid = item["fixture"]["id"]
            if fid in st["alerted"]:
                continue
            elapsed = (item["fixture"].get("status") or {}).get("elapsed") or 0
            t = item.get("teams") or {}
            hg = (t.get("home") or {}).get("goals")
            ag = (t.get("away") or {}).get("goals")
            if hg is None or ag is None:
                if goals_map is None:
                    goals_map = {f["fixture"]["id"]: f["goals"]
                                 for f in get(st, "/fixtures", {"live": "all"})}
                g = goals_map.get(fid)
                if not g or g["home"] is None:
                    continue
                hg, ag = g["home"], g["away"]
            side = "Home" if hg - ag >= MIN_LEAD else "Away" if ag - hg >= MIN_LEAD else None
            if not side:
                continue
            odds_val = leader_odds(item).get(side)
            if odds_val is None or odds_val > ODDS_MAX:
                continue

            if 30 <= elapsed <= 45 and elapsed >= FIRST_HALF_MIN:
                path = "1 - First half (30+ min)"
            elif elapsed >= SECOND_HALF_MIN:
                path = "1 - Second half (70+ min)"
            else:
                path = "2 - Goal difference"

            level, body, title = analyze(st, fid, side, elapsed, path)
            st["alerted"].append(fid)
            if ONLY_LOW_RISK and level != "LOW":
                print(f"Skipped {title}: risk {level}")
                continue
            send_mail(f"[{level} RISK] {title} ({elapsed}') odds {odds_val}", body)
            st["sent"] += 1
            print(f"Mail sent: {title}")
    except OutOfBudget:
        print("Daily API request limit reached, stopping for today")
    finally:
        save_state(st)
        print(f"Requests used today: {st['req']}, mails today: {st['sent']}")


if __name__ == "__main__":
    main()
