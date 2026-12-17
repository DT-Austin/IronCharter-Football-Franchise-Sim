"""Iron Charter local game server (stdlib only).

Run:  py game.py        (Windows)
      python3 game.py   [--port 8765] [--no-browser]

Serves ui/ at /, assets/ at /assets/, mods/ at /modfiles/ (no path escape),
and the JSON API in ../UI-CONTRACT.md. One franchise in memory; a lock
serialises state access so a sim can never race a page read.

Pages from systems/api.py are returned as-is (team logo paths rewritten to
URLs). Extra pages built here, all from real state:

  boxscore    {found, game, weather, pregame, scoring_events[], halves:
               [{half, home, away}] (older saves only), quarter_scores
               {home:[q1..q4, OT?], away:[...]}, line_score {kind,
               periods, note}, clock_detail, players:{home:[{player_id,
               name, position,team_id,stats}], away:[...]}, team_totals:
               {home, away}, drives[] (decoded), drives_detail}
               Quarters come from the stored quarter_scores or the
               events' quarter field (api.line_score); a halves-only
               older game stays halves, never split into quarters.
  freeagents  {found, team_id, cap_space, roster_size, players:[player row
               + market_aav, suggested_years], waivers:[...], note}
  trades      {found, team_id, other_team_id, deadline_week, week,
               my_players/other_players:[row+trade_value],
               my_picks/other_picks:[{id,year,round,original_team_id,
               original_team_name,owner_team_id,value,label}],
               recent_trades:[transaction...], teams:[ids]}
  coaches     {found, team, staff:{role: coach}, scheme, league:[{team_id,
               head_coach...}], pool:[coach...], moves:[...]}
  injuries    {found, team_id, report:[injuries.injury_report row],
               league:[...], practice_squad:[player row...],
               suspensions:[...]}
  depth       {found, team, chart:{position:[row+depth+role+fatigue]},
               captains, manual:[positions with a manual order]}
  playoffs    {found, year, phase, rounds:[{round, games:[game row]}],
               champion, champion_id, runner_up, seeds, picture:
               standings playoff picture, note}
  mods        systems.api.mod_manager_page + presentation

Playtest pages (../PLAYTEST-UI-CONTRACT.md):

  power       api.power_rankings_page
  odds        {found, **sportsbook.odds_page, games:[odds + home_team/
               away_team team rows + home_logo/away_logo], user_team_id}
  gameplan    {found, team, team_id, opponent, next_game (+odds), report,
               sliders:{id:0-100}, slider_defs/options:[{id,label,
               description,min,max,neutral,value}], odds, note}
               (opponent/next_game/report/odds null when none is next)
  mockdrafts  {found, mocks (latest first), checkpoints:[{id,label,week}],
               checkpoint_labels, team_id, year, note}
  discipline  {found, **career.discipline_report, injury_log (recent,
               newest first), roster_needs (state list), injuries:
               league injury report, team_id, phase}
  offseason   {found, phase, year, team, team_id, offseason (state record
               minus the raw draft session), stage, free_agents (top 80,
               each + interested_teams[:6]), free_agent_count, cap,
               cap_space, roster_size, needs, draft (summary or null),
               note}
  draftroom   {found, phase, team, team_id, draft (sanitised
               main.draft_state_view: pool/board = scouting.big_board
               fog-of-war rows, never raw overall; or null), board,
               my_picks (slots owned), my_picks_made, needs, note}

Schedule/dashboard/boxscore game rows carry game_key and odds (the full
sportsbook.game_odds dict; schedule is one schedule_odds pass).  Inbox is
conversations.filter_inbox_items-filtered, counts included.  Free agents:
interested_teams (AI suitors, limit 6) computed for the top 80 by overall;
the rest get [] and interested_teams_computed=False.

Actions: clear_inbox, dismiss_gripe, dismiss_inbox, set_gameplan,
reset_gameplan, start_negotiation, submit_offer, accept_counter,
preview_offer, withdraw_negotiation, place_bet, refill_bankroll,
begin_offseason, fa_wave, close_fa, skip_fa, draft_until_user, make_pick,
auto_pick, skip_draft, finish_draft (plus the old ones).  Draft actions
return the sanitised draft view, board included (the offseason page's
draft summary is the one without a board).
finish_draft/skip_draft also start the new season (schedule set).

Advance modes: next (one week / one playoff round / begin offseason
and STOP in free agency; refuses inside the interactive offseason),
watch (sim the week or playoff round; result.watch_game_id is the
user's game, or the featured game on a bye / after elimination),
regular (stop at playoffs_ready), playoffs (explicit: every remaining
round), entire (season = entire).  Sportsbook lines update before and
after every sim, so closing lines and fake bets settle honestly.

Money is $M (contracts/cap). Unplayed games have null scores.
"""
import argparse
import copy
import json
import mimetypes
import os
import re
import shutil
import sys
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import main as engine
from systems import (api, career, contracts, conversations,
                     events as game_events, free_agency, injuries,
                     mock_drafts, modding, negotiations, scouting,
                     game_shows, show_voices, sportsbook, studio_shows, trades,
                     training)
from systems import settings as game_settings

FROZEN = bool(getattr(sys, "frozen", False))
# Frozen (PyInstaller onedir): read-only ui/assets live in _MEIPASS (_internal);
# saves/mods/voices live beside the EXE so they stay writable and moddable.
RESOURCE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
UI, ASSETS = RESOURCE / "ui", RESOURCE / "assets"
MODS, SAVES = ROOT / "mods", ROOT / "saves"
if FROZEN:
    for _d in (MODS, SAVES, ROOT / "voices"):
        _d.mkdir(parents=True, exist_ok=True)
    _shipped = RESOURCE / "shipped_mods"
    if _shipped.is_dir() and not any(MODS.iterdir()):
        shutil.copytree(_shipped, MODS, dirs_exist_ok=True)
    os.environ["IC_VOICES_DIR"] = str(ROOT / "voices")  # exe folder wins, always
LOCK = threading.RLock()
STATE = {"state": None}


class Refusal(Exception):
    """Plain-English no, shown to the player as-is."""


# ------------------------------------------------------------------- helpers
def asset_url(path):
    """State asset path -> URL. Shipped defaults are design-relative
    (logos/teams/pit.png); mod assets are relative to mods/."""
    if not path or not isinstance(path, str):
        return None
    if path.startswith(("http://", "https://", "/")):
        return path
    if path.startswith("logos/"):
        return "/assets/" + quote(path[len("logos/"):])
    return "/modfiles/" + quote(path)


