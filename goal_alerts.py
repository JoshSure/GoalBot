#!/usr/bin/env python3
"""
Goal alerts: football-data.org (FREE tier) -> Telegram.

How it works
  * Reads your tracked matches from the published Google Sheet (or a CSV file).
  * ONE request per check: /v4/matches for today returns every match in the free
    competitions with its status and score, so all tracked games are covered at once.
  * Free tier allows 10 requests/minute and has no daily cap, so it polls every
    POLL_SECONDS (default 30). Scores on the free tier can be DELAYED by the provider.
  * Free tier has no goal-scorer / minute data: alerts show the score change only.
  * Kickoff times come from the API (utcDate), so a wrong sheet timezone cannot shift
    the polling window. Every exit path sends a Telegram message.

Secrets / env:  FOOTBALL_DATA_TOKEN, TELEGRAM_BOT_TOKEN, FOOTBALL_CHAT_ID, SHEET_CSV_URL
Optional env:   POLL_SECONDS (30), WINDOW_MINUTES (150), CSV_UTC_OFFSET_HOURS (0),
                MAX_RUNTIME_MIN (340), FT_ALERTS (1), TRACK_DATE (YYYY-MM-DD)
"""
import csv, html, io, json, logging, os, re, time, unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import requests

API_BASE = "https://api.football-data.org/v4"
API_TOKEN = os.environ.get("FOOTBALL_DATA_TOKEN", "")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("FOOTBALL_CHAT_ID", "")

POLL = max(10.0, float(os.environ.get("POLL_SECONDS", "30")))   # <=6 calls/min, limit is 10
MAX_RUN = float(os.environ.get("MAX_RUNTIME_MIN", "340")) * 60
WINDOW_MIN = float(os.environ.get("WINDOW_MINUTES", "150"))
CSV_PATH = os.environ.get("CSV_PATH", "tracked_matches.csv")
CSV_UTC_OFFSET = float(os.environ.get("CSV_UTC_OFFSET_HOURS", "0"))  # your sheet is UTC
EAT = timedelta(hours=3)
FT_ALERTS = os.environ.get("FT_ALERTS", "1") == "1"
MIN_SIDE, MIN_AVG = 0.78, 0.82
WORKFLOW_FILE = os.environ.get("WORKFLOW_FILE", "goal-alerts.yml")
LIVE = {"IN_PLAY", "PAUSED"}
VOID = {"POSTPONED", "CANCELLED"}

log = logging.getLogger("goals")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
_warned = set()


# ------------------------------------------------------------------ helpers
def api_get(path, params=None, tries=3):
    for i in range(tries):
        try:
            r = requests.get(f"{API_BASE}/{path}", params=params,
                             headers={"X-Auth-Token": API_TOKEN}, timeout=15)
            if r.status_code in (401, 403):
                raise PermissionError(f"HTTP {r.status_code} - check FOOTBALL_DATA_TOKEN ({r.text[:150]})")
            if r.status_code == 429:
                wait = int(r.headers.get("X-RequestCounter-Reset", 60) or 60) + 1
                log.warning("rate limited, waiting %ss", wait); time.sleep(min(wait, 90)); continue
            r.raise_for_status()
            return r.json()
        except PermissionError:
            raise
        except Exception as e:
            if i == tries - 1:
                raise
            log.warning("api retry (%s)", e); time.sleep(2 * (i + 1))
    raise RuntimeError("rate limited (429) after retries")


_last_tg = 0.0
TG_MIN_GAP = 1.1          # Telegram allows ~1 message/second per chat


def tg_send(text, tries=5):
    """Send to Telegram, spaced out and retried: waits out 429 'retry_after', retries 5xx/network errors."""
    global _last_tg
    for i in range(tries):
        gap = TG_MIN_GAP - (time.time() - _last_tg)
        if gap > 0:
            time.sleep(gap)
        try:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                              json={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML",
                                    "disable_web_page_preview": True}, timeout=10)
            _last_tg = time.time()
            try:
                body = r.json()
            except ValueError:
                body = {}
            if body.get("ok"):
                return body.get("result", {}).get("message_id")
            if r.status_code == 429:
                wait = (body.get("parameters") or {}).get("retry_after", 5)
                log.warning("telegram rate limited, waiting %ss (try %d/%d)", wait, i + 1, tries)
                time.sleep(min(float(wait), 60) + 0.5); continue
            if r.status_code >= 500:
                log.warning("telegram %s, retrying", r.status_code); time.sleep(2 * (i + 1)); continue
            log.error("telegram rejected message: %s", r.text[:300]); return None   # 4xx: retrying won't help
        except Exception as e:
            _last_tg = time.time()
            log.warning("telegram send failed (%s), try %d/%d", e, i + 1, tries)
            time.sleep(2 * (i + 1))
    log.error("telegram gave up after %d tries", tries)
    return None


