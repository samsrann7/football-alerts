import os, json, smtplib, ssl, imaplib, time
import html as htmllib
from email.mime.multipart import MIMEMultipart
from email.header import Header
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
import requests

# ---------- SETTINGS ----------
ODDS_MAX = 1.05          # leader odds this or lower
MIN_LEAD = 2             # goals lead (2-0, 3-0, 0-2 ...)
MIN_MINUTE = 65          # alert only after this minute (second half only)
MAX_EMAILS_PER_DAY = 15
DAILY_REQUEST_LIMIT = 95  # free plan = 100/day, keep a small safety gap
ONLY_LOW_RISK = True     # True = send only "LOW" comeback-risk matches
DELETE_AFTER_HOURS = 12  # football alert mails older than this are deleted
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


API_ERRORS = []   # API messages like "plan does not allow this" are collected here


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
    j = r.json()
    if j.get("errors"):
        API_ERRORS.append(f"{path}: {j['errors']}")
    return j.get("response") or []


def send_mail(subject, body, html=None):
    if html:
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body, "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))
    else:
        msg = MIMEText(body, "plain", "utf-8")
    # FBALERT tag = only football alert mails are auto-deleted later
    msg["Subject"] = Header("FBALERT " + subject, "utf-8")
    msg["From"], msg["To"] = GMAIL_USER, MAIL_TO
    with smtplib.SMTP_SSL("smtp.gmail.com", 465,
                          context=ssl.create_default_context()) as s:
        s.login(GMAIL_USER, GMAIL_PASS)
        s.send_message(msg)


def cleanup_old_mails(hours=DELETE_AFTER_HOURS):
    """Deletes ONLY mails with FBALERT in subject that are older than `hours`."""
    try:
        M = imaplib.IMAP4_SSL("imap.gmail.com")
        M.login(GMAIL_USER, GMAIL_PASS)
        cutoff = time.time() - hours * 3600
        for box in ("INBOX", "[Gmail]/Sent Mail", "[Gmail]/Trash"):
            typ, _ = M.select('"' + box + '"')
            if typ != "OK":
                continue
            typ, data = M.search(None, "SUBJECT", '"FBALERT"')
            if typ != "OK":
                continue
            for num in data[0].split():
                typ, d = M.fetch(num, "(INTERNALDATE)")
                ts = time.mktime(imaplib.Internaldate2tuple(d[0]))
                if ts < cutoff:
                    if box != "[Gmail]/Trash":
                        M.copy(num, '"[Gmail]/Trash"')
                    M.store(num, "+FLAGS", "\\Deleted")
            M.expunge()
        M.logout()
        print("Old alert mails cleaned")
    except Exception as e:
        print("Cleanup skipped:", e)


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


GREEN, ORANGE, RED, GREY, BLUE = "green", "orange", "red", "grey", "blue"
COL = {  # text colour, background colour
    GREEN: ("#1b7f3b", "#e7f6ec"), ORANGE: ("#b26a00", "#fff3dd"),
    RED: ("#c62828", "#fdeaea"), GREY: ("#5f6368", "#f1f3f4"),
    BLUE: ("#1a56b0", "#e8f0fe"),
}
ICON = {GREEN: "🟢", ORANGE: "🟠", RED: "🔴", GREY: "⚪", BLUE: "🔵"}
LEVEL_TE = {"LOW": "తక్కువ", "MEDIUM": "మధ్యస్థం", "HIGH": "ఎక్కువ"}
LEVEL_COL = {"LOW": GREEN, "MEDIUM": ORANGE, "HIGH": RED}