def rewrite_assets(obj):
    """Rewrite logo/css/html/frame paths anywhere in a page dict to URLs."""
    if isinstance(obj, dict):
        return {k: (asset_url(v) if k in ("logo", "css", "html", "frame", "show_logo",
                                          "away_logo", "home_logo") and isinstance(v, str)
                    else rewrite_assets(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [rewrite_assets(v) for v in obj]
    return obj


def state():
    if STATE["state"] is None:
        raise Refusal("No franchise loaded yet. Start a new one or load a save.")
    return STATE["state"]


def user_team_id(s):
    return (s.get("settings") or {}).get("user_team_id")


def team(s, team_id):
    t = next((t for t in s["teams"] if t["id"] == team_id), None)
    if t is None:
        raise Refusal("That team does not exist.")
    return t


def find_player(s, player_id):
    for t in s["teams"]:
        for pool in ("roster", "practice_squad"):
            p = next((p for p in t.get(pool) or [] if p.get("id") == player_id), None)
            if p:
                return p, t, pool
    p = next((p for p in s.get("free_agents") or [] if p.get("id") == player_id), None)
    return (p, None, "free_agent") if p else (None, None, None)


def record_text(t):
    return "%d-%d" % (t.get("wins", 0), t.get("losses", 0)) + \
        ("-%d" % t["ties"] if t.get("ties") else "")


def team_row(t):
    colors = dict(t.get("colors") or {})
    colors.setdefault("accentOnDark", colors.get("accent"))
    return {"id": t["id"], "name": t["name"], "slot": t.get("slot"),
            "abbreviation": t.get("abbreviation"), "city": t.get("city"),
            "nickname": t.get("nickname"),
            "conference": t.get("conference_display") or t.get("conference"),
            "division": t.get("division_display") or t.get("division"),
            "conference_slot": t.get("conference"),
            "division_slot": t.get("division"),
            "logo": asset_url(t.get("logo")), "colors": colors,
            "wins": t.get("wins", 0), "losses": t.get("losses", 0),
            "ties": t.get("ties", 0), "text": record_text(t),
            "points_for": t.get("points_for", 0),
            "points_against": t.get("points_against", 0),
            "defense": t.get("defense"), "roster_size": len(t.get("roster") or []),
            "stadium": t.get("stadium")}


def presentation(s=None):
    mods = (s or {}).get("mods") or {}
    league = copy.deepcopy(mods.get("league") or modding.DEFAULT_LEAGUE)
    networks = copy.deepcopy(mods.get("networks") or modding.DEFAULT_NETWORKS)
    out = {"league_name": league.get("name"), "league": league,
           "networks": networks,
           "score_bugs": copy.deepcopy(mods.get("score_bugs") or {}),
           "score_bug_css": {k: asset_url(v) for k, v in
                             (mods.get("score_bug_css") or {}).items()},
           "championship": league.get("championship"),
           "weekly_show": league.get("weekly_show"),
           "logo": asset_url(league.get("logo"))}
    out = rewrite_assets(out)
    out["league"]["conference_logos"] = {
        k: asset_url(v) for k, v in (league.get("conference_logos") or {}).items()}
    return out


def advance_info(s):
    phase, week, year = s.get("phase"), s.get("week") or 0, s.get("year")
    if phase == "offseason_fa":
        return ("Free Agency",
                "%s free agency is open and waiting on you. Sign who you "
                "want, run an AI wave, or close it in the Offseason." % year)
    if phase == "offseason_draft":
        return ("Draft Room",
                "The %s draft is on the clock. Make your picks, or skip "
                "the draft and let the room run it." % year)
    if phase in ("playoffs_ready", "playoffs"):
        status = engine.playoff_status(s) or {}
        round_name = status.get("round") or {
            18: "Wild Card", 19: "Divisional",
            20: "Conference Championship", 21: "Championship"}.get(
                week, "Wild Card")
        label = ("Sim the Charter Final" if round_name == "Championship"
                 else "Sim %s" % round_name)
        uid = user_team_id(s)
        alive = [tid for ids in (status.get("alive") or {}).values()
                 for tid in ids]
        if uid is not None and alive and uid not in alive:
            hint = ("Your club is out. Sim the %s round, or watch it "
                    "like any other week." % round_name)
        elif round_name == "Wild Card" and uid in (
                (status.get("seeds") or {}).get("Liberty", [None])[:1] +
                (status.get("seeds") or {}).get("Union", [None])[:1]):
            hint = ("First-round bye. Sim Wild Card weekend and see who "
                    "comes to you.")
        else:
            hint = ("%s %s. One round, then it stops -- game plan, "
                    "watch your game, same as any week."
                    % (year, round_name))
        return label, hint
    if phase == "season_complete":
        return ("Begin the Offseason",
                "Retirements and expiring contracts, then it stops in free "
                "agency. Nothing signs or drafts without you.")
    if week == 0:
        return "Sim Week 1", "%s preseason is done and the schedule is set." % year
    if week >= 18:
        return "Sim Wild Card", "%s regular season is done. The Cut is next." % year
    return "Sim Week %d" % (week + 1), "Week %d of 18 is final." % week


def saves_list():
    SAVES.mkdir(exist_ok=True)
    return [{"name": p.stem,
             "modified": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
            for p in sorted(SAVES.glob("*.json"), key=lambda p: -p.stat().st_mtime)]


def mods_page_data(s=None):
    data = api.mod_manager_page(s, str(MODS))
    data["mods_root"] = "mods"
    for m in data.get("mods") or []:
        m.pop("path", None)
    return data


def meta():
    s = STATE["state"]
    if s is None:
        return {"has_game": False, "year": None, "week": None, "phase": None,
                "advance_label": None, "advance_hint": None,
                "user_team_id": None, "teams": [], "saves": saves_list(),
                "presentation": presentation(),
                "mods": mods_page_data()}
    label, hint = advance_info(s)
    return {"has_game": True, "year": s["year"], "week": s.get("week") or 0,
            "phase": s.get("phase"),
            "offseason_stage": (s.get("offseason") or {}).get("stage"),
            "advance_label": label,
            "advance_hint": hint, "user_team_id": user_team_id(s),
            "playoffs": engine.playoff_status(s),
            "teams": [team_row(t) for t in s["teams"]], "saves": saves_list(),
            "presentation": presentation(s),
            "mods": {"enabled": (s.get("mods") or {}).get("enabled", []),
                     "warnings": (s.get("mods") or {}).get("warnings", []),
                     **mods_page_data(s)},
            "settings": s.get("settings")}


def game_rows(s, games):
    return [api._game_row(s, g) for g in games]


# ------------------------------------------------------------------ odds
def attach_odds(s, row):
    """One row's full sportsbook odds (or None if it cannot be priced)."""
    if not isinstance(row, dict):
        return row
    row["game_key"] = sportsbook.game_key(s, row)
    try:
        row["odds"] = sportsbook.game_odds(s, row)
    except (ValueError, KeyError):
        row["odds"] = None
    return row


def attach_odds_rows(s, rows):
    """Odds for many rows in ONE schedule_odds pass.  Rows the schedule
    does not hold (this year's playoff games) are priced one by one --
    there are at most 13; other years get odds=None rather than a
    272-game re-price of history."""
    rows = [r for r in rows or [] if isinstance(r, dict)]
    if not rows:
        return rows
    try:
        by_key = {o["game_key"]: o for o in sportsbook.schedule_odds(s)}
    except (ValueError, KeyError):
        by_key = {}
    for row in rows:
        row["game_key"] = sportsbook.game_key(s, row)
        odds = by_key.get(row["game_key"])
        if odds is None and row.get("year") == s.get("year"):
            try:
                odds = sportsbook.game_odds(s, row)
            except (ValueError, KeyError):
                odds = None
        row["odds"] = odds
    return rows


def filtered_inbox(s, team_id):
    """api.inbox with cleared/dismissed/stale items dropped and every
    count recomputed from what is actually left."""
    page = api.inbox(s, team_id)
    items = conversations.filter_inbox_items(s, team_id, page.get("items"))
    counts = {}
    for item in items:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    page.update(items=items, total=len(items), counts=counts,
                urgent=[i for i in items if i.get("priority", 9) <= 1])
    return page


# ---------------------------------------------------------------- extra pages
def page_boxscore(s, game_id):
    g = next((g for g in s.get("games") or [] if g.get("id") == game_id), None)
    if g is None:
        raise Refusal("That game has not been played (or does not exist), "
                      "so there is no box score.")
    names = {t["id"]: t["name"] for t in s["teams"]}
    events = [dict(e, team_name=names.get(e.get("team_id")))
              for e in g.get("scoring_events") or []]
    line = api.line_score(g)
    for event in events:      # half stays derivable for old consumers
        if event.get("half") is None and event.get("quarter") is not None:
            q = event["quarter"]
            event["half"] = (1 if q in (1, 2) else 2 if q in (3, 4)
                             else "OT")
    players, totals = {}, {}
    for side, tid in (("home", g["home_id"]), ("away", g["away_id"])):
        rows = [dict(r) for r in (g.get("player_stats") or {}).values()
                if r.get("team_id") == tid]
        rows.sort(key=lambda r: (engine.POSITION_ORDER.index(r["position"])
                                 if r.get("position") in engine.POSITION_ORDER else 99,
                                 -sum((r.get("stats") or {}).values())))
        players[side] = rows
        totals[side] = {k: (max((r["stats"].get(k, 0) for r in rows), default=0)
                            if k in engine.MAX_STAT_KEYS else
                            sum(r["stats"].get(k, 0) for r in rows))
                        for k in engine.STAT_KEYS}
    try:
        drives = game_events.decode_game_drives(g)
    except Exception:
        drives = []
    if line["kind"] == "quarters":
        # Drive period is the quarter (1-4, OT 5+).  Relabel here so a
        # decoder written for halves can never call Q3 overtime.
        for drive in drives:
            period = drive.get("period")
            if isinstance(period, int) and 1 <= period <= 4:
                drive.update(quarter=period, display_quarter=period,
                             period_label="Q%d" % period)
            elif isinstance(period, int) and period >= 5:
                drive.update(quarter="OT", display_quarter=None,
                             period_label="OT" if period == 5
                             else "OT%d" % (period - 4))
    clocks = api.clock_detail(g)
    row = attach_odds(s, api._game_row(s, g))
    return {"found": True, "game": row, "odds": row.get("odds"),
            "game_key": row.get("game_key"),
            "weather": g.get("weather"), "weather_forecast": g.get("weather_forecast"),
            "pregame": g.get("pregame"), "scoring_events": events,
            "quarter_scores": line["quarter_scores"],
            "line_score": line, "periods": line["periods"],
            "halves": line["halves"],
            "clock_detail": clocks or None,
            "timeouts": clocks.get("timeouts",
                                   clocks.get("timeouts_remaining")),
            "two_minute_warnings": clocks.get(
                "two_minute_warnings", clocks.get("two_minute_warning")),
            "players": players, "team_totals": totals,
            "drives": drives, "drives_detail": g.get("drives_detail"),
            "overtime_periods": g.get("overtime_periods", 0),
            "note": line["note"]}


FA_DETAILED = 80   # interested teams computed this deep, best first


def fa_rows(s, limit=None):
    """Free-agent rows, best first.  interested_teams (AI suitors,
    limit 6) only for the top FA_DETAILED -- pricing every fringe body
    against 31 teams is the slow part and nobody reads it."""
    players = sorted(s.get("free_agents") or [],
                     key=lambda p: (-(p.get("overall") or 0), p.get("id") or 0))
    if limit is not None:
        players = players[:limit]
    rows = []
    for i, p in enumerate(players):
        row = api._player_row(p)
        detailed = i < FA_DETAILED
        row.update(market_aav=round(free_agency.market_aav(s, p), 2),
                   suggested_years=free_agency.suggested_years(p),
                   last_team_name=p.get("last_team_name"),
                   interested_teams=(free_agency.teams_interested(
                       s, p, limit=6) if detailed else []),
                   interested_teams_computed=detailed)
        rows.append(row)
    return rows


def page_freeagents(s, team_id):
    t = team(s, team_id)
    rows = fa_rows(s)
    waivers = [dict(api._player_row(w["player"]), from_team_id=w.get("from_team_id"),
                    from_team_name=w.get("from_team_name"), week=w.get("week"))
               for w in s.get("waivers") or [] if isinstance(w, dict) and w.get("player")]
    return {"found": True, "team_id": team_id, "team": team_row(t),
            "cap": contracts.team_cap(s, t), "cap_space": contracts.team_cap(s, t)["space"],
            "roster_size": len(t["roster"]), "players": rows, "waivers": waivers,
            "units": "$M",
            "note": ("Nobody is a free agent right now. The pool fills when "
                     "contracts expire and players are cut.") if not rows else
                    "Open a negotiation to haggle years, AAV, guaranteed "
                    "money and bonus; interested teams are the AI suitors."}


def pick_row(s, pick):
    names = {t["id"]: t["name"] for t in s["teams"]}
    return dict(pick, original_team_name=names.get(pick.get("original_team_id")),
                owner_team_name=names.get(pick.get("owner_team_id")),
                value=round(trades.pick_value(pick["round"]), 1),
                label="%s round %s%s" % (pick["year"], pick["round"],
                      "" if pick.get("original_team_id") == pick.get("owner_team_id")
                      else " (from %s)" % names.get(pick.get("original_team_id"))))


def page_trades(s, team_id, other_id=None):
    mine = team(s, team_id)
    other = team(s, other_id) if other_id else next(t for t in s["teams"] if t["id"] != team_id)

    def players(t):
        rows = [dict(api._player_row(p, t),
                     trade_value=round(trades.player_trade_value(p), 1))
                for p in t["roster"]]
        return sorted(rows, key=lambda r: -r["trade_value"])
    recent = [x for x in s.get("transactions") or []
              if "trade" in str(x.get("type", ""))][-25:]
    return {"found": True, "team_id": team_id, "other_team_id": other["id"],
            "team": team_row(mine), "other_team": team_row(other),
            "week": s.get("week") or 0, "year": s["year"],
            "deadline_week": trades.trade_deadline_week(s),
            "my_players": players(mine), "other_players": players(other),
            "my_picks": [pick_row(s, p) for p in trades.picks_for_team(s, team_id)],
            "other_picks": [pick_row(s, p) for p in trades.picks_for_team(s, other["id"])],
            "recent_trades": list(reversed(recent)),
            "teams": [t["id"] for t in s["teams"]],
            "note": "Values are the trade engine's points. The other team "
                    "still has to say yes."}


def page_coaches(s, team_id):
    t = team(s, team_id)
    return {"found": True, "team_id": team_id, "team": team_row(t),
            "staff": copy.deepcopy(t.get("staff") or {}),
            "scheme": t.get("scheme"),
            "league": [{"team_id": x["id"], "scheme": x.get("scheme"),
                        "head_coach": copy.deepcopy((x.get("staff") or {}).get("head_coach"))}
                       for x in s["teams"]],
            "pool": copy.deepcopy(s.get("coaching_pool") or []),
            "moves": (s.get("coaching_moves") or [])[-25:],
            "note": "Staff moves happen in the coaching carousel each "
                    "offseason; hiring and firing are not wired to buttons yet."}


def page_injuries(s, team_id):
    t = team(s, team_id)
    return {"found": True, "team_id": team_id, "team": team_row(t),
            "report": injuries.injury_report(s, team_id),
            "league": injuries.injury_report(s),
            "practice_squad": [api._player_row(p, t)
                               for p in t.get("practice_squad") or []],
            "suspensions": [dict(api._player_row(p, x), team_id=x["id"])
                            for x in s["teams"] for p in x["roster"]
                            if p.get("suspension")],
            "note": "The AI elevates practice-squad cover each week, "
                    "including for your team."}


def page_depth(s, team_id):
    t = team(s, team_id)
    chart = {}
    for pos in engine.POSITION_ORDER:
        group = [p for p in t["roster"] if p["position"] == pos]
        order = (t.get("depth_chart") or {}).get(pos) or []
        rank = {pid: i for i, pid in enumerate(order)}
        group.sort(key=lambda p: (rank.get(p["id"], 999), -p["overall"], p["id"]))
        chart[pos] = [dict(api._player_row(p, t, i + 1),
                           fatigue=round(float(p.get("fatigue", 0.0)), 1),
                           available=engine._player_available(p))
                      for i, p in enumerate(group)]
    return {"found": True, "team_id": team_id, "team": team_row(t),
            "chart": chart, "captains": t.get("captains"),
            "manual": sorted((t.get("depth_chart") or {}).keys()),
            "defense": t.get("defense"),
            "note": "Move a man up and the sim uses that order at his position."}


def page_playoffs(s, year=None):
    year = year or s["year"]
    if year == s["year"] and s.get("phase") in ("playoffs_ready", "playoffs"):
        engine.ensure_playoffs(s)
    games = [g for g in s.get("games") or []
             if g.get("year") == year and g.get("phase") == "playoffs"]
    played_keys = {(g.get("round"), g.get("home_id"), g.get("away_id"))
                   for g in games}
    fixtures = [g for g in s.get("schedule") or []
                if g.get("year") == year and g.get("phase") == "playoffs"
                and (g.get("round"), g.get("home_id"),
                     g.get("away_id")) not in played_keys]
    games = games + fixtures
    rounds = []
    for g in games:
        bucket = next((r for r in rounds if r["round"] == g.get("round")), None)
        if bucket is None:
            bucket = {"round": g.get("round"), "games": []}
            rounds.append(bucket)
        bucket["games"].append(api._game_row(s, g))
    attach_odds_rows(s, [g for r in rounds for g in r["games"]])
    record = next((r for r in s.get("history") or [] if r.get("year") == year), {})
    final = games[-1] if games else None
    return {"found": True, "year": year, "phase": s.get("phase"),
            "playoffs": engine.playoff_status(s)
            if year == s["year"] else None,
            "rounds": rounds, "champion": record.get("champion"),
            "champion_id": final.get("winner_id") if final and record.get("champion") else None,
            "runner_up": record.get("runner_up"), "seeds": record.get("seeds"),
            "picture": [{"conference": c["conference"],
                         "playoff_picture": c["playoff_picture"],
                         "tiebreakers": c.get("tiebreakers", []),
                         "first_out": c.get("first_out")}
                        for c in api.standings_page(s)["conferences"]],
            "note": ("No playoff games yet this season. The picture is "
                     "provisional: record, then the tiebreaker order, "
                     "head-to-head first.")
                    if not games else None}


# ------------------------------------------------------- playtest pages
def slider_defs(sliders):
    return [{"id": k, "label": v[0], "description": v[1], "min": 0,
             "max": 100, "neutral": 50, "value": sliders.get(k, 50)}
            for k, v in training.USER_GAMEPLAN_SLIDERS.items()]


def page_gameplan(s, team_id):
    mine = team(s, team_id)
    sliders = training.normalize_user_gameplan(mine.get("user_gameplan"))
    defs = slider_defs(sliders)
    if s.get("phase") in ("playoffs_ready", "playoffs"):
        engine.ensure_playoffs(s)
    nxt = None
    if s.get("phase") in ("preseason", "in_season", "playoffs_ready",
                          "playoffs", None):
        upcoming = [g for g in s.get("schedule") or []
                    if g.get("year") in (None, s["year"])
                    and (g.get("week") or 0) > (s.get("week") or 0)
                    and team_id in (g.get("home_id"), g.get("away_id"))]
        nxt = min(upcoming, key=lambda g: g.get("week") or 99) if upcoming else None
    if nxt is None:
        return {"found": True, "team": team_row(mine), "team_id": team_id,
                "opponent": None, "next_game": None, "report": None,
                "sliders": sliders, "slider_defs": defs, "options": defs,
                "odds": None, "phase": s.get("phase"), "week": s.get("week") or 0,
                "note": ("No game is next for your club (phase: %s). The "
                         "sliders still stand for whenever you play again."
                         % s.get("phase"))}
    opp_id = nxt["away_id"] if nxt["home_id"] == team_id else nxt["home_id"]
    opp = team(s, opp_id)
    row = attach_odds(s, api._game_row(s, nxt))
    return {"found": True, "team": team_row(mine), "team_id": team_id,
            "opponent": team_row(opp), "opponent_id": opp_id,
            "next_game": row,
            "report": training.opponent_report(s, mine, opp,
                                               week=nxt.get("week")),
            "sliders": sliders, "slider_defs": defs, "options": defs,
            "odds": row.get("odds"), "phase": s.get("phase"),
            "week": s.get("week") or 0,
            "note": ("50 is exactly neutral. The sliders feed the sim for "
                     "your next game and stand until you change them.")}


def page_odds(s, week=None):
    page = sportsbook.odds_page(s, week)
    by_id = {t["id"]: t for t in s["teams"]}
    for g in page.get("games") or []:
        for side in ("home", "away"):
            t = by_id.get(g.get(side + "_id"))
            g[side + "_team"] = team_row(t) if t else None
            g[side + "_logo"] = asset_url(t.get("logo")) if t else None
    page.update(found=True, phase=s.get("phase"),
                user_team_id=user_team_id(s))
    return page


def mocks_latest_first(s):
    order = {name: i for i, name in enumerate(mock_drafts.MOCK_CHECKPOINTS)}
    return sorted(copy.deepcopy(s.get("mock_drafts") or []),
                  key=lambda m: (m.get("year") or 0,
                                 order.get(m.get("checkpoint"), 99)),
                  reverse=True)


def page_mockdrafts(s, team_id=None):
    mocks = mocks_latest_first(s)
    return {"found": True, "mocks": mocks, "mock_drafts": mocks,
            "checkpoints": [{"id": c,
                             "label": mock_drafts.CHECKPOINT_LABELS[c],
                             "week": mock_drafts.CHECKPOINT_WEEKS[c]}
                            for c in mock_drafts.MOCK_CHECKPOINTS],
            "checkpoint_labels": dict(mock_drafts.CHECKPOINT_LABELS),
            "team_id": team_id, "year": s["year"], "phase": s.get("phase"),
            "note": (None if mocks else
                     "No mock yet. They land at Week 5, Week 10, Week 15, "
                     "the start of the playoffs and the start of the "
                     "offseason.")}


def page_discipline(s, team_id=None):
    """League-wide unless team_id is asked for explicitly."""
    page = career.discipline_report(s, team_id=team_id)
    log = [copy.deepcopy(r) for r in s.get("injury_log") or []
           if isinstance(r, dict)
           and (team_id is None or r.get("team_id") == team_id)]
    page.update(found=True, team_id=team_id, phase=s.get("phase"),
                injury_log=list(reversed(log[-60:])),
                injuries=injuries.injury_report(s, team_id),
                roster_needs=copy.deepcopy(s.get("roster_needs") or []),
                note=("Fines, suspensions, arrests and league bans. A "
                      "gambling ban names the exact ticket."))
    return page


def trimmed_offseason(s):
    off = s.get("offseason")
    if not off:
        return None
    out = {k: copy.deepcopy(v) for k, v in off.items() if k != "draft"}
    session = off.get("draft") or {}
    out["draft"] = ({"year": session.get("year"),
                     "current": session.get("current"),
                     "total_slots": len(session.get("slots") or []),
                     "picks_made": len(session.get("picks") or []),
                     "complete": bool(session.get("complete"))}
                    if session else None)
    return out


def sanitised_draft(s, view=None, board_limit=200, team_id=None):
    """main.draft_state_view with the raw pool replaced by the user
    team's fog-of-war big board (board_limit=0 for a summary), slot
    team names filled in.  None when no draft session exists."""
    view = engine.draft_state_view(s) if view is None else view
    if not view or "slots" not in view:
        return None
    names = {t["id"]: t["name"] for t in s["teams"]}
    pool = view.get("pool") or []

    def slot_row(slot):
        if not slot:
            return None
        return dict(copy.deepcopy(slot),
                    owner_team_name=names.get(slot.get("owner_team_id")),
                    team_id=slot.get("owner_team_id"),
                    team_name=names.get(slot.get("owner_team_id")),
                    original_team_name=names.get(slot.get("original_team_id")))
    out = {k: copy.deepcopy(v) for k, v in view.items()
           if k not in ("pool", "slots", "current_slot", "next_user_slot")}
    out["slots"] = [slot_row(x) for x in view["slots"]]
    out["current_slot"] = slot_row(view.get("current_slot"))
    out["next_user_slot"] = slot_row(view.get("next_user_slot"))
    board = []
    uid = team_id if team_id is not None else user_team_id(s)
    if board_limit and pool and uid is not None:
        slot = view.get("current_slot") or {}
        board = scouting.big_board(s, team(s, uid), pool,
                                   limit=board_limit,
                                   round_number=slot.get("round") or 1)
        for row in board:
            row["id"] = row.get("player_id")
    out["pool"] = board
    out["board"] = board
    return out


def draft_my_picks(view, team_id):
    if not view:
        return [], []
    made = {p.get("pick"): p for p in view.get("picks") or []}
    slots = [dict(x, made=made.get(x.get("slot_number")),
                  is_made=x.get("slot_number") in made)
             for x in view.get("slots") or []
             if x.get("owner_team_id") == team_id]
    return slots, [p for p in view.get("picks") or []
                   if p.get("team_id") == team_id]


def page_offseason(s, team_id):
    mine = team(s, team_id)
    cap = contracts.team_cap(s, mine)
    in_draft = s.get("phase") == "offseason_draft"
    draft = sanitised_draft(s, board_limit=0, team_id=team_id) \
        if in_draft else None
    notes = {"offseason_fa": ("Free agency is open and the AI market has "
                              "not touched it yet unless you ran a wave. "
                              "Sign, run a wave, or close it to open the "
                              "draft."),
             "offseason_draft": "The draft is live in the Draft Room.",
             "season_complete": ("Begin the offseason when ready; it stops "
                                 "in free agency.")}
    return {"found": True, "phase": s.get("phase"), "year": s["year"],
            "week": s.get("week") or 0,
            "stage": (s.get("offseason") or {}).get("stage"),
            "offseason": trimmed_offseason(s),
            "team": team_row(mine), "team_id": team_id,
            "free_agents": fa_rows(s, limit=FA_DETAILED),
            "free_agent_count": len(s.get("free_agents") or []),
            "cap": cap, "cap_space": cap["space"],
            "roster_size": len(mine["roster"]),
            "needs": scouting.draft_needs(mine),
            "draft": draft, "units": "$M",
            "note": notes.get(s.get("phase"),
                              "No offseason is running right now.")}


def page_draftroom(s, team_id):
    mine = team(s, team_id)
    needs = scouting.draft_needs(mine)
    if s.get("phase") != "offseason_draft":
        return {"found": True, "phase": s.get("phase"), "year": s["year"],
                "team": team_row(mine), "team_id": team_id, "draft": None,
                "board": [], "needs": needs,
                "my_picks": [pick_row(s, p)
                             for p in trades.picks_for_team(s, team_id)],
                "my_picks_made": [],
                "note": ("The draft room opens when free agency closes "
                         "(phase now: %s). Your pick ownership is below."
                         % s.get("phase"))}
    view = sanitised_draft(s, board_limit=200, team_id=team_id)
    slots, made = draft_my_picks(view, team_id)
    return {"found": True, "phase": s.get("phase"), "year": s["year"],
            "team": team_row(mine), "team_id": team_id, "draft": view,
            "board": (view or {}).get("board") or [], "needs": needs,
            "my_picks": slots, "my_picks_made": made,
            "cap": contracts.team_cap(s, mine),
            "roster_size": len(mine["roster"]),
            "note": ("The board is your scouts' estimates, never the true "
                     "overall. Best 200 left.")}


def get_page(s, name, q):
    def num(key):
        v = q.get(key, [None])[0]
        try:
            return int(v) if v not in (None, "") else None
        except ValueError:
            raise Refusal("%s must be a number." % key)
    team_id = num("team_id") or user_team_id(s)
    week, year = num("week"), num("year")

    def need_team():
        if team_id is None:
            raise Refusal("Pick your team first.")
        return team_id
    if name == "dashboard":
        if s.get("phase") in ("playoffs_ready", "playoffs"):
            engine.ensure_playoffs(s)
        page = api.dashboard(s, need_team())
        if s.get("phase") in ("playoffs_ready", "playoffs"):
            status = engine.playoff_status(s) or {}
            page["playoffs"] = status
            uid = need_team()
            alive = [tid for ids in (status.get("alive") or {}).values()
                     for tid in ids]
            page["playoff_alive"] = uid in alive
            fixtures = [g for g in s.get("schedule") or []
                        if g.get("year") == s["year"]
                        and g.get("phase") == "playoffs"
                        and g.get("week") == status.get("week")]
            featured = next(
                (g for g in fixtures
                 if uid in (g.get("home_id"), g.get("away_id"))),
                fixtures[0] if fixtures else None)
            page["playoff_game"] = (attach_odds(s, api._game_row(s, featured))
                                    if featured else None)
            page["playoff_bye"] = bool(
                page["playoff_alive"] and featured is not None
                and uid not in (featured.get("home_id"),
                                featured.get("away_id")))
        page["advance_label"], page["advance_hint"] = advance_info(s)
        box = filtered_inbox(s, need_team())   # api counts are unfiltered
        page.update(needs_attention=box["items"][:5],
                    inbox_total=box["total"], inbox_counts=box["counts"],
                    advance_blocked_by=[i for i in box["items"]
                                        if i.get("priority") == 0],
                    offseason_stage=(s.get("offseason") or {}).get("stage"))
        for key in ("next_game", "last_game"):
            if page.get(key):
                attach_odds(s, page[key])
        page["odds"] = (page.get("next_game") or {}).get("odds")
    elif name == "standings":
        page = api.standings_page(s)
    elif name == "roster":
        page = api.roster_table(s, need_team())
    elif name == "team":
        page = api.team_page(s, need_team())
    elif name == "player":
        if num("player_id") is None:
            raise Refusal("Which player?")
        page = api.player_page(s, num("player_id"))
        if not page.get("found"):  # practice squad is not in api's pools
            p, t, pool = find_player(s, num("player_id"))
            if p:
                page = {"found": True, "player": api._player_row(p, t),
                        "status": pool, "team": api._team_brief(t) if t else None,
                        "stats": api._stats(p), "playoff_stats": api._stats(p, "playoff_stats"),
                        "attributes": p.get("attributes"), "traits": p.get("traits") or [],
                        "season_history": p.get("season_history") or []}
    elif name == "schedule":
        if s.get("phase") in ("playoffs_ready", "playoffs"):
            engine.ensure_playoffs(s)
        page = api.schedule_page(s, week=week, team_id=num("team_id"),
                                 year=year or "current")
        attach_odds_rows(s, list(page.get("games") or [])
                         + [g for r in page.get("playoff_rounds") or []
                            for g in r.get("games") or []]
                         + list(page.get("my_team") or []))
    elif name == "leaders":
        page = api.leaders_page(s, team_id=team_id)
    elif name == "inbox":
        page = filtered_inbox(s, need_team())
        mine = need_team()
        page["conversations"] = [c for c in s.get("conversations") or []
                                 if c.get("team_id") == mine
                                 and c.get("status") not in
                                 ("expired", "dismissed")][-25:]
        page["gripes"] = conversations.active_gripes(s, team_id=mine)
        page["promises"] = [p for p in s.get("promises") or []
                            if p.get("team_id") == mine][-25:]
    elif name == "cap":
        page = api.cap_page(s, need_team())
    elif name == "draft":
        page = api.draft_page(s, year=year, team_id=team_id)
        if not page.get("prospects"):
            page["note"] = ("No draft class exists yet; past drafts and "
                            "pick ownership are below.")
        page["mocks"] = page["mock_drafts"] = mocks_latest_first(s)
        page["phase"] = s.get("phase")
        page["board"] = []
        if team_id:
            page["my_picks"] = [pick_row(s, p)
                                for p in trades.picks_for_team(s, team_id)]
            page["scouting"] = copy.deepcopy(
                (team(s, team_id).get("scouting") or {}))
            page["needs"] = scouting.draft_needs(team(s, team_id))
            if s.get("draft_class"):
                page["board"] = scouting.big_board(
                    s, team(s, team_id), s["draft_class"], limit=200)
                for row in page["board"]:
                    row["id"] = row.get("player_id")
    elif name == "history":
        page = api.history_page(s)
    elif name == "search":
        page = api.search(s, q.get("q", [""])[0])
    elif name == "show":
        page = api.weekly_show_data(s, week if week is not None
                                    else max(1, s.get("week") or 0),
                                    team_id=team_id, year=year or "current")
        page["presentation"] = presentation(s)
    elif name == "studio_show":
        page = studio_shows.episode(
            s, q.get("show", ["drive_chart"])[0],
            week=week, year=year, team_id=team_id,
            spoiler=q.get("spoiler", [""])[0] in ("1", "true", "yes"))
    elif name == "game_show":
        _kind = q.get("kind", ["pregame"])[0]
        page = (game_shows.halftime_manifest(s, num("game_id"))
                if _kind == "halftime"
                else game_shows.pregame_manifest(s, num("game_id")))
    elif name == "studio_episodes":
        page = {"found": True,
                "episodes": studio_shows.available_episodes(s)}
    elif name == "mods":
        page = dict(mods_page_data(s), found=True,
                    presentation=presentation(s),
                    note="Mods apply when a franchise is created. Enable or "
                         "disable in mods/load-order.txt, then start new.")
    elif name == "boxscore":
        page = page_boxscore(s, num("game_id"))
    elif name == "freeagents":
        page = page_freeagents(s, need_team())
    elif name == "trades":
        page = page_trades(s, need_team(), num("other_team_id"))
    elif name == "coaches":
        page = page_coaches(s, need_team())
    elif name == "injuries":
        page = page_injuries(s, need_team())
    elif name == "depth":
        page = page_depth(s, need_team())
    elif name == "playoffs":
        page = page_playoffs(s, year)
    elif name in ("power", "power_rankings"):
        page = api.power_rankings_page(s, week=week, year=year,
                                       team_id=team_id)
    elif name == "odds":
        page = page_odds(s, week)
    elif name == "gameplan":
        page = page_gameplan(s, need_team())
    elif name in ("mockdrafts", "mock_drafts", "mocks"):
        page = page_mockdrafts(s, team_id)
    elif name == "discipline":
        page = page_discipline(s, num("team_id"))
    elif name == "offseason":
        page = page_offseason(s, need_team())
    elif name in ("draftroom", "draft_room"):
        page = page_draftroom(s, need_team())
    else:
        raise Refusal("No page called %s." % name)
    if isinstance(page, dict) and page.get("found") is False:
        raise Refusal(str(page.get("error") or "Not found."))
    return rewrite_assets(page)


# -------------------------------------------------------------------- actions
def refresh_if_possible(t):
    if hasattr(engine, "repair_team_refs"):
        engine.repair_team_refs(t)
    if not engine.picker_shortfalls(t):
        engine.refresh_team(t)


def offer_terms(body):
    """Negotiation terms from flat fields and/or an offer dict."""
    offer = body.get("offer") if isinstance(body.get("offer"), dict) else {}
    return {k: body.get(k, offer.get(k))
            for k in ("years", "aav", "total", "guaranteed",
                      "signing_bonus")}


def do_action(s, body):
    action = body.get("action")
    uid = user_team_id(s)
    if uid is None and action not in ("conversation",):
        raise Refusal("Pick your team first.")
    mine = team(s, uid) if uid else None
    pid = body.get("player_id")

    if action == "conversation":
        result = conversations.resolve_conversation(
            s, body.get("conversation_id"), body.get("option_id"),
            week=s.get("week") or 0)
        return result.get("message") or "Conversation resolved.", result
    if action == "start_conversation":
        p, t, _ = find_player(s, pid)
        if not p or t is None or t["id"] != uid:
            raise Refusal("You can only talk to your own players.")
        try:
            convo = conversations.start_conversation(s, pid, topic=body.get("topic"),
                                                     week=s.get("week") or 0)
        except ValueError:
            convo = conversations.start_conversation(
                s, pid, topic="praise_positive", week=s.get("week") or 0)
        return "Conversation opened with %s." % p["name"], convo
    if action == "cut":
        p = next((p for p in mine["roster"] if p["id"] == pid), None)
        if not p:
            raise Refusal("He is not on your roster.")
        have = len([x for x in mine["roster"] if x["position"] == p["position"]])
        need = engine.PICKER_MINIMUMS.get(p["position"], 0)
        if have - 1 < need:
            raise Refusal("Cutting %s leaves %d %s; the sim needs %d. "
                          "Sign cover first." % (p["name"], have - 1, p["position"], need))
        result = free_agency.cut_player(s, mine, p, week=s.get("week") or 0)
        refresh_if_possible(mine)
        return "%s was cut and goes on waivers." % p["name"], result
    if action == "sign":
        p = next((p for p in s.get("free_agents") or [] if p["id"] == pid), None)
        if not p:
            raise Refusal("He is not a free agent right now.")
        result = free_agency.sign_free_agent(s, mine, p, week=s.get("week") or 0)
        refresh_if_possible(mine)
        return "%s signed." % p["name"], result
    if action == "extend":
        p = next((p for p in mine["roster"] if p["id"] == pid), None)
        if not p:
            raise Refusal("He is not on your roster.")
        offer = contracts.extension_offer(p, s["year"])
        contracts.sign_extension(p, s["year"], offer=offer)
        return ("%s extended: $%.2fM over %s years."
                % (p["name"], offer["contract"].get("total", 0),
                   len([e for e in offer["contract"].get("years", []) if not e.get("void")]))), offer
    if action == "trade":
        other = team(s, body.get("other_team_id"))
        gives = {"player_ids": body.get("give_player_ids") or [],
                 "pick_ids": body.get("give_pick_ids") or []}
        gets = {"player_ids": body.get("get_player_ids") or [],
                "pick_ids": body.get("get_pick_ids") or []}
        week = s.get("week") or 0
        report = trades.evaluate_trade(s, mine, other, gives, gets, week=week)
        if not report["valid"]:
            raise Refusal("That trade is not legal: " + "; ".join(report["errors"]))
        if not report["team_b_accepts"]:
            raise Refusal("%s says no. You are offering %.0f points of value "
                          "for %.0f." % (other["name"], report["a_gives_value"],
                                         report["b_gives_value"]))
        result = trades.execute_trade(s, mine, other, gives, gets, week=week)
        for t in (mine, other):
            refresh_if_possible(t)
        return "Trade done with %s." % other["name"], result
    if action == "promote":
        p = next((p for p in mine["roster"] if p["id"] == pid), None)
        if not p:
            raise Refusal("He is not on your roster.")
        chart = page_depth(s, uid)["chart"][p["position"]]
        order = [r["id"] for r in chart]
        i = order.index(pid)
        if i == 0:
            raise Refusal("%s is already first at %s." % (p["name"], p["position"]))
        order[i - 1], order[i] = order[i], order[i - 1]
        training.set_depth_chart(mine, p["position"], order)
        refresh_if_possible(mine)
        return "%s moves up to %s%d." % (p["name"], p["position"], i), {"order": order}
    if action == "scout":
        prospect = next((p for p in s.get("draft_class") or [] if p.get("id") == pid), None)
        if not prospect:
            raise Refusal("He is not in the current draft class.")
        result = scouting.allocate_scouting(s, mine, prospect,
                                            int(body.get("points") or 3))
        return "Scouted %s." % prospect["name"], result
    # ------------------------------------------------- playtest actions
    if action == "clear_inbox":
        result = conversations.clear_inbox(
            s, uid, items=api.inbox(s, uid).get("items"))
        return "Inbox cleared.", result
    if action == "dismiss_gripe":
        result = conversations.dismiss_gripe(
            s, body.get("gripe_id", body.get("id")), team_id=uid)
        return result.get("message") or "Gripe dismissed.", result
    if action in ("dismiss_inbox", "dismiss_inbox_item"):
        result = conversations.dismiss_inbox_item(
            s, uid, item=body.get("item"), kind=body.get("kind"),
            item_id=body.get("item_id", body.get("id")))
        return result.get("message") or "Dismissed.", result
    if action in ("set_gameplan", "reset_gameplan"):
        sliders = body.get("sliders", body.get("gameplan"))
        result = training.set_user_gameplan(
            mine, None if action == "reset_gameplan" else sliders,
            reset=action == "reset_gameplan")
        result["slider_defs"] = result["options"]
        return ("Game plan back to neutral." if action == "reset_gameplan"
                else "Game plan set. It feeds your next sim."), result
    if action == "start_negotiation":
        kind = {"fa": "free_agent", "freeagent": "free_agent",
                "free_agent": "free_agent", "sign": "free_agent",
                "extend": "extension", "extension": "extension"}.get(
                    str(body.get("kind") or "").lower())
        neg = negotiations.start_negotiation(
            s, mine, pid, kind=kind, week=s.get("week") or 0)
        return neg.get("message") or "Negotiation opened.", \
            dict(neg, negotiation=copy.deepcopy(neg))
    if action in ("submit_offer", "preview_offer", "accept_counter",
                  "withdraw_negotiation"):
        nid = body.get("negotiation_id", body.get("id"))
        if action == "preview_offer":
            result = negotiations.preview_offer(s, nid, **offer_terms(body))
            return ("That offer is legal." if result.get("legal") else
                    "; ".join(result.get("errors") or ["Not legal."])), result
        if action == "withdraw_negotiation":
            neg = negotiations.withdraw_negotiation(s, nid)
            return neg.get("message") or "Negotiation ended.", \
                dict(neg, negotiation=copy.deepcopy(neg))
        result = (negotiations.accept_counter(
                      s, nid, week=s.get("week") or 0)
                  if action == "accept_counter" else
                  negotiations.submit_offer(s, nid, week=s.get("week") or 0,
                                            **offer_terms(body)))
        if result.get("verdict") == "accepted":
            refresh_if_possible(mine)
        return result.get("message") or "Offer answered.", result
    if action == "place_bet":
        game = body.get("game_key", body.get("game", body.get("key")))
        if game is None and body.get("game_id") is not None:
            game = next((g for g in s.get("games") or []
                         if g.get("id") == body["game_id"]), None)
        if game is None:
            raise Refusal("Which game? Send its game_key.")
        ticket = sportsbook.place_bet(
            s, game, body.get("market"), body.get("selection"),
            body.get("stake"), book_id=body.get("book_id"))
        return "Ticket in: %s" % ticket.get("description"), \
            {"bet": ticket, "ticket": ticket,
             "bankroll": sportsbook.bankroll(s)}
    if action in ("refill_bankroll", "refill_fake_bankroll"):
        amount = body.get("amount") or sportsbook.STARTING_BANKROLL
        result = sportsbook.refill_fake_bankroll(s, amount)
        return "Fake bankroll refilled.", {"bankroll": result}
    if action == "begin_offseason":
        engine.begin_offseason(s)
        return ("Free agency is open. The AI market has not touched it "
                "yet."), {"phase": s.get("phase"),
                          "offseason": trimmed_offseason(s)}
    if action in ("fa_wave", "advance_fa_wave"):
        result = engine.advance_fa_wave(s)
        return ("AI market wave %s done: %d signings. Your move again."
                % (result.get("wave"), len(result.get("signings") or []))), \
            dict(result, offseason=trimmed_offseason(s))
    if action in ("close_fa", "close_free_agency", "skip_fa",
                  "skip_free_agency"):
        view = (engine.skip_free_agency(s) if action.startswith("skip")
                else engine.close_free_agency(s))
        return ("Free agency closed. The draft room is open."), \
            {"phase": s.get("phase"), "offseason": trimmed_offseason(s),
             "draft": sanitised_draft(s, view, team_id=uid)}
    if action in ("draft_until_user", "sim_draft_until_user"):
        view = engine.sim_draft_until_user(s)
        made = copy.deepcopy(view.get("picks_made") or [])
        draft = sanitised_draft(s, view, team_id=uid)
        draft["picks_made"] = made
        return ("You are on the clock." if draft.get("user_on_clock") else
                "The draft slots are done; finish the draft."
                if draft.get("complete") else "AI picks simmed."), \
            {"phase": s.get("phase"), "draft": draft, "picks_made": made}
    if action in ("make_pick", "auto_pick"):
        advance_after = bool(body.get("advance"))
        result = (engine.auto_pick_user(s, advance=advance_after)
                  if action == "auto_pick" else
                  engine.make_user_pick(s, pid, advance=advance_after))
        pick = result.get("pick") or {}
        return ("Pick %s: %s, %s." % (pick.get("pick"),
                                      pick.get("player_name"),
                                      pick.get("position"))), \
            {"phase": s.get("phase"), "pick": pick,
             "draft": sanitised_draft(s, result.get("draft"), team_id=uid)}
    if action in ("skip_draft", "finish_draft"):
        draft = (engine.skip_draft(s) if action == "skip_draft" else
                 engine.finish_draft_interactive(
                     s, auto_remaining=bool(body.get("auto_remaining"))))
        engine.start_season(s)
        sportsbook.update_lines(s)
        return ("%s is ready: draft done, preseason done, schedule set."
                % s["year"]), \
            {"phase": s.get("phase"), "year": s["year"],
             "draft_picks": len((draft or {}).get("picks") or []),
             "draft": {k: copy.deepcopy((draft or {}).get(k)) for k in
                       ("year", "picks", "undrafted_signings",
                        "post_draft_cuts")},
             "offseason": trimmed_offseason(s)}
    raise Refusal("Unknown action %r." % action)


# -------------------------------------------------------------------- advance
def check_can_sim(s):
    thin = []
    for t in s["teams"]:
        for pos, (have, need) in engine.picker_shortfalls(t).items():
            thin.append("%s has %d %s, needs %d" % (t["name"], have, pos, need))
    if thin:
        raise Refusal("Cannot sim yet: " + "; ".join(thin[:4]) +
                      ". Sign a free agent or undo the move that thinned the roster.")


OFFSEASON_GUIDANCE = {
    "offseason_fa": ("Free agency is waiting on you, so nothing sims past "
                     "it. Sign who you want, run an AI wave, or close free "
                     "agency in the Offseason."),
    "offseason_draft": ("The draft is live, so nothing sims past it. Make "
                        "your picks or skip the draft in the Draft Room."),
}


def simmed(s, fn):
    """One sim with the sportsbook updated on both sides: lines open and
    re-price before, close at the last pregame number and settle fake
    bets after."""
    sportsbook.update_lines(s)
    result = fn()
    sportsbook.update_lines(s)
    return result


def advance(s, mode):
    mode = {"week": "next", "sim_week": "next", "season": "entire",
            "entire_season": "entire", "regular_season": "regular",
            "watch_week": "watch"}.get(mode, mode or "next")
    phase = s.get("phase")
    if phase in OFFSEASON_GUIDANCE:
        raise Refusal(OFFSEASON_GUIDANCE[phase])
    if mode not in ("next", "watch", "regular", "playoffs", "entire"):
        raise Refusal("Unknown advance mode %r. Use next, watch, regular, "
                      "playoffs or entire." % mode)
    if phase == "season_complete":
        if mode != "next":
            raise Refusal("The season is already complete. Begin the "
                          "offseason; it stops in free agency.")
        engine.begin_offseason(s)   # STOP: no AI market, no draft
        return {"kind": "offseason_fa", "year": s["year"], "week": 0,
                "phase": s.get("phase"), "games": [], "user_game_id": None,
                "offseason": trimmed_offseason(s),
                "message": ("Free agency is open and waiting on you. "
                            "Nothing has signed yet.")}
    if phase == "preseason" and not engine._schedule_ready(s, s["year"]):
        engine.start_season(s)
    week = s.get("week") or 0
    ready = phase == "playoffs_ready" or week >= 18

    def playoff_result(kind):
        check_can_sim(s)
        record = simmed(s, lambda: engine.finish_season(s))
        playoffs = [g for g in s["games"] if g["year"] == s["year"]
                    and g["phase"] == "playoffs"]
        return {"kind": kind, "year": s["year"], "week": 18,
                "phase": s.get("phase"),
                "games": attach_odds_rows(s, game_rows(s, playoffs)),
                "champion": record.get("champion"),
                "message": ("%s wins the Charter Final. Begin the offseason "
                            "when ready; it stops in free agency."
                            % record.get("champion"))}

    if mode == "regular":
        if ready:
            raise Refusal("The regular season is already done. The "
                          "playoffs are next.")
        check_can_sim(s)
        simmed(s, lambda: engine.sim_regular_season(s))
        games = [g for g in s["games"] if g["year"] == s["year"]
                 and g.get("week") == 18]
        return {"kind": "regular", "year": s["year"], "week": 18,
                "phase": s.get("phase"),
                "games": attach_odds_rows(s, game_rows(s, games)),
                "champion": None,
                "message": ("Regular season done, stopped before the "
                            "playoffs. Week 18 finals below.")}
    if mode == "entire":
        if ready:
            return playoff_result("entire")
        check_can_sim(s)
        record = simmed(s, lambda: engine.sim_entire_season(s))
        playoffs = [g for g in s["games"] if g["year"] == s["year"]
                    and g["phase"] == "playoffs"]
        return {"kind": "entire", "year": s["year"], "week": 18,
                "phase": s.get("phase"),
                "games": attach_odds_rows(s, game_rows(s, playoffs)),
                "champion": record.get("champion"),
                "message": ("%s wins the Charter Final. Begin the offseason "
                            "when ready; it stops in free agency."
                            % record.get("champion"))}
    if mode == "playoffs":
        # Explicit all-at-once only; the normal flow (next/watch, the
        # hub card, the primary button) sims one round at a time.
        if not ready:
            raise Refusal("The regular season is not finished yet "
                          "(week %d of 18)." % week)
        return playoff_result("playoffs")
    if ready:   # next / watch at the Cut: one round, like any week
        check_can_sim(s)
        engine.ensure_playoffs(s)
        status = engine.playoff_status(s) or {}
        round_name = status.get("round") or "Wild Card"
        uid = user_team_id(s)
        alive_before = [tid for ids in (status.get("alive") or {}).values()
                        for tid in ids]
        games = simmed(s, lambda: engine.sim_playoff_round(s))
        rows = attach_odds_rows(s, game_rows(s, games))
        mine = next((r for r in rows
                     if uid is not None
                     and uid in (r["home_id"], r["away_id"])), None)
        featured = mine or (rows[0] if rows else None)
        record = next((r for r in s.get("history") or []
                       if r.get("year") == s["year"]), {})
        champion = record.get("champion") \
            if s.get("phase") == "season_complete" else None
        bye = bool(uid in alive_before and mine is None)
        eliminated = bool(uid is not None and alive_before
                          and uid not in alive_before)
        if champion:
            message = ("%s wins the Charter Final. Begin the offseason "
                       "when ready; it stops in free agency." % champion)
        elif mode == "watch" and mine:
            message = ("%s simmed. Your game is ready to replay drive "
                       "by drive, pregame and halftime included."
                       % round_name)
        elif mode == "watch" and bye:
            message = ("%s simmed on your bye. Here is the featured "
                       "game." % round_name)
        elif mode == "watch" and eliminated:
            message = ("%s simmed. Your club is out, so here is the "
                       "featured game." % round_name)
        else:
            nxt = (engine.playoff_status(s) or {}).get("round")
            message = ("%s is final.%s" % (
                round_name,
                " %s is next." % nxt if nxt else ""))
        return {"kind": "watch" if mode == "watch" else "playoff_round",
                "year": s["year"], "week": s.get("week"),
                "phase": s.get("phase"), "round": round_name,
                "games": rows,
                "user_game_id": mine.get("id") if mine else None,
                "user_game": mine,
                "watch_game_id": featured.get("id") if featured else None,
                "bye": bye, "eliminated": eliminated,
                "champion": champion,
                "playoffs": engine.playoff_status(s),
                "message": message}
    check_can_sim(s)
    games = simmed(s, lambda: engine.sim_week(s))
    rows = attach_odds_rows(s, game_rows(s, games))
    uid = user_team_id(s)
    mine = next((r for r in rows
                 if uid is not None and uid in (r["home_id"], r["away_id"])),
                None)
    return {"kind": "watch" if mode == "watch" else "week",
            "year": s["year"], "week": s["week"], "phase": s.get("phase"),
            "games": rows,
            "user_game_id": mine.get("id") if mine else None,
            "user_game": mine, "bye": mine is None,
            "message": (("Week %d simmed. Your game is ready to replay "
                         "drive by drive." % s["week"]) if mine else
                        "Week %d simmed. Your team was on a bye."
                        % s["week"]) if mode == "watch" else None}


def safe_name(name):
    name = re.sub(r"[^A-Za-z0-9 _-]", "", str(name or "")).strip()
    if not name:
        raise Refusal("Give the save a name (letters and numbers).")
    return name[:60]


# ---------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, base, rel):
        target = (base / unquote(rel)).resolve()
        if base.resolve() not in target.parents and target != base.resolve():
            return self.send_json({"error": "Not found."}, 404)
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            return self.send_json({"error": "Not found: %s" % rel}, 404)
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type",
                         mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        try:
            if url.path == "/api/show_voices":
                return self.send_json(show_voices.status())
            if url.path == "/api/show_voice":
                q = parse_qs(url.query)
                r = show_voices.get_or_synthesize(
                    (q.get("text") or [""])[0],
                    speaker=(q.get("speaker") or [None])[0],
                    speaker_id=(q.get("speaker_id") or [None])[0],
                    voice=(q.get("voice") or [None])[0],
                    speed=(q.get("speed") or [None])[0])
                if not r:
                    return self.send_json(
                        {"error": "Voice pack unavailable.",
                         **show_voices.status()}, 503)
                body = Path(r["path"]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "private, max-age=86400")
                self.end_headers()
                self.wfile.write(body)
                return
            if url.path == "/api/meta":
                with LOCK:
                    return self.send_json(meta())
            if url.path.startswith("/api/page/"):
                with LOCK:
                    page_name = url.path[len("/api/page/"):].strip("/")
                    page = get_page(state(), page_name,
                                    parse_qs(url.query))
                    if page_name == "studio_show":
                        # Episode generation writes the story ledger
                        # (frozen episode, picks, grading); persist it
                        # now, not at the next advance.
                        SAVES.mkdir(exist_ok=True)
                        engine.save_game(state(), SAVES / "autosave.json")
                    return self.send_json(page)
            if url.path.startswith("/assets/"):
                return self.send_file(ASSETS, url.path[len("/assets/"):])
            if url.path.startswith("/modfiles/"):
                return self.send_file(MODS, url.path[len("/modfiles/"):])
            return self.send_file(UI, url.path.lstrip("/") or "index.html")
        except Refusal as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:  # keep the game up; say what broke
            self.send_json({"error": "%s: %s" % (type(exc).__name__, exc)}, 500)

    def do_POST(self):
        url = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            with LOCK:
                if url.path == "/api/new":
                    s = engine.new_franchise(
                        seed=body.get("seed"),
                        mods_dir=str(MODS) if MODS.is_dir() else None)
                    engine.start_season(s)
                    sportsbook.update_lines(s)   # opening lines, day one
                    STATE["state"] = s
                    return self.send_json(meta())
                if url.path == "/api/pick-team":
                    s = state()
                    t = team(s, body.get("team_id"))
                    game_settings.set_setting(s, "user_team_id", t["id"])
                    return self.send_json(meta())
                if url.path == "/api/advance":
                    s = state()
                    result = advance(s, body.get("mode") or "next")
                    SAVES.mkdir(exist_ok=True)
                    engine.save_game(s, SAVES / "autosave.json")
                    return self.send_json({"meta": meta(),
                                           "result": rewrite_assets(result)})
                if url.path == "/api/save":
                    SAVES.mkdir(exist_ok=True)
                    engine.save_game(state(), SAVES / (safe_name(body.get("name")) + ".json"))
                    return self.send_json(meta())
                if url.path == "/api/load":
                    path = SAVES / (safe_name(body.get("name")) + ".json")
                    if not path.is_file():
                        raise Refusal("No save called %s." % body.get("name"))
                    s = engine.load_game(path)
                    modding.ensure_mod_defaults(s)
                    # Mid-offseason (offseason_fa / offseason_draft) and
                    # season_complete saves resume exactly where they
                    # stand: start_season would refuse, and must not run.
                    if s.get("phase") in ("preseason", "in_season") and \
                            not engine._schedule_ready(s, s["year"]):
                        engine.start_season(s)
                    STATE["state"] = s
                    return self.send_json(meta())
                if url.path == "/api/action":
                    s = state()
                    try:
                        message, result = do_action(s, body)
                    except Refusal:
                        raise
                    except (ValueError, KeyError) as exc:
                        raise Refusal(str(exc).strip("'\""))
                    return self.send_json({"ok": True, "message": message,
                                           "result": rewrite_assets(
                                               copy.deepcopy(result))
                                           if isinstance(result, (dict, list)) else result,
                                           "meta": meta()})
                return self.send_json({"error": "No such endpoint."}, 404)
        except Refusal as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": "%s: %s" % (type(exc).__name__, exc)}, 500)


def main():
    parser = argparse.ArgumentParser(description="Iron Charter")
    parser.add_argument("--port", type=int, default=0,
                        help="0 = pick a free port (default; no clashes)")
    parser.add_argument("--browser", action="store_true",
                        help="open in the default browser instead of a window")
    parser.add_argument("--no-browser", action="store_true",
                        help="headless server only (testing)")
    args = parser.parse_args()
    show_voices.write_diagnostic()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    print("Iron Charter at %s" % url)
    if args.no_browser:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if not args.browser:
        try:
            import webview  # pywebview: real app window, Edge WebView2 on Windows
            webview.create_window("Iron Charter", url, width=1440, height=920,
                                  min_size=(1024, 640))
            webview.start()
            server.shutdown()
            return
        except Exception as exc:  # no WebView2 / not installed: fall back
            print("App window unavailable (%s); opening browser." % exc)
    webbrowser.open(url)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