def warn_once(key, text):
    if key not in _warned:
        _warned.add(key); tg_send(text)


def eat_str(dt):
    return (dt + EAT).strftime("%H:%M")


# ------------------------------------------------------- name normalisation
STOP = {"fc", "afc", "cf", "cfc", "sc", "sv", "fsv", "vfb", "vfl", "tsv", "ac", "as", "ssc",
        "fk", "rc", "rcd", "ud", "cd", "ca", "club", "de", "deportivo", "calcio", "bsc", "ssd", "us", "sd"}
TOKEN_MAP = {"utd": "united", "man": "manchester"}
ALIAS = {"internazionale milano": "inter", "internazionale": "inter", "inter milan": "inter",
         "bayern munchen": "bayern munich", "stade brestois": "brest", "brestois": "brest",
         "west bromwich albion": "west brom", "queens park rangers": "qpr",
         "paris saint germain": "psg", "borussia monchengladbach": "gladbach",
         "hamburger": "hamburg", "racing lens": "lens", "rc lens": "lens",
         "stade rennais": "rennes", "olympique lyonnais": "lyon",
         "olympique marseille": "marseille", "wolverhampton wanderers": "wolves",
         "brighton and hove albion": "brighton", "nottingham forest": "nottm forest"}


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9 ]", " ", s.replace("&", " and "))
    toks = [TOKEN_MAP.get(t, t) for t in s.split() if not t.isdigit()]
    return " ".join(t for t in toks if t not in STOP)


def variants(s):
    n = norm(s)
    out = {n, ALIAS.get(n, n)}
    out |= {ALIAS[v] for v in list(out) if v in ALIAS}
    return out


def sim(a, b):
    best = 0.0
    for x in variants(a):
        for y in variants(b):
            if not x or not y:
                continue
            tx, ty = set(x.split()), set(y.split())
            best = max(best, len(tx & ty) / min(len(tx), len(ty)),
                       SequenceMatcher(None, x, y).ratio())
    return best


def team_sim(name, team):
    """Compare a sheet name against the API team's full name and short name."""
    return max(sim(name, team.get("name") or ""), sim(name, team.get("shortName") or ""))