def verdict_te(level, lead_name, trail_name, lead, limited):
    if level == "LOW":
        v = (f"మొత్తం మీద చూస్తే {trail_name} తిరిగి రావడం కష్టంగానే కనిపిస్తోంది. "
             f"{lead_name} {lead} గోల్స్ ఆధిక్యంలో ఉంది, ఆట కూడా ముగింపు దశకు చేరింది. "
             f"కాబట్టి కమ్‌బ్యాక్ అవకాశం తక్కువ.")
    elif level == "MEDIUM":
        v = (f"ఈ మ్యాచ్‌ని పూర్తిగా సురక్షితం అని చెప్పలేం. కొన్ని అంశాలు {trail_name} కి "
             f"అనుకూలంగా ఉన్నాయి, కాబట్టి మిగిలిన సమయంలో జాగ్రత్తగా గమనించాలి.")
    else:
        v = (f"ఇక్కడ కమ్‌బ్యాక్ ప్రమాదం ఎక్కువగానే ఉంది. {trail_name} ఒత్తిడి పెంచుతోంది "
             f"లేదా {lead_name} బలహీనపడుతోంది. odds తక్కువగా ఉన్నా ఇది రిస్క్ మ్యాచ్.")
    if limited:
        v += (" ⚠️ అయితే జట్టు ఫామ్ / షాట్ల డేటా పూర్తిగా అందుబాటులో లేదు, కాబట్టి ఈ అంచనా "
              "ప్రధానంగా స్కోర్, సమయం, odds మీదే ఆధారపడింది. నమ్మకం పరిమితం.")
    return v


def build_email(level, limited, pts, info, F, verdict, details):
    lv = LEVEL_TE[level] + (" (పరిమిత డేటా)" if limited else "")
    badge = f"కమ్‌బ్యాక్ రిస్క్: {lv}"
    # ---------- plain text ----------
    t = [badge, f"పాయింట్లు: {pts}", "", f"మ్యాచ్: {info['match']}  ({info['league']})",
         f"గ్రౌండ్: {info['ground']}", f"స్కోర్: {info['score']}   హాఫ్ టైమ్: {info['ht']}",
         f"ముందున్న టీమ్: {info['leader']}   odds: {info['odds']}  (మార్కెట్ అవకాశం సుమారు {info['implied']}%)",
         f"ట్రిగ్గర్: {info['path']}", "", "విశ్లేషణ:"]
    for c, title, text in F:
        t.append(f"{ICON[c]} {title}: {text}")
    t += ["", "మొత్తం అభిప్రాయం:", verdict, "", "---- వివరాలు ----", details, "",
          "గమనిక: ఇది గణాంక అంచనా మాత్రమే, హామీ కాదు. బెట్ వేసే ముందు సైట్‌లో odds మీరే చెక్ చేసుకోండి."]
    text_body = "\n".join(t)
    # ---------- html ----------
    e = htmllib.escape
    fc, bg = COL[LEVEL_COL[level]]
    rows = ""
    for c, title, text in F:
        tc, tb = COL[c]
        rows += (f'<div style="border-left:5px solid {tc};background:{tb};padding:10px 12px;'
                 f'margin:8px 0;border-radius:6px"><b style="color:{tc}">{ICON[c]} {e(title)}</b>'
                 f'<br><span style="color:#222">{e(text)}</span></div>')
    vc, vb = COL[LEVEL_COL[level]]
    html = f"""<div style="font-family:Arial,Helvetica,sans-serif;max-width:640px;margin:auto;color:#222">
<div style="background:{fc};color:#fff;padding:16px;border-radius:10px;text-align:center">
<div style="font-size:13px;opacity:.9">కమ్‌బ్యాక్ రిస్క్</div>
<div style="font-size:26px;font-weight:bold">{e(LEVEL_TE[level])}</div>
<div style="font-size:12px;margin-top:4px">{'పరిమిత డేటా ఆధారంగా అంచనా · ' if limited else ''}పాయింట్లు: {pts}</div></div>
<h3 style="margin:16px 0 4px">{e(info['match'])}</h3>
<div style="font-size:13px;color:#555">{e(info['league'])} · {e(info['ground'])}</div>
<table style="width:100%;border-collapse:collapse;margin:10px 0;font-size:14px">
<tr><td style="padding:5px;border-bottom:1px solid #eee">స్కోర్</td><td style="padding:5px;border-bottom:1px solid #eee"><b>{e(info['score'])}</b> (హాఫ్ టైమ్ {e(info['ht'])})</td></tr>
<tr><td style="padding:5px;border-bottom:1px solid #eee">ముందున్న టీమ్</td><td style="padding:5px;border-bottom:1px solid #eee"><b>{e(info['leader'])}</b></td></tr>
<tr><td style="padding:5px;border-bottom:1px solid #eee">odds</td><td style="padding:5px;border-bottom:1px solid #eee"><b>{e(str(info['odds']))}</b> (మార్కెట్ అవకాశం సుమారు {info['implied']}%)</td></tr>
<tr><td style="padding:5px">ట్రిగ్గర్</td><td style="padding:5px">{e(info['path'])}</td></tr></table>
<h3 style="margin:16px 0 4px">విశ్లేషణ</h3>{rows}
<div style="background:{vb};border:2px solid {vc};padding:12px;border-radius:8px;margin:14px 0">
<b style="color:{vc}">మొత్తం అభిప్రాయం</b><br>{e(verdict)}</div>
<h3 style="margin:16px 0 4px">వివరాలు</h3>
<pre style="background:#f6f6f6;padding:10px;border-radius:6px;font-size:12px;white-space:pre-wrap">{e(details)}</pre>
<div style="font-size:12px;color:#777;margin-top:12px">గమనిక: ఇది గణాంక అంచనా మాత్రమే, హామీ కాదు. బెట్ వేసే ముందు సైట్‌లో odds మీరే చెక్ చేసుకోండి.</div></div>"""
    return text_body, html