def kickoff_of(m):
    return datetime.strptime(m["utcDate"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def best_match(home, away, sheet_ko, matches):
    best, score = None, 0
    for m in matches:
        if abs((kickoff_of(m) - sheet_ko).total_seconds()) > 14 * 3600:
            continue                            # different game of the same teams
        h = team_sim(home, m["homeTeam"]); a = team_sim(away, m["awayTeam"])
        if h >= MIN_SIDE and a >= MIN_SIDE and (h + a) / 2 >= MIN_AVG and (h + a) > score:
            best, score = m, h + a
    return best


# ------------------------------------------------------------ tracked list
SHEET_URL = os.environ.get("SHEET_CSV_URL", "").strip()
_sheet = {"rows": 0, "skipped": 0}
DT_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M")


def read_rows():
    if SHEET_URL:
        r = requests.get(SHEET_URL, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        text = r.content.decode("utf-8-sig")
        if text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
            raise RuntimeError("Google returned a web page instead of CSV - ensure sheet link is "
                               "published (File > Share > Publish to web > CSV)")
        return list(csv.reader(io.StringIO(text)))
    with open(CSV_PATH, newline="", encoding="utf-8-sig") as fh:
        return list(csv.reader(fh))


def parse_dt(text):
    text = text.strip()
    for fmt in DT_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    return None


def load_tracked(day):
    rows = read_rows()
    hi = next((i for i, r in enumerate(rows)
               if any("league" in c.lower() for c in r) and any("home" in c.lower() for c in r)), None)
    if hi is None:
        raise RuntimeError("Could not find header row (League / Date / Home / Away) in sheet")
    head = [h.strip().lower() for h in rows[hi]]
    ci = lambda key: next(i for i, h in enumerate(head) if key in h)
    c_lg, c_dt, c_h, c_a = ci("league"), ci("date"), ci("home"), ci("away")
    clean = lambda s: re.sub(r"\s*\(.*$", "", s).strip()
    out = []
    _sheet["rows"] = _sheet["skipped"] = 0
    for r in rows[hi + 1:]:
        if len(r) <= max(c_lg, c_dt, c_h, c_a) or not r[c_h].strip():
            continue
        _sheet["rows"] += 1
        ko = parse_dt(r[c_dt])
        if ko is None:
            _sheet["skipped"] += 1; continue
        ko = (ko - timedelta(hours=CSV_UTC_OFFSET)).replace(tzinfo=timezone.utc)
        if ko.date() == day:
            out.append({"league": r[c_lg].strip(), "kickoff": ko,
                        "home": clean(r[c_h]), "away": clean(r[c_a])})
    return out


def fetch_day(day):
    data = api_get("matches", {"dateFrom": day.isoformat(),
                               "dateTo": (day + timedelta(days=1)).isoformat()})
    return data.get("matches", [])


def resolve(tracked, matches):
    matched, missing, drift = {}, [], []
    for t in tracked:
        m = best_match(t["home"], t["away"], t["kickoff"], matches)
        if not m:
            missing.append(f'{t["home"]} v {t["away"]}'); continue
        api_ko = kickoff_of(m)
        if abs((api_ko - t["kickoff"]).total_seconds()) > 1800:
            drift.append(f'{m["homeTeam"]["name"]} v {m["awayTeam"]["name"]}: '
                         f'sheet {eat_str(t["kickoff"])} / feed {eat_str(api_ko)} EAT')
        matched[m["id"]] = {"kickoff": api_ko, "league": m["competition"]["name"],
                            "home": m["homeTeam"].get("shortName") or m["homeTeam"]["name"],
                            "away": m["awayTeam"].get("shortName") or m["awayTeam"]["name"]}
    return matched, missing, drift


# --------------------------------------------------------------- scheduling
def windows(matched, done):
    w = sorted((i_["kickoff"] - timedelta(minutes=2), i_["kickoff"] + timedelta(minutes=WINDOW_MIN))
               for i, i_ in matched.items() if i not in done)
    merged = []
    for s, e in w:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


# ----------------------------------------------------------------- alerts
def score_of(m):
    sc = m.get("score") or {}
    ft = sc.get("fullTime") or {}
    h, a = ft.get("home") or 0, ft.get("away") or 0
    if sc.get("duration") == "PENALTY_SHOOTOUT":          # fullTime includes shoot-out goals
        p = sc.get("penalties") or {}
        h, a = h - (p.get("home") or 0), a - (p.get("away") or 0)
    return (h, a)


def minute(m):
    if m.get("status") == "PAUSED":
        return "HT"
    mi = m.get("minute")
    return f"{mi}'" if mi else ""


def goal_alert(m, info, prev, cur):
    home, away = html.escape(info["home"]), html.escape(info["away"])
    n = max(1, (cur[0] + cur[1]) - (prev[0] + prev[1]))
    if n > 1:
        title = f"{n} NEW GOALS"
    else:
        title = "GOAL — " + ("both teams" if cur[0] > prev[0] and cur[1] > prev[1]
                             else home if cur[0] > prev[0] else away)
    mn = minute(m)
    tg_send(f"⚽ <b>{title}!</b>\n{html.escape(info['league'])}\n"
            f"{home} <b>{cur[0]} – {cur[1]}</b> {away}" + (f" ⏱ {mn}" if mn else ""))
    log.info("GOAL %s %s-%s %s", info["home"], cur[0], cur[1], info["away"])


def correction_alert(info, prev, cur):
    tg_send(f"🚫 <b>Score corrected</b> (goal disallowed?)\n{html.escape(info['home'])} "
            f"<b>{cur[0]} – {cur[1]}</b> {html.escape(info['away'])} (was {prev[0]} – {prev[1]})")


# ------------------------------------------------------------- handover
def handover(scores, done, seen, day):
    repo, tok = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and tok):
        log.error("no GitHub env - cannot hand over"); return
    state = json.dumps({"day": day.isoformat(),
                        "scores": {str(k): v for k, v in scores.items()},
                        "done": sorted(done), "seen": sorted(seen)})
    r = requests.post(
        f"https://api.github.com/repos/{repo}/actions/workflows/"
        f"{WORKFLOW_FILE}/dispatches",
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"},
        json={"ref": os.environ.get("GITHUB_REF_NAME", "main"), "inputs": {"state": state}}, timeout=15)
    log.info("handover -> HTTP %s", r.status_code)
    if r.status_code >= 300:
        tg_send(f"❌ Goal tracker handover failed (HTTP {r.status_code}) - alerts will stop.")


# ------------------------------------------------- duplicate-run guard
def another_run_active():
    """Start-of-day guard. True if an earlier run of this workflow is live, or an
    earlier cron/external start already completed successfully today (UTC). Fails open:
    if GitHub can't be asked, we carry on (a duplicate beats a missed match)."""
    repo, tok = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    try:
        me = int(os.environ.get("GITHUB_RUN_ID") or 0)
    except ValueError:
        me = 0
    if not (repo and tok and me):
        return False
    try:
        r = requests.get(f"https://api.github.com/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs",
                         params={"per_page": 30},
                         headers={"Authorization": f"Bearer {tok}",
                                  "Accept": "application/vnd.github+json"}, timeout=15)
        r.raise_for_status()
        today = datetime.now(timezone.utc).date().isoformat()
        for run in r.json().get("workflow_runs", []):
            if run["id"] >= me:
                continue                      # only earlier runs outrank this one
            if run["status"] != "completed":
                log.info("guard: run %s (%s) is %s - exiting", run["id"], run["event"], run["status"])
                return True
            # a finished start-of-day run (cron or external trigger) today; handover
            # successors are named "handover" by the workflow's run-name and never count
            if (run["event"] in ("schedule", "workflow_dispatch")
                    and run.get("display_title") != "handover"
                    and run.get("conclusion") == "success"
                    and run["created_at"][:10] == today):
                log.info("guard: run %s (%s) already completed today - exiting", run["id"], run["event"])
                return True
    except Exception as e:
        log.warning("guard check failed (%s) - continuing", e)
    return False


# ------------------------------------------------------------- catch-up
def catch_up(day, matched, done, scores, seen):
    """All watch windows are over but matches are still pending (late start, or the
    feed was slow to say FINISHED). Report final results; return ids still live."""
    try:
        feed = {m["id"]: m for m in fetch_day(day) if m["id"] in matched}
    except Exception as e:
        tg_send(f"⚠️ Goal tracker catch-up failed: {html.escape(str(e)[:200])}")
        return set()
    live, lines = set(), []
    for fid in sorted((i for i in matched if i not in done), key=lambda i: matched[i]["kickoff"]):
        info, m = matched[fid], feed.get(fid)
        home, away = html.escape(info["home"]), html.escape(info["away"])
        if not m:
            lines.append(f"• {home} v {away}: not in feed"); done.add(fid); continue
        st, cur = m.get("status"), score_of(m)
        if st in LIVE:
            live.add(fid); continue
        if st == "FINISHED":
            lines.append(f"🏁 {home} <b>{cur[0]} – {cur[1]}</b> {away}"); scores[fid] = cur
        else:
            lines.append(f"• {home} v {away}: {(st or 'unknown').lower()}")
        done.add(fid)
    if lines:
        tg_send("⏱ <b>Catch-up results</b> - the watch windows had already ended, "
                "so live goal alerts were missed for:\n" + "\n".join(lines))
    return live


# -------------------------------------------------------------------- main
def main():
    start = time.time()
    run_start = datetime.now(timezone.utc)
    day = run_start.date()
    if os.environ.get("TRACK_DATE"):
        day = datetime.strptime(os.environ["TRACK_DATE"], "%Y-%m-%d").date()
    state = json.loads(os.environ.get("HANDOVER_STATE") or "{}")
    if state.get("day") and not os.environ.get("TRACK_DATE"):
        day = datetime.strptime(state["day"], "%Y-%m-%d").date()
    log.info("run started %s UTC, tracking day %s, handover=%s",
             run_start.strftime("%Y-%m-%d %H:%M"), day, bool(state))
    if not state and os.environ.get("GITHUB_EVENT_NAME") in ("schedule", "workflow_dispatch"):
        if os.environ.get("FORCE_RUN", "").lower() == "true":
            log.info("guard skipped: FORCE_RUN=true")
        elif another_run_active():
            return
    try:
        tracked = load_tracked(day)
    except Exception as e:
        tg_send(f"❌ <b>Goal tracker could not read your fixtures</b>\n{html.escape(str(e))}")
        raise
    if not tracked:
        log.info("No tracked matches for %s - nothing to do.", day)
        if state:
            tg_send(f"❌ Goal tracker handover run found no matches for {day} - alerts stopped.")
        elif _sheet["skipped"] and _sheet["skipped"] == _sheet["rows"]:
            tg_send("⚠️ Goal tracker: could not read any dates in the sheet - check the Date / Time format.")
        else:
            tg_send(f"ℹ️ Goal tracker: no sheet matches dated {day} (UTC). "
                    f"{_sheet['rows']} rows read, {_sheet['skipped']} unreadable dates. "
                    f"Run started {run_start.strftime('%H:%M')} UTC.")
        return
    try:
        matched, missing, drift = resolve(tracked, fetch_day(day))
    except Exception as e:
        tg_send(f"❌ <b>Goal tracker could not start</b>\n{html.escape(str(e))}")
        raise
    done = set(state.get("done", [])); seen = set(state.get("seen", []))
    scores = {int(k): tuple(v) for k, v in state.get("scores", {}).items()}
    if not state:
        lines = [f"• {html.escape(m['home'])} v {html.escape(m['away'])} — {eat_str(m['kickoff'])} EAT"
                 for m in sorted(matched.values(), key=lambda x: x["kickoff"])]
        msg = (f"✅ <b>Goal tracker started</b> (football-data.org free) — {len(matched)}/{len(tracked)} "
               f"matches linked ({_sheet['rows']} sheet rows read).\n"
               f"Now {eat_str(run_start)} EAT · checking every {POLL:.0f}s\n" + "\n".join(lines))
        if missing:
            msg += ("\n⚠️ Not found (competition may not be in the free tier):\n"
                    + "\n".join(html.escape(m) for m in missing))
        if drift:
            msg += "\n⚠️ Sheet time differs from feed (feed time is used):\n" + "\n".join(html.escape(d) for d in drift)
        tg_send(msg)
    if not matched:
        tg_send("⏹ Goal tracker stopping: none of today's sheet matches were found in the feed.")
        return
    announced = set(seen)

    while True:
        t0 = time.time()
        now = datetime.now(timezone.utc)
        pending = {i for i in matched if i not in done}
        merged = windows(matched, done)

        if not pending or not merged:
            tg_send("⏹ Goal tracker finished - all tracked matches are done.")
            return
        if t0 - start > MAX_RUN:
            handover(scores, done, seen, day); return

        if not any(s <= now <= e for s, e in merged):
            nxt = min((s for s, _ in merged if s > now), default=None)
            if nxt is not None:
                time.sleep(min(60.0, max(5.0, (nxt - now).total_seconds())))
                continue
            if not catch_up(day, matched, done, scores, seen):
                log.info("catch-up complete - nothing left to track")
                return
            pending = {i for i in matched if i not in done}   # something is still in play: keep polling

        try:
            feed = {m["id"]: m for m in fetch_day(day) if m["id"] in matched}
            log.info("feed: %d of %d tracked matches returned", len(feed), len(matched))
            for fid in pending:
                m = feed.get(fid)
                if not m:
                    continue
                info, st, cur = matched[fid], m.get("status"), score_of(m)
                if st in LIVE:
                    seen.add(fid)
                    if fid not in scores:       # joined late -> baseline silently; else count from 0-0
                        late = now > info["kickoff"] + timedelta(minutes=5)
                        scores[fid] = cur if late else (0, 0)
                    if fid not in announced:
                        announced.add(fid)
                        tg_send(f"🔴 Tracking live: {html.escape(info['home'])} <b>{cur[0]} – {cur[1]}</b> "
                                f"{html.escape(info['away'])}")
                    prev = scores[fid]
                    if cur[0] > prev[0] or cur[1] > prev[1]:
                        goal_alert(m, info, prev, cur)
                    elif cur[0] < prev[0] or cur[1] < prev[1]:
                        correction_alert(info, prev, cur)
                    scores[fid] = cur
                elif st == "FINISHED":
                    prev = scores.get(fid, cur if fid not in seen else (0, 0))
                    if cur[0] > prev[0] or cur[1] > prev[1]:
                        goal_alert(m, info, prev, cur)
                    if FT_ALERTS:
                        tg_send(f"🏁 <b>FT</b> {html.escape(info['home'])} <b>{cur[0]} – {cur[1]}</b> "
                                f"{html.escape(info['away'])}")
                    scores[fid] = cur; done.add(fid)
                elif st in VOID:
                    tg_send(f"⚠️ {html.escape(info['home'])} v {html.escape(info['away'])}: {st.lower()}")
                    done.add(fid)
        except PermissionError as e:
            tg_send(f"❌ Goal tracker stopped: {html.escape(str(e))}"); raise
        except Exception as e:
            log.error("poll failed: %s", e)
            warn_once(("poll", str(e)[:80]),
                      f"⚠️ Goal tracker poll error (will keep retrying): {html.escape(str(e)[:200])}")

        time.sleep(max(0.0, POLL - (time.time() - t0)))


if __name__ == "__main__":
    main()