def analyze(st, fid, side, elapsed, path):
    API_ERRORS.clear()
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
    has_stats = (t_shots + t_sot + t_poss) > 0
    has_form = tf["form"] != "-" and lf["form"] != "-"
    ln, tn = lead_t["name"], trail_t["name"]
    goals = fx["goals"]
    lead_by = abs((goals["home"] or 0) - (goals["away"] or 0))

    # ---- risk points (higher = trailing team can come back) + Telugu reasons ----
    pts, F = 0, []
    remaining = 90 - elapsed
    if remaining > 30:
        pts += 2
        F.append((RED, "మిగిలిన సమయం", f"ఇంకా సుమారు {remaining} నిమిషాలు ఉన్నాయి. ఇంత సమయంలో ఆట మలుపు తిరిగే అవకాశం ఉంటుంది."))
    elif remaining > 15:
        pts += 1
        F.append((ORANGE, "మిగిలిన సమయం", f"ఇంకా సుమారు {remaining} నిమిషాలు ఉన్నాయి. కొంత అవకాశం ఉంది, కానీ సమయం వేగంగా తగ్గుతోంది."))
    elif remaining > 0:
        F.append((GREEN, "మిగిలిన సమయం", f"ఆట చివరి దశలో ఉంది, సుమారు {remaining} నిమిషాలే మిగిలాయి. వెనుకబడిన జట్టుకు ఇది చాలా తక్కువ సమయం."))
    else:
        F.append((GREEN, "మిగిలిన సమయం", "ఆట అదనపు సమయంలో ఉంది. తిరిగి రావడానికి దాదాపు సమయం లేదు."))

    if lead_by >= 3:
        F.append((GREEN, "ఆధిక్యం", f"{ln} {lead_by} గోల్స్ తేడాతో ముందుంది. ఇది చాలా పెద్ద ఆధిక్యం, దీన్ని అధిగమించడం చాలా అరుదు."))
    else:
        F.append((BLUE, "ఆధిక్యం", f"{ln} {lead_by} గోల్స్ ఆధిక్యంలో ఉంది. {tn} కనీసం రెండు గోల్స్ కొట్టాలి, ఒక గోల్‌తో సరిపోదు."))

    if has_stats:
        if t_sot >= 5:
            pts += 2
            F.append((RED, "వెనుకబడిన టీమ్ దాడులు", f"{tn} {t_shots} షాట్లు కొట్టింది, వాటిలో {t_sot} టార్గెట్‌పైకి వెళ్ళాయి. బాగా ఒత్తిడి పెడుతోంది."))
        elif t_sot >= 3:
            pts += 1
            F.append((ORANGE, "వెనుకబడిన టీమ్ దాడులు", f"{tn} {t_shots} షాట్లు కొట్టింది, {t_sot} టార్గెట్‌పైకి. కొంత ప్రమాదం ఉంది."))
        else:
            F.append((GREEN, "వెనుకబడిన టీమ్ దాడులు", f"{tn} {t_shots} షాట్లే కొట్టింది, టార్గెట్‌పైకి {t_sot} మాత్రమే. పెద్దగా ఒత్తిడి కనిపించట్లేదు."))
        if t_poss >= 60:
            pts += 1
            F.append((ORANGE, "బంతిపై పట్టు", f"{tn} దగ్గర {t_poss}% బంతి ఉంది, దాడులు కొనసాగించే అవకాశం ఉంది."))
    else:
        F.append((GREY, "ఈ మ్యాచ్ గణాంకాలు", "ఈ మ్యాచ్ షాట్లు, పొసెషన్ వివరాలు API నుంచి రాలేదు, కాబట్టి వాటిని లెక్కలోకి తీసుకోలేదు."))

    if has_form:
        if tf["gf_avg"] >= 2:
            pts += 2
            F.append((RED, f"{tn} ఫామ్", f"గత 5 మ్యాచ్‌ల్లో సగటున {tf['gf_avg']:.1f} గోల్స్ చేసింది (ఫామ్ {tf['form']}). గోల్స్ కొట్టగల జట్టే."))
        elif tf["gf_avg"] >= 1.3:
            pts += 1
            F.append((ORANGE, f"{tn} ఫామ్", f"గత 5 మ్యాచ్‌ల్లో సగటున {tf['gf_avg']:.1f} గోల్స్ చేసింది (ఫామ్ {tf['form']}). మధ్యస్థ స్కోరింగ్."))
        else:
            F.append((GREEN, f"{tn} ఫామ్", f"గత 5 మ్యాచ్‌ల్లో సగటున {tf['gf_avg']:.1f} గోల్స్ మాత్రమే చేసింది (ఫామ్ {tf['form']}). స్కోరింగ్ బలహీనం."))
        if lf["ga_avg"] >= 2:
            pts += 2
            F.append((RED, f"{ln} డిఫెన్స్", f"గత 5 మ్యాచ్‌ల్లో సగటున {lf['ga_avg']:.1f} గోల్స్ ఇచ్చింది. డిఫెన్స్ బలహీనం."))
        elif lf["ga_avg"] >= 1.3:
            pts += 1
            F.append((ORANGE, f"{ln} డిఫెన్స్", f"గత 5 మ్యాచ్‌ల్లో సగటున {lf['ga_avg']:.1f} గోల్స్ ఇచ్చింది. తరచుగా గోల్స్ ఇస్తోంది."))
        else:
            F.append((GREEN, f"{ln} డిఫెన్స్", f"గత 5 మ్యాచ్‌ల్లో సగటున {lf['ga_avg']:.1f} గోల్స్ మాత్రమే ఇచ్చింది. డిఫెన్స్ గట్టిగా ఉంది."))
    else:
        F.append((GREY, "జట్ల ఫామ్", "గత 5 మ్యాచ్‌ల ఫామ్ డేటా API నుంచి రాలేదు, కాబట్టి దీన్ని లెక్కలోకి తీసుకోలేదు."))

    if reds.get(lead_t["id"], 0) > 0:
        pts += 3
        F.append((RED, "రెడ్ కార్డ్", f"{ln} ఆటగాడికి రెడ్ కార్డ్ పడింది, 10 మందితో ఆడుతోంది. ఇది కమ్‌బ్యాక్ అవకాశాన్ని పెంచుతుంది."))
    if reds.get(trail_t["id"], 0) > 0:
        pts -= 2
        F.append((GREEN, "రెడ్ కార్డ్", f"{tn} ఆటగాడికి రెడ్ కార్డ్ పడింది, ఆ జట్టు 10 మందితో ఉంది. కమ్‌బ్యాక్ మరింత కష్టం."))
    if not any(reds.values()):
        F.append((GREEN, "రెడ్ కార్డ్", "ఇద్దరికీ రెడ్ కార్డ్‌లు లేవు, ఆట సమాన సంఖ్యతో సాగుతోంది."))

    if tp:
        F.append((BLUE, f"{tn} కీలక ఆటగాళ్లు", "టాప్ స్కోరర్లు: " + ", ".join(f"{n} ({g} గోల్స్)" for n, g, a, r in tp) + " (ఈ సీజన్)."))
    if lp:
        F.append((BLUE, f"{ln} కీలక ఆటగాళ్లు", "టాప్ స్కోరర్లు: " + ", ".join(f"{n} ({g} గోల్స్)" for n, g, a, r in lp) + " (ఈ సీజన్)."))
    if not tp and not lp:
        F.append((GREY, "ఆటగాళ్ల డేటా", "ఆటగాళ్ల సీజన్ గణాంకాలు API నుంచి రాలేదు."))
    if inj:
        F.append((BLUE, "గాయాలు / అందుబాటులో లేనివారు", f"{len(inj)} మంది ఆటగాళ్లు అందుబాటులో లేరని నమోదైంది (వివరాలు కింద ఉన్నాయి)."))

    if API_ERRORS:
        F.append((GREY, "డేటా గమనిక", "API కొన్ని వివరాలను ఇవ్వలేదు (బహుశా ప్లాన్ పరిమితి): " + " | ".join(API_ERRORS)[:220]))

    level = "LOW" if pts <= 2 else "MEDIUM" if pts <= 5 else "HIGH"
    limited = not (has_stats and has_form)

    v = fx["fixture"].get("venue") or {}
    ht = fx["score"]["halftime"]
    details = [
        f"LAST 5 - {ln}: {lf['form']}  scored {lf['gf']}, conceded {lf['ga']}",
        f"LAST 5 - {tn}: {tf['form']}  scored {tf['gf']}, conceded {tf['ga']}",
        "",
        f"THIS MATCH - {tn}: shots {t_shots}, on target {t_sot}, possession {t_poss}%",
        f"RED CARDS: {home['name']} {reds.get(home['id'], 0)}, {away['name']} {reds.get(away['id'], 0)}",
        "",
        f"KEY PLAYERS (season stats, top scorers) - {ln}:",
    ]
    details += [f"  {n}: {g} goals in {a} apps, rating {r}" for n, g, a, r in lp] or ["  no data"]
    details.append(f"KEY PLAYERS (season stats, top scorers) - {tn}:")
    details += [f"  {n}: {g} goals in {a} apps, rating {r}" for n, g, a, r in tp] or ["  no data"]
    details += ["", "INJURIES / ABSENT:"]
    details += [f"  {i['player']['name']} ({i['team']['name']}): {i['player'].get('reason')}"
                for i in inj[:10]] or ["  none listed"]

    info = {
        "path": path,
        "match": f"{home['name']} vs {away['name']}",
        "league": f"{fx['league']['name']}, {fx['league']['country']}",
        "ground": f"{v.get('name')}, {v.get('city')}",
        "score": f"{goals['home']}-{goals['away']} ({elapsed} నిమిషం)",
        "ht": f"{ht['home']}-{ht['away']}",
        "leader": ln, "odds": odds_val,
        "implied": f"{100 / odds_val:.1f}" if odds_val else "-",
    }
    verdict = verdict_te(level, ln, tn, lead_by, limited)
    text_body, html_body = build_email(level, limited, pts, info, F, verdict, "\n".join(details))
    title = f"{home['name']} {goals['home']}-{goals['away']} {away['name']}"
    return level, text_body, html_body, title


odds_val = None


def main():
    global odds_val
    st = load_state()

    if os.environ.get("SEND_TEST") == "1":
        send_mail("Football alert - TEST", "Setup works. Gmail is connected.")
        print("Test mail sent")
        save_state(st)
        cleanup_old_mails()
        return

    try:
        if st["sent"] >= MAX_EMAILS_PER_DAY:
            print("Daily email limit reached")
            return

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
            if elapsed < MIN_MINUTE:
                continue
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

            path = f"After {MIN_MINUTE} min"

            # rule matched -> analyse and send immediately in this same run
            st["alerted"].append(fid)
            try:
                level, body, html_body, title = analyze(st, fid, side, elapsed, path)
            except Exception as e:
                # analysis failed: still send a quick alert so nothing is missed
                print("Analysis failed:", e)
                level, title, html_body = "UNVERIFIED", f"Fixture {fid} {hg}-{ag}", None
                body = (f"Rule matched but detailed analysis failed.\n"
                        f"PATH: {path}\nFIXTURE ID: {fid}\n"
                        f"SCORE: {hg}-{ag} at {elapsed}'\n"
                        f"LEADER: {side}  |  ODDS: {odds_val}\nERROR: {e}")
            if ONLY_LOW_RISK and level not in ("LOW", "UNVERIFIED"):
                print(f"Skipped {title}: risk {level}")
                continue
            send_mail(f"[{level} RISK] {title} ({elapsed}') odds {odds_val}", body, html_body)
            st["sent"] += 1
            print(f"Mail sent: {title}")
            save_state(st)
    except OutOfBudget:
        print("Daily API request limit reached, stopping for today")
    finally:
        save_state(st)
        print(f"Requests used today: {st['req']}, mails today: {st['sent']}")
        cleanup_old_mails()


if __name__ == "__main__":
    main()
