"""Football franchise simulator.

Austin's engine, extended 2026-12-16 with a multi-season franchise loop.
Fictional league and players. Python standard library only.
"""
import argparse
import copy
import gzip
import importlib
import inspect
import json
import os
import random
import tempfile
from contextlib import contextmanager
from pathlib import Path

from systems import (api as ui_api, attributes, awards, calibration, career,
                     coaches, coaching_effects, conversations, contracts,
                     finances, free_agency,
                     injuries, media, modding, morale, scouting, settings as game_settings,
                     tiebreakers, trades, training)
from systems import schedule as schedule_system
from systems import weather as weather_system
from systems import events as game_events

STAT_KEYS = (
    "pass_attempts", "completions", "pass_yards", "pass_tds",
    "interceptions", "carries", "rush_yards", "rush_tds", "fumbles",
    "sacks_taken", "targets", "receptions", "receiving_yards",
    "receiving_tds", "sacks", "picks", "tackles", "tfl",
    "forced_fumbles", "deflections",
    # Special teams (05-special). Only what the sim earns: every kick,
    # punt and return below is an actual simulated play, never a rate
    # applied after the fact.
    "fg_attempts", "fg_made", "fg_long", "xp_attempts", "xp_made",
    "punts", "punt_yards", "punt_net_yards", "punts_inside_20",
    "punt_touchbacks", "punt_long", "kickoffs", "kickoff_touchbacks",
    "punt_returns", "punt_return_yards", "punt_return_tds",
    "kick_returns", "kick_return_yards", "kick_return_tds",
    "safeties", "two_point_attempts", "two_point_conversions",
)

# Longs are maxima, not totals: a season/career "long" is the biggest
# single kick, and a per-game long cannot be recovered by subtracting
# the season dicts (an earlier 55-yarder would hide this game's 48).
# sim_game collects the game's own maxima in _GAME_STAT_MAXIMA and
# hands them to _stat_diff; career/awards take max(), never sum().
MAX_STAT_KEYS = ("fg_long", "punt_long")
_GAME_STAT_MAXIMA = None

CURRENT_STATS_KEY = "stats"

def empty_stats():
    return {key: 0 for key in STAT_KEYS}

@contextmanager
def stats_context(stats_key):
    """Route every stat write inside the block to stats_key."""
    global CURRENT_STATS_KEY
    if stats_key not in ("stats", "playoff_stats"):
        raise ValueError("unknown stats key: %r" % (stats_key,))
    previous = CURRENT_STATS_KEY
    CURRENT_STATS_KEY = stats_key
    try:
        yield
    finally:
        CURRENT_STATS_KEY = previous

def ensure_player_stats(player):
    """Backfill missing stat dicts/keys (old saves). Idempotent."""
    for stats_key in ("stats", "playoff_stats"):
        stats = player.setdefault(stats_key, empty_stats())
        for key in STAT_KEYS:
            stats.setdefault(key, 0)
    return player

def reset_player_stats(player):
    # clear()+update() keeps the same dict objects, so any reference
    # someone is already holding sees the reset instead of stale numbers.
    ensure_player_stats(player)
    for stats_key in ("stats", "playoff_stats"):
        player[stats_key].clear()
        player[stats_key].update(empty_stats())

def reset_season_stats(teams):
    """Zero BOTH regular and playoff stats for every rostered player.

    Called at the start of sim_season only. Never call it between the
    regular season and the playoffs, or between playoff rounds.
    Whoever archives player season stats into history must do it BEFORE
    the next year's sim_season call.
    """
    for team in teams:
        for player in team["roster"]:
            reset_player_stats(player)

_ID_COUNTERS = {
    "player": "next_player_id",
    "team": "next_team_id",
    "game": "next_game_id",
}

def _is_id(value):
    return isinstance(value, int) and not isinstance(value, bool)

def ensure_id_counters(state):
    """Fill in any missing counter, starting above IDs already present.

    Lets an older/partial save (or a state dict built by another part)
    gain counters without reissuing an ID that is already on a roster.
    Existing counters are trusted and never lowered.
    """
    if "next_player_id" not in state:
        seen = [p["id"] for t in state.get("teams", [])
                for p in t.get("roster", []) if _is_id(p.get("id"))]
        for key in ("players", "free_agents"):
            seen += [p["id"] for p in state.get(key, []) if _is_id(p.get("id"))]
        state["next_player_id"] = max(seen, default=0) + 1
    if "next_team_id" not in state:
        seen = [t["id"] for t in state.get("teams", []) if _is_id(t.get("id"))]
        state["next_team_id"] = max(seen, default=0) + 1
    if "next_game_id" not in state:
        seen = [g["id"] for g in state.get("games", []) if _is_id(g.get("id"))]
        state["next_game_id"] = max(seen, default=0) + 1
    return state

def allocate_id(state, kind):
    """Return the next permanent int ID for kind in
    {"player", "team", "game"} and advance that counter."""
    counter = _ID_COUNTERS[kind]          # KeyError on a typo, on purpose
    ensure_id_counters(state)
    new_id = state[counter]
    state[counter] = new_id + 1
    return new_id

def assign_game_id(state, game):
    """Give a game dict its permanent "id" if it does not have one.

    Call this when the schedule is CREATED, not when the game is simmed,
    so unplayed games already have a stable ID for the schedule screen,
    box-score links, and history. Re-calling it on the same game is a
    no-op, so rescheduling/re-simming never renumbers a game.
    """
    if not _is_id(game.get("id")):
        game["id"] = allocate_id(state, "game")
    return game

def make_player(state, name, position, age, overall):
    """Austin's make_player plus "id" (permanent) and "team_id".

    "team_id" starts None; refresh_team stamps it from the roster the
    player is actually on, so a trade/release only has to move the dict
    and refresh both teams (set it back to None for a free agent).
    Names stay non-unique on purpose — 20x20 name lists collide, and the
    ID is the identity.
    """
    return {
        "id": allocate_id(state, "player"),
        "team_id": None,
        "name": name,
        "position": position,
        "age": age,
        "overall": overall,
        "stats": empty_stats(),
        "playoff_stats": empty_stats(),
    }

first_names = ["Marcus", "Tyler", "DeAndre", "Caleb", "Jalen", "Trevor", "Malik", "Derek", "Andre", "Justin", "Khalil", "Ryan", "Devon", "Chris", "Trey", "Jordan", "Isaiah", "Colton", "Zaire", "Blake"]

last_names = ["Carter", "Brooks", "Hayes", "Turner", "Reed", "Coleman", "Price", "Barnes", "Ross", "Kelly", "Morgan", "Bell", "Murphy", "Bailey", "Rivera", "Cooper", "Richardson", "Cox", "Ward", "Torres"]

def make_random_player(state, position, mean):
    name = modding.random_player_name(state, first_names, last_names)
    overall = max(68, min(97, round(random.gauss(mean, 5))))
    age = random.randint(22, 34)
    return make_player(state, name, position, age, overall)

def make_rated_player(state, position, low, high, quality=0):
    name = modding.random_player_name(state, first_names, last_names)
    middle = (low + high) / 2 + quality
    overall = max(low, min(high, round(random.gauss(middle, (high - low) / 6))))
    age = max(21, min(38, round(random.gauss(27, 3))))
    return make_player(state, name, position, age, overall)

starter_slots = [
    ("QB", 80, 95), ("RB", 82, 99), ("FB", 60, 70),
    ("WR", 83, 99), ("WR", 75, 90), ("WR", 70, 85),
    ("TE", 80, 92), ("OT", 75, 92), ("OT", 75, 92),
    ("OG", 75, 92), ("OG", 75, 92), ("C", 80, 95),
    ("DT", 82, 93), ("DT", 75, 88),
    ("LEDG", 80, 99), ("REDG", 80, 99),
    ("MLB", 80, 95), ("MLB", 75, 86),
    ("FS", 78, 94), ("SS", 78, 94),
    ("CB", 82, 99), ("CB", 75, 90), ("CB", 75, 85),
    ("K", 80, 99), ("P", 75, 92),
]

backup_template = {"QB": 1, "RB": 3, "WR": 3, "TE": 2, "OT": 2, "OG": 2, "C": 1,
                   "DT": 2, "LEDG": 2, "REDG": 1, "MLB": 3, "FS": 1, "SS": 1, "CB": 3}

def make_roster(state):
    """25 starters + QB2 (70-82) + 27 backups (65-78) = 53.

    Returned in generation order; make_team/refresh_team sets depth.
    Team quality is rolled once and nudges every rating center, as before
    (clamped inside each range, so QB2 stays 70-82).
    """
    roster = []
    quality = random.gauss(0, 3)
    for position, low, high in starter_slots:
        roster.append(make_rated_player(state, position, low, high, quality))
    roster.append(make_rated_player(state, "QB", 70, 82, quality))  # QB2
    for position, count in backup_template.items():
        for _ in range(count):
            roster.append(make_rated_player(state, position, 65, 78, quality))
    return roster

POSITION_ORDER = ["QB", "RB", "FB", "WR", "TE", "OT", "OG", "C",
                  "DT", "LEDG", "REDG", "MLB", "FS", "SS", "CB", "K", "P"]

DEFENSIVE_STARTERS = {"DT": 2, "LEDG": 1, "REDG": 1, "MLB": 2,
                      "FS": 1, "SS": 1, "CB": 3}

PICKER_MINIMUMS = {"QB": 1, "RB": 2, "WR": 4, "TE": 2,
                   "DT": 2, "LEDG": 2, "REDG": 1, "MLB": 2,
                   "FS": 1, "SS": 1, "CB": 3}

def _player_available(player):
    return not (player.get("injury") or player.get("suspension") or player.get("holdout"))

def players_at(team, position):
    """Depth at a position: manual depth chart first, available men first.
    If injuries/suspensions/holdouts would leave the sim below its picker
    minimum, the least-bad unavailable men are appended as emergency cover."""
    group=[p for p in team["roster"] if p["position"]==position]
    order=(team.get("depth_chart") or {}).get(position) or []
    if order:
        rank={pid:i for i,pid in enumerate(order)}
        group=sorted(group,key=lambda p:(rank.get(p.get("id"),999),-p["overall"]))
    available=[p for p in group if _player_available(p)]
    need=PICKER_MINIMUMS.get(position,0)
    if len(available)<need:
        have={id(p) for p in available}  # identity: dict == deep-compares whole players
        available=available+[p for p in group if id(p) not in have][:need-len(available)]
    return available

def picker_shortfalls(team):
    """{position: (have, need)} for every position too thin to sim.

    Empty dict means the team is safe to sim. UI/franchise code should
    call this to block Advance with a named reason ("needs 2 LEDG, has
    1") instead of letting a picker raise IndexError.
    """
    shortfalls = {}
    for position, need in PICKER_MINIMUMS.items():
        have = len(players_at(team, position))
        if have < need:
            shortfalls[position] = (have, need)
    return shortfalls

def refresh_team(team):
    """Re-derive depth from the roster as it stands. Call after ANY roster
    or overall change: generation, signing, cut, trade, draft, aging /
    progression, injury return, and after loading a save.

    - Orders team["roster"] by football position, then overall high to
      low, so players_at() hands the pickers QB1/RB1/WR1... first. Ties
      break on the lower player ID, so depth is stable across saves and
      does not shuffle every refresh. Unknown positions are kept, after
      the known ones — nobody is ever dropped.
    - team["qb"] / team["rb"] point at the best QB / RB dicts themselves
      (same objects as in the roster, so stats land in one place).
    - team["defense"] = rounded average of the best 11 defensive starters
      (DT2 LEDG1 REDG1 MLB2 FS1 SS1 CB3), Austin's original rounding.
    - Stamps each player's "team_id".

    Raises ValueError, before mutating anything, if a position is below
    its picker minimum: a half-refreshed team with a stale qb is worse
    than a loud failure. Check picker_shortfalls(team) first when a
    roster is legitimately mid-rebuild (e.g. during free agency) and
    refresh once it is filled.

    Save/load warning: JSON cannot store the shared qb/rb references, so
    do not save them as player copies. Save the roster (and at most
    qb_id/rb_id), then call refresh_team on load to re-link the real
    dicts — otherwise QB stats accumulate on a detached copy.
    """
    shortfalls = picker_shortfalls(team)
    if shortfalls:
        detail = ", ".join(
            f"{pos} has {have}, needs {need}"
            for pos, (have, need) in sorted(shortfalls.items()))
        raise ValueError(
            f"{team.get('name', 'team')} is too thin to sim: {detail}")

    def depth_key(player):
        position = player["position"]
        if position in POSITION_ORDER:
            group = (0, POSITION_ORDER.index(position), "")
        else:
            group = (1, 0, position)
        return group + (-player["overall"], player.get("id", 0))

    if team.get("auto_depth_chart", True):
        team["roster"].sort(key=depth_key)
    # auto_depth_chart off: keep the roster/manual order as the depth order
    # (players_at still puts available men and any manual chart first).
    for player in team["roster"]:
        player["team_id"] = team.get("id")

    team["qb"] = players_at(team, "QB")[0]
    team["rb"] = players_at(team, "RB")[0]
    starters = []
    for position, count in DEFENSIVE_STARTERS.items():
        starters.extend(players_at(team, position)[:count])
    team["defense"] = round(
        sum(p["overall"] for p in starters) / len(starters))
    return team

def make_team(state, name, conference, division):
    """Team with a permanent int "id" and a refreshed 53-man roster.

    Does NOT append itself to state["teams"] — the caller's league loop
    owns that, exactly as in main.py:

        state = new_state()
        for conference, divisions in league.items():
            for division, names in divisions.items():
                for name in names:
                    state["teams"].append(
                        make_team(state, name, conference, division))

    Team IDs then run 1-32 in league order, but nothing may assume that:
    look teams up by "id", not by list position (main.py's
    teams.index(team) in make_games and own.index(team) for division
    place are the coordinator's to replace or keep deliberately).
    Record keys (wins/losses/...) stay with the season part, as before.
    """
    team = {
        "id": allocate_id(state, "team"),
        "name": name,
        "conference": conference,
        "division": division,
        "roster": make_roster(state),
    }
    return refresh_team(team)

def _cfg(state):
    return (state or {}).get("settings") or {}

_DIFFICULTY_DELTA = {"easy": 2.0, "normal": 0.0, "hard": -1.5, "expert": -3.0}

def _game_weather(state, home, away, week):
    """Deterministic conditions for one game (no RNG-stream disturbance).

    Rating-point deltas, both offences: wind/rain/snow hurt passing most.
    Disabled in settings, or no state (bare calibration sim_game calls),
    is always clear/neutral so the tuned baseline is unchanged there.
    """
    if not state or not _cfg(state).get("weather_effects_enabled", True):
        return {"condition": "clear", "pass_delta": 0.0, "run_delta": 0.0}
    rng = random.Random("weather-%s-%s-%s-%s" % (
        state.get("year"), week, home.get("id"), away.get("id")))
    roll = rng.random()
    if roll < 0.65:
        condition, p, r = "clear", 0.0, 0.0
    elif roll < 0.80:
        condition, p, r = "wind", -2.0, 0.0
    elif roll < 0.92 or (week or 0) < 12:
        condition, p, r = "rain", -1.5, -0.5
    else:
        condition, p, r = "snow", -2.5, -1.0
    return {"condition": condition, "pass_delta": p, "run_delta": r}

def _form_delta(player, cfg):
    """Morale + fatigue, in rating points, hard-bounded and settings-gated."""
    delta = 0.0
    if cfg.get("morale_effects_enabled", True):
        delta += (morale.morale_modifiers(player)["overall_delta"]
                  * cfg.get("morale_effect_strength", 1.0))
    if cfg.get("fatigue_enabled", True):
        delta -= min(1.5, max(0.0, float(player.get("fatigue", 0.0)) - 55.0) * 0.03)
    return delta

def _prepare_game_modifiers(state, home, away, week=None):
    """Install per-team _game_modifiers for one game; return (weather, old).

    Home field is +/-0.6 rating points at the 1.0 default (applied to
    offence and defence, so the matchup edge is about 1.2), difficulty
    moves only the user's team, weather moves both offences.  No state =
    neutral, preserving bare-engine calibration.
    """
    cfg = _cfg(state)
    weather = {"condition":"clear","pass_delta":0.0,"run_delta":0.0}  # real weather: systems.weather
    old = {id(t): t.get("_game_modifiers") for t in (home, away)}
    for team, is_home in ((home, True), (away, False)):
        delta = 0.0
        if state:
            delta += (0.6 if is_home else -0.6) * cfg.get("home_field_advantage", 1.0)
            if cfg.get("user_team_id") is not None and team.get("id") == cfg["user_team_id"]:
                delta += _DIFFICULTY_DELTA.get(cfg.get("difficulty", "normal"), 0.0)
        roster = team.get("roster", [])
        team["_game_modifiers"] = {
            "rating_delta": delta,
            "pass_delta": weather["pass_delta"], "run_delta": weather["run_delta"],
            "form_delta": (sum(_form_delta(x, cfg) for x in roster) / len(roster)
                           if state and roster else 0.0),
            "settings": dict(cfg) if state else
                        {"morale_effects_enabled": False, "fatigue_enabled": False},
        }
    return weather, old

def _effective_rating(team, player):
    mods = team.get("_game_modifiers") or {}
    return (player["overall"] + mods.get("rating_delta", 0.0)
            + _form_delta(player, mods.get("settings") or
                          {"morale_effects_enabled": False, "fatigue_enabled": False}))


def sim_carry(player, defense, rating=None, fx=None):
    expected = 3.9 + ((player["overall"] if rating is None else rating) - 78) * 0.06 - (defense - 85) * 0.04
    expected += weather_system.current_effects()["run_yards_delta"] + (fx or {}).get("rush_yards",0.0)
    return round(random.gauss(expected, 3.5))

def sim_pass(qb, defense, target, qb_rating=None, target_rating=None, fx=None):
    fx=fx or {}
    profiles = {"WR": (-0.04, 0.16, 9.2), "TE": (0.025, 0.08, 8.0), "RB": (0.11, 0.04, 6.2)}
    chance_bonus, explosive, mean = profiles[target["position"]]
    qb_rating = qb["overall"] if qb_rating is None else qb_rating
    target_rating = target["overall"] if target_rating is None else target_rating
    chance = 0.63 + (qb_rating - 80) * 0.004 - (defense - 85) * 0.003 + chance_bonus + (target_rating - 84) * 0.002
    int_chance = 0.024 - (qb_rating - 80) * 0.0005 + (defense - 85) * 0.0004
    _wx = weather_system.current_effects()
    chance += _wx["completion_delta"]; explosive *= _wx["explosive_multiplier"]
    mean += _wx["pass_yards_delta"]; int_chance += _wx["interception_delta"]
    chance=max(0.30,min(0.88,chance+fx.get("completion",0.0)))
    int_chance=max(0.004,min(0.060,int_chance+fx.get("interception",0.0)))
    explosive=max(0.01,min(0.40,explosive+fx.get("explosive",0.0)))
    mean+=fx.get("pass_yards",0.0)
    roll = random.random()
    if roll < int_chance:
        return {"complete": False, "yards": 0, "interception": True}
    elif roll < int_chance + chance:
        if random.random() < explosive:
            yards = random.randint(20, 45)
        else:
            yards = max(-2, round(random.gauss(mean + (target_rating - 84) * 0.05, 4.5)))
        return {"complete": True, "yards": yards, "interception": False}
    else:
        return {"complete": False, "yards": 0, "interception": False}

def pick_carrier(team):
    backs = players_at(team, "RB")[:4]
    return random.choices(backs, weights=[62, 25, 9, 4][:len(backs)])[0]

def pick_target(team):
    wrs = players_at(team, "WR")
    tes = players_at(team, "TE")
    backs = players_at(team, "RB")
    options = [wrs[0], wrs[1], wrs[2], tes[0], backs[0], wrs[3], tes[1], backs[1]]
    return random.choices(options, weights=[26, 18, 12, 15, 11, 7, 6, 5])[0]

def pick_sacker(team):
    options = [players_at(team, "LEDG")[0], players_at(team, "REDG")[0],
               players_at(team, "DT")[0], players_at(team, "DT")[1],
               players_at(team, "MLB")[0], players_at(team, "MLB")[1],
               players_at(team, "LEDG")[1], players_at(team, "FS")[0]]
    return random.choices(options, weights=[24, 24, 11, 7, 10, 6, 10, 8])[0]

def pick_interceptor(team):
    cbs = players_at(team, "CB")
    mlbs = players_at(team, "MLB")
    options = [cbs[0], cbs[1], cbs[2], players_at(team, "FS")[0],
               players_at(team, "SS")[0], mlbs[0], mlbs[1]]
    return random.choices(options, weights=[22, 18, 12, 18, 14, 10, 6])[0]

def pick_tackler(team, play_type):
    mlbs = players_at(team, "MLB")
    dts = players_at(team, "DT")
    cbs = players_at(team, "CB")
    options = [mlbs[0], mlbs[1], dts[0], dts[1], players_at(team, "LEDG")[0],
               players_at(team, "REDG")[0], players_at(team, "SS")[0],
               players_at(team, "FS")[0], cbs[0], cbs[1], cbs[2]]
    if play_type == "run":
        weights = [19, 15, 10, 8, 8, 8, 11, 8, 5, 4, 4]
    else:
        weights = [12, 8, 2, 2, 3, 3, 13, 14, 16, 14, 13]
    return random.choices(options, weights=weights)[0]

def sim_play(team, opponent, down, to_go, ball=None, fx=None):
    # ball is optional (05-special): backed up inside the 10 the call
    # sheet shrinks -- dives that cannot lose much and a quick game
    # that is hard to sack. Without it a drive starting at the 3 took
    # full dropbacks and safeties ran at triple a real league's rate;
    # with it a safety is still earned, just properly rare.
    backed_up = ball is not None and ball <= 10
    _om = opponent.get("_game_modifiers") or {}
    defense = opponent["defense"] + _om.get("rating_delta", 0.0) + _om.get("form_delta", 0.0)
    _mods = team.get("_game_modifiers") or {}
    if fx is None: fx=coaching_effects.matchup_effects(team,opponent)
    qb = team["qb"]
    rb = team["rb"]
    run_chance = 0.45 + (rb["overall"] - qb["overall"]) * 0.005
    if to_go <= 2:
        run_chance = 0.65
    elif down >= 3 and to_go >= 5:
        run_chance = 0.12
    elif down == 2 and to_go >= 10:
        run_chance = 0.25
    run_chance += (team.get("scheme") or {}).get("run_pass_lean",0.0)
    if (team.get("active_gameplan") or {}).get("opponent_id")==opponent.get("id"):
        run_chance += (team.get("gameplan_modifiers") or {}).get("run_chance_delta",0.0)
    _wx = weather_system.current_effects()
    run_chance += _wx["run_chance_delta"] + fx.get("run_chance",0.0)  # user slider
    run_chance=max(0.05,min(0.85,run_chance))
    if random.random() < run_chance:
        carrier = pick_carrier(team)
        if random.random() < max(0.002,min(0.030,0.01+fx.get("fumble",0.0))) + _wx["fumble_delta"]:
            return {"type": "run", "yards": 0, "turnover": "Fumble", "player": carrier}
        yards = sim_carry(carrier, defense, _effective_rating(team, carrier) + _mods.get("run_delta", 0.0), fx=fx)
        return {"type": "run", "yards": max(-2, yards) if backed_up else yards, "turnover": False, "player": carrier, "defender": pick_tackler(opponent, "run")}
    else:
        sack_chance = max(0.015,min(0.160,0.069 + (defense - 85) * 0.002 + fx.get("sack",0.0)))
        if backed_up:
            sack_chance *= 0.22
        if random.random() < sack_chance:
            return {"type": "sack", "yards": -random.randint(3, 10), "turnover": False, "defender": pick_sacker(opponent)}
        target = pick_target(team)
        result = sim_pass(qb, defense, target, _effective_rating(team, qb) + _mods.get("pass_delta", 0.0), _effective_rating(team, target), fx=fx)
        if result["interception"]:
            return {"type": "pass", "yards": 0, "turnover": "Interception", "player": target, "defender": pick_interceptor(opponent)}
        return {"type": "pass", "yards": result["yards"], "turnover": False, "complete": result["complete"], "player": target, "defender": pick_tackler(opponent, "pass")}

# ---------------------------------------------------------------------
# Special teams (05-special). Kickers and punters are the rostered K/P
# and their overall moves make chances, punt distance/placement and
# kickoff touchbacks; returners are a real depth player whose overall
# moves return yardage. All stat writes go through CURRENT_STATS_KEY,
# so playoff kicks land in playoff_stats like everything else.
# ---------------------------------------------------------------------

def _special_stats(player):
    return ensure_player_stats(player)[CURRENT_STATS_KEY]

def _note_stat_max(player, key, value):
    stats = _special_stats(player)
    stats[key] = max(stats.get(key, 0), value)
    if _GAME_STAT_MAXIMA is not None and player.get("id") is not None:
        mine = _GAME_STAT_MAXIMA.setdefault(str(player["id"]), {})
        mine[key] = max(mine.get(key, 0), value)

def _specialist(team, position):
    """(player, effective_overall) for the K or P who actually kicks.

    players_at() already drops the injured/suspended, and K/P are not
    picker minimums, so a hurt specialist means an emergency man: the
    other specialist first, then the quarterback, at a real penalty.
    Stats are credited to whoever kicked, which is the honest line.
    """
    group = players_at(team, position)
    if group:
        return group[0], group[0]["overall"]
    for fallback in ("P" if position == "K" else "K", "QB"):
        group = players_at(team, fallback)
        if group:
            return group[0], group[0]["overall"] - 18
    player = team["roster"][0]
    return player, player["overall"] - 18

def pick_returner(team):
    """The return man: best available depth WR/RB/CB, stable week to
    week so return stats accumulate on one player like a real job."""
    candidates = (players_at(team, "WR")[2:] + players_at(team, "RB")[1:]
                  + players_at(team, "CB")[2:])
    if not candidates:
        candidates = players_at(team, "WR") or team["roster"]
    return max(candidates, key=lambda p: (p["overall"], -p.get("id", 0)))

def _return_yards(returner, kind):
    """Return yardage before the end zone caps it. A fat tail, not a
    separate touchdown roll: a return TD happens only when the yards
    actually cover the distance to the goal line."""
    bonus = (returner["overall"] - 78) * 0.12
    roll = random.random()
    if kind == "punt":
        if roll < 0.0065:
            return random.randint(65, 100)
        if roll < 0.053:
            return random.randint(20, 45)
        return max(-3, round(random.gauss(8.0 + bonus, 4.5)))
    if roll < 0.0065:
        return random.randint(85, 105)
    if roll < 0.043:
        return random.randint(35, 62)
    return max(5, round(random.gauss(20.5 + bonus, 5.5)))

def _record_return(returner, kind, caught_at):
    """Sim and record one return from caught_at (returning team's own
    yard line). Returns (start_or_None_if_touchdown, return_yards)."""
    yards = min(_return_yards(returner, kind), 100 - caught_at)
    touchdown = caught_at + yards >= 100
    stats = _special_stats(returner)
    stats[kind + "_returns"] += 1
    stats[kind + "_return_yards"] += yards
    if touchdown:
        stats[kind + "_return_tds"] += 1
    return (None if touchdown else max(1, min(99, caught_at + yards)),
            yards)

def sim_field_goal(ball, team=None):
    """One field-goal try from ball. Returns the old result string.

    With a team (every engine call) the rostered kicker kicks it:
    distance sets the base chance on a smooth slope, his overall
    shifts it about eleven points from a weak leg to an elite one, and
    the attempt/make/long are recorded. team=None keeps the old
    league-average call working for anything that only has a spot.
    The 4th-down attempt threshold itself (ball >= 58, so 59 yards
    max) is unchanged -- coaches, not legs, own that decision here.
    """
    distance = (100 - ball) + 17
    kicker, overall = _specialist(team, "K") if team else (None, 89)
    chance = 1.0 - max(0, distance - 25) * 0.0085 + (overall - 89) * 0.006 + weather_system.field_goal_delta(distance)
    made = random.random() < max(0.05, min(0.995, chance))
    if kicker is not None:
        stats = _special_stats(kicker)
        stats["fg_attempts"] += 1
        if made:
            stats["fg_made"] += 1
            _note_stat_max(kicker, "fg_long", distance)
    return "Field goal" if made else "Missed field goal"

def _sim_extra_point(team):
    """The 33-yard kick after a touchdown. Returns (kicker, made)."""
    kicker, overall = _specialist(team, "K")
    chance = max(0.86, min(0.985, 0.945 + (overall - 89) * 0.004))
    made = random.random() < chance
    stats = _special_stats(kicker)
    stats["xp_attempts"] += 1
    stats["xp_made"] += 1 if made else 0
    return kicker, made

def _sim_two_point(team, opponent):
    """One two-point try: a pass to a real target or a carry, priced
    off the quarterback against the defense. Returns (player, made).
    Scrimmage stats are deliberately untouched -- a conversion is not
    a completion or a carry in the book either."""
    player = pick_target(team) if random.random() < 0.55 else pick_carrier(team)
    chance = (0.48 + (team["qb"]["overall"] - 84) * 0.004
              - (opponent["defense"] - 85) * 0.004)
    made = random.random() < max(0.35, min(0.62, chance))
    stats = _special_stats(player)
    stats["two_point_attempts"] += 1
    stats["two_point_conversions"] += 1 if made else 0
    return player, made

def sim_punt(team, opponent, ball):
    """Punt from ball, with the return. Returns where the opponent
    takes over: {"start", "touchdown", "player_id", "player_name",
    "return_yards", "punt_yards", ...}; start is None on a return TD.

    Gross distance is the punter's leg (about 44 yards for a weak P,
    50 for an elite one, before the field runs out). A punt that would
    reach the end zone is a placement try: better punters keep it in
    play inside the 12 more often, the rest are touchbacks to the 20.
    Net is the book number: gross minus return yards minus 20 for a
    touchback. Calibration note: the old code teleported the ball
    35-50 yards with no return; gross-minus-return here lands the
    next drive in about the same place, which is why scoring holds.
    """
    punter, overall = _specialist(team, "P")
    gross = round(random.gauss(47.5 + (overall - 84) * 0.35, 4.2))
    gross = max(30, min(66, gross))
    landing = ball + gross
    touchback = False
    if landing >= 100:
        keep = max(0.38, min(0.82, 0.60 + (overall - 84) * 0.02))
        if random.random() < keep:
            landing = max(86, min(99, 99 - int(abs(random.gauss(6, 3.5)))))
        else:
            landing, touchback = 100, True
        gross = landing - ball
    stats = _special_stats(punter)
    stats["punts"] += 1
    stats["punt_yards"] += gross
    _note_stat_max(punter, "punt_long", gross)
    out = {"start": None, "touchdown": False, "player_id": None,
           "player_name": None, "return_yards": 0, "punt_yards": gross,
           "punter_id": punter.get("id")}
    if touchback:
        stats["punt_touchbacks"] += 1
        stats["punt_net_yards"] += gross - 20
        out["start"] = 20
        return out
    caught_at = max(1, min(99, 100 - landing))
    # Deep punts are fair-caught or downed far more often than returned.
    return_chance = 0.18 if caught_at <= 10 else 0.45
    if random.random() < return_chance:
        returner = pick_returner(opponent)
        start, yards = _record_return(returner, "punt", caught_at)
        out.update(start=start, touchdown=start is None,
                   player_id=returner.get("id"),
                   player_name=returner.get("name"), return_yards=yards)
        stats["punt_net_yards"] += gross - yards
    else:
        out["start"] = caught_at
        stats["punt_net_yards"] += gross
    if out["start"] is not None and out["start"] <= 19:
        stats["punts_inside_20"] += 1
    return out

def sim_kickoff(kicking, receiving, free_kick=False):
    """Kickoff (or the free kick after a safety) and its return.

    A strong leg buys touchbacks to the 25; a weak one gets returned,
    and the average takeover stays near the old fixed 25 so the return
    game adds variance and the odd touchdown, not free field position.
    Free kicks come from deeper and are fielded in space, so the team
    that just scored the safety starts around its 35. Returns the
    same shape as sim_punt.
    """
    kicker, overall = _specialist(kicking, "K")
    stats = _special_stats(kicker)
    stats["kickoffs"] += 1
    touchback_chance = (0.10 if free_kick else
                        max(0.25, min(0.80, 0.60 + (overall - 89) * 0.025)))
    out = {"start": None, "touchdown": False, "player_id": None,
           "player_name": None, "return_yards": 0,
           "kicker_id": kicker.get("id"), "seconds": 0}
    if random.random() < touchback_chance:
        stats["kickoff_touchbacks"] += 1
        out["start"] = 25
        return out
    caught_at = random.randint(8, 18) if free_kick else random.randint(0, 6)
    returner = pick_returner(receiving)
    start, yards = _record_return(returner, "kick", max(1, caught_at))
    out.update(start=start, touchdown=start is None,
               player_id=returner.get("id"),
               player_name=returner.get("name"), return_yards=yards,
               seconds=7)   # a touchback runs no clock; a return does
    return out

def record_tackle(play, yards, touchdown):
    if not touchdown:
        play["defender"][CURRENT_STATS_KEY]["tackles"] += 1
        if yards < 0:
            play["defender"][CURRENT_STATS_KEY]["tfl"] += 1

def record_stats(team, play, ball):
    qb = team["qb"]
    # Capped at both goal lines: a safety loses only the yards to the
    # goal line, exactly as a touchdown gains only the yards to it.
    yards = max(-ball, min(play["yards"], 100 - ball))
    touchdown = ball + yards >= 100
    if play["type"] == "run":
        rb = play["player"]
        rb[CURRENT_STATS_KEY]["carries"] += 1
        if play["turnover"]:
            rb[CURRENT_STATS_KEY]["fumbles"] += 1
        else:
            rb[CURRENT_STATS_KEY]["rush_yards"] += yards
            record_tackle(play, yards, touchdown)
            if touchdown:
                rb[CURRENT_STATS_KEY]["rush_tds"] += 1
    elif play["type"] == "sack":
        qb[CURRENT_STATS_KEY]["sacks_taken"] += 1
        play["defender"][CURRENT_STATS_KEY]["sacks"] += 1
        record_tackle(play, yards, touchdown)
    else:
        receiver = play["player"]
        receiver[CURRENT_STATS_KEY]["targets"] += 1
        qb[CURRENT_STATS_KEY]["pass_attempts"] += 1
        if play["turnover"]:
            qb[CURRENT_STATS_KEY]["interceptions"] += 1
            play["defender"][CURRENT_STATS_KEY]["picks"] += 1
        elif play.get("complete"):
            qb[CURRENT_STATS_KEY]["completions"] += 1
            qb[CURRENT_STATS_KEY]["pass_yards"] += yards
            receiver[CURRENT_STATS_KEY]["receptions"] += 1
            receiver[CURRENT_STATS_KEY]["receiving_yards"] += yards
            record_tackle(play, yards, touchdown)
            if touchdown:
                qb[CURRENT_STATS_KEY]["pass_tds"] += 1
                receiver[CURRENT_STATS_KEY]["receiving_tds"] += 1

def play_time(play):
    # Snap to next snap for a running clock; snap to whistle when the
    # clock stops anyway.  Recalibrated +4s on huddle plays for four
    # quarters: quarter breaks, two-minute warnings, timeouts and a
    # clock that really stops on scores all give time back, and at the
    # old numbers the league ran 72 plays a team at 24.5 points.
    if play["turnover"]:
        return random.randint(6, 10)
    if play["type"] == "run":
        return random.randint(35, 41)
    if play["type"] == "sack" or play.get("complete"):
        return random.randint(33, 39)
    return random.randint(5, 8)

def _field_goal_drive(team, ball, clock):
    kicker, _overall = _specialist(team, "K")
    return {"result": sim_field_goal(ball, team), "ball": ball,
            "clock": clock, "distance": (100 - ball) + 17,
            "player_id": kicker.get("id"), "player_name": kicker.get("name")}

QUARTER_SECONDS = 900

def _period_half(period):
    """Derived half for a period: 1-2 -> 1, 3-4 -> 2, 5+ -> "OT"."""
    return "OT" if period >= 5 else 1 if period <= 2 else 2

def _note_two_minute_warning(game_clock, clock):
    """Record the Q2/Q4 two-minute warning the first time the clock
    reaches 2:00.  A running clock is stopped AT 120 by sim_drive's
    runoff; a play snapped just above 2:00 can end just below it, and
    the warning is then the dead ball after that play, as in the book."""
    if (game_clock and game_clock["period"] in (2, 4) and clock <= 120
            and game_clock["period"]
            not in game_clock["two_minute_warnings"]):
        game_clock["two_minute_warnings"].append(game_clock["period"])
        return True
    return False

def sim_drive(team, opponent, start, clock, fx=None, detail=game_events.DEFAULT_DETAIL,
              game_clock=None, down=1, to_go=None):
    """One drive.  With ``game_clock`` (every sim_game call) this is a
    real four-quarter drive:

    game_clock = {"period": 1-4 (5+ in overtime), "scores": [h, a],
                  "offense": 0|1, "timeouts_used": [[h1, h2], [a1, a2]],
                  "two_minute_warnings": [...]}

    It is mutated in place -- period, timeouts and warnings -- because
    a drive that is alive at the end of Q1/Q3 simply keeps going in
    Q2/Q4: same ball, same down, same distance, no kickoff, no fresh
    set of downs.  Only Q2/Q4 (and an overtime period) can end a drive
    on the clock, and only those periods get the end-of-period field
    goal, the two-minute warning and timeouts (3 per half per team).

    Clock model: a play's snap-to-whistle time is charged first, so a
    score or turnover is timestamped in the quarter it happened in and
    stops the clock; the huddle runoff of an inbounds play is charged
    after it, and that runoff is what a quarter break, the two-minute
    warning or a timeout can cut off.  Incompletions and turnovers
    have no runoff.  Late: a trailing/tied offense hurries and throws,
    a leading offense runs and drains, the trailing defense burns its
    timeouts, and a lead that can be kneeled out in Q4 is kneeled out.

    Without game_clock the old bare call still works: one period of
    whatever clock it was handed, ending "End of period" at 0:00.
    """
    if fx is None: fx=coaching_effects.matchup_effects(team,opponent)
    gc = game_clock
    ball = start
    if to_go is None:
        to_go = min(10, 100 - ball)
    offense = gc.get("offense", 0) if gc else 0
    # Scores cannot change mid-drive, so the margin is fixed here.
    margin = (gc["scores"][offense] - gc["scores"][1 - offense]) if gc else 0
    _note_two_minute_warning(gc, clock)
    log = game_events.DriveLog(detail, start, clock)

    def period():
        return gc["period"] if gc else None

    def finish(result, ball, clock, **extra):
        out = {"result": result, "ball": ball, "clock": clock,
               "period": period(), "down": down, "to_go": to_go,
               "log": log.finish(result, ball, clock)}
        out.update(extra)
        return out

    def field_goal(end_clock):
        out = _field_goal_drive(team, ball, end_clock)
        log.kick(team, out["result"], ball, down, to_go, end_clock)
        out.update(period=period(), down=down, to_go=to_go,
                   log=log.finish(out["result"], ball, end_clock))
        return out

    def timeouts_left(idx):
        return 3 - gc["timeouts_used"][idx][0 if period() <= 2 else 1]

    def use_timeout(idx):
        gc["timeouts_used"][idx][0 if period() <= 2 else 1] += 1

    def hurry(clock):
        """Is the offense in a two-minute drill at this clock?"""
        if not gc:
            return clock <= 120
        if period() == 2:
            return clock <= 120 and margin <= 14
        if period() >= 4:       # Q4 and overtime: only if it needs points
            return clock <= 120 and margin <= 0
        return False

    def charge_runoff(clock, runoff):
        """The running clock between snaps.  A quarter break and the
        two-minute warning both stop it where they fall."""
        if runoff <= 0 or clock <= 0:
            return clock
        if (gc and period() in (2, 4)
                and period() not in gc["two_minute_warnings"]
                and clock > 120 >= clock - runoff):
            _note_two_minute_warning(gc, 120)
            return 120
        clock -= runoff
        if clock <= 0:
            if gc and period() in (1, 3):
                gc["period"] += 1       # same drive, next quarter
                return QUARTER_SECONDS
            return 0
        return clock

    def maybe_timeout(clock, runoff):
        """Timeouts after an inbounds play, Q2/Q4 only.  Returns the
        runoff left (0 when one is called).  Nobody burns one the
        two-minute warning is about to give them free."""
        if not gc or runoff <= 0 or period() not in (2, 4):
            return runoff
        if (period() not in gc["two_minute_warnings"]
                and clock > 120 >= clock - runoff):
            return runoff
        if (period() == 4 and 0 < margin <= 16 and clock <= 180
                and timeouts_left(1 - offense)):
            use_timeout(1 - offense)    # trailing defense stops it
            return 0
        if (clock <= 120 and ((period() == 4 and margin <= 0)
                              or (period() == 2 and margin <= 14))
                and (clock <= 75 or clock - runoff <= 12)
                and timeouts_left(offense)):
            use_timeout(offense)        # two-minute drill
            return 0
        return runoff

    def can_kneel_out(clock, down):
        """Can Q4 be kneeled away from here, defence timeouts counted?
        Kneels on 1st-3rd down only, unless the clock dies on the
        4th-down kneel itself -- never a kneel that hands it over."""
        timeouts = timeouts_left(1 - offense)
        while down <= 3:
            clock -= 2
            if clock <= 0:
                return True
            if timeouts:
                timeouts -= 1
            else:
                clock -= 38
                if clock <= 0:
                    return True
            down += 1
        return clock <= 2

    while down <= 4 and clock > 0:
        # Victory formation: a Q4 lead that fits in the downs left.
        if (gc and period() == 4 and margin > 0 and clock <= 120
                and ball >= 3 and can_kneel_out(clock, down)):
            qb = team["qb"]
            play = {"type": "run", "yards": -1, "turnover": False,
                    "player": qb, "defender": None}
            qb[CURRENT_STATS_KEY]["carries"] += 1
            qb[CURRENT_STATS_KEY]["rush_yards"] -= 1
            clock = max(0, clock - 2)
            _note_two_minute_warning(gc, clock)
            log.play(team, play, ball, down, to_go, clock)
            ball -= 1
            down += 1
            to_go += 1
            if clock <= 0:
                return finish("End of period", ball, 0)
            if clock > 0:
                if timeouts_left(1 - offense) and margin <= 16:
                    use_timeout(1 - offense)
                else:
                    clock = charge_runoff(clock, 38)
            continue
        # End of the half/game (never a quarter break): kick it if the
        # kick can matter.  Down 4-8 late the offence heaves instead,
        # and a Q4 lead is never risked on a needless kick.
        if clock <= 10 and ball >= 58 and (not gc or period() >= 5
                                           or period() in (2, 4)):
            pointless = gc and period() >= 4 and (
                margin > 0 and period() == 4 or -8 <= margin <= -4)
            if not pointless:
                return field_goal(0)
        if down == 4:
            _a = fx.get("fourth_down", 0.0)  # user slider; 0 = the old rule exactly
            go = ((to_go <= 2 + 2*_a and ball >= 40 - 15*_a)
                  or (to_go <= 5 + 3*_a and ball >= 70 - 12*_a))
            if gc and period() == 4 and margin < 0:
                # No punting a game away, no field goal when only a
                # touchdown does it; a kick that ties is still kicked.
                go = go or (ball < 58 and (clock <= 180
                                           or (clock <= 300 and ball >= 35))) \
                     or (-8 <= margin <= -4 and clock <= 180)
            elif gc and period() >= 5 and margin < 0:
                go = go or ball < 58 or margin < -3
            elif gc and period() == 2 and clock <= 30 and ball >= 45:
                go = True       # one more shot before halftime
            if not go:
                if ball >= 58:
                    return field_goal(max(0, clock - 8))
                _c = max(0, clock - 11)
                log.kick(team, "Punt", ball, down, to_go, _c)
                return finish("Punt", ball, _c,
                              punt=sim_punt(team, opponent, ball))
        roll = random.random()
        if roll < 0.03:
            before, was_down, was_to_go = ball, down, to_go
            ball = min(99, ball + random.randint(5, 15))
            log.penalty(True, clock, before, was_down, was_to_go, ball)
            down = 1
            to_go = min(10, 100 - ball)
            continue
        elif roll < 0.08:
            yards = random.choice([5, 5, 10])
            before = ball
            ball = max(1, ball - yards)
            log.penalty(False, clock, before, down, to_go, ball)
            to_go = to_go + yards
            continue
        # Late play-calling: run it with a lead, throw it chasing one.
        play_fx = fx
        if gc and ((period() == 4 and clock <= 300 and margin)
                   or (period() == 2 and clock <= 120 and margin <= 14)):
            play_fx = dict(fx)
            lean = 0.35 if period() == 4 and margin > 0 else -0.30
            play_fx["run_chance"] = fx.get("run_chance", 0.0) + lean
        play = sim_play(team, opponent, down, to_go, ball=ball, fx=play_fx)
        record_stats(team, play, ball)
        time = play_time(play)
        if time > 10:   # huddle plays only: tempo plan / tempo scheme
            time = max(5, round(time + fx.get("play_clock_seconds", 0.0)))
        rushing = hurry(clock)
        if rushing:
            time = min(time, random.randint(12, 20))
        elif gc and period() == 4 and time > 10 and clock <= 300:
            if margin > 0:
                time += 4               # drain the play clock
            elif margin < 0:
                time = min(time, random.randint(18, 24))
        running = (not play["turnover"] and (play["type"] in ("run", "sack")
                                             or play.get("complete")))
        landed = ball + play["yards"]
        terminal = (bool(play["turnover"]) or landed >= 100 or landed <= 0
                    or (down == 4 and play["yards"] < to_go))
        # Snap to whistle first: the score/turnover belongs to the
        # quarter it happened in, and stops the clock there.
        play_seconds = min(time, 6) if running else time
        clock = max(0, clock - play_seconds)
        warned = _note_two_minute_warning(gc, clock)
        log.play(team, play, ball, down, to_go, clock)
        if not terminal:
            if clock <= 0 and gc and period() in (1, 3):
                gc["period"] += 1       # play ended the quarter; drive on
                clock = QUARTER_SECONDS
            elif running and clock > 0 and not warned:
                # A play that crosses 2:00 gets the warning at its dead
                # ball, so there is no huddle runoff after it either.
                runoff = maybe_timeout(clock, max(0, time - play_seconds))
                if rushing and clock <= 30:
                    runoff = min(runoff, max(0, clock - 8))   # spike it
                clock = charge_runoff(clock, runoff)
        if play["turnover"]:
            defender = play.get("defender") or {}
            return finish(play["turnover"], ball, clock,
                          player_id=defender.get("id"),
                          player_name=defender.get("name"))
        ball = landed
        if ball >= 100:
            scorer = play.get("player") or {}
            return finish("Touchdown", ball, clock,
                          player_id=scorer.get("id"),
                          player_name=scorer.get("name"),
                          play_type=play["type"])
        if ball <= 0:
            # Earned safety: sacked, run down or caught-and-tackled in
            # his own end zone. Penalties still stop at the 1 above
            # (half the distance), so there is no flag-only safety.
            defender = play.get("defender") or {}
            if defender:
                _special_stats(defender)["safeties"] += 1
            return finish("Safety", ball, clock,
                          player_id=defender.get("id"),
                          player_name=defender.get("name"),
                          play_type=play["type"])
        if play["yards"] >= to_go:
            down = 1
            to_go = min(10, 100 - ball)
        else:
            down = down + 1
            to_go = to_go - play["yards"]
    if down > 4:
        return finish("Turnover on downs", ball, clock)
    return finish("End of period", ball, 0)

def drive_points(result):
    """Points the OFFENSE scored on the drive itself. A touchdown is
    6 now -- the try is a real kick or conversion in sim_game, not a
    free point -- and a safety is the defense's 2, so it is 0 here."""
    if result == "Touchdown":
        return 6
    elif result == "Field goal":
        return 3
    else:
        return 0

def next_start(drive):
    """Where the next offense takes over after a non-kickoff ending.
    Punts carry their simulated landing/return spot; Touchdown/Field
    goal/Safety keep a sane fallback, but sim_game kicks off instead."""
    if drive["result"] == "Punt" and drive.get("punt"):
        return drive["punt"]["start"] or 25
    if drive["result"] in ("Touchdown", "Field goal"):
        return 25
    if drive["result"] == "Safety":
        return 35
    return max(1, min(99, 100 - drive["ball"]))

drive_counts = {}

# Fictional overtime, designed for this league (05-special):
#   * One 10:00 period, coin toss, winner receives a real kickoff.
#   * Both teams are guaranteed a possession. A defensive touchdown,
#     a safety or a punt-return touchdown on the first possession ends
#     it anyway -- the scoring team has had its chance and taken it.
#     The second possession always gets at least 4:00, even if the
#     first drive ate the clock, so the guarantee is a real drive and
#     not a 0:20 heave; if the clock ran out mid-drive, the second
#     team receives a kickoff for it.
#   * After both possessions it is sudden death for whatever clock is
#     left. Regular season: still tied when the clock dies is a tie.
#   * Playoffs: further 10:00 sudden-death periods until somebody
#     wins, the offense keeping the ball where a period caught it.
#     No whole-game re-sim, so every stat in the box score happened.
#   * Tries only when they can matter: none after a sudden-death or
#     game-winning touchdown. Down 1 after the answering touchdown,
#     teams go for two and the win.
OVERTIME_SECONDS = 600
OVERTIME_SECOND_POSSESSION_FLOOR = 240

def sim_game(home, away, playoffs=False, state=None, week=None, conditions=None, weather_effects=True, detail=game_events.DEFAULT_DETAIL):
    """Sim one game: four 15:00 quarters, then overtime if tied.
    Returns {"home", "away", "scoring_events", "quarter_scores",
    "timeouts", "two_minute_warnings", "overtime_periods", "drives",
    "drives_detail", "drives_v", "stat_maxima"} -- see _sim_game for
    the exact interface.  Events keep the old keys (team_id/type/
    points/half/clock, half "OT" in overtime) and add "quarter"
    (1-4 or "OT"; clock is seconds left IN that quarter),
    player_id/player_name plus distance/return_yards where earned.
    Event points always sum to the final score: a touchdown is 6,
    the try its own event (0 for a miss), a safety 2, returns 6."""
    global _GAME_STAT_MAXIMA
    previous_maxima = _GAME_STAT_MAXIMA
    _GAME_STAT_MAXIMA = {}
    _weather, _old_mods = _prepare_game_modifiers(state, home, away, week)
    try:
        with weather_system.active(conditions, enabled=weather_effects):
            result = _sim_game(home, away, playoffs, detail)
        result["stat_maxima"] = _GAME_STAT_MAXIMA
        result["weather"] = conditions
        return result
    finally:
        _GAME_STAT_MAXIMA = previous_maxima
        for _t in (home, away):
            if _old_mods[id(_t)] is None: _t.pop("_game_modifiers", None)
            else: _t["_game_modifiers"] = _old_mods[id(_t)]

def _sim_game(home, away, playoffs, detail):
    """Four 15:00 quarters, then the overtime above.

    A drive alive at the end of Q1/Q3 carries into Q2/Q4 inside
    sim_drive (same ball/down/distance); a score, turnover or kick as
    a quarter dies hands the next quarter to whoever was due the ball.
    Halftime is the only regulation break that changes possession: the
    team that did not receive the opening kickoff receives.

    Interface (presentation depends on it exactly):
      scoring event  "quarter": 1|2|3|4|"OT", "clock": seconds left
                     IN THAT QUARTER (0-900; overtime 0-600),
                     "half": 1|2|"OT" derived for old code
      result         "quarter_scores": {"home": [q1..q4], "away": [...]}
                     with a 5th combined-overtime element ONLY when
                     overtime was played; each list sums to the final
                     "timeouts": used counts -- home_used/away_used are
                     regulation totals, *_by_half the [1st, 2nd] split
                     (3 a half; overtime has no separate timeouts)
                     "two_minute_warnings": quarters warned, e.g. [2, 4]
                     "drives_v": 2 (drive period 1-4, overtime 5, 6...;
                     absence in an old save means v1 halves)
    """
    teams = [home, away]
    scores = [0, 0]
    quarter_points = [[0, 0, 0, 0, 0], [0, 0, 0, 0, 0]]
    events = []
    drives = []
    state = {"ot_phase": None, "ot_period": 0}  # first/second/sudden
    gc = {"period": 1, "scores": scores, "offense": 0,
          "timeouts_used": [[0, 0], [0, 0]], "two_minute_warnings": []}
    fx = [None, None]

    def event(idx, kind, points, period, clock, player_id=None,
              player_name=None, **detail):
        quarter_points[idx][min(period, 5) - 1] += points
        out = {"team_id": teams[idx].get("id"), "type": kind,
               "points": points,
               "quarter": "OT" if period >= 5 else period,
               "half": _period_half(period), "clock": clock}
        if period >= 5:
            out["overtime_period"] = state["ot_period"]
        if player_id is not None:
            out["player_id"] = player_id
            out["player_name"] = player_name
        out.update({k: v for k, v in detail.items() if v is not None})
        events.append(out)

    def touchdown(idx, kind, period, clock, player_id=None,
                  player_name=None, defensive=False, **detail):
        scores[idx] += 6
        event(idx, kind, 6, period, clock, player_id, player_name, **detail)
        phase = state["ot_phase"]
        if phase == "sudden" or (phase == "first" and defensive):
            return                      # game already won
        if phase == "second" and scores[idx] > scores[1 - idx]:
            return                      # answering score took the lead
        margin = scores[idx] - scores[1 - idx]
        late = phase is not None or (period == 4 and clock <= 600)
        # The chart, kept small: tie it, get within a field goal, make
        # it one score, or stretch 1/5 to 3/7 -- late only, plus the
        # overtime answer down 1, which goes for the win.
        if late and (margin in (-10, -8, -5, -2, 1, 5)
                     or (phase == "second" and margin == -1)):
            player, made = _sim_two_point(teams[idx], teams[1 - idx])
            scores[idx] += 2 if made else 0
            event(idx, "Two-point conversion" if made
                  else "Failed two-point conversion",
                  2 if made else 0, period, clock,
                  player.get("id"), player.get("name"))
        else:
            kicker, made = _sim_extra_point(teams[idx])
            scores[idx] += 1 if made else 0
            event(idx, "Extra point" if made else "Missed extra point",
                  1 if made else 0, period, clock,
                  kicker.get("id"), kicker.get("name"), distance=33)

    def kickoff(receiving, clock, free_kick=False):
        """One kickoff: (takeover spot or None on a return TD, clock).
        Returns run clock and touchbacks do not, as in the real book;
        that time is also what keeps the return game's extra scores
        from inflating the calibrated scoring average.  A return that
        uses up Q1/Q3 without scoring starts the drive next quarter."""
        period = gc["period"]
        result = sim_kickoff(teams[1 - receiving], teams[receiving],
                             free_kick=free_kick)
        start_clock = clock
        clock = max(0, clock - result.get("seconds", 0))
        _note_two_minute_warning(gc, clock)
        if result["touchdown"]:
            _b = list(scores)
            touchdown(receiving, "Kick return touchdown", period, clock,
                      result["player_id"], result["player_name"],
                      return_yards=result["return_yards"])
            if detail != "off":
                drives.append([period, receiving, start_clock, 25, clock,
                               100, 0, 0, "T",
                               scores[receiving] - _b[receiving], [], period])
            return None, clock
        if clock <= 0 and period in (1, 3):
            gc["period"] += 1
            clock = QUARTER_SECONDS
        return result["start"], clock

    def possession(offense, start, clock, down=1, to_go=None):
        """One drive and its immediate scoring. Returns what happens
        next: kind "drive" (next_offense at start), "kickoff"
        (next_offense receives; free_kick after a safety) or
        "period_end" (offense still has it at ball, down/to_go kept)."""
        defense = 1 - offense
        _before_scores = list(scores)
        gc["offense"] = offense
        start_period = gc["period"]
        result = sim_drive(teams[offense], teams[defense], start, clock,
                           fx=fx[offense], detail=detail, game_clock=gc,
                           down=down, to_go=to_go)
        clock = result["clock"]
        period = gc["period"]   # the quarter the drive ENDED in
        _note_two_minute_warning(gc, clock)
        drive_counts[result["result"]] = \
            drive_counts.get(result["result"], 0) + 1
        out = {"kind": "drive", "clock": clock, "next_offense": defense,
               "start": None, "free_kick": False, "defensive_score": False,
               "result": result["result"], "ball": result["ball"],
               "offense": offense, "down": result.get("down", 1),
               "to_go": result.get("to_go")}
        kind = result["result"]
        if kind == "Touchdown":
            touchdown(offense, "Touchdown", period, clock,
                      result.get("player_id"), result.get("player_name"),
                      play_type=result.get("play_type"))
            out["kind"] = "kickoff"
        elif kind == "Field goal":
            scores[offense] += 3
            event(offense, "Field goal", 3, period, clock,
                  result.get("player_id"), result.get("player_name"),
                  distance=result.get("distance"))
            out["kind"] = "kickoff"
        elif kind == "Safety":
            scores[defense] += 2
            event(defense, "Safety", 2, period, clock,
                  result.get("player_id"), result.get("player_name"),
                  play_type=result.get("play_type"))
            out.update(kind="kickoff", free_kick=True, defensive_score=True)
        elif kind == "Punt" and (result.get("punt") or {}).get("touchdown"):
            punt = result["punt"]
            touchdown(defense, "Punt return touchdown", period, clock,
                      punt["player_id"], punt["player_name"],
                      defensive=True, return_yards=punt["return_yards"])
            out.update(kind="kickoff", next_offense=offense,
                       defensive_score=True)
        elif kind in ("Interception", "Fumble") and random.random() < 0.10:
            touchdown(defense, "Defensive touchdown", period, clock,
                      result.get("player_id"), result.get("player_name"),
                      defensive=True)
            out.update(kind="kickoff", next_offense=offense,
                       defensive_score=True)
        elif kind == "End of period":
            out.update(kind="period_end", next_offense=offense,
                       start=max(1, min(99, result["ball"])))
        else:
            out["start"] = next_start(result)
        game_events.append_drive(
            drives, start_period, offense, result,
            (scores[offense] - _before_scores[offense])
            - (scores[defense] - _before_scores[defense]),
            end_period=period)
        return out

    def receive(offense, clock, free_kick=False):
        """Kick off until somebody actually takes over (return TDs
        chain: the scoring team kicks it back).  A return touchdown
        as Q1/Q3 dies is kicked off to open the next quarter; one as
        a half dies returns start None and the caller ends the half."""
        while True:
            start, clock = kickoff(offense, clock, free_kick)
            free_kick = False
            if start is not None:
                return offense, start, clock
            offense = 1 - offense
            if clock <= 0:
                if gc["period"] in (1, 3):
                    gc["period"] += 1
                    clock = QUARTER_SECONDS
                    continue
                return offense, None, clock

    receiving = random.randint(0, 1)
    fx = [coaching_effects.matchup_effects(teams[i], teams[1 - i], half=1)
          for i in (0, 1)]
    offense, start, clock = receive(receiving, QUARTER_SECONDS)
    while True:
        if start is None or clock <= 0:     # a half died on a kickoff
            if gc["period"] != 2:
                break
            gc["period"], clock = 3, QUARTER_SECONDS
            fx = [coaching_effects.matchup_effects(teams[i], teams[1 - i],
                                                   half=2) for i in (0, 1)]
            offense, start, clock = receive(1 - receiving, clock)
            continue
        out = possession(offense, start, clock)
        clock = out["clock"]
        if clock <= 0:
            if gc["period"] in (1, 3):
                # Scored/turned it over/kicked as the quarter died:
                # whoever was due the ball opens the next quarter.
                gc["period"] += 1
                clock = QUARTER_SECONDS
            elif gc["period"] == 2:
                start = None                # halftime, handled above
                continue
            else:
                break                       # end of regulation
        if out["kind"] == "kickoff":
            offense, start, clock = receive(out["next_offense"], clock,
                                            out["free_kick"])
        else:
            offense, start = out["next_offense"], out["start"]

    if scores[0] == scores[1]:
        def ot_possession(offense, clock, start=None, kick_first=False,
                          free_kick=False, down=1, to_go=None):
            if kick_first:
                start, clock = kickoff(offense, clock, free_kick)
                if start is None:       # return TD is the possession
                    return {"kind": "kickoff", "clock": clock,
                            "next_offense": 1 - offense, "start": None,
                            "free_kick": False, "defensive_score": False,
                            "result": "Kick return touchdown",
                            "ball": 100, "offense": offense,
                            "down": 1, "to_go": None}
            return possession(offense, start, clock, down=down, to_go=to_go)

        state["ot_period"] = 1
        gc["period"] = 5
        clock = OVERTIME_SECONDS
        first = random.randint(0, 1)
        state["ot_phase"] = "first"
        out = ot_possession(first, clock, kick_first=True)
        clock = out["clock"]
        if not out["defensive_score"]:
            state["ot_phase"] = "second"
            clock = max(clock, OVERTIME_SECOND_POSSESSION_FLOOR)
            if out["kind"] == "drive":
                out = ot_possession(1 - first, clock, start=out["start"])
            else:       # score, or the clock died on the first drive
                out = ot_possession(1 - first, clock, kick_first=True,
                                    free_kick=out["free_kick"])
            clock = out["clock"]
            state["ot_phase"] = "sudden"
            while scores[0] == scores[1]:
                if clock <= 0 or out["kind"] == "period_end":
                    if not playoffs:
                        break           # a regular-season tie stands
                    state["ot_period"] += 1
                    gc["period"] = 4 + state["ot_period"]
                    clock = OVERTIME_SECONDS
                    if out["kind"] == "period_end":
                        # Same ball, down and distance into the new
                        # period; a fresh drive row, an honest down.
                        out = ot_possession(out["offense"], clock,
                                            start=out["start"],
                                            down=min(4, out["down"]),
                                            to_go=out["to_go"])
                        clock = out["clock"]
                        continue
                if out["kind"] == "kickoff":
                    out = ot_possession(out["next_offense"], clock,
                                        kick_first=True,
                                        free_kick=out["free_kick"])
                else:
                    out = ot_possession(out["next_offense"], clock,
                                        start=out["start"])
                clock = out["clock"]

    played_ot = state["ot_period"] > 0
    used = gc["timeouts_used"]
    return {"home": scores[0], "away": scores[1],
            "scoring_events": events,
            "quarter_scores": {
                "home": quarter_points[0][:5 if played_ot else 4],
                "away": quarter_points[1][:5 if played_ot else 4]},
            "timeouts": {"home_used": sum(used[0]),
                         "away_used": sum(used[1]),
                         "home_by_half": list(used[0]),
                         "away_by_half": list(used[1])},
            "two_minute_warnings": list(gc["two_minute_warnings"]),
            "overtime_periods": state["ot_period"], "drives": drives,
            "drives_detail": detail, "drives_v": 2}


conferences = ("Liberty", "Union")

division_names = ["East", "North", "South", "West"]

def division_teams(teams, conference, division):
    return [t for t in teams if t["conference"] == conference and t["division"] == division]

intra_rotation = [
    {"East": "North", "North": "East", "South": "West", "West": "South"},
    {"East": "South", "South": "East", "North": "West", "West": "North"},
    {"East": "West", "West": "East", "North": "South", "South": "North"},
]

def record_key(t):
    return (t["wins"] + t["ties"] / 2, t["points_for"] - t["points_against"])

def set_initial_places(teams):
    """Seed team["place"] 0-3 from league order. Call once, at creation.

    There are no prior standings in season 1, so the order teams were built
    in (the league dict in main.py) stands in for last year's finish, which
    is exactly what the old own.index(team) did. Season 1's schedule is
    therefore identical to today's; only season 2 onward changes.
    """
    for conference in conferences:
        for division in division_names:
            group = division_teams(teams, conference, division)
            if len(group) != 4:
                raise ValueError(
                    f"{conference} {division} has {len(group)} teams, expected 4"
                )
            for place, team in enumerate(group):
                team["place"] = place

def validate_places(teams):
    """Fail loudly unless every division holds places 0, 1, 2, 3 exactly once.

    The whole formula rests on that: a duplicated or missing place has no
    valid schedule at all. Called by make_games, so a bad place can never
    reach a season.
    """
    if len(teams) != 32:
        raise ValueError(f"expected 32 teams, got {len(teams)}")
    for conference in conferences:
        for division in division_names:
            group = division_teams(teams, conference, division)
            places = [t.get("place") for t in group]
            if len(group) != 4 or set(places) != {0, 1, 2, 3}:
                raise ValueError(
                    f"{conference} {division} places are {places}, expected 0-3 once each"
                )

def team_at_place(teams, conference, division, place):
    """The team that finished `place` in that division -- by place, not index."""
    matches = [
        t for t in division_teams(teams, conference, division) if t.get("place") == place
    ]
    if len(matches) != 1:
        raise ValueError(
            f"{conference} {division} has {len(matches)} teams at place {place}, expected 1"
        )
    return matches[0]

def update_places(teams, games=None):
    """Rewrite every team["place"] from the standings that just finished.

    Uses record_key, the same order playoff_seeds uses (record, then point
    differential), so the team seeded as division winner is always the team
    that gets the first-place schedule next year. No head-to-head tiebreakers
    exist yet; when they do, both places must move to the new key together.
    An exact tie on record AND differential keeps league order, because
    sorted() is stable and division_teams preserves the teams list.

    Must run after sim_season and before the next one resets the records.
    """
    for conference in conferences:
        for division in division_names:
            group = division_teams(teams, conference, division)
            group = tiebreakers.sort_division(group,games,teams) if games else sorted(group,key=record_key,reverse=True)
            for place, team in enumerate(group):
                team["place"] = place

def team_opponents(teams, team, year):
    """17 opponents for one team in one season. Formula unchanged from main.py.

    Only two lines differ from the original: place comes from
    team["place"], and same-place opponents come from team_at_place().
    """
    conference = team["conference"]
    division = team["division"]
    own = division_teams(teams, conference, division)
    place = team["place"]
    opponents = []
    for rival in own:  # 6: division, twice each
        if rival is not team:
            opponents.extend([rival, rival])
    intra = intra_rotation[year % 3][division]
    opponents.extend(division_teams(teams, conference, intra))  # 4
    for d in division_names:  # 2: same place, other two intra divisions
        if d not in (division, intra):
            opponents.append(team_at_place(teams, conference, d, place))
    other_conference = "Union" if conference == "Liberty" else "Liberty"
    i = division_names.index(division)
    if conference == "Liberty":
        inter = division_names[(i + year) % 4]
        extra = division_names[(i + year + 2) % 4]
    else:
        inter = division_names[(i - year) % 4]
        extra = division_names[(i - year - 2) % 4]
    opponents.extend(division_teams(teams, other_conference, inter))  # 4
    opponents.append(team_at_place(teams, other_conference, extra, place))  # 17th
    return opponents

def make_games(teams, year):
    """All 272 games, each matchup once. Same output and order as main.py.

    teams.index() became an id() map: index() compares dicts by value and
    rescans the list, id() is the actual team object. Tuple order is list
    order, not home/away (see module docstring).
    """
    validate_places(teams)
    order = {id(team): number for number, team in enumerate(teams)}
    games = []
    for team in teams:
        for opponent in team_opponents(teams, team, year):
            if order[id(team)] < order[id(opponent)]:
                games.append((team, opponent))
    return games

def playoff_seeds(teams, conference):
    winners = []
    rest = []
    for division in division_names:
        group = division_teams(teams, conference, division)
        group.sort(key=record_key, reverse=True)
        winners.append(group[0])
        rest.extend(group[1:])
    winners.sort(key=record_key, reverse=True)
    rest.sort(key=record_key, reverse=True)
    return winners + rest[:3]

def _next_game_id(state):
    return allocate_id(state, "game")

def record_game(state, year, phase, round_name, home, away, score, order, week=None, player_stats=None, pregame=None):
    """Append one finished game to state["games"] and return the record.

    phase: "regular" or "playoffs". round_name: None for regular, else
    "Wild Card" / "Divisional" / "Conference Championship" /
    "Championship". score: sim_game's {"home": int, "away": int}.
    Names are snapshotted alongside ids so history still reads correctly
    if a team is ever renamed; ids are the truth, names are display.
    "conference" is set only when both teams share one (so the
    Championship and inter-conference regular games get None).
    winner_id/loser_id are None for a regular-season tie.
    "drives"/"drives_detail" are systems/events.py's compact drive rows
    ([] / None for a caller that simmed without them); decode with
    game_events.decode_game_drives, never by row index in UI code.
    """
    if score["home"] > score["away"]:
        winner, loser = home, away
    elif score["away"] > score["home"]:
        winner, loser = away, home
    else:
        winner = loser = None
    game = {
        "id": _next_game_id(state),
        "year": year,
        "phase": phase,
        "round": round_name,
        "order": order,
        "conference": (home["conference"]
                       if home["conference"] == away["conference"] else None),
        "home_id": home["id"],
        "away_id": away["id"],
        "home_name": home["name"],
        "away_name": away["name"],
        "home_score": score["home"],
        "away_score": score["away"],
        "winner_id": winner["id"] if winner is not None else None,
        "loser_id": loser["id"] if loser is not None else None,
        "week": week,
        "scoring_events": score.get("scoring_events",[]),
        "overtime_periods": score.get("overtime_periods", 0),
        "drives": score.get("drives",[]),
        "drives_detail": score.get("drives_detail"),
        "drives_v": score.get("drives_v"),
        "quarter_scores": score.get("quarter_scores"),
        "timeouts": score.get("timeouts"),
        "two_minute_warnings": score.get("two_minute_warnings"),
        "player_stats": player_stats or {},
        "pregame": pregame or {},
        "weather": score.get("weather"),
        "weather_forecast": score.get("weather_forecast"),
    }
    state.setdefault("games", []).append(game)
    return game

def games_for(state, year=None, phase=None):
    """Stored games, optionally filtered, in (year, phase, order) order."""
    found = [g for g in state.get("games", [])
             if (year is None or g["year"] == year)
             and (phase is None or g["phase"] == phase)]
    return sorted(found, key=lambda g: (g["year"], g["phase"] != "regular",
                                        g["order"]))

def get_or_create_season_record(state, year):
    for record in state.setdefault("history", []):
        if record["year"] == year:
            return record
    record = {
        "year": year,
        "standings": [],
        "seeds": {},            # conference -> [team_id, ...], index 0 = 1 seed
        "regular_game_ids": [],
        "playoff_game_ids": [],
        "champion_id": None,
        "champion_name": None,
    }
    state["history"].append(record)
    return record

def standings_snapshot(teams, games=None):
    """Final standings as plain data, division by division.

    Uses the engine's own record_key (record, then point differential),
    so the UI never re-sorts. Copies values -- later seasons resetting
    wins/points on the live team dicts cannot rewrite history.
    """
    snapshot = []
    conferences = []
    for team in teams:
        if team["conference"] not in conferences:
            conferences.append(team["conference"])
    for conference in conferences:
        for division in division_names:
            group = division_teams(teams, conference, division)
            group = tiebreakers.sort_division(group,games,teams) if games else sorted(group,key=record_key,reverse=True)
            for rank, team in enumerate(group, 1):
                snapshot.append({
                    "team_id": team["id"],
                    "name": team["name"],
                    "conference": conference,
                    "division": division,
                    "division_rank": rank,
                    "wins": team["wins"],
                    "losses": team["losses"],
                    "ties": team["ties"],
                    "points_for": team["points_for"],
                    "points_against": team["points_against"],
                    "point_differential": (team["points_for"]
                                           - team["points_against"]),
                })
    return snapshot

def _stat_snapshot(teams, key):
    return {p["id"]: dict(p[key]) for t in teams for p in t["roster"]}

def _stat_diff(teams, before, key, maxima=None):
    """Per-game lines by subtraction, except MAX_STAT_KEYS: a game's
    fg_long/punt_long comes from sim_game's own stat_maxima, because
    subtracting season maxima would report 0 (or a few yards) for a
    real kick whenever an earlier one was longer."""
    out={}
    for t in teams:
        for p in t["roster"]:
            d={k:p[key].get(k,0)-before.get(p["id"],{}).get(k,0) for k in STAT_KEYS}
            for k in MAX_STAT_KEYS:
                d[k]=(maxima or {}).get(str(p["id"]),{}).get(k,0)
            if any(d.values()):
                out[str(p["id"])]={"player_id":p["id"],"name":p["name"],"position":p["position"],"team_id":t["id"],"stats":d}
    return out

def _schedule_ready(state, year):
    sched=state.get("schedule") or []
    return bool(sched) and all(g.get("year")==year for g in sched)

def _setup_regular_season(state, teams, year, schedule_year=None):
    """Reset records/stats and build this year's schedule (stored in state,
    so mid-season saves carry it). Idempotent only via callers checking
    _schedule_ready; calling it twice would wipe a season in progress."""
    for t in teams:
        t.update(wins=0,losses=0,ties=0,points_for=0,points_against=0)
    reset_season_stats(teams); career.reset_games_played(state)
    record=get_or_create_season_record(state,year)
    pairs=make_games(teams, year if schedule_year is None else schedule_year)
    sched=schedule_system.make_schedule(teams,pairs)
    weather_system.attach_forecasts(sched,{t["id"]:t for t in teams})
    state["schedule"]=[dict(g,year=year) for g in sched]
    record["bye_weeks"]={str(k):v for k,v in schedule_system.bye_weeks(sched,teams).items()}
    state["week"]=0
    ensure_draft_class(state, year+1)  # upcoming class exists all season
    _power_rankings_snapshot(state, 0)
    return record

def sim_week(state, week=None):
    """Simulate exactly one regular-season week. state["week"] is the last
    completed week (0 before Week 1); returns that week's game records.
    Phase becomes in_season, or playoffs_ready after Week 18."""
    teams=state["teams"]; year=state["year"]
    if not _schedule_ready(state,year):
        _setup_regular_season(state,teams,year,state.get("season_index"))
    ensure_draft_class(state, year+1)  # old saves mid-season
    done=state.get("week") or 0
    if week is None: week=done+1
    if week!=done+1 or not 1<=week<=18:
        raise ValueError(f"cannot sim week {week}: last completed week is {done}")
    record=get_or_create_season_record(state,year)
    by_id={t["id"]:t for t in teams}; order=len(record.get("regular_game_ids") or [])
    cfg=state.get("settings") or {}
    for t in teams: t["auto_depth_chart"]=cfg.get("auto_depth_chart",True)
    event_detail=game_events.detail_for(state); played_games=[]
    with stats_context("stats"):
        state["week"]=week
        injuries.advance_legal_cases(state, week=week)
        week_games=[g for g in state["schedule"] if g["week"]==week]
        played=[]
        for g in week_games:
            home,away=by_id[g["home_id"]],by_id[g["away_id"]]
            for a,b in ((home,away),(away,home)):
                refresh_team(a)
                coaching_effects.ensure_gameplan(state,a,b,context=f"{year}:week:{week}")
                training.practice_plan(a,"normal",week=week,year=year)
            pregame={str(t["id"]):{"wins":t["wins"],"losses":t["losses"],"ties":t["ties"]} for t in (home,away)}
            before=_stat_snapshot([home,away],"stats")
            _wx=weather_system.realize(g.get("weather_forecast")) or weather_system.generate(home,week)
            score=sim_game(home,away,state=state,week=week,conditions=_wx,weather_effects=cfg.get("weather_effects_enabled",True),detail=event_detail)
            score["weather_forecast"]=g.get("weather_forecast")
            pstats=_stat_diff([home,away],before,"stats",score.get("stat_maxima"))
            home["points_for"]+=score["home"]; home["points_against"]+=score["away"]
            away["points_for"]+=score["away"]; away["points_against"]+=score["home"]
            if score["home"]>score["away"]: home["wins"]+=1; away["losses"]+=1
            elif score["away"]>score["home"]: away["wins"]+=1; home["losses"]+=1
            else: home["ties"]+=1; away["ties"]+=1
            game=record_game(state,year,"regular",None,home,away,score,order,week=week,player_stats=pstats,pregame=pregame)
            order+=1; record["regular_game_ids"].append(game["id"]); played.append((home,away,score)); played_games.append(game)
            for t in (home,away):
                career.record_team_game(t,players=[p for p in t["roster"] if _player_available(p)])
                training.update_fatigue(t,played_game=True,rest_days=2)
            margin=score["home"]-score["away"]
            morale.update_after_game(state,home,True if margin>0 else False if margin<0 else None,margin)
            morale.update_after_game(state,away,True if margin<0 else False if margin>0 else None,-margin)
        injuries.advance_recovery(state,week)  # heal even if new injuries are off
        if cfg.get("injuries_enabled",True):
            for home,away,_ in played:
                for t in (home,away): injuries.roll_game_injuries(state,t,week,rate_scale=cfg.get("injury_frequency",1.0),severity_scale=cfg.get("injury_severity",1.0))
        _manage_practice_squads(state,week)
        career.advance_suspensions(state); career.roll_discipline(state,week=week)
        if cfg.get("trades_enabled",True) and cfg.get("cpu_trades_enabled",True):
            trades.ai_trade_round(state,week=week,user_team_id=cfg.get("user_team_id"))
        morale.update_weekly(state,week)
        if week in (6,12,18):
            conversations.generate_gripes(state,week)
            conversations.auto_resolve_ai_conversations(state,week=week,user_team_id=cfg.get("user_team_id"))
        conversations.check_promises(state,week)
        finances.weekly_finances(state,week,[g["home_id"] for g in week_games])
        awards.weekly_awards(state,week); media.generate_weekly_news(state,week)
    state["week"]=week
    _power_rankings_snapshot(state, week)
    if week<18:
        state["phase"]="in_season"
        _mock_draft_checkpoint(state, week=week)
    if week>=18:
        record["standings"]=standings_snapshot(teams,games_for(state,year,"regular"))
        state["phase"]="playoffs_ready"
        _mock_draft_checkpoint(state, "playoffs", week=week)
        ensure_playoffs(state)  # Wild Card fixtures on the schedule
    else:
        state["phase"]="in_season"
    return played_games

def sim_season(state, teams, year, schedule_year=None):
    """Weekly regular season: real weeks/byes/home-away, per-game stats and
    scoring events, injuries, morale, gripes, trades, news, awards, finances.
    Sims every remaining week; sim_week() is the one-week version."""
    if not _schedule_ready(state,year):
        _setup_regular_season(state,teams,year,schedule_year)
    while (state.get("week") or 0)<18:
        sim_week(state)
    record=get_or_create_season_record(state,year)
    record["standings"]=standings_snapshot(teams,games_for(state,year,"regular"))
    return record

def snapshot_team_stats(teams, stats_key):
    return [(player, dict(ensure_player_stats(player)[stats_key]))
            for team in teams for player in team["roster"]]

def restore_team_stats(snapshot, stats_key):
    for player, saved in snapshot:
        player[stats_key].clear()
        player[stats_key].update(saved)

PLAYOFF_ROUNDS = (("Wild Card", 19), ("Divisional", 20),
                  ("Conference Championship", 21), ("Championship", 22))
PLAYOFF_ROUND_WEEKS = dict(PLAYOFF_ROUNDS)


def _playoff_pairings(alive, round_name):
    """Fixtures for one round from {conference: [team_id,...]} alive
    lists (seed order). Higher seed hosts; reseeding every round."""
    pairs = []
    if round_name == "Championship":
        return [(alive["Liberty"][0], alive["Union"][0])]
    for conference in ("Liberty", "Union"):
        ids = alive[conference]
        if round_name == "Wild Card":
            pairs += [(ids[1], ids[6]), (ids[2], ids[5]), (ids[3], ids[4])]
        elif round_name == "Divisional":
            pairs += [(ids[0], ids[3]), (ids[1], ids[2])]
        else:  # Conference Championship
            pairs += [(ids[0], ids[1])]
    return pairs


def _playoff_advance_alive(alive, seeds, round_name, winners):
    """Alive lists for the next round. winners: {(home,away): winner_id}
    for this round's fixtures. The 1-seed's Wild Card bye joins here."""
    if round_name == "Championship":
        return {"Liberty": [], "Union": []}
    out = {}
    for conference in ("Liberty", "Union"):
        ids = alive[conference]
        if round_name == "Wild Card":
            pairs = [(ids[1], ids[6]), (ids[2], ids[5]), (ids[3], ids[4])]
            nxt = [ids[0]] + [winners[p] for p in pairs]
        elif round_name == "Divisional":
            pairs = [(ids[0], ids[3]), (ids[1], ids[2])]
            nxt = [winners[p] for p in pairs]
        else:
            nxt = [winners[(ids[0], ids[1])]]
        rank = {tid: i for i, tid in enumerate(seeds[conference])}
        out[conference] = sorted(nxt, key=lambda tid: rank[tid])
    return out


def ensure_playoffs(state):
    """Create/refresh the playoff bracket and stamp the current round's
    fixtures onto the schedule (weeks 19-22), exactly like regular
    fixtures, so hub/schedule/odds/broadcast/gameplan all see them.
    Idempotent; reconstructs from stored playoff games, so a save from
    before round-by-round playoffs (or mid-bracket) resumes honestly.
    Returns the bracket dict, or None before Week 18 / after the Final
    has been archived."""
    year = state["year"]
    if state.get("phase") == "season_complete":
        return state.get("playoff_bracket")
    if (state.get("week") or 0) < 18:
        return None
    record = get_or_create_season_record(state, year)
    bracket = state.get("playoff_bracket")
    if not bracket or bracket.get("year") != year:
        seeds = record.get("seeds") or {}
        if not all(len(seeds.get(c) or []) == 7
                   for c in ("Liberty", "Union")):
            seeds = {c: [t["id"] for t in
                         tiebreakers.playoff_seeds_tiebroken(
                             state, c, year=year)]
                     for c in ("Liberty", "Union")}
            record["seeds"] = seeds
        bracket = {"year": year, "seeds": seeds,
                   "alive": {c: list(seeds[c]) for c in seeds},
                   "round_index": 0, "complete": False,
                   "champion_id": None}
        state["playoff_bracket"] = bracket
        # Replay any rounds already in the books (old saves / resume).
        played = {(g["round"], g["home_id"], g["away_id"]): g
                  for g in games_for(state, year, "playoffs")}
        while bracket["round_index"] < len(PLAYOFF_ROUNDS):
            round_name = PLAYOFF_ROUNDS[bracket["round_index"]][0]
            pairs = _playoff_pairings(bracket["alive"], round_name)
            if not all((round_name, h, a) in played for h, a in pairs):
                break
            winners = {(h, a): played[(round_name, h, a)]["winner_id"]
                       for h, a in pairs}
            if round_name == "Championship":
                bracket["champion_id"] = winners[pairs[0]]
                bracket["complete"] = True
            bracket["alive"] = _playoff_advance_alive(
                bracket["alive"], bracket["seeds"], round_name, winners)
            bracket["round_index"] += 1
    if bracket.get("complete"):
        return bracket
    round_name, week = PLAYOFF_ROUNDS[bracket["round_index"]]
    by_id = {t["id"]: t for t in state["teams"]}
    schedule = state.setdefault("schedule", [])
    have = {(g.get("year"), g.get("week"), g.get("home_id"),
             g.get("away_id")) for g in schedule}
    new = []
    for home_id, away_id in _playoff_pairings(bracket["alive"], round_name):
        if (year, week, home_id, away_id) in have:
            continue
        fixture = {"year": year, "week": week, "phase": "playoffs",
                   "round": round_name, "home_id": home_id,
                   "away_id": away_id,
                   "home_name": by_id[home_id]["name"],
                   "away_name": by_id[away_id]["name"]}
        schedule.append(fixture)
        new.append(fixture)
    if new:
        weather_system.attach_forecasts(new, by_id)
    return bracket


def playoff_status(state):
    """Bracket summary for UI/API, or None when no bracket is live."""
    bracket = state.get("playoff_bracket")
    if not bracket or bracket.get("year") != state.get("year"):
        return None
    idx = bracket.get("round_index") or 0
    round_name = (PLAYOFF_ROUNDS[idx][0]
                  if idx < len(PLAYOFF_ROUNDS) else None)
    return {"year": bracket["year"], "round": round_name,
            "round_index": idx,
            "week": PLAYOFF_ROUND_WEEKS.get(round_name),
            "seeds": bracket.get("seeds"), "alive": bracket.get("alive"),
            "complete": bool(bracket.get("complete")),
            "champion_id": bracket.get("champion_id")}


def play_playoff_game(state, year, round_name, home, away, order,
                      fixture=None):
    """Sim one playoff game, store it, return the winner.

    Playoff overtime runs further sudden-death periods until somebody
    wins, so the stored box score is the game that was actually played.
    The fixture (when the round was scheduled round-by-round) carries
    the forecast the hub showed; kickoff weather realizes from it,
    exactly like a regular week."""
    week = PLAYOFF_ROUND_WEEKS.get(round_name, 19)
    forecast = (fixture or {}).get("weather_forecast")
    _wx = weather_system.realize(forecast) or \
        weather_system.generate(home, week)
    cfg = state.get("settings") or {}
    for _a, _b in ((home, away), (away, home)):
        refresh_team(_a)
        coaching_effects.ensure_gameplan(
            state, _a, _b, context=f"{year}:playoffs:{round_name}")
        training.practice_plan(_a, "normal", week=week, year=year)
    pregame = {str(t["id"]): {"wins": t["wins"], "losses": t["losses"],
                              "ties": t["ties"]} for t in (home, away)}
    with stats_context("playoff_stats"):
        _before = _stat_snapshot([home, away], "playoff_stats")
        score = sim_game(home, away, playoffs=True, state=state, week=week,
                         conditions=_wx,
                         weather_effects=cfg.get(
                             "weather_effects_enabled", True),
                         detail=game_events.detail_for(state))
    if score["home"] == score["away"]:
        raise RuntimeError("playoff overtime ended tied")
    score["weather_forecast"] = forecast
    record = get_or_create_season_record(state, year)
    game = record_game(state, year, "playoffs", round_name,
                       home, away, score, order, week=week,
                       player_stats=_stat_diff(
                           [home, away], _before, "playoff_stats",
                           score.get("stat_maxima")),
                       pregame=pregame)
    for _t in (home, away):
        career.record_team_game(
            _t, playoff=True,
            players=[x for x in _t["roster"] if _player_available(x)])
    record["playoff_game_ids"].append(game["id"])
    return home if score["home"] > score["away"] else away


def sim_playoff_round(state):
    """Sim exactly one playoff round -- a playoff week, with the same
    weekly side effects a regular week gets (recovery, injuries,
    suspensions, morale, finances, news). Stops with the next round's
    fixtures on the schedule. The Charter Final archives the season.
    Returns that round's game records."""
    if (state.get("week") or 0) < 18:
        raise ValueError("the regular season is not finished yet")
    bracket = ensure_playoffs(state)
    if bracket is None or bracket.get("complete"):
        raise ValueError("the playoffs are already complete")
    year = state["year"]
    round_name, week = PLAYOFF_ROUNDS[bracket["round_index"]]
    by_id = {t["id"]: t for t in state["teams"]}
    record = get_or_create_season_record(state, year)
    order = len(record.get("playoff_game_ids") or [])
    fixtures = {(g["home_id"], g["away_id"]): g
                for g in state.get("schedule") or []
                if g.get("year") == year and g.get("week") == week
                and g.get("phase") == "playoffs"}
    cfg = state.get("settings") or {}
    for t in state["teams"]:
        t["auto_depth_chart"] = cfg.get("auto_depth_chart", True)
    injuries.advance_legal_cases(state, week=week)
    state["week"] = week
    state["phase"] = "playoffs"
    played, winners = [], {}
    for home_id, away_id in _playoff_pairings(bracket["alive"], round_name):
        home, away = by_id[home_id], by_id[away_id]
        winner = play_playoff_game(
            state, year, round_name, home, away, order,
            fixture=fixtures.get((home_id, away_id)))
        order += 1
        game = state["games"][-1]
        played.append(game)
        winners[(home_id, away_id)] = winner["id"]
        for t in (home, away):
            training.update_fatigue(t, played_game=True, rest_days=2)
        margin = game["home_score"] - game["away_score"]
        morale.update_after_game(state, home, margin > 0, abs(margin))
        morale.update_after_game(state, away, margin < 0, abs(margin))
    injuries.advance_recovery(state, week)
    if cfg.get("injuries_enabled", True):
        for game in played:
            for tid in (game["home_id"], game["away_id"]):
                injuries.roll_game_injuries(
                    state, by_id[tid], week,
                    rate_scale=cfg.get("injury_frequency", 1.0),
                    severity_scale=cfg.get("injury_severity", 1.0))
    _manage_practice_squads(state, week)
    career.advance_suspensions(state)
    career.roll_discipline(state, week=week)
    morale.update_weekly(state, week)
    conversations.check_promises(state, week)
    finances.weekly_finances(state, week,
                             [g["home_id"] for g in played])
    awards.weekly_awards(state, week)
    media.generate_weekly_news(state, week)
    _power_rankings_snapshot(state, week)
    if round_name == "Championship":
        bracket["champion_id"] = winners[
            _playoff_pairings(bracket["alive"], round_name)[0]]
        bracket["complete"] = True
        record["champion_id"] = bracket["champion_id"]
        record["champion_name"] = by_id[bracket["champion_id"]]["name"]
        # Charter Final MVP, voted from the final's own box score the
        # moment it exists (see systems/awards.py).
        awards.award_charter_final_mvp(state, year)
    bracket["alive"] = _playoff_advance_alive(
        bracket["alive"], bracket["seeds"], round_name, winners)
    bracket["round_index"] += 1
    if not bracket["complete"]:
        ensure_playoffs(state)   # next round's fixtures, on the schedule
    else:
        _archive_season(state)
    return played


def sim_playoffs(state, teams, year):
    """Both brackets + Championship, round by round; records seeds and
    champion. Headless convenience -- the game UI sims one round at a
    time via sim_playoff_round. Returns the champion team dict."""
    bracket = ensure_playoffs(state)
    while bracket is not None and not bracket.get("complete"):
        sim_playoff_round(state)
        bracket = state.get("playoff_bracket")
    by_id = {t["id"]: t for t in teams}
    return by_id[bracket["champion_id"]]


league = {
    "Liberty": {
        "East": ["Buffalo Blizzard", "Miami Sharks", "Boston Minutemen", "New York Empire"],
        "North": ["Baltimore Admirals", "Cincinnati Tigers", "Cleveland Rockers", "Pittsburgh Steelmen"],
        "South": ["Houston Chainhands", "Indianapolis Racers", "Jacksonville Leopards", "Nashville Outlaws"],
        "West": ["Denver Altitude", "Kansas City Conductors", "Las Vegas Bandits", "Los Angeles Surf"],
    },
    "Union": {
        "East": ["Dallas Cattle Barons", "New York Colossus", "Philadelphia Foundry", "Washington Sentinels"],
        "North": ["Chicago Union", "Detroit Assembly", "Green Bay Lumbermen", "Minnesota Northmen"],
        "South": ["Atlanta Firebirds", "Charlotte Crowns", "New Orleans Cottonmouths", "Tampa Marauders"],
        "West": ["Phoenix Scorpions", "Los Angeles Stars", "San Francisco Gold Rush", "Seattle Evergreens"],
    },
}

# Growth/decline retuned 2026-12-16 (fix 03, long-term drift). The old
# curve could not re-create the starter slots the league starts with: a
# typical signed rookie peaked 4-6 points below the starter he replaced,
# and decline then took 1.0-1.6/yr (plus acceleration and a cliff), so
# best-11 defense fell 85.4 -> ~80.8 by year 20 with no feedback and
# scoring drifted up. Young growth is now higher where the deficit was
# measured (defense, TE, line, specialists; WR was already stable and is
# unchanged, QB/RB only a little -- their depth, not their starters, is
# what the engine over-rewards) and decline/acceleration are ~15% gentler
# outside QB/WR (whose original decline is kept: gentler QB decline was
# measured holding QB1 ~1.5 points above the initial league in years
# 5-9), so a star stays a star for a realistic span instead of falling
# off a cliff the year after his peak. Peak ages and ceilings are untouched, as
# are sim_carry/sim_pass: Austin's scoring formulas were never the problem.
POSITION_AGING = {
    "QB":   {"peak_start": 28, "peak_end": 33, "growth": 1.60, "decline": 0.80, "accel": 0.35, "ceiling": 99},
    "RB":   {"peak_start": 26, "peak_end": 27, "growth": 2.18, "decline": 1.36, "accel": 0.59, "ceiling": 99},
    "FB":   {"peak_start": 26, "peak_end": 29, "growth": 1.10, "decline": 0.85, "accel": 0.38, "ceiling": 78},
    "WR":   {"peak_start": 27, "peak_end": 29, "growth": 1.80, "decline": 1.10, "accel": 0.50, "ceiling": 99},
    "TE":   {"peak_start": 27, "peak_end": 30, "growth": 2.00, "decline": 0.85, "accel": 0.38, "ceiling": 96},
    "OT":   {"peak_start": 27, "peak_end": 31, "growth": 1.81, "decline": 0.77, "accel": 0.34, "ceiling": 96},
    "OG":   {"peak_start": 27, "peak_end": 31, "growth": 1.81, "decline": 0.77, "accel": 0.34, "ceiling": 96},
    "C":    {"peak_start": 27, "peak_end": 32, "growth": 1.75, "decline": 0.68, "accel": 0.30, "ceiling": 97},
    "DT":   {"peak_start": 27, "peak_end": 30, "growth": 1.95, "decline": 0.85, "accel": 0.38, "ceiling": 97},
    "LEDG": {"peak_start": 27, "peak_end": 29, "growth": 2.21, "decline": 0.94, "accel": 0.42, "ceiling": 99},
    "REDG": {"peak_start": 27, "peak_end": 29, "growth": 2.21, "decline": 0.94, "accel": 0.42, "ceiling": 99},
    "MLB":  {"peak_start": 27, "peak_end": 29, "growth": 2.08, "decline": 1.02, "accel": 0.42, "ceiling": 97},
    "FS":   {"peak_start": 27, "peak_end": 29, "growth": 2.08, "decline": 0.94, "accel": 0.42, "ceiling": 97},
    "SS":   {"peak_start": 27, "peak_end": 29, "growth": 2.08, "decline": 0.94, "accel": 0.42, "ceiling": 97},
    "CB":   {"peak_start": 26, "peak_end": 28, "growth": 2.25, "decline": 1.19, "accel": 0.51, "ceiling": 99},
    "K":    {"peak_start": 28, "peak_end": 35, "growth": 1.50, "decline": 0.51, "accel": 0.21, "ceiling": 99},
    "P":    {"peak_start": 28, "peak_end": 35, "growth": 1.50, "decline": 0.51, "accel": 0.21, "ceiling": 96},
}

MIN_OVERALL = 50

MAX_GAIN = 7

MAX_LOSS = 9

def _clamp(value, low, high):
    return max(low, min(high, value))

def _adjusted_overall(player, cfg):
    """Overall read on a common scale, so a 68 FB (ceiling 78) is not
    treated as a no-talent 68 quarterback."""
    return player["overall"] + (99 - cfg["ceiling"]) * 0.7

def _expected_delta(player, cfg):
    """(mean change, spread, stage) for the player's current (new) age."""
    age = player["age"]
    overall = player["overall"]

    if age <= cfg["peak_start"]:
        # Young: biggest gains well before the peak, tapering into it.
        # age == peak_start still gets a small last step up.
        distance = cfg["peak_start"] - age
        age_factor = 0.55 + 0.18 * min(distance, 4)          # 0.55 .. 1.27
        # Current rating as a talent signal, steeper than the original
        # 0.35 + 0.030/pt (fix 03): ~0.15 at 65, ~0.65 at 75, ~0.90 at 80,
        # 1.10 at 84+. The old shallow curve is why a flat growth boost
        # inflated backups as fast as it restored starters; this one puts
        # the extra development on the men who can actually become
        # starters and leaves a 65 backup a backup.
        talent = _clamp(0.15 + (_adjusted_overall(player, cfg) - 65) * 0.050,
                        0.15, 1.10)
        # Headroom: full growth 16+ points below the ceiling, very little
        # right under it.
        headroom = _clamp((cfg["ceiling"] - overall) / 16, 0.10, 1.0)
        return cfg["growth"] * age_factor * talent * headroom, 1.5, "young"

    if age <= cfg["peak_end"]:
        # Prime: stable on average. Only the men right at the ceiling drift
        # down a little, so 97-99 is a season or two, not a decade.
        mean = -0.35 if overall >= cfg["ceiling"] - 4 else 0.0
        return mean, 0.95, "prime"

    # Old: decline that accelerates. Elite players hold on slightly better
    # (they are the ones still employed at that age); fringe players fall
    # slightly faster. The effect is kept mild so the spread does not blow up.
    years_past = age - cfg["peak_end"]
    mean = -(cfg["decline"] + cfg["accel"] * (years_past - 1))
    adjusted = _adjusted_overall(player, cfg)
    if adjusted >= 90:
        mean *= 0.85
    elif adjusted < 75:
        mean *= 1.10
    return mean, 1.25, "decline"

def progress_player(player, rng=None, calibration_state=None):
    """Age one player by a year and move his overall. Mutates the dict in
    place (so team["qb"]/team["rb"] references stay correct) and returns the
    integer overall change actually applied, after clamps."""
    rng = rng or random
    try:
        cfg = POSITION_AGING[player["position"]]
    except KeyError:
        raise ValueError("No aging curve for position %r" % (player["position"],))

    player["age"] += 1
    mean, spread, stage = _expected_delta(player, cfg)
    mean += calibration.progression_bonus(calibration_state, player, stage=stage)
    change = rng.gauss(mean, spread)

    if stage == "young":
        # Symmetric tails: a breakout winter or a stalled one. They cancel
        # in the league average but are where surprise stars/busts come from.
        roll = rng.random()
        if roll < 0.07:
            change += 2.5
        elif roll < 0.14:
            change -= 2.5
    elif stage == "decline":
        # The cliff: likelier every year past the peak, capped at 15%.
        years_past = player["age"] - cfg["peak_end"]
        if rng.random() < min(0.03 + 0.02 * (years_past - 1), 0.15):
            change -= 3.5

    settings_cfg = _cfg(calibration_state) if isinstance(calibration_state, dict) else {}
    if change > 0:
        change *= settings_cfg.get("progression_speed", 1.0)
    elif change < 0:
        # Decline-stage losses (and prime drift) are regression; a young
        # player's stalled winter is not made worse by the old-man dial.
        if stage != "young":
            change *= settings_cfg.get("regression_speed", 1.0)
    old = player["overall"]
    change = _clamp(round(change), -MAX_LOSS, MAX_GAIN)
    player["overall"] = _clamp(old + change, MIN_OVERALL, cfg["ceiling"])
    return player["overall"] - old

def age_players(teams, rng=None, calibration_state=None):
    """Age every roster and practice-squad player once (same curves).

    Returns one change record per player, for an offseason report screen:
        {"id", "name", "position", "team", "age", "old_overall",
         "new_overall", "delta"}
    ``id``/``team`` are None if the dicts do not carry them yet. Nothing is
    removed, retired, re-sorted, or recomputed here; the caller refreshes
    depth charts and team["defense"] afterwards.
    """
    rng = rng or random
    changes = []
    for team in teams:
        for player in list(team["roster"]) + list(team.get("practice_squad", [])):
            old = player["overall"]
            delta = progress_player(player, rng, calibration_state)
            changes.append({
                "id": player.get("id"),
                "name": player["name"],
                "position": player["position"],
                "team": team.get("name"),
                "age": player["age"],
                "old_overall": old,
                "new_overall": player["overall"],
                "delta": delta,
                "roster_status": player.get("roster_status", "roster"),
            })
    return changes

ROSTER_TEMPLATE = {
    "QB": 3, "RB": 4, "FB": 1, "WR": 6, "TE": 3,
    "OT": 4, "OG": 4, "C": 2,
    "DT": 4, "LEDG": 3, "REDG": 2, "MLB": 5,
    "FS": 2, "SS": 2, "CB": 6,
    "K": 1, "P": 1,
}

STARTER_COUNTS = {
    "QB": 1, "RB": 1, "FB": 1, "WR": 3, "TE": 1,
    "OT": 2, "OG": 2, "C": 1,
    "DT": 2, "LEDG": 1, "REDG": 1, "MLB": 2,
    "FS": 1, "SS": 1, "CB": 3,
    "K": 1, "P": 1,
}

DRAFT_ROUNDS = 7

SPECIALIST_EARLIEST_ROUND = 4

RETIREMENT_START_AGE = {
    "QB": 33, "RB": 27, "FB": 29, "WR": 30, "TE": 30,
    "OT": 31, "OG": 31, "C": 31,
    "DT": 30, "LEDG": 30, "REDG": 30, "MLB": 29,
    "FS": 29, "SS": 29, "CB": 29,
    "K": 35, "P": 34,
}

# Draft pipeline retuned 2026-12-16 (fix 03). Two structural faults, not
# just "rookies too weak":
# 1. The 320-man class was barely bigger than annual vacancies (5 draft
#    cuts a team = 160, plus retirements free agency could not refill), so
#    nearly everyone was signed and there was almost no selection; scarce
#    spots were worst (14 REDG and 12 FS a year for 32 starting jobs each).
#    The class is now 420, weighted to the positions that were hollowing
#    out, so teams draft the top of a pool again. WR stays 36 and the QB
#    pool/ratings stay near-original: they were already near steady
#    state, and boosting them only lifts scoring.
# 2. One narrow gaussian per position (sd 4.0-4.5, cap 83-86) has no elite
#    tail to select FROM. Means move only 0-1 points (RB/K/P excepted:
#    backs enter ready, and a 74-mean kicker pool cannot replace an 89.8
#    average starter), but sd widens to 5.0-5.5 and caps rise ~3, so the
#    top of the class can become the 89-90 edge/CB the initial slots have
#    while the median prospect is unchanged. No rookie is minted a star:
#    a 3-sigma cap hit is rare, and the best CB in a typical class is ~83.
DRAFT_CLASS_COUNTS = {
    "QB": 16, "RB": 30, "FB": 8, "WR": 36, "TE": 24,
    "OT": 32, "OG": 32, "C": 18,
    "DT": 34, "LEDG": 26, "REDG": 22, "MLB": 36,
    "FS": 20, "SS": 20, "CB": 46,
    "K": 10, "P": 10,
}

ROOKIE_RATINGS = {
    "QB": (72, 4.5, 62, 86), "RB": (74, 5.0, 64, 88), "FB": (64, 3.0, 58, 72),
    "WR": (72, 4.5, 62, 86), "TE": (70, 5.0, 60, 86),
    "OT": (72, 5.0, 61, 87), "OG": (72, 5.0, 61, 86), "C": (72, 5.0, 61, 86),
    "DT": (72, 5.0, 61, 87), "LEDG": (73, 5.5, 62, 89), "REDG": (73, 5.5, 62, 89),
    "MLB": (72, 5.0, 61, 87), "FS": (72, 5.0, 61, 87), "SS": (72, 5.0, 61, 87),
    "CB": (72, 5.5, 62, 89), "K": (79, 5.0, 65, 91), "P": (76, 5.0, 64, 90),
}

POSITION_VALUE = {
    "QB": 7, "RB": 0, "FB": -6, "WR": 2, "TE": 0,
    "OT": 3, "OG": 1, "C": 1,
    "DT": 2, "LEDG": 3, "REDG": 3, "MLB": 1,
    "FS": 1, "SS": 1, "CB": 3,
    "K": -7, "P": -7,
}

_YOUNG = [(21, 25), (22, 42), (23, 24), (24, 8), (25, 1)]

_STANDARD = [(21, 15), (22, 40), (23, 30), (24, 12), (25, 3)]

_OLDER = [(21, 6), (22, 34), (23, 36), (24, 18), (25, 6)]

ROOKIE_AGES = {
    "QB": _OLDER, "RB": _YOUNG, "FB": _STANDARD, "WR": _YOUNG, "TE": _STANDARD,
    "OT": _OLDER, "OG": _OLDER, "C": _OLDER,
    "DT": _STANDARD, "LEDG": _STANDARD, "REDG": _STANDARD, "MLB": _STANDARD,
    "FS": _STANDARD, "SS": _STANDARD, "CB": _YOUNG,
    "K": _OLDER, "P": _OLDER,
}

FIRST_NAMES = [
    "Marcus", "Tyler", "DeAndre", "Caleb", "Jalen", "Trevor", "Malik", "Derek",
    "Andre", "Justin", "Khalil", "Ryan", "Devon", "Chris", "Trey", "Jordan",
    "Isaiah", "Colton", "Zaire", "Blake", "Aaron", "Bryce", "Camden", "Darius",
    "Elijah", "Garrett", "Hassan", "Ivan", "Jonah", "Kaden", "Lamar", "Micah",
    "Nolan", "Omar", "Preston", "Quentin", "Rashad", "Silas", "Terrence",
    "Victor", "Wesley", "Xavier", "Yusuf", "Zachary", "Amari", "Bennett",
    "Desmond", "Emmett",
]

LAST_NAMES = [
    "Carter", "Brooks", "Hayes", "Turner", "Reed", "Coleman", "Price", "Barnes",
    "Ross", "Kelly", "Morgan", "Bell", "Murphy", "Bailey", "Rivera", "Cooper",
    "Richardson", "Cox", "Ward", "Torres", "Abbott", "Brennan", "Calloway",
    "Delaney", "Ellison", "Frost", "Granger", "Holloway", "Ingram", "Jennings",
    "Kowalski", "Lawson", "Mercer", "Novak", "Okafor", "Pruitt", "Quarles",
    "Rutledge", "Serrano", "Tanner", "Upton", "Vance", "Whitaker", "Yates",
    "Zielinski", "Ashford", "Boone", "Crane",
]

def next_player_id(state):
    """Return the next permanent player ID and advance state['next_player_id'].

    The one and only ID allocator in this module -- see the file docstring.
    """
    if state.get("next_player_id") is None:
        used = []
        for team in state.get("teams", []):
            used.extend(p.get("id") for p in team.get("roster", []))
        used.extend(p.get("id") for p in state.get("retired", []))
        ints = [i for i in used if isinstance(i, int)]
        state["next_player_id"] = max(ints, default=0) + 1
    player_id = state["next_player_id"]
    state["next_player_id"] = player_id + 1
    return player_id

def _team_id(team):
    return team.get("id", team.get("team_id"))

def _rng(rng):
    # Default to the random module itself so a globally seeded sim stays
    # reproducible; a random.Random instance works the same way.
    return random if rng is None else rng

def roster_vacancies(team):
    """{position: spots open} against the exact template; only open spots.

    Raises ValueError on an unknown position or a group over the template,
    because fixing that means cutting someone, which this module won't do.
    """
    counts = {position: 0 for position in ROSTER_TEMPLATE}
    for player in team["roster"]:
        position = player["position"]
        if position not in counts:
            raise ValueError(f"{team['name']}: unknown position {position!r}")
        counts[position] += 1
    vacancies = {}
    for position, wanted in ROSTER_TEMPLATE.items():
        if counts[position] > wanted:
            raise ValueError(
                f"{team['name']}: {counts[position]} at {position}, "
                f"template is {wanted} (needs a cut, not a draft pick)"
            )
        if counts[position] < wanted:
            vacancies[position] = wanted - counts[position]
    return vacancies

def validate_rosters(teams):
    """Raise ValueError unless every roster is exactly 53, exact counts,
    with no duplicate player IDs across the league."""
    seen_ids = set()
    for team in teams:
        vacancies = roster_vacancies(team)
        if vacancies or len(team["roster"]) != 53:
            raise ValueError(
                f"{team['name']}: {len(team['roster'])} players, "
                f"vacancies {vacancies}"
            )
        for player in team["roster"]:
            player_id = player.get("id")
            if player_id is not None:
                if player_id in seen_ids:
                    raise ValueError(f"duplicate player id {player_id!r}")
                seen_ids.add(player_id)

def retirement_probability(player):
    """Chance this player retires this offseason, 0.0-1.0.

    Age curve by position, shifted by overall: every overall point above the
    position baseline (78, but 66 for FB -- main.py rates fullbacks 60-70, so
    a 65 FB is normal, not fringe) makes a player effectively ~0.15 years
    younger, and vice versa. A small
    fringe term lets low-rated backups wash out young (there are no cuts
    yet), plus a 0.5% floor for career-ending stuff. Nobody plays forever:
    the curve caps at 95% a year and reaches it fast past the start age.
    """
    age = player["age"]
    overall = player["overall"]
    baseline = 66 if player["position"] == "FB" else 78
    effective_age = age - (overall - baseline) * 0.15
    years_past = effective_age - RETIREMENT_START_AGE[player["position"]]
    if years_past < 0:
        chance = 0.005
    else:
        # 6% at the start age, ~15% two years past, ~39% at four, ~95% at six.
        chance = 0.06 * (1.6 ** years_past)
    if overall < baseline - 6:
        chance += (baseline - 6 - overall) * 0.008
    return max(0.005, min(0.95, chance))

def process_retirements(state, year, rng=None):
    """Roll retirements for every rostered player.

    ``year`` is the upcoming season the player will NOT play. Retired players
    are removed from rosters and deep-copied into state['retired'] with
    retired_year / last_team_id / last_team_name added. Returns summary
    records (also what goes into history). Does not age anyone.
    """
    rng = _rng(rng)
    if not _cfg(state).get("retirements_enabled", True):
        return []
    frequency = _cfg(state).get("retirement_frequency", 1.0)
    retired = state.setdefault("retired", [])
    summaries = []
    for team in state["teams"]:
        staying = []
        for player in team["roster"]:
            if player.get("id") is None:  # legacy roster with no IDs yet
                player["id"] = next_player_id(state)
            if rng.random() < min(0.99, retirement_probability(player) * frequency):
                archived = copy.deepcopy(player)
                archived["retired_year"] = year
                archived["last_team_id"] = _team_id(team)
                archived["last_team_name"] = team["name"]
                retired.append(archived)
                summaries.append({
                    "player_id": player["id"], "player_name": player["name"],
                    "position": player["position"], "age": player["age"],
                    "overall": player["overall"],
                    "team_id": _team_id(team), "team_name": team["name"],
                })
            else:
                staying.append(player)
        team["roster"] = staying
    return summaries

def _make_prospect(state, position, year, rng, make_name=None, street=False):
    mean, sd, low, high = ROOKIE_RATINGS[position]
    if street:
        # Emergency fill only: clearly worse than a real prospect.
        mean, sd, low, high = mean - 7, 2.5, low - 3, 70
    overall = max(low, min(high, round(rng.gauss(mean, sd))))
    if not street:
        # 1.5/0.5 = about +/-5 overall across the class.  A literal
        # multiplier on a 72 rating would be nonsense; bounds move too.
        shift = round((_cfg(state).get("draft_class_strength", 1.0) - 1.0) * 10)
        overall = max(low + shift, min(high + shift, overall + shift))
        low, high = low + shift, high + shift
    overall = calibration.apply_draft_calibration(state, position, overall, mean, low=low, high=high, street=street)
    ages = ROOKIE_AGES[position]
    age = rng.choices([a for a, _ in ages], weights=[w for _, w in ages])[0]
    if make_name is not None:
        name = make_name(rng)
    else:
        name = modding.random_player_name(state, FIRST_NAMES, LAST_NAMES, rng)
    return {
        "id": next_player_id(state),
        "name": name,
        "position": position,
        "age": age,
        "overall": overall,
        "team_id": None,
        "stats": empty_stats(),
        "playoff_stats": empty_stats(),
        "rookie_year": year,
    }

def generate_draft_class(state, year, rng=None, make_name=None):
    """One independent rookie class (420 prospects), best-first per position
    is NOT assumed anywhere -- pick logic searches the pool.

    ``make_name`` is an optional callable(rng) -> str for a shared name
    generator. No potential, no scouting fields: overall is the truth.
    """
    rng = _rng(rng)
    prospects = []
    for position, count in DRAFT_CLASS_COUNTS.items():
        for _ in range(count):
            prospects.append(_make_prospect(state, position, year, rng, make_name))
    return prospects

def draft_order(teams):
    """Worst to best: wins + ties/2, then point differential, then points
    for, then name so ties are deterministic. No playoff adjustment yet --
    pass order= to run_draft when that exists."""
    return sorted(
        teams,
        key=lambda t: (
            t.get("wins", 0) + t.get("ties", 0) / 2,
            t.get("points_for", 0) - t.get("points_against", 0),
            t.get("points_for", 0),
            t["name"],
        ),
    )

def _best_available(pool, position):
    candidates = [p for p in pool if p["position"] == position]
    return max(candidates, key=lambda p: p["overall"]) if candidates else None

def _open_positions(team):
    """Vacancies against the template, WITHOUT raising on an over-full
    group -- mid-draft a team that just used an extra pick legitimately
    has both."""
    counts = {position: 0 for position in ROSTER_TEMPLATE}
    for player in team["roster"]:
        if player["position"] in counts:
            counts[player["position"]] += 1
    return {position: wanted - counts[position]
            for position, wanted in ROSTER_TEMPLATE.items()
            if counts[position] < wanted}

def _choose_prospect(team, pool, rng, round_number=None, rating_of=None, year=None):
    """Best need-based pick for one vacancy, or None if the pool has nobody
    at any vacant position. Score = overall + positional value + starter
    hole (+4) / thin depth (+1) + weakness of the current group + noise."""
    best = None
    best_score = None
    for position in _open_positions(team):
        if (round_number is not None and round_number < SPECIALIST_EARLIEST_ROUND
                and position in ("FB", "K", "P")):
            continue
        if rating_of is None:
            prospect = _best_available(pool, position)
        else:
            candidates = [x for x in pool if x["position"] == position]
            prospect = max(candidates, key=lambda x: rating_of(team, x)) if candidates else None
        if prospect is None:
            continue
        incumbents = players_at(team, position)
        score = (rating_of(team, prospect) if rating_of else prospect["overall"]) + POSITION_VALUE[position]
        if len(incumbents) < STARTER_COUNTS[position]:
            score += 4
        elif len(incumbents) == STARTER_COUNTS[position]:
            score += 1
        if incumbents:
            best_incumbent = max(p["overall"] for p in incumbents)
            score += max(0.0, min(3.0, (80 - best_incumbent) * 0.2))
            starters = sorted(incumbents, key=lambda p: -p["overall"])[:STARTER_COUNTS[position]]
            oldest = max(p.get("age", 0) for p in starters)
            if oldest >= 30:  # succession plan, not just today's hole
                score += min(2.0, (oldest - 29) * 0.5)
            if year is not None and any(
                    p.get("contract") and contracts.years_remaining(p, year) <= 1
                    for p in starters):
                score += 1.0  # starter in a walk year
        score += rng.uniform(-1.0, 1.0)
        if best_score is None or score > best_score:
            best, best_score = prospect, score
    return best

def _sign(team, player, year, source, round_number=None, pick_number=None):
    player["acquired"] = {
        "year": year, "source": source,
        "round": round_number, "pick": pick_number,
        "team_id": _team_id(team), "team_name": team["name"],
    }
    team["roster"].append(player)
    return {
        "round": round_number, "pick": pick_number, "source": source,
        "team_id": _team_id(team), "team_name": team["name"],
        "player_id": player["id"], "player_name": player["name"],
        "position": player["position"], "age": player["age"],
        "overall": player["overall"],
    }

def _record_history(state, record):
    state.setdefault("drafts", []).append(record)

def _call_flexible(fn, values):
    """Call a sibling-system function with whichever named args it takes.

    mock_drafts / negotiations / power_rankings / smart scouting were
    built concurrently; this keeps main.py working against their real
    signatures without guessing positional order.  Required params we
    have no value for raise TypeError naturally."""
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**values)
    return fn(**{k: v for k, v in values.items() if k in params})

def _optional_system(name):
    try:
        return importlib.import_module("systems." + name)
    except ImportError:
        return None

def _scout_rating_of(state):
    """Composite scouted value (never the hidden truth), cached per draft.

    Estimated overall + a share of the potential gap - bust risk - a
    little for an older prospect.  None when scouting is off/absent, in
    which case pick logic reads overall as it always did."""
    if state is None or state.get("settings") is None \
            or not _cfg(state).get("scouting_enabled", True):
        return None
    cache = {}
    def rating_of(team, prospect):
        key = (team.get("id"), prospect.get("id"))
        if key not in cache:
            r = scouting.scout_report(state, team, prospect)
            cache[key] = (r["estimated_overall"]
                          + (r["estimated_potential"] - r["estimated_overall"]) * 0.18
                          - r["bust_risk_estimate"] * 2.0
                          - max(0, prospect.get("age", 22) - 22) * 0.3)
        return cache[key]
    rating_of.cache = cache  # shared with scouting.smart_draft_choice
    return rating_of

def _draft_choice(team, pool, rng, round_number, rating_of=None,
                  state=None, year=None, pick_number=None):
    """Who this pick takes.  scouting.smart_draft_choice when that system
    provides it (needs / scouted talent / potential / bust / positional
    value / age / contract / scheme fit); otherwise the fallback here:
    need first (composite scouted value, starter hole, weak/aging/
    walk-year incumbents, positional value), then the best upgrade over
    the worst man in a group.  A pick is an asset, so it is always used
    while the class has anybody left; specialists stay out of the early
    rounds while anything else is there."""
    if state is not None and pool:
        smart = getattr(scouting, "smart_draft_choice", None)
        if smart is not None:
            chosen = _call_flexible(smart, {
                "state": state, "team": team, "pool": pool,
                "prospects": pool, "available": pool, "rng": rng,
                "round_number": round_number, "round": round_number,
                "year": year, "pick": pick_number,
                "pick_number": pick_number, "overall_pick": pick_number,
                "rating_cache": getattr(rating_of, "cache", None)})
            pid = chosen if isinstance(chosen, int) else \
                (chosen.get("player_id", chosen.get("id"))
                 if isinstance(chosen, dict) else None)
            match = next((x for x in pool if x.get("id") == pid), None)
            if match is not None:
                return match
            # Smart system declined (None): fall through, never waste a pick.
    prospect = _choose_prospect(team, pool, rng, round_number, rating_of, year=year)
    if prospect is not None:
        return prospect
    positions = [p for p in POSITION_ORDER if _best_available(pool, p)]
    if round_number < SPECIALIST_EARLIEST_ROUND:
        positions = [p for p in positions
                     if p not in ("FB", "K", "P")] or positions
    best = None
    best_score = None
    for position in positions:
        candidates = [x for x in pool if x["position"] == position]
        candidate = max(candidates, key=lambda x: rating_of(team, x)) \
            if rating_of else _best_available(pool, position)
        incumbents = players_at(team, position)
        score = (rating_of(team, candidate) if rating_of
                 else candidate["overall"]) + POSITION_VALUE[position]
        if incumbents:
            worst = min(p["overall"] for p in incumbents)
            score += max(-6.0, min(6.0, (candidate["overall"] - worst) * 0.75))
        score += rng.uniform(-1.0, 1.0)
        if best_score is None or score > best_score:
            best, best_score = candidate, score
    return best

def _post_draft_cuts(state, year):
    """Camp cuts back to the exact template after the picks are made.

    Lowest man in each over-full group goes, with a just-drafted rookie
    getting +4 of benefit of the doubt -- teams do not usually cut their
    own draft class in May, but a bad enough pick still loses his spot.
    Cut men land in free agency through free_agency.cut_player (dead money
    and a transaction record included). Returns the cut records."""
    def keep_value(player):
        acquired = player.get("acquired") or {}
        bonus = 4 if (acquired.get("source") == "draft"
                      and acquired.get("year") == year) else 0
        return (player["overall"] + bonus, -player.get("age", 0))

    cuts = []
    for team in state["teams"]:
        for position, wanted in ROSTER_TEMPLATE.items():
            group = sorted((p for p in team["roster"]
                            if p["position"] == position), key=keep_value)
            while len(group) > wanted:
                player = group.pop(0)
                free_agency.cut_player(state, team, player, to_waivers=False)
                cuts.append({"team_id": _team_id(team),
                             "team_name": team["name"],
                             "player_id": player["id"],
                             "player_name": player["name"],
                             "position": position,
                             "overall": player["overall"]})
    return cuts

def repair_team_refs(team):
    """Re-link qb/rb to roster dicts without refresh_team's minimums.

    Mid-offseason a team may legitimately have no QB at all (retired +
    expired); refresh_team rightly refuses, but a save still has to
    work.  Best man at the position, else any rostered man as a
    placeholder until the roster is filled and refresh_team runs."""
    roster = team.get("roster") or []
    if not roster:
        return team
    for player in roster:
        player["team_id"] = team.get("id")
    for role, position in (("qb", "QB"), ("rb", "RB")):
        if not any(p is team.get(role) for p in roster):
            group = sorted((p for p in roster if p["position"] == position),
                           key=lambda p: (-p["overall"], p.get("id", 0)))
            team[role] = group[0] if group else roster[0]
    return team

def _new_draft_session(state, year, order, pool, retirements=None):
    """Plain-JSON draft session: slots (ownership + comp picks), cursor,
    picks made, pool ids.  The pool itself is a player list owned by the
    caller (state['draft_class'] interactively, so a mid-draft save
    carries exactly who is left)."""
    for team in state["teams"]:  # an unknown position is still a loud bug
        for player in team["roster"]:
            if player["position"] not in ROSTER_TEMPLATE:
                raise ValueError(f"{team['name']}: unknown position "
                                 f"{player['position']!r}")
    if not trades.picks_for_year(state, year):
        trades.ensure_pick_year(state, year)
    slots = []
    for index, slot in enumerate(
            trades.ordered_draft_picks(state, year, order, DRAFT_ROUNDS), 1):
        slot = copy.deepcopy(slot)
        slot["slot_number"] = index
        slot["pick"] = index
        slot["compensatory"] = trades.is_compensatory_pick(slot)
        slots.append(slot)
    return {"year": year, "slots": slots, "current": 0, "picks": [],
            "unused_picks": [], "pool_ids": [p.get("id") for p in pool],
            "order_team_ids": [_team_id(t) for t in order],
            "retirements": retirements or [], "complete": False}

def _draft_slot_team(state, slot):
    return next(t for t in state["teams"] if _team_id(t) == slot["owner_team_id"])

def _draft_apply_pick(state, session, pool, prospect):
    """Make the current slot's pick (prospect None = unused).  Advances
    the cursor; returns the pick record or None."""
    slot = session["slots"][session["current"]]
    session["current"] += 1
    if prospect is None:
        session["unused_picks"].append(copy.deepcopy(slot))
        session["pool_ids"] = [p.get("id") for p in pool]
        return None
    team = _draft_slot_team(state, slot)
    pool[:] = [p for p in pool if p.get("id") != prospect.get("id")]
    record = _sign(team, prospect, session["year"], "draft",
                   slot["round"], slot.get("slot_number") or len(session["picks"]) + 1)
    original = next((t for t in state["teams"]
                     if _team_id(t) == slot["original_team_id"]), {})
    record.update({"pick_id": slot["id"],
                   "original_team_id": slot["original_team_id"],
                   "original_team_name": original.get("name"),
                   "compensatory": trades.is_compensatory_pick(slot)})
    prospect["acquired"].update(
        pick_id=slot["id"], original_team_id=slot["original_team_id"],
        compensatory=record["compensatory"])
    session["picks"].append(record)
    session["pool_ids"] = [p.get("id") for p in pool]
    repair_team_refs(team)
    return record

def _draft_ai_pick(state, session, pool, rng, rating_of=None):
    slot = session["slots"][session["current"]]
    team = _draft_slot_team(state, slot)
    prospect = _draft_choice(team, pool, rng, slot["round"], rating_of,
                             state=state, year=session["year"],
                             pick_number=slot.get("slot_number"))
    return _draft_apply_pick(state, session, pool, prospect)

def _finish_draft_session(state, session, pool, rng, rating_of=None,
                           make_name=None):
    """Camp cuts + undrafted fill + history, once every slot is done."""
    if session["current"] < len(session["slots"]):
        raise ValueError("draft is not finished: %d slots left"
                         % (len(session["slots"]) - session["current"]))
    year = session["year"]
    by_id = {_team_id(t): t for t in state["teams"]}
    order = [by_id[i] for i in session["order_team_ids"] if i in by_id]
    cuts = _post_draft_cuts(state, year)
    # Undrafted: remainder of the same class first, worst team first, one
    # signing per team per cycle so the worst team can't take everyone.
    undrafted = []
    while any(roster_vacancies(team) for team in order):
        for team in order:
            vacancies = roster_vacancies(team)
            if not vacancies:
                continue
            prospect = _choose_prospect(team, pool, rng, rating_of=rating_of,
                                        year=year)
            if prospect is not None:
                pool[:] = [p for p in pool if p.get("id") != prospect.get("id")]
                undrafted.append(_sign(team, prospect, year, "undrafted"))
            else:
                # Class has nobody left at a needed position (rare: mass
                # kicker/fullback retirement). Low-rated street free agent,
                # recorded honestly as such, never a clone of who left.
                position = next(p for p in POSITION_ORDER if p in vacancies)
                player = _make_prospect(state, position, year, rng,
                                        make_name, street=True)
                undrafted.append(_sign(team, player, year, "street_free_agent"))
    for team in state["teams"]:
        refresh_team(team)
    validate_rosters(state["teams"])
    slots = session["slots"]
    record = {
        "type": "draft", "year": year,
        "draft_order": [{"team_id": _team_id(t), "team_name": t["name"]}
                        for t in order],
        "retirements": session.get("retirements") or [],
        "picks": session["picks"],
        "pick_ownership": copy.deepcopy(slots),
        "compensatory_picks": [copy.deepcopy(s) for s in slots
                               if trades.is_compensatory_pick(s)],
        "unused_picks": session["unused_picks"],
        "post_draft_cuts": cuts,
        "undrafted_signings": undrafted,
    }
    trades.consume_pick_year(state, year)
    _record_history(state, record)
    session["complete"] = True
    session["pool_ids"] = [p.get("id") for p in pool]
    return record

def run_draft(state, year, rng=None, order=None, draft_class=None,
              make_name=None, retirements=None):
    """Draft the picks teams actually own, then cuts + undrafted fill.

    ``year`` is the upcoming season. ``order`` optionally overrides
    draft_order(state['teams']) -- it sets the SLOTS only; ownership comes
    from state['draft_picks'] (systems/trades.py), so a traded pick is made
    by its new owner in the original team's slot, compensatory picks go at
    the end of their round, a team with extra picks drafts extra players
    and a team with none drafts none. A year with no picks on record (a
    legacy/standalone state) is stocked with the plain 7 per team first.
    Every pick is used while the class lasts; camp cuts then settle the
    template and the undrafted phase fills what is still open. The year's
    picks are consumed. Stores one history record and returns it. On
    return every roster is exact-53 (validated) and refreshed.

    Headless all-AI version; the interactive offseason drives the same
    session primitives pick by pick (see begin_offseason et al.).
    """
    rng = _rng(rng)
    order = list(order) if order is not None else draft_order(state["teams"])
    pool = list(draft_class) if draft_class is not None else \
        generate_draft_class(state, year, rng, make_name)
    rating_of = _scout_rating_of(state)
    session = _new_draft_session(state, year, order, pool, retirements)
    while session["current"] < len(session["slots"]):
        _draft_ai_pick(state, session, pool, rng, rating_of)
    return _finish_draft_session(state, session, pool, rng, rating_of,
                                 make_name=make_name)

def run_offseason_draft(state, year, rng=None, order=None, make_name=None):
    """Retirements, then draft + undrafted fill, as one history record.

    ``year`` is the upcoming season. Age/progress players BEFORE calling;
    reset season stats and records AFTER. Returns the history record.
    """
    rng = _rng(rng)
    retirements = process_retirements(state, year, rng)
    return run_draft(state, year, rng=rng, order=order, make_name=make_name,
                     retirements=retirements)

SAVE_VERSION = 1

_ROLES = ("qb", "rb")

_REF_KEYS = ("qb_id", "rb_id", "qb_roster_index", "rb_roster_index")

_INT_FIELDS = ("year", "next_player_id", "next_game_id")

class SaveLoadError(Exception):
    """A save could not be written, or a save file could not be loaded."""

def _player_id(player):
    if "id" in player:
        return player["id"]
    return player.get("player_id")

def _team_label(team, index):
    name = team.get("name")
    return f"team {name!r}" if name else f"team at index {index}"

def _validate_common(data, source):
    """Structural checks shared by save (in-memory) and load (from disk)."""
    if not isinstance(data, dict):
        raise SaveLoadError(f"{source}: state must be a dict, got {type(data).__name__}")
    for field in _INT_FIELDS:
        value = data.get(field)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
            raise SaveLoadError(f"{source}: {field!r} must be an int, got {value!r}")
    teams = data.get("teams")
    if not isinstance(teams, list):
        raise SaveLoadError(f"{source}: 'teams' must be a list, got {type(teams).__name__}")
    seen_ids = {}
    for i, team in enumerate(teams):
        if not isinstance(team, dict):
            raise SaveLoadError(f"{source}: teams[{i}] must be a dict")
        roster = team.get("roster")
        if not isinstance(roster, list) or not all(isinstance(p, dict) for p in roster):
            raise SaveLoadError(
                f"{source}: {_team_label(team, i)} 'roster' must be a list of player dicts"
            )
        for player in roster + list(team.get("practice_squad", []) or []):
            pid = _player_id(player)
            if pid is None:
                continue
            if pid in seen_ids:
                raise SaveLoadError(
                    f"{source}: duplicate active player id {pid!r} "
                    f"({seen_ids[pid]} and {_team_label(team, i)})"
                )
            seen_ids[pid] = _team_label(team, i)

def _serialize_team(team, index):
    label = _team_label(team, index)
    roster = team["roster"]
    # Shallow: json.dumps never mutates, and deepcopying every roster was
    # a large slice of save time. Callers must not mutate the result.
    out = {key: value for key, value in team.items()
           if key not in _ROLES and key not in _REF_KEYS}
    for role in _ROLES:
        player = team.get(role)
        if player is None:
            raise SaveLoadError(f"cannot save: {label} has no {role!r}")
        # Identity, not equality: a detached copy with identical fields
        # is exactly the bug this format exists to prevent.
        matches = [i for i, p in enumerate(roster) if p is player]
        if not matches:
            raise SaveLoadError(
                f"cannot save: {label} {role!r} "
                f"({player.get('name', '?')!r}) is not in its roster"
            )
        pid = _player_id(player)
        if pid is not None:
            out[f"{role}_id"] = pid
        else:
            out[f"{role}_roster_index"] = matches[0]
    return out

def _compact_game_for_save(game):
    """Copy of one game with zero per-player stat keys dropped.

    Most of a box score is zeros (a QB has no tackles). Only known
    STAT_KEYS at exactly 0 are dropped, and load_game re-expands them,
    so the round trip is exact. Unexpected shapes pass through untouched.
    """
    stats = game.get("player_stats") if isinstance(game, dict) else None
    if not isinstance(stats, dict) or not stats:
        return game
    out = dict(game)
    compact = {}
    for pid, line in stats.items():
        if isinstance(line, dict) and isinstance(line.get("stats"), dict):
            line = dict(line)
            line["stats"] = {k: v for k, v in line["stats"].items()
                             if not (k in STAT_KEYS and v == 0)}
        compact[pid] = line
    out["player_stats"] = compact
    return out

def _expand_game_from_save(game):
    """Inverse of _compact_game_for_save (also a no-op on old full saves)."""
    stats = game.get("player_stats") if isinstance(game, dict) else None
    if isinstance(stats, dict):
        for line in stats.values():
            if isinstance(line, dict) and isinstance(line.get("stats"), dict):
                for key in STAT_KEYS:
                    line["stats"].setdefault(key, 0)
    return game

def save_game(state, path):
    """Write ``state`` to ``path`` as gzipped versioned JSON. Returns the Path.

    Format (2026-12-16): compact separators + gzip, zero box-score stat
    keys dropped (re-expanded on load), and a history record's
    championship_game stored as {"id": ...} when that game is in
    state["games"] (rehydrated on load) instead of a second full copy.
    No history is pruned here: games, scores, standings, champions,
    player season archives, awards, news, conversations and the Hall of
    Legends all save in full. load_game still reads the old plain
    indented-JSON saves. The file keeps whatever name the caller gave it
    (franchise.json is fine); the format is detected by content.

    Does not mutate ``state``. The write is atomic-ish: the JSON is
    fully serialized in memory first (so a non-JSON value cannot
    clobber a good save), then written to a temp file in the same
    directory, fsynced, and os.replace()d over the target -- a crash
    mid-write leaves the previous save intact. Parent directories are
    created. Raises SaveLoadError on any problem.
    """
    path = Path(path)
    _validate_common(state, "cannot save")
    version = state.get("version", SAVE_VERSION)
    if version != SAVE_VERSION:
        raise SaveLoadError(
            f"cannot save: state version {version!r}, this code writes "
            f"version {SAVE_VERSION}"
        )

    # Shallow top level plus targeted copies only where the saved shape
    # differs (games/history below); json.dumps does not mutate the rest.
    data = {k: v for k, v in state.items() if k != "teams"}
    data["version"] = SAVE_VERSION
    for field in ("history", "games", "retired"):
        data.setdefault(field, [])
    data["teams"] = [_serialize_team(t, i) for i, t in enumerate(state["teams"])]
    game_ids = {g.get("id") for g in data["games"] if isinstance(g, dict)}
    data["games"] = [_compact_game_for_save(g) for g in data["games"]]
    history = []
    for record in data["history"]:
        final = record.get("championship_game") if isinstance(record, dict) else None
        if isinstance(final, dict) and final.get("id") in game_ids:
            record = dict(record)
            record["championship_game"] = {"id": final["id"]}
        history.append(record)
    data["history"] = history

    try:
        payload = gzip.compress(
            json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
            compresslevel=6, mtime=0)
    except (TypeError, ValueError) as exc:
        raise SaveLoadError(
            f"cannot save to {path}: state is not JSON-serializable ({exc}). "
            "history/games/retired must hold plain records with IDs, "
            "not sets or live objects."
        ) from exc

    tmp_name = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent,
            prefix=path.name + ".", suffix=".tmp", delete=False,
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)  # after close: required on Windows
        tmp_name = None
    except OSError as exc:
        raise SaveLoadError(f"cannot save to {path}: {exc}") from exc
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return path

def _restore_team(team, index, source):
    label = _team_label(team, index)
    roster = team["roster"]
    for role in _ROLES:
        if role in team:
            raise SaveLoadError(
                f"{source}: {label} contains a duplicated {role!r} object; "
                f"version {SAVE_VERSION} files store {role + '_id'!r} instead"
            )
        if f"{role}_id" in team:
            pid = team.pop(f"{role}_id")
            matches = [p for p in roster if _player_id(p) is not None and _player_id(p) == pid]
            if len(matches) != 1:
                raise SaveLoadError(
                    f"{source}: {label} {role + '_id'}={pid!r} matches "
                    f"{len(matches)} players in its roster, expected 1"
                )
            team[role] = matches[0]
        elif f"{role}_roster_index" in team:
            i = team.pop(f"{role}_roster_index")
            if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(roster):
                raise SaveLoadError(
                    f"{source}: {label} {role + '_roster_index'}={i!r} is "
                    f"outside its roster of {len(roster)}"
                )
            team[role] = roster[i]
        else:
            raise SaveLoadError(
                f"{source}: {label} has neither {role + '_id'!r} nor "
                f"{role + '_roster_index'!r}"
            )
    return team

def load_game(path):
    """Load a save file and return the in-memory state dict.

    team["qb"]/team["rb"] are resolved back to the roster dicts
    themselves (identity, not copies). Raises SaveLoadError with the
    path and the specific problem for a missing file, corrupt JSON,
    an unsupported version, or a dangling qb/rb reference.
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise SaveLoadError(f"no save file at {path}") from None
    except OSError as exc:
        raise SaveLoadError(f"cannot read save file {path}: {exc}") from exc
    if raw[:2] == b"\x1f\x8b":  # gzip magic; anything else is an old plain save
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError) as exc:
            raise SaveLoadError(f"save file {path} is corrupt gzip: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SaveLoadError(f"save file {path} is not valid JSON: {exc}") from exc

    source = f"save file {path}"
    if not isinstance(data, dict):
        raise SaveLoadError(f"{source}: top level must be an object")
    if "version" not in data:
        raise SaveLoadError(f"{source}: missing 'version' (not a franchise save?)")
    if data["version"] != SAVE_VERSION:
        raise SaveLoadError(
            f"{source}: save version {data['version']!r}, this code reads "
            f"version {SAVE_VERSION} only"
        )
    _validate_common(data, source)
    for field in ("history", "games", "retired"):
        data.setdefault(field, [])
    data["games"] = [_expand_game_from_save(g) for g in data["games"]]
    by_id = {g.get("id"): g for g in data["games"] if isinstance(g, dict)}
    for record in data["history"]:
        final = record.get("championship_game") if isinstance(record, dict) else None
        if isinstance(final, dict) and set(final) == {"id"} and final["id"] in by_id:
            record["championship_game"] = dict(by_id[final["id"]])
    data["teams"] = [_restore_team(t, i, source) for i, t in enumerate(data["teams"])]
    # Saves from before a stat existed (special teams, 05) gain the
    # keys at 0 here, so no reader has to guess whether they are there.
    for team in data["teams"]:
        for player in team["roster"]:
            ensure_player_stats(player)
    for field in ("free_agents", "retired"):
        for player in data.get(field, []) or []:
            if isinstance(player, dict):
                ensure_player_stats(player)
    # Saves from before the Charter Final MVP existed gain it here,
    # voted from each recorded final's box score; a final with no
    # player stats stays without one. Idempotent on every load.
    awards.backfill_charter_final_mvps(data)
    return data

_OUT_DIVISION_ORDER = ("East", "North", "South", "West")

_OUT_PLAYOFF_PHASES = ("playoff", "playoffs", "postseason")

_OUT_FINAL_ROUNDS = ("championship", "championship game",
                     "league championship", "final", "title game")

def _out_stats(player, playoff=False):
    return player.get("playoff_stats" if playoff else "stats") or {}

def _out_stat(player, key, playoff=False):
    return _out_stats(player, playoff).get(key, 0) or 0

def _out_all_players(teams):
    """Every rostered player with his team. Roster is the authority, so a
    starter referenced again as team["qb"] is never counted twice."""
    return [(p, t) for t in teams for p in t.get("roster", [])]

def _out_record(team):
    return (team.get("wins", 0) or 0, team.get("losses", 0) or 0,
            team.get("ties", 0) or 0)

def _out_record_games(team):
    return sum(_out_record(team))

def _out_record_key(team):
    """Same order the engine uses: record, then point differential.
    No extra tiebreaker is invented here; equal teams keep input order."""
    wins, _losses, ties = _out_record(team)
    diff = (team.get("points_for", 0) or 0) - (team.get("points_against", 0) or 0)
    return (wins + ties / 2, diff)

def _out_record_text(team):
    wins, losses, ties = _out_record(team)
    return f"{wins}-{losses}-{ties}" if ties else f"{wins}-{losses}"

def _out_name(value):
    """Team name from a string or a team dict; None if there isn't one."""
    if isinstance(value, dict):
        return value.get("name")
    if isinstance(value, str) and value:
        return value
    return None

def _out_game_teams(game):
    home = _out_name(game.get("home")) or _out_name(game.get("home_team")) \
        or _out_name(game.get("home_name"))
    away = _out_name(game.get("away")) or _out_name(game.get("away_team")) \
        or _out_name(game.get("away_name"))
    return home, away

def _out_game_scores(game):
    home = game.get("home_score", game.get("home_points"))
    away = game.get("away_score", game.get("away_points"))
    if home is None or away is None:
        score = game.get("score")
        if isinstance(score, dict):
            home = score.get("home") if home is None else home
            away = score.get("away") if away is None else away
    # Old sim_game() returned {"home": 24, "away": 17}: numbers are scores,
    # never team names.
    if home is None and isinstance(game.get("home"), (int, float)):
        home = game["home"]
    if away is None and isinstance(game.get("away"), (int, float)):
        away = game["away"]
    return home, away

def _out_is_played(game):
    home, away = _out_game_scores(game)
    return home is not None and away is not None

def _out_is_playoff(game):
    phase = str(game.get("phase") or "").strip().lower()
    if phase in _OUT_PLAYOFF_PHASES:
        return True
    if phase in ("regular", "regular season"):
        return False
    return bool(game.get("round"))

def _out_regular_games(games):
    return [g for g in (games or []) if not _out_is_playoff(g) and _out_is_played(g)]

def _out_playoff_games(games):
    return [g for g in (games or []) if _out_is_playoff(g)]

def _out_winner_loser(game):
    """(winner, loser, winner_score, loser_score), or None if the game
    was not played, was tied, or does not name both teams."""
    if not game or not _out_is_played(game):
        return None
    home, away = _out_game_teams(game)
    home_score, away_score = _out_game_scores(game)
    if not home or not away or home_score == away_score:
        return None
    if home_score > away_score:
        return home, away, home_score, away_score
    return away, home, away_score, home_score

def _out_final_game(games):
    for game in _out_playoff_games(games):
        round_name = str(game.get("round") or "").strip().lower()
        if game.get("is_championship") or round_name in _OUT_FINAL_ROUNDS:
            return game
    return None

def _out_table(headers, rows, right_align_from=1):
    """One plain table: first column(s) left, numbers right-aligned."""
    rows = [[str(cell) for cell in row] for row in rows]
    widths = []
    for i, header in enumerate(headers):
        widths.append(max([len(str(header))] + [len(r[i]) for r in rows]))

    def line(cells):
        parts = []
        for i, cell in enumerate(cells):
            cell = str(cell)
            parts.append(cell.rjust(widths[i]) if i >= right_align_from
                         else cell.ljust(widths[i]))
        return "  ".join(parts).rstrip()

    print(line(headers))
    for row in rows:
        print(line(row))

def _out_player_label(player, team):
    label = f"{player.get('name', 'Unknown')} ({player.get('position', '?')}, {team.get('name', '?')})"
    return label

def _out_leaders(teams, key, playoff=False, then=()):
    """All players with a positive total in `key`, best first."""
    rows = [(p, t) for p, t in _out_all_players(teams)
            if _out_stat(p, key, playoff) > 0]
    rows.sort(key=lambda x: tuple(_out_stat(x[0], k, playoff)
                                  for k in (key,) + tuple(then)),
              reverse=True)
    return rows

def print_standings(teams, conference=None):
    """Final/current regular-season standings, one division at a time.

    Order is the engine's: record, then point differential. No clinch or
    seed tags are shown, because the engine does not hand them to us here.
    """
    conferences = []
    for team in teams:
        if team.get("conference") not in conferences:
            conferences.append(team.get("conference"))
    if conference is not None:
        conferences = [c for c in conferences if c == conference]

    for conf in conferences:
        divisions = [d for d in _OUT_DIVISION_ORDER
                     if any(t.get("conference") == conf and t.get("division") == d
                            for t in teams)]
        for team in teams:  # keep any division we did not expect
            if team.get("conference") == conf and team.get("division") not in divisions:
                divisions.append(team.get("division"))

        for division in divisions:
            group = [t for t in teams if t.get("conference") == conf
                     and t.get("division") == division]
            group.sort(key=_out_record_key, reverse=True)
            print(f"\n{conf} {division}")
            rows = []
            leader_wins, leader_losses, leader_ties = _out_record(group[0])
            for team in group:
                wins, losses, ties = _out_record(team)
                played = wins + losses + ties
                pct = (wins + ties / 2) / played if played else 0
                # Games behind, ties counted as half a win and half a loss.
                behind = (((leader_wins + leader_ties / 2) - (wins + ties / 2))
                          + ((losses + ties / 2) - (leader_losses + leader_ties / 2))) / 2
                points_for = team.get("points_for", 0) or 0
                points_against = team.get("points_against", 0) or 0
                rows.append([
                    team.get("name", "?"), wins, losses, ties,
                    f"{pct:.3f}",
                    "-" if behind == 0 else f"{behind:.1f}".rstrip("0").rstrip("."),
                    points_for, points_against,
                    f"{points_for - points_against:+d}",
                ])
            _out_table(["Team", "W", "L", "T", "PCT", "GB", "PF", "PA", "DIFF"], rows)

def print_leaders(teams, limit=5, playoff=False):
    """League leaders from EVERY roster, not just the named starters.

    Regular season by default ("stats"); playoff=True reads
    "playoff_stats" instead and says so in the heading. The two are never
    added together. Forced fumbles and deflections are left out
    until the engine actually records them.
    """
    print("\nPlayoff leaders" if playoff else "\nRegular-season leaders")

    def show(title, headers, rows):
        print(f"\n{title}")
        if rows:
            _out_table(headers, rows[:limit])
        else:
            print("  Nothing recorded.")

    rows = []
    for p, t in _out_leaders(teams, "pass_yards", playoff, then=("pass_tds",)):
        s = _out_stats(p, playoff)
        attempts = s.get("pass_attempts", 0)
        completions = s.get("completions", 0)
        rows.append([_out_player_label(p, t), f"{completions}/{attempts}",
                     f"{completions / attempts:.1%}" if attempts else "-",
                     f"{s.get('pass_yards', 0):,}", s.get("pass_tds", 0),
                     s.get("interceptions", 0)])
    show("Passing", ["Player", "C/A", "CMP%", "YDS", "TD", "INT"], rows)

    rows = []
    for p, t in _out_leaders(teams, "rush_yards", playoff, then=("rush_tds",)):
        s = _out_stats(p, playoff)
        carries = s.get("carries", 0)
        rows.append([_out_player_label(p, t), carries,
                     f"{s.get('rush_yards', 0):,}",
                     f"{s.get('rush_yards', 0) / carries:.1f}" if carries else "-",
                     s.get("rush_tds", 0)])
    show("Rushing", ["Player", "CAR", "YDS", "AVG", "TD"], rows)

    rows = []
    for p, t in _out_leaders(teams, "receiving_yards", playoff,
                             then=("receiving_tds",)):
        s = _out_stats(p, playoff)
        catches = s.get("receptions", 0)
        rows.append([_out_player_label(p, t),
                     f"{catches}/{s.get('targets', 0)}",
                     f"{s.get('receiving_yards', 0):,}",
                     f"{s.get('receiving_yards', 0) / catches:.1f}" if catches else "-",
                     s.get("receiving_tds", 0)])
    show("Receiving", ["Player", "REC/TGT", "YDS", "AVG", "TD"], rows)

    for key, title, column in (("sacks", "Sacks", "SACKS"),
                               ("picks", "Interceptions", "INT"),
                               ("tackles", "Tackles", "TKL"),
                               ("tfl", "Tackles for loss", "TFL")):
        rows = [[_out_player_label(p, t), _out_stat(p, key, playoff)]
                for p, t in _out_leaders(teams, key, playoff)]
        show(title, ["Player", column], rows)

    rows = []
    for p, t in _out_leaders(teams, "fg_made", playoff, then=("fg_long",)):
        s = _out_stats(p, playoff)
        attempts = s.get("fg_attempts", 0)
        rows.append([_out_player_label(p, t),
                     f"{s.get('fg_made', 0)}/{attempts}",
                     f"{s.get('fg_made', 0) / attempts:.1%}" if attempts else "-",
                     s.get("fg_long", 0),
                     f"{s.get('xp_made', 0)}/{s.get('xp_attempts', 0)}"])
    show("Kicking", ["Player", "FG", "FG%", "LONG", "XP"], rows)

    rows = []
    for p, t in _out_leaders(teams, "punts", playoff, then=("punt_yards",)):
        s = _out_stats(p, playoff)
        punts = s.get("punts", 0)
        rows.append([_out_player_label(p, t), punts,
                     f"{s.get('punt_yards', 0) / punts:.1f}" if punts else "-",
                     f"{s.get('punt_net_yards', 0) / punts:.1f}" if punts else "-",
                     s.get("punts_inside_20", 0), s.get("punt_long", 0)])
    show("Punting", ["Player", "PUNTS", "AVG", "NET", "IN20", "LONG"], rows)

    rows = []
    for p, t in _out_leaders(teams, "punt_return_yards", playoff):
        s = _out_stats(p, playoff)
        rows.append([_out_player_label(p, t), s.get("punt_returns", 0),
                     s.get("punt_return_yards", 0), s.get("punt_return_tds", 0),
                     s.get("kick_returns", 0), s.get("kick_return_yards", 0),
                     s.get("kick_return_tds", 0)])
    show("Returns", ["Player", "PR", "PR YDS", "PR TD", "KR", "KR YDS", "KR TD"], rows)

def calculate_league_averages(teams, games=None):
    """Regular-season totals and per-team-game averages, with the
    denominator stated instead of buried.

    Played regular-season games in `games` win when they are supplied;
    otherwise the teams' own W-L-T is counted; a team list with no records
    at all is treated as a finished 17-game season (32 teams = 544
    team-games). Playoff games and playoff_stats never enter this.
    """
    regular = _out_regular_games(games)
    record_games = sum(_out_record_games(t) for t in teams)
    if regular:
        team_games = 2 * len(regular)
    elif record_games:
        team_games = record_games
    elif games is not None:
        team_games = 0  # a schedule was handed over and none of it is played
    else:
        team_games = len(teams) * 17

    if regular:
        points = sum(sum(_out_game_scores(g)) for g in regular)
    else:
        points = sum(t.get("points_for", 0) or 0 for t in teams)

    totals = {"points": points}
    for key in ("pass_attempts", "completions", "pass_yards", "pass_tds",
                "interceptions", "carries", "rush_yards", "rush_tds",
                "fumbles", "sacks_taken", "targets", "receptions",
                "receiving_yards", "receiving_tds", "sacks", "picks",
                "tackles", "tfl"):
        totals[key] = sum(_out_stat(p, key) for p, _t in _out_all_players(teams))
    # A sack is a scrimmage play but not a pass attempt. Penalties are not
    # recorded as plays by the engine, so they are not claimed here.
    totals["plays"] = totals["pass_attempts"] + totals["carries"] + totals["sacks_taken"]

    return {
        "games": team_games / 2,
        "team_games": team_games,
        "totals": totals,
        "per_team_game": {k: (v / team_games if team_games else 0)
                          for k, v in totals.items()},
        "completion_pct": (totals["completions"] / totals["pass_attempts"]
                           if totals["pass_attempts"] else 0),
        "yards_per_carry": (totals["rush_yards"] / totals["carries"]
                            if totals["carries"] else 0),
        "yards_per_attempt": (totals["pass_yards"] / totals["pass_attempts"]
                              if totals["pass_attempts"] else 0),
    }

def print_league_averages(teams, games=None, verbose=False,
                          regular_drive_counts=None):
    """The calibration check, regular season only.

    `regular_drive_counts` is printed only when the caller tracked drive
    outcomes for the regular season separately; the old global
    drive_counts mixed in the playoffs, so it is not read from here.
    """
    averages = calculate_league_averages(teams, games)
    if not averages["team_games"]:
        print("\nLeague averages: no regular-season games played yet.")
        return
    per = averages["per_team_game"]
    game_count = averages["games"]
    game_count = int(game_count) if game_count == int(game_count) else game_count
    print(f"\nLeague per team-game (regular season: {game_count} games, "
          f"{averages['team_games']} team-games)")
    print(f"  Points          {per['points']:.1f}")
    print(f"  Pass attempts   {per['pass_attempts']:.1f}   "
          f"completions {per['completions']:.1f} ({averages['completion_pct']:.1%})")
    print(f"  Pass yards      {per['pass_yards']:.1f}   "
          f"({averages['yards_per_attempt']:.1f} per attempt)")
    print(f"  Carries         {per['carries']:.1f}   "
          f"rush yards {per['rush_yards']:.1f} ({averages['yards_per_carry']:.1f} per carry)")
    print(f"  Sacks taken     {per['sacks_taken']:.2f}")
    if verbose:
        print(f"  Scrimmage plays {per['plays']:.1f}   "
              f"(attempts + carries + sacks; penalties not recorded)")
        print(f"  Pass TD / INT   {per['pass_tds']:.2f} / {per['interceptions']:.2f}")
        print(f"  Rush TD         {per['rush_tds']:.2f}")
        print(f"  Rushing fumbles lost {per['fumbles']:.2f}")
        print(f"  Tackles / TFL   {per['tackles']:.1f} / {per['tfl']:.1f}")
        if regular_drive_counts:
            drives = sum(regular_drive_counts.values())
            print(f"  Drive outcomes ({drives:,} regular-season drives)")
            for result, count in sorted(regular_drive_counts.items(),
                                        key=lambda item: item[1], reverse=True):
                print(f"    {result}: {count:,} ({count / drives:.1%})")

def print_playoff_results(games):
    """Stored playoff games by round, in the order they were stored.
    An unplayed game says so; it is never printed as 0-0."""
    playoffs = _out_playoff_games(games)
    if not playoffs:
        print("\nPlayoffs: no games recorded.")
        return
    rounds = []
    for game in playoffs:
        round_name = game.get("round") or "Playoffs"
        if round_name not in rounds:
            rounds.append(round_name)
    for round_name in rounds:
        print(f"\n{round_name}")
        for game in playoffs:
            if (game.get("round") or "Playoffs") != round_name:
                continue
            home, away = _out_game_teams(game)
            home_score, away_score = _out_game_scores(game)
            if home_score is None or away_score is None:
                print(f"  {away or '?'} at {home or '?'} - not played yet")
            else:
                print(f"  {away or '?'} {away_score} at {home or '?'} {home_score}")

def _out_top_line(teams, label, key, detail):
    leaders = _out_leaders(teams, key)
    if not leaders:
        return None
    player, team = leaders[0]
    return (f"  {label:<9} {player.get('name', 'Unknown')} "
            f"({team.get('name', '?')}) - {detail(_out_stats(player))}")

def print_season_summary(teams, year=None, games=None, champion=None,
                         runner_up=None, verbose=False):
    """One season without the wall of text.

    Default: champion, division winners, the league scoring line and four
    leader lines - short enough to run twenty seasons and still read it.
    verbose=True adds full standings, every playoff result, top-five
    leaders and the detailed averages.
    """
    print(f"\n=== {year} ===" if year is not None else "\n=== Season ===")

    final = _out_winner_loser(_out_final_game(games))
    champion_name = _out_name(champion) or (final[0] if final else None)
    runner_up_name = _out_name(runner_up) or (final[1] if final else None)
    if champion_name:
        line = f"Champion: {champion_name}"
        # Only quote the final score when it agrees with the champion.
        if final and final[0] == champion_name:
            line += f" (beat {final[1]} {final[2]}-{final[3]})"
        elif runner_up_name:
            line += f" (beat {runner_up_name})"
        print(line)
    else:
        print("Champion: not recorded")

    if verbose:
        print_standings(teams)
        if games:
            print_playoff_results(games)
        print_leaders(teams)
        print_league_averages(teams, games, verbose=True)
        return

    if any(_out_record_games(t) for t in teams):
        winners = []
        seen = []
        for team in teams:
            key = (team.get("conference"), team.get("division"))
            if key not in seen:
                seen.append(key)
        for conf, division in seen:
            group = [t for t in teams if t.get("conference") == conf
                     and t.get("division") == division]
            group.sort(key=_out_record_key, reverse=True)
            winners.append(f"{conf} {division}: {group[0].get('name', '?')} "
                           f"{_out_record_text(group[0])}")
        print("Division winners")
        for winner in winners:
            print(f"  {winner}")

    averages = calculate_league_averages(teams, games)
    if averages["team_games"] and averages["totals"]["points"]:
        per = averages["per_team_game"]
        line = f"League: {per['points']:.1f} points per team-game"
        if averages["totals"]["pass_attempts"]:
            line += (f", {per['pass_yards']:.0f} pass yards, "
                     f"{per['rush_yards']:.0f} rush yards, "
                     f"{per['sacks_taken']:.1f} sacks taken")
        print(line)

    lines = [
        _out_top_line(teams, "Passing", "pass_yards",
                      lambda s: f"{s.get('pass_yards', 0):,} yards, "
                                f"{s.get('pass_tds', 0)} TD, {s.get('interceptions', 0)} INT"),
        _out_top_line(teams, "Rushing", "rush_yards",
                      lambda s: f"{s.get('rush_yards', 0):,} yards, {s.get('rush_tds', 0)} TD"),
        _out_top_line(teams, "Receiving", "receiving_yards",
                      lambda s: f"{s.get('receiving_yards', 0):,} yards, "
                                f"{s.get('receiving_tds', 0)} TD"),
        _out_top_line(teams, "Sacks", "sacks",
                      lambda s: f"{s.get('sacks', 0)}"),
    ]
    lines = [line for line in lines if line]
    if lines:
        print("Regular-season leaders")
        for line in lines:
            print(line)

def _out_history_final(entry):
    """The title game for a history entry, wherever it was stored."""
    for key in ("championship_game", "final", "championship"):
        game = entry.get(key)
        if isinstance(game, dict) and ("home" in game or "home_team" in game
                                       or "home_score" in game):
            return game
    return _out_final_game(entry.get("games"))

def _out_history_row(entry):
    final = _out_winner_loser(_out_history_final(entry))
    champion = _out_name(entry.get("champion")) \
        or _out_name(entry.get("champion_name")) \
        or (final[0] if final else None)
    runner_up = _out_name(entry.get("runner_up")) \
        or _out_name(entry.get("runnerup")) \
        or (final[1] if final else None)
    score = f"{final[2]}-{final[3]}" if final and final[0] == champion else "-"
    year = entry.get("year", entry.get("season", "?"))
    return year, champion, runner_up, score

def print_champions(history):
    """Every finished season on one line each."""
    if not history:
        print("\nChampions: no seasons recorded yet.")
        return
    print("\nChampions")
    rows = []
    for entry in history:
        year, champion, runner_up, score = _out_history_row(entry)
        rows.append([year, champion or "Not recorded", runner_up or "-", score])
    _out_table(["Year", "Champion", "Runner-up", "Final"], rows, right_align_from=3)

def print_history(history, verbose=False):
    """League history. Default is the champions table plus title counts,
    however many seasons there are. verbose=True reprints each season from
    whatever was actually stored for it - nothing is reconstructed."""
    if not history:
        print("\nHistory: no seasons recorded yet.")
        return

    print_champions(history)

    titles = {}
    for entry in history:
        _year, champion, _runner_up, _score = _out_history_row(entry)
        if champion:
            titles[champion] = titles.get(champion, 0) + 1
    if titles:
        print("\nTitles")
        for name, count in sorted(titles.items(),
                                  key=lambda item: (-item[1], item[0])):
            print(f"  {name}: {count}")

    if not verbose:
        return
    for entry in history:
        year, champion, runner_up, _score = _out_history_row(entry)
        teams = entry.get("teams") or entry.get("standings") or []
        if isinstance(teams, list) and teams:
            print_season_summary(teams, year=year, games=entry.get("games"),
                                 champion=champion, runner_up=runner_up,
                                 verbose=True)
        else:
            print(f"\n=== {year} ===")
            print(f"Champion: {champion or 'not recorded'}")
            if entry.get("games"):
                print_playoff_results(entry["games"])
            else:
                print("No standings or games were stored for this season.")

def print_multi_season_summary(seasons, verbose=False):
    """A run of seasons, compact by default.

    Each item is a dict: {"year", "teams", "games", "champion",
    "runner_up"} - only "teams" is required. History entries that kept
    their team snapshots work as-is.
    """
    for season in seasons:
        print_season_summary(season.get("teams") or [],
                             year=season.get("year", season.get("season")),
                             games=season.get("games"),
                             champion=season.get("champion"),
                             runner_up=season.get("runner_up"),
                             verbose=verbose)

EARNED_STATS = (
    "pass_attempts", "completions", "pass_yards", "pass_tds", "interceptions",
    "carries", "rush_yards", "rush_tds", "fumbles", "sacks_taken",
    "targets", "receptions", "receiving_yards", "receiving_tds",
    "sacks", "picks", "tackles", "tfl",
    "fg_attempts", "fg_made", "fg_long", "xp_attempts", "xp_made",
    "punts", "punt_yards", "punt_net_yards", "punts_inside_20",
    "punt_touchbacks", "punt_long", "kickoffs", "kickoff_touchbacks",
    "punt_returns", "punt_return_yards", "punt_return_tds",
    "kick_returns", "kick_return_yards", "kick_return_tds",
    "safeties", "two_point_attempts", "two_point_conversions",
)

DATA_LIMITS = {
    "has_weeks": False,
    "has_play_by_play": False,
    "has_per_game_player_stats": False,
    "has_box_scores": False,
    "has_period_scores": True,        # quarter_scores on four-quarter games; old saves may lack it
    "has_injuries": False,
    "has_transactions": False,        # no trades / signings / cuts
    "game_record_is": "year, phase, round, order, home/away ids, final score",
    "player_stats_are": "season totals, regular/playoff split",
    "note": ("'order' is the order games were simulated in, not a week or a "
             "date. Do not present it as one."),
}

_PHASE_ALIASES = {"playoff": "playoffs", "postseason": "playoffs",
                  "regular_season": "regular", "legacy": "combined",
                  "all": "combined", "total": "combined"}

def _phase(phase):
    phase = str(phase).lower()
    return _PHASE_ALIASES.get(phase, phase)

def _first(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return default

def _id_of(obj):
    return _first(obj, "id", "team_id", "player_id", "game_id")

def _teams(state):
    if isinstance(state, list):            # a bare teams list still works
        return state
    return state.get("teams", []) or []

def _records(state, *keys):
    if not isinstance(state, dict):
        return []
    for k in keys:
        v = state.get(k)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):            # e.g. history keyed by year
            out = []
            for key, rec in v.items():
                if isinstance(rec, dict):
                    rec = dict(rec)
                    rec.setdefault("year", key)
                    out.append(rec)
            return out
    return []

def current_year(state):
    """The state's year, or None if it does not carry one."""
    return _first(state, "year", "season", "current_year", "current_season")

def team_by_id(state, team_id):
    """The stored team dict for team_id, or None. A live reference: read it,
    don't mutate it from UI/show code. Names are never used as ids."""
    for t in _teams(state):
        if _id_of(t) == team_id:
            return t
    return None

def player_by_id(state, player_id, include_retired=True):
    """The stored player dict for player_id (rosters first, then retired
    records), or None. Duplicate names are why this is by id only."""
    for t in _teams(state):
        for p in t.get("roster", []):
            if _id_of(p) == player_id:
                return p
    if include_retired:
        for p in _records(state, "retired_players", "retired"):
            if _id_of(p) == player_id:
                return p
    return None

def player_team(state, player_id):
    """The team currently rostering player_id, or None (retired / unknown).
    No transaction log exists, so this says nothing about past teams."""
    for t in _teams(state):
        if any(_id_of(p) == player_id for p in t.get("roster", [])):
            return t
    return None

def normalize_game(game):
    """One stored game -> one predictable dict (a copy). Fields the engine
    did not store come back None; nothing is derived except winner_id /
    margin, which follow directly from the final score. An unplayed game
    (no score) keeps score None -- never 0-0."""
    score = game.get("score") if isinstance(game.get("score"), dict) else {}
    home = _first(game, "home_score", default=score.get("home"))
    away = _first(game, "away_score", default=score.get("away"))
    home_id = _first(game, "home_id", "home_team_id", "home")
    away_id = _first(game, "away_id", "away_team_id", "away")
    if isinstance(home_id, dict):
        home_id = _id_of(home_id)
    if isinstance(away_id, dict):
        away_id = _id_of(away_id)
    played = home is not None and away is not None
    winner = None
    if played and home != away:
        winner = home_id if home > away else away_id
    return {
        "id": _id_of(game),
        "year": _first(game, "year", "season"),
        "phase": _phase(game["phase"]) if game.get("phase") else None,
        "round": game.get("round"),
        "order": game.get("order"),
        "home_id": home_id, "away_id": away_id,
        "home_score": home, "away_score": away,
        "played": played,
        "winner_id": winner,                       # None = tie or unplayed
        "margin": abs(home - away) if played else None,
        # Four-quarter fields; None on games simmed before them.
        "quarter_scores": game.get("quarter_scores"),
        "timeouts": game.get("timeouts"),
        "two_minute_warnings": game.get("two_minute_warnings"),
        "overtime_periods": game.get("overtime_periods", 0),
    }

def all_games(state):
    """Every stored game, normalized, in (year, order) sequence."""
    games = [normalize_game(g) for g in _records(state, "games", "game_records",
                                                 "results")]
    return sorted(games, key=lambda g: (g["year"] is None, g["year"] or 0,
                                        g["order"] is None, g["order"] or 0))

def games_for_season(state, year, phase=None):
    """Stored games for one year, optionally one phase ("regular" /
    "playoffs"), in simulated order. Order is NOT a week."""
    out = [g for g in all_games(state) if g["year"] == year]
    if phase is not None:
        out = [g for g in out if g["phase"] == _phase(phase)]
    return out

def games_for_team(state, team_id, year=None):
    """A team's stored games (home or away), optionally one year."""
    return [g for g in all_games(state)
            if team_id in (g["home_id"], g["away_id"])
            and (year is None or g["year"] == year)]

def score_extremes(state, year, phase=None):
    """The only 'notable game' claims a final score can honestly support:
    closest, biggest margin, highest and lowest combined score. Ties keep
    the earliest order. No upsets (no pre-game records/ratings stored),
    no comebacks, no game-winning drives -- the data cannot see inside
    a game. Returns {} if nothing was played."""
    played = [g for g in games_for_season(state, year, phase) if g["played"]]
    if not played:
        return {}
    total = lambda g: g["home_score"] + g["away_score"]  # noqa: E731
    return {
        "closest": min(played, key=lambda g: g["margin"]),
        "biggest_margin": max(played, key=lambda g: g["margin"]),
        "highest_scoring": max(played, key=total),
        "lowest_scoring": min(played, key=total),
        "games_played": len(played),
        "points_per_team_game": round(sum(total(g) for g in played)
                                      / (2 * len(played)), 1),
    }

def stat_dict(player, phase="regular"):
    """A player's season totals for "regular", "playoffs", or "combined",
    as a copy -- or None when the engine never stored that split. Legacy
    flat stats (original main.py, playoffs mixed in) answer only to
    "combined". Combined of a real split is a plain sum of the two."""
    phase = _phase(phase)
    stats = player.get("stats") if isinstance(player.get("stats"), dict) else {}
    splits = {
        "regular": player.get("regular_stats") or stats.get("regular") or (stats if isinstance(player.get("playoff_stats"), dict) else None),
        "playoffs": (player.get("playoff_stats") or stats.get("playoff")
                     or stats.get("playoffs")),
    }
    if phase in splits:
        return dict(splits[phase]) if isinstance(splits[phase], dict) else None
    if phase == "combined":
        if any(isinstance(s, dict) for s in splits.values()):
            out = {}
            for s in splits.values():
                for k, v in (s or {}).items():
                    if isinstance(v, (int, float)):
                        out[k] = (max(out.get(k, 0), v) if k in MAX_STAT_KEYS
                                  else out.get(k, 0) + v)
            return out
        flat = {k: v for k, v in stats.items() if isinstance(v, (int, float))}
        return flat or None
    raise ValueError("phase must be 'regular', 'playoffs', or 'combined'")

def leaders(state, stat, phase="regular", limit=5, positions=None):
    """Season-total leaders as DATA (no prints): [{rank, player_id, name,
    position, team_id, team_name, value, stats}, ...], best first, ties
    broken by name then id so output is stable. Only stats the engine
    earns are allowed; players with no stored split for the phase are
    skipped rather than shown as zeros. Season totals only -- this can
    never answer 'who was best this week / in that game'."""
    if stat not in EARNED_STATS:
        raise ValueError(f"{stat!r} is not recorded by the engine; "
                         f"earned stats: {', '.join(EARNED_STATS)}")
    rows = []
    for t in _teams(state):
        for p in t.get("roster", []):
            if positions and p.get("position") not in positions:
                continue
            s = stat_dict(p, phase)
            if s is None or stat not in s:
                continue
            rows.append({"player_id": _id_of(p), "name": p.get("name"),
                         "position": p.get("position"), "team_id": _id_of(t),
                         "team_name": t.get("name"), "value": s[stat],
                         "stats": s})
    rows.sort(key=lambda r: (-r["value"], r["name"] or "",
                             str(r["player_id"])))
    out = rows[:limit] if limit else rows
    for i, r in enumerate(out, 1):
        r["rank"] = i
    return out

def leader_board(state, phase="regular", limit=5):
    """The usual boards in one call, same row shape as leaders()."""
    return {label: leaders(state, stat, phase, limit)
            for label, stat in (("passing", "pass_yards"),
                                ("rushing", "rush_yards"),
                                ("receiving", "receiving_yards"),
                                ("sacks", "sacks"), ("picks", "picks"),
                                ("tackles", "tackles"), ("tfl", "tfl"))}

def champion_history(state):
    """[{year, champion_id, champion_name, ...as stored}] oldest first.
    champion_name is looked up by id when the team still exists; a stored
    name is kept if it doesn't. Seasons the engine never archived simply
    are not here -- nothing is backfilled."""
    out = []
    for rec in _records(state, "history", "champions", "seasons"):
        if not isinstance(rec, dict):
            continue
        cid = _first(rec, "champion_id", "champion_team_id", "champion")
        if isinstance(cid, dict):
            cid = _id_of(cid)
        if cid is None and not rec.get("champion_name"):
            continue
        row = copy.deepcopy(rec)
        row["year"] = _first(rec, "year", "season")
        row["champion_id"] = cid
        team = team_by_id(state, cid) if cid else None
        row["champion_name"] = (team.get("name") if team
                                else rec.get("champion_name"))
        out.append(row)
    return sorted(out, key=lambda r: (r["year"] is None, r["year"] or 0))

def _year_records(state, year, *keys):
    """Retired/draft records as stored. With a year, only records stamped
    that year -- an undated record is not guessed into a season."""
    recs = copy.deepcopy(_records(state, *keys))
    if year is None:
        return recs
    return [r for r in recs if isinstance(r, dict)
            and _first(r, "year", "season", "retired_year", "draft_year") == year]

def _player_snapshot(p):
    row = {k: p.get(k) for k in ("name", "position", "age", "overall")}
    row["id"] = _id_of(p)
    for phase in ("regular", "playoffs"):
        s = stat_dict(p, phase)
        if s is not None:
            row[phase + "_stats"] = s
    if "regular_stats" not in row and "playoffs_stats" not in row:
        legacy = stat_dict(p, "combined")
        if legacy:
            row["stats_combined_legacy"] = legacy   # playoffs mixed in
    return row

def _team_snapshot(t, include_roster=True):
    row = {"id": _id_of(t)}
    for k in ("name", "conference", "division", "defense", "wins", "losses",
              "ties", "points_for", "points_against"):
        if t.get(k) is not None:        # as stored; never recomputed here
            row[k] = t[k]
    for role in ("qb", "rb"):           # ids, not duplicate player dicts
        ref = t.get(role)
        if isinstance(ref, dict) and _id_of(ref):
            row[role + "_id"] = _id_of(ref)
        elif t.get(role + "_id"):
            row[role + "_id"] = t[role + "_id"]
    if include_roster:
        row["roster"] = [_player_snapshot(p) for p in t.get("roster", [])]
    return row

def season_snapshot(state, year=None, include_rosters=True):
    """One JSON-ready dict a UI or show can render from: teams (stored
    records, engine's order -- standings/seeds are NOT re-sorted here),
    that year's games, regular+playoff leader boards, champion history,
    year-stamped retired/draft records, and DATA_LIMITS so the consumer
    cannot quietly overclaim. year defaults to the state's year; roster
    stats are the state's current totals, so snapshotting an old year
    gives its games/champion but TODAY'S rosters -- past rosters exist
    only if the engine archived them in history."""
    year = current_year(state) if year is None else year
    return {
        "year": year,
        "phase": state.get("phase") if isinstance(state, dict) else None,
        "teams": [_team_snapshot(t, include_rosters) for t in _teams(state)],
        "games": games_for_season(state, year) if year is not None
                 else all_games(state),
        "score_extremes": score_extremes(state, year) if year is not None else {},
        "leaders": {"regular": leader_board(state, "regular"),
                    "playoffs": leader_board(state, "playoffs")},
        "champions": champion_history(state),
        "retired_players": _year_records(state, year, "retired_players", "retired"),
        "draft_records": _year_records(state, year, "draft_records",
                                       "draft_history", "drafts"),
        "limits": dict(DATA_LIMITS),
    }

def _jsonable(obj, _seen=()):
    """Deep copy into plain JSON types. Cyclic back-references (e.g. a
    player pointing at his team) become None instead of crashing."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if id(obj) in _seen:
        return None
    if isinstance(obj, dict):
        return {str(k): _jsonable(v, _seen + (id(obj),)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v, _seen + (id(obj),)) for v in obj]
    return str(obj)

def export_state_json(state, path=None, snapshot=False, year=None):
    """JSON string of the whole stored state (extra fields preserved,
    cycles broken), or of season_snapshot() when snapshot=True. Writes
    to path too when given. This is an export, not the save format --
    loading a franchise back is the save system's job."""
    data = season_snapshot(state, year) if snapshot else _jsonable(state)
    text = json.dumps(data, indent=2)
    if path:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    return text


# ---------------------------------------------------------------- franchise

FIRST_SEASON_YEAR = 2026

# ---------------------------------------------------------- practice squads
# injuries.py owns the legal moves (elevate/return/IR); this is the AI that
# actually makes them, once a week after injuries are rolled, plus the
# offseason churn.  Long injury (>=4 weeks) -> IR + promotion (own squad
# first, otherwise poach the best healthy man at the position from another
# squad, which is how the real thing works: a poach must go to the active
# roster).  Short injury that leaves a position at/below its sim minimum ->
# temporary game-day elevation, returned when the man he covered for is
# healthy.  Promotions stay until their IR man is activated, and in the
# offseason they simply compete: _rebalance_and_cuts cuts the worst man in
# an over-template group, so a promotion who outplayed somebody keeps the
# job.  Roster size may therefore sit over 53 in-season (IR men stay on the
# roster list, flagged); exact-53 is restored by the offseason, as it
# already was for trades.

def _ps_log(state, kind, team, player, week=None, **details):
    transactions = state.setdefault("transactions", [])
    record = {"id": max([t.get("id", 0) for t in transactions
                         if isinstance(t, dict) and isinstance(t.get("id"), int)],
                        default=0) + 1,
              "type": kind, "year": state.get("year"), "week": week,
              "team_id": team.get("id"), "team_name": team.get("name"),
              "player_id": player.get("id"), "player_name": player.get("name"),
              "position": player.get("position")}
    record.update(details)
    transactions.append(record)
    return record

def _street_ps_callback(st, tm, pos):
    return _make_prospect(st, pos, st["year"], random, street=True)

def _elevate_ps(state, team, player, week, kind, for_player, from_team=None):
    if from_team is not None and from_team is not team:
        from_team["practice_squad"].remove(player)
        player["team_id"] = team.get("id"); player["roster_status"] = "roster"
        team["roster"].append(player)
    else:
        injuries.elevate_from_practice_squad(state, team, player, allow_over_limit=True)
    player["ps_elevation"] = {
        "kind": kind, "year": state.get("year"), "week": week,
        "for_player_id": for_player.get("id"),
        "from_team_id": (from_team or team).get("id"),
        "return_week": (week + (for_player.get("injury") or {}).get("weeks_out", 1)
                        if kind == "game_day" and week is not None else None)}
    by_year = player.setdefault("ps_elevations_by_year", {})
    by_year[str(state.get("year"))] = by_year.get(str(state.get("year")), 0) + 1
    if not player.get("contract"):
        contracts.make_contract(player, state["year"], 2 if kind == "promotion" else 1)
    # Re-wire the room: a returning/poached man can carry stale one-sided
    # relationship edges, which morale._edges rightly does not expect.
    morale.initialize_morale({"teams": [team], "year": state.get("year")})
    return _ps_log(state, "practice_squad_" + kind, team, player, week,
                   for_player_id=for_player.get("id"),
                   from_team_id=(from_team or team).get("id"),
                   poached=bool(from_team is not None and from_team is not team))

def _return_ps(state, team, player, week=None, reason="covered player healthy"):
    """Back to the squad, cutting its worst man if the spot was refilled.
    False (and no move) if the roster would drop below a sim minimum."""
    if player.get("injury"):
        return False  # he got hurt himself; he stays until healthy
    position = player["position"]
    if sum(1 for x in team["roster"] if x["position"] == position) - 1 < PICKER_MINIMUMS.get(position, 0):
        return False
    squad = team.setdefault("practice_squad", [])
    while len(squad) >= injuries.PRACTICE_SQUAD_SIZE:
        worst = min(squad, key=lambda x: (x["overall"], -x["age"]))
        squad.remove(worst); worst["team_id"] = None
        worst["roster_status"] = "free_agent"; worst["contract"] = None
        state.setdefault("free_agents", []).append(worst)
        _ps_log(state, "practice_squad_release", team, worst, week,
                reason="spot needed for a returning elevation")
    player.pop("ps_elevation", None); player["contract"] = None
    injuries.return_to_practice_squad(state, team, player)
    _ps_log(state, "practice_squad_return", team, player, week, reason=reason)
    return True

def _manage_practice_squads(state, week):
    if not _cfg(state).get("auto_injury_replacements", True):
        return []
    events = []
    for team in state["teams"]:
        changed = False
        by_id = {x.get("id"): x for x in team["roster"]}
        for player in list(team["roster"]):
            elevation = player.get("ps_elevation") or {}
            if elevation.get("kind") == "game_day" and week > (elevation.get("week") or 0):
                covered = by_id.get(elevation.get("for_player_id"))
                if covered is None or not covered.get("injury"):
                    changed |= _return_ps(state, team, player, week)
        for player in list(team["roster"]):
            injury = player.get("injury") or {}
            if injury.get("on_ir") and injury.get("weeks_out", 0) <= 0:
                if injury.get("ir_week") is not None and week - injury["ir_week"] < injuries.IR_MINIMUM_WEEKS:
                    continue
                replacement = next((x for x in team["roster"]
                                    if (x.get("ps_elevation") or {}).get("for_player_id") == player.get("id")
                                    and (x.get("ps_elevation") or {}).get("kind") == "promotion"), None)
                if replacement is not None and injuries.active_roster_count(team) >= 53:
                    changed |= _return_ps(state, team, replacement, week, "IR man activated")
                try:
                    injuries.return_from_ir(player, week=week, team=team); changed = True
                    events.append(_ps_log(state, "ir_return", team, player, week))
                except ValueError:
                    pass
        covered_ids = {(x.get("ps_elevation") or {}).get("for_player_id") for x in team["roster"] if _player_available(x)}
        for hurt in sorted(list(team["roster"]),
                           key=lambda x: -((x.get("injury") or {}).get("weeks_out", 0))):
            injury = hurt.get("injury") or {}
            if not injury or injury.get("weeks_out", 0) <= 0:
                continue
            if not injury.get("on_ir") and injury.get("weeks_out", 0) < injuries.IR_MINIMUM_WEEKS:
                continue
            if not injury.get("on_ir"):
                injuries.place_on_ir(hurt, week=week); changed = True
                events.append(_ps_log(state, "ir_placement", team, hurt, week,
                                      weeks_out=injury.get("weeks_out")))
            # An IR man whose replacement also got hurt gets covered again
            # (covered_ids only counts available replacements).
            if hurt.get("id") in covered_ids:
                continue
            own = [x for x in team.get("practice_squad", [])
                   if x["position"] == hurt["position"] and injuries.is_available(x)]
            if own:
                events.append(_elevate_ps(state, team, max(own, key=lambda x: x["overall"]),
                                          week, "promotion", hurt))
            else:
                poach = [(x["overall"], other, x) for other in state["teams"] if other is not team
                         for x in other.get("practice_squad", [])
                         if x["position"] == hurt["position"] and injuries.is_available(x)]
                if poach:
                    _, donor, candidate = max(poach, key=lambda row: row[0])
                    events.append(_elevate_ps(state, team, candidate, week,
                                              "promotion", hurt, from_team=donor))
                    injuries.ensure_practice_squad(state, donor, _street_ps_callback)
        elevations = 0
        for position, need in PICKER_MINIMUMS.items():
            if elevations >= 2:
                break
            healthy = [x for x in team["roster"] if x["position"] == position and _player_available(x)]
            hurt = [x for x in team["roster"] if x["position"] == position and x.get("injury")
                    and not x["injury"].get("on_ir") and x.get("id") not in covered_ids]
            squad = [x for x in team.get("practice_squad", [])
                     if x["position"] == position and injuries.is_available(x)]
            if hurt and squad and len(healthy) <= need:
                events.append(_elevate_ps(state, team, max(squad, key=lambda x: x["overall"]),
                                          week, "game_day", hurt[0]))
                elevations += 1; changed = True
        injuries.ensure_practice_squad(state, team, _street_ps_callback)
        def _active(): return [x for x in team["roster"] if not (x.get("injury") or {}).get("on_ir") and (x.get("ps_elevation") or {}).get("kind")!="game_day"]
        while len(_active()) < 53 and team.get("practice_squad"):
            cand=max([x for x in team["practice_squad"] if injuries.is_available(x)] or team["practice_squad"], key=lambda x:x["overall"])
            events.append(_elevate_ps(state,team,cand,week,"promotion",team["roster"][0])); changed=True
            injuries.ensure_practice_squad(state, team, _street_ps_callback)
        while len(_active()) > 53:
            cands=[x for x in _active() if x.get("ps_elevation")] or sorted(_active(),key=lambda x:x["overall"])
            man=min(cands,key=lambda x:x["overall"])
            if man.get("ps_elevation") and _return_ps(state,team,man,week,"roster limit"): changed=True; continue
            free_agency.cut_player(state,team,man); changed=True
        if changed and not picker_shortfalls(team):
            refresh_team(team)
    return events

def _practice_squad_churn(state, rng=None):
    """Offseason: game-day men go back, old/stale/fringe squad men retire or
    are released.  Promotions stay on the roster to compete for the job.
    Refill happens in _refill_practice_squads/_ensure_systems, so a squad
    is never the same sixteen men forever."""
    rng = _rng(rng); cfg = _cfg(state)
    for team in state["teams"]:
        for player in list(team["roster"]):
            if (player.get("ps_elevation") or {}).get("kind") == "game_day":
                if not _return_ps(state, team, player, None, "season over"):
                    player.pop("ps_elevation", None)  # still hurt/thin: roster man now
            elif player.get("ps_elevation"):
                player.pop("ps_elevation", None)  # promotion: now just a roster man
        kept = []
        for player in team.get("practice_squad", []):
            player["practice_squad_years"] = player.get("practice_squad_years", 0) + 1
            if (cfg.get("retirements_enabled", True)
                    and rng.random() < min(0.99, retirement_probability(player)
                                           * cfg.get("retirement_frequency", 1.0))):
                archived = copy.deepcopy(player)
                archived.update(retired_year=state.get("year"),
                                last_team_id=team.get("id"), last_team_name=team.get("name"))
                state.setdefault("retired", []).append(archived)
                _ps_log(state, "practice_squad_retirement", team, player)
                continue
            stale = ((player["age"] >= 29 and player["overall"] < 74)
                     or (player["practice_squad_years"] >= 3 and player["overall"] < 70)
                     or player["overall"] <= 61)
            if stale or rng.random() < (0.18 if player["overall"] < 68 else 0.08):
                player["team_id"] = None; player["roster_status"] = "free_agent"
                player["contract"] = None
                state.setdefault("free_agents", []).append(player)
                _ps_log(state, "practice_squad_release", team, player,
                        reason="stale" if stale else "offseason churn")
            else:
                kept.append(player)
        team["practice_squad"] = kept

def _refill_practice_squads(state):
    """Young free agents first (undrafted/cuts), street fill after."""
    for team in state["teams"]:
        wanted = list(injuries.PRACTICE_SQUAD_TEMPLATE)
        for player in team.get("practice_squad", []):
            if player["position"] in wanted:
                wanted.remove(player["position"])
        for position in wanted:
            candidates = [x for x in state.get("free_agents", [])
                          if x["position"] == position and x["age"] <= 28 and x["overall"] <= 77]
            if candidates and len(team.get("practice_squad", [])) < injuries.PRACTICE_SQUAD_SIZE:
                player = max(candidates, key=lambda x: x["overall"])
                player["contract"] = None; player.pop("ps_elevation", None)
                injuries.sign_to_practice_squad(state, team, player)
                _ps_log(state, "practice_squad_signing", team, player)
        injuries.ensure_practice_squad(state, team, _street_ps_callback)

def _ensure_systems(state):
    game_settings.ensure_settings(state)
    state.setdefault("free_agents",[]); state.setdefault("transactions",[])
    attributes.initialize_league_details(state)
    coaches.initialize_staff(state); finances.initialize_finances(state)
    if not any(p.get("contract") for t in state["teams"] for p in t["roster"]):
        contracts.initialize_contracts(state)
    trades.initialize_picks(state)
    for t in state["teams"]:
        t["auto_depth_chart"]=_cfg(state).get("auto_depth_chart",True)
        injuries.ensure_practice_squad(state,t,make_player_callback=_street_ps_callback)
        training.assign_roles(t); training.choose_captains(t)
        scouting.ensure_scouting_department(state,t)
    morale.initialize_morale(state); calibration.capture_baseline(state)
    return state

def _preseason(state):
    training.training_camp(state)
    sched=training.preseason_schedule(state)
    by_id={t["id"]:t for t in state["teams"]}
    saved=snapshot_team_stats(state["teams"],"stats")
    for week in sched.get("weeks",[]):
        for g in week.get("games",[]):
            h=by_id.get(g.get("home_id")); a=by_id.get(g.get("away_id"))
            if h and a:
                refresh_team(h); refresh_team(a)
                training.apply_gameplan(h,None,opponent=a,context=f"{state['year']}:preseason")
                training.apply_gameplan(a,None,opponent=h,context=f"{state['year']}:preseason")
                sc=sim_game(h,a,state=state,week=0,detail="off")
                g["home_score"],g["away_score"]=sc["home"],sc["away"]
    restore_team_stats(saved,"stats")
    state.setdefault("preseason",{})[str(state["year"])]=sched

def new_franchise(seed=None, start_year=FIRST_SEASON_YEAR, mods_dir=None):
    if seed is None:
        # Every franchise gets its own seed, stored in the save. Without
        # this, unseeded restarts wrote identical Week 1 shows.
        seed = random.SystemRandom().randrange(1, 2**31)
    random.seed(seed)
    state={"version":SAVE_VERSION,"year":start_year,"season_index":0,"phase":"preseason","seed":seed,"week":0,
           "next_player_id":1,"next_team_id":1,"next_game_id":1,"teams":[],"games":[],"history":[],"retired":[],"drafts":[]}
    for conference,divisions in league.items():
        for division,names in divisions.items():
            for name in names: state["teams"].append(make_team(state,name,conference,division))
    set_initial_places(state["teams"]); _ensure_systems(state)
    modding.ensure_mod_defaults(state)
    if mods_dir:
        modding.apply_mods(state, mods_dir, mode="new")
    return state

def start_season(state):
    """Preseason + schedule + reset, leaving phase=preseason, week=0 with
    the schedule ready. Safe to call again for the same year (no second
    preseason, no re-reset of a season in progress). offseason() already
    blanked records/stats; the reset here is the same one sim_season
    always did, so nothing is lost."""
    if state.get("preseason_done_year")==state["year"] and _schedule_ready(state,state["year"]):
        return get_or_create_season_record(state,state["year"])
    if state.get("phase") in ("season_complete","offseason_fa","offseason_draft"):
        raise ValueError("season is complete; run the offseason first")
    _ensure_systems(state); modding.ensure_mod_defaults(state); _preseason(state)
    state["preseason_done_year"]=state["year"]
    for t in state["teams"]: refresh_team(t); finances.owner_goals(state,t)
    record=_setup_regular_season(state,state["teams"],state["year"],state["season_index"])
    state["phase"]="preseason"
    return record

def _archive_season(state):
    """Awards and archives once the Charter Final is in the books;
    phase=season_complete. Called by sim_playoff_round after the
    Final, and by finish_season for a bracket completed any other way."""
    if state.get("phase") == "season_complete":
        return get_or_create_season_record(state, state["year"])
    teams = state["teams"]
    record = get_or_create_season_record(state, state["year"])
    record["season_index"] = state["season_index"]
    update_places(teams, games_for(state, state["year"], "regular"))
    record["final_places"] = {str(t["id"]): t["place"] for t in teams}
    final = games_for(state, state["year"], "playoffs")[-1]
    champion = next(t for t in teams if t["id"] == final["winner_id"])
    record["champion"] = champion["name"]
    record["champion_id"] = champion["id"]
    record["champion_name"] = champion["name"]
    record["championship_game"] = dict(final)
    record["runner_up"] = (final["away_name"]
                           if final["winner_id"] == final["home_id"]
                           else final["home_name"])
    # Idempotent; normally already voted in sim_playoff_round.
    _final_mvp = awards.award_charter_final_mvp(state, state["year"])
    if _final_mvp:
        media.charter_final_mvp_news(state, _final_mvp)
    awards.season_awards(state); awards.all_star_teams(state)
    awards.all_league_team(state); awards.update_records(state)
    for t in teams:
        for p in t["roster"]:
            attributes.award_season_xp(
                p, games_played=career.games_played(p) or 0, wins=t["wins"])
            attributes.spend_xp_auto(p, max_overall_gain=0,
                                     apply_overall=False)
    career.archive_season(state)
    finances.evaluate_owner_goals(state); finances.season_finances(state)
    coaches.staff_progression(state); coaches.coaching_carousel(state)
    awards.induct_hall_of_fame(state)
    game_events.prune_old_seasons(state)
    state["phase"] = "season_complete"
    _mock_draft_checkpoint(state)
    return record


def finish_season(state):
    """Play any remaining playoff rounds, then awards/archives;
    phase=season_complete. The UI sims rounds one at a time instead
    (sim_playoff_round); this is the headless/entire-season path."""
    if state.get("phase") == "season_complete":
        return get_or_create_season_record(state, state["year"])
    if (state.get("week") or 0) < 18:
        raise ValueError("the regular season is not finished yet")
    bracket = ensure_playoffs(state)
    while bracket is not None and not bracket.get("complete"):
        sim_playoff_round(state)
        bracket = state.get("playoff_bracket")
    return _archive_season(state)
def run_season(state):
    if state.get("phase") in ("season_complete","offseason_fa","offseason_draft"): offseason(state)
    if not _schedule_ready(state,state["year"]): start_season(state)
    if (state.get("week") or 0)<18: state["phase"]="in_season"
    elif state.get("phase") not in ("playoffs","season_complete"):
        state["phase"]="playoffs_ready"
    sim_season(state,state["teams"],state["year"],state["season_index"])
    return finish_season(state)

def sim_regular_season(state):
    """Sim to the end of Week 18 ONLY: phase=playoffs_ready, no playoff
    game touched (playtest item 3).  finish_season() plays them."""
    if state.get("phase") in ("season_complete","offseason_fa","offseason_draft"):
        raise ValueError("the season is over; run the offseason first")
    if not _schedule_ready(state,state["year"]): start_season(state)
    record=sim_season(state,state["teams"],state["year"],state["season_index"])
    state["phase"]="playoffs_ready"
    return record

def sim_entire_season(state):
    """Regular season AND playoffs/awards: phase=season_complete."""
    if state.get("phase")=="season_complete":
        return get_or_create_season_record(state,state["year"])
    if (state.get("week") or 0)<18: sim_regular_season(state)
    return finish_season(state)

def _rebalance_and_cuts(state, draft_cuts=0, skip_team_ids=()):
    for t in state["teams"]:
        # cut over-template groups first (trades can create them)
        for pos,wanted in ROSTER_TEMPLATE.items():
            group=sorted([p for p in t["roster"] if p["position"]==pos],key=lambda p:p["overall"])
            while len(group)>wanted:
                free_agency.cut_player(state,t,group.pop(0)); 
        if draft_cuts and t.get("id") not in (skip_team_ids or ()):
            cands=sorted(t["roster"],key=lambda p:(p["overall"]-(p["age"]-27),p["overall"]))
            cut=0
            for p in cands:
                if cut>=draft_cuts: break
                if p["position"] in ("K","P","FB"): continue
                free_agency.cut_player(state,t,p); cut+=1

def _ai_extensions(state):
    for t in state["teams"]:
        if t.get("id")==_cfg(state).get("user_team_id") and not _cfg(state).get("auto_user_contracts",False):
            continue
        for p in list(t["roster"]):
            if p.get("contract") and p["contract"].get("kind")!="rfa_tender" and contracts.years_remaining(p,state["year"])<=1 and p["overall"]>=86 and random.random()<0.6:
                try: contracts.sign_extension(p,state["year"])
                except Exception: pass

def _offseason_free_agency(state):
    if _cfg(state).get("free_agency_enabled",True):
        free_agency.run_free_agency(state,include_user_teams=_cfg(state).get("auto_user_free_agency",False))
        if _cfg(state).get("auto_fill_rosters",True):
            free_agency.fill_roster_holes(state)

def _auto_scouting(state,draft_class):
    # No reset here any more: the class has existed all season and the
    # user's in-season allocations must survive into the draft.  The
    # cycle resets in ensure_draft_class when a NEW class is generated.
    for t in state["teams"]:
        scouting.ensure_scouting_department(state,t)
        if t.get("id")==_cfg(state).get("user_team_id") and not _cfg(state).get("auto_scouting",False):
            continue
        for p in sorted(draft_class,key=lambda x:-x["overall"])[:10]:
            try: scouting.allocate_scouting(state,t,p,3)
            except Exception: break

def ensure_draft_class(state, year=None):
    """The upcoming class for ``year`` (default state year + 1), generated
    once and reused: mod/custom prospects first, enriched, mod colleges.
    A matching class already in state is returned untouched, so the men
    scouted and mock-drafted all season are the men drafted.  Generating
    a new class starts a new scouting cycle."""
    year = state["year"] + 1 if year is None else year
    existing = state.get("draft_class") or []
    if existing and all(p.get("rookie_year") == year for p in existing):
        return existing
    draft_class = modding.draft_class_for_year(
        state, year, generate_draft_class(state, year))
    scouting.enrich_prospects(draft_class)
    modding.apply_mod_colleges(state, draft_class)
    state["draft_class"] = draft_class
    for t in state.get("teams", []):
        scouting.reset_scouting(state, t)
    return draft_class

def _power_rankings_snapshot(state, week):
    module = _optional_system("power_rankings")
    if module is None:
        return None
    fn = getattr(module, "update_rankings", None) or \
        getattr(module, "snapshot_rankings", None)
    return fn(state, week=week) if fn else None

def _mock_draft_checkpoint(state, checkpoint=None, week=None):
    """Mock drafts due at this point (week5/10/15, playoffs, offseason).

    systems/mock_drafts.ensure_mock_drafts owns due/dedupe logic and is
    called after every simmed week and at offseason begin, so each
    order is a true snapshot of that week."""
    module = _optional_system("mock_drafts")
    fn = getattr(module, "ensure_mock_drafts", None) if module else None
    return fn(state) if fn else None

# ------------------------------------------------- interactive offseason
# Playtest fix 6: the offseason stops and asks.  season_complete
# --begin_offseason--> offseason_fa --close_free_agency-->
# offseason_draft --finish_draft_interactive--> preseason.  Every stage
# is plain JSON in state["offseason"] (+ state["draft_class"] as the
# remaining pool), so a save mid-FA or mid-draft loads and resumes.
# offseason(state) called directly still runs the whole thing headless.

def _user_team_id(state):
    return _cfg(state).get("user_team_id")

def _offseason_stage(state, stage):
    off = state.get("offseason") or {}
    if off.get("stage") != stage:
        raise ValueError("offseason is at %r (phase %r), not %r"
                         % (off.get("stage"), state.get("phase"), stage))
    return off

def begin_offseason(state):
    """Aging, retirements, expiring contracts, AI extensions, waivers --
    then STOP in free agency, before the AI market touches anything, so
    the user gets first crack at the pool.  Returns state["offseason"]."""
    if state.get("phase") in ("offseason_fa", "offseason_draft"):
        return state["offseason"]
    if state.get("phase") != "season_complete":
        raise ValueError("offseason can only run after a completed season")
    order = draft_order(state["teams"])
    ensure_draft_class(state, state["year"] + 1)  # old saves: class now
    contracts.settle_completed_season(state)
    calibration.calibrate_league(state)
    age_players(state["teams"], calibration_state=state)
    for t in state["teams"]:
        for p in list(t["roster"]) + list(t.get("practice_squad", [])):
            attributes.sync_attributes_to_overall(p)
    previous = state["year"]
    state["year"] += 1; state["season_index"] += 1; state["week"] = 0
    injuries.heal_offseason(state)
    _practice_squad_churn(state)
    retirements = process_retirements(state, state["year"])
    contracts.run_contract_offseason(state)
    _ai_extensions(state)
    former = {p["id"]: t["id"] for t in state["teams"] for p in t["roster"]}
    expired = contracts.advance_contracts(state)
    trades.record_expired_free_agents(state, state["year"], expired, former)
    _fa_ids = {p.get("id") for p in state.setdefault("free_agents", [])}
    for p in expired:
        if p.get("id") not in _fa_ids:
            state["free_agents"].append(p); _fa_ids.add(p.get("id"))
    _rebalance_and_cuts(state)
    free_agency.process_waivers(state)
    for t in state["teams"]:
        repair_team_refs(t)
    state["offseason"] = {
        "stage": "fa", "year": state["year"], "previous_year": previous,
        "order_team_ids": [t["id"] for t in order],
        "retirements": retirements,
        "expired_player_ids": [p.get("id") for p in expired],
        "fa_waves_run": 0, "fa_results": [], "draft": None,
        "summary": {"retirements": len(retirements),
                    "expired_contracts": len(expired),
                    "free_agents": len(state["free_agents"])},
    }
    state["phase"] = "offseason_fa"
    _mock_draft_checkpoint(state, "offseason")
    return state["offseason"]

def _run_ai_market(state, rounds, include_user):
    """Finish the AI free-agent market (free_agency.run_free_agency:
    stars shopped upgrade-first through a final sweep, so a healthy
    elite QB signs somewhere instead of sitting in the pool, item 12)."""
    return free_agency.run_free_agency(
        state, rounds=rounds, include_user_teams=include_user)

def advance_fa_wave(state, include_user=False):
    """One AI market wave, then back to the user.  Sign your targets
    before calling it; call it as often as you like."""
    off = _offseason_stage(state, "fa")
    if not _cfg(state).get("free_agency_enabled", True):
        result = {"rounds": 0, "signings": [], "disabled": True}
    else:
        stage = ("opening", "middle", "final")[min(off["fa_waves_run"], 2)]
        result = free_agency.run_ai_market(
            state, exclude_user=not include_user, stage=stage)
        free_agency.process_waivers(state)
    off["fa_waves_run"] += 1
    signings = (result or {}).get("signings") or []
    off["fa_results"].append({"wave": off["fa_waves_run"],
                              "signings": len(signings)})
    for t in state["teams"]:
        repair_team_refs(t)
    return {"wave": off["fa_waves_run"], "phase": state["phase"],
            "result": result, "signings": signings,
            "free_agents_remaining": len(state.get("free_agents") or [])}

def close_free_agency(state, auto_user=False):
    """Finish the market (AI waves + roster fill, so elites sign), award
    comp picks, make draft room on AI rosters, and open the draft.
    The user's roster is not auto-filled or auto-cut unless auto_user.
    Returns draft_state_view(state)."""
    off = _offseason_stage(state, "fa")
    include_user = bool(auto_user or _cfg(state).get("auto_user_free_agency", False))
    if _cfg(state).get("free_agency_enabled", True):
        result = _run_ai_market(state, max(1, 3 - off["fa_waves_run"]),
                                include_user)
        off["fa_results"].append(
            {"wave": "close",
             "signings": len((result or {}).get("signings") or [])})
        if _cfg(state).get("auto_fill_rosters", True):
            uid = _user_team_id(state)
            free_agency.fill_roster_holes(
                state, exclude_team_ids=[] if include_user or uid is None else [uid])
    trades.award_compensatory_picks(state, state["year"])
    uid = _user_team_id(state)
    _rebalance_and_cuts(state, draft_cuts=5,
                        skip_team_ids=[] if include_user or uid is None else [uid])
    free_agency.process_waivers(state)
    draft_class = ensure_draft_class(state, state["year"])
    _auto_scouting(state, draft_class)
    by_id = {t["id"]: t for t in state["teams"]}
    order = [by_id[i] for i in off["order_team_ids"] if i in by_id]
    off["draft"] = _new_draft_session(state, state["year"], order,
                                      draft_class, off.get("retirements"))
    off["stage"] = "draft"
    off["summary"]["free_agents_after_fa"] = len(state.get("free_agents") or [])
    state["phase"] = "offseason_draft"
    for t in state["teams"]:
        repair_team_refs(t)
    return draft_state_view(state)

def skip_free_agency(state):
    """CPU runs the whole market, user team included, then the draft."""
    return close_free_agency(state, auto_user=True)

def draft_state_view(state):
    """Raw draft data for the game/UI layer.  ``pool`` is the live
    remaining state['draft_class'] (run it through
    scouting.big_board for fog-of-war display; do not show raw overall)."""
    off = state.get("offseason") or {}
    session = off.get("draft")
    if not session:
        return {"phase": state.get("phase"), "stage": off.get("stage"),
                "draft": None, "complete": False}
    slots, current = session["slots"], session["current"]
    slot = slots[current] if current < len(slots) else None
    uid = _user_team_id(state)
    names = {t["id"]: t["name"] for t in state["teams"]}
    next_user = next((s for s in slots[current:]
                      if uid is not None and s["owner_team_id"] == uid), None)
    pool = state.get("draft_class") or []
    return {"phase": state.get("phase"), "stage": off.get("stage"),
            "year": session["year"], "current": current,
            "total_slots": len(slots), "slots": slots,
            "current_slot": slot,
            "on_clock_team_id": slot["owner_team_id"] if slot else None,
            "on_clock_team_name": names.get(slot["owner_team_id"]) if slot else None,
            "user_team_id": uid,
            "user_on_clock": bool(slot and uid is not None
                                  and slot["owner_team_id"] == uid),
            "next_user_slot": next_user,
            "picks": session["picks"], "unused_picks": session["unused_picks"],
            "pool": pool, "pool_ids": [p.get("id") for p in pool],
            "available_count": len(pool),
            "order_team_ids": session["order_team_ids"],
            "complete": current >= len(slots)}

def sim_draft_until_user(state):
    """AI picks until the user is on the clock (or the slots run out).
    Returns the view plus ``picks_made``.  A complete view still needs
    finish_draft_interactive() for cuts/contracts."""
    off = _offseason_stage(state, "draft")
    session, pool, uid = off["draft"], state["draft_class"], _user_team_id(state)
    rating_of = _scout_rating_of(state)
    made = []
    while session["current"] < len(session["slots"]):
        slot = session["slots"][session["current"]]
        if uid is not None and slot["owner_team_id"] == uid:
            break
        record = _draft_ai_pick(state, session, pool, random, rating_of)
        if record:
            made.append(record)
    view = draft_state_view(state); view["picks_made"] = made
    return view

def _user_on_clock(state):
    off = _offseason_stage(state, "draft")
    view = draft_state_view(state)
    if view["complete"]:
        raise ValueError("the draft slots are done; finish the draft")
    if not view["user_on_clock"]:
        raise ValueError("%s is on the clock, not your team"
                         % view["on_clock_team_name"])
    return off

def make_user_pick(state, player_id, advance=False):
    """Draft one man for the user.  Only on the user's clock, only from
    the remaining pool, any position (camp cuts settle the template).
    advance=True then sims the AI to the user's next pick."""
    off = _user_on_clock(state)
    pool = state["draft_class"]
    prospect = next((p for p in pool if p.get("id") == player_id), None)
    if prospect is None:
        raise ValueError("player %r is not in the remaining draft pool"
                         % (player_id,))
    record = _draft_apply_pick(state, off["draft"], pool, prospect)
    view = sim_draft_until_user(state) if advance else draft_state_view(state)
    return {"pick": record, "draft": view}

def auto_pick_user(state, advance=False):
    """Smart auto-pick for the user's current slot only."""
    off = _user_on_clock(state)
    record = _draft_ai_pick(state, off["draft"], state["draft_class"],
                            random, _scout_rating_of(state))
    view = sim_draft_until_user(state) if advance else draft_state_view(state)
    return {"pick": record, "draft": view}

def finish_draft_interactive(state, auto_remaining=False):
    """Cuts, undrafted fill, rookie contracts, cap, practice squads;
    phase=preseason (camp/preseason games run in start_season, as
    before).  Next year's class is generated before returning.
    Returns the draft history record."""
    off = _offseason_stage(state, "draft")
    session, pool = off["draft"], state["draft_class"]
    rating_of = _scout_rating_of(state)
    if session["current"] < len(session["slots"]):
        if not auto_remaining:
            raise ValueError("draft slots remain; pick, sim, or skip_draft()")
        while session["current"] < len(session["slots"]):
            _draft_ai_pick(state, session, pool, random, rating_of)
    draft = _finish_draft_session(state, session, pool, random, rating_of)
    for t in state["teams"]:
        for p in t["roster"]:
            if not p.get("contract"):
                acq = p.get("acquired") or {}
                if acq.get("source") == "draft" and acq.get("round"):
                    p["contract"] = contracts.rookie_contract(
                        acq["round"], acq.get("pick") or 1, state["year"], player=p)
                elif acq.get("source") == "undrafted":
                    contracts.undrafted_contract(p, state["year"])
                else:
                    contracts.make_contract(p, state["year"], 1)
    try: trades.consume_pick_year(state, state["year"])
    except Exception: pass
    trades.ensure_pick_years(state)
    contracts.ai_cap_management(state)
    state["draft_class"] = []
    _refill_practice_squads(state)
    _ensure_systems(state)
    for t in state["teams"]:
        refresh_team(t); t.update(wins=0, losses=0, ties=0,
                                  points_for=0, points_against=0)
    reset_season_stats(state["teams"]); career.reset_games_played(state)
    off["stage"] = "done"
    off["summary"].update({"draft_picks": len(draft["picks"]),
                           "undrafted": len(draft["undrafted_signings"])})
    state["phase"] = "preseason"
    ensure_draft_class(state, state["year"] + 1)
    return draft

def skip_draft(state):
    """Smart auto-draft every remaining slot, user included, and finish."""
    return finish_draft_interactive(state, auto_remaining=True)

def offseason(state):
    """Headless whole offseason (CLI/validators), or finish an
    interactive one from wherever it stands.  Returns the draft record."""
    if state.get("phase") == "season_complete":
        begin_offseason(state)
    if state.get("phase") == "offseason_fa":
        close_free_agency(state)
    if state.get("phase") == "offseason_draft":
        return skip_draft(state)
    raise ValueError("offseason can only run after a completed season")

def run_franchise(state, seasons, verbose=False, quiet=False, save_path=None):
    results = []
    for _ in range(seasons):
        record = run_season(state)
        results.append(record)
        if not quiet:
            games = games_for(state, record["year"])
            print_season_summary(state["teams"], year=record["year"], games=games,
                                 champion=record.get("champion_name"), verbose=verbose)
        if save_path:
            save_game(state, save_path)
    return results

def build_parser():
    parser = argparse.ArgumentParser(description="Fictional football franchise simulator")
    parser.add_argument("--seasons", type=int, default=1)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--start-year", type=int, default=FIRST_SEASON_YEAR)
    parser.add_argument("--load")
    parser.add_argument("--save")
    parser.add_argument("--mods", help="mods folder (default: ./mods if it exists)")
    parser.add_argument("--no-mods", action="store_true")
    parser.add_argument("--list-mods", action="store_true")
    parser.add_argument("--validate-mods", action="store_true")
    parser.add_argument("--export-mod-templates", metavar="FOLDER")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--quiet", action="store_true")
    group.add_argument("--verbose", action="store_true")
    return parser

def main(argv=None):
    args = build_parser().parse_args(argv)
    mods_dir = None if args.no_mods else (args.mods or ("mods" if Path("mods").is_dir() else None))
    if args.list_mods:
        for item in modding.discover_mods(mods_dir or "mods"):
            print(("on " if item["enabled"] else "off"), item["id"], "-", item["name"])
        return 0
    if args.seasons < 1 and not (args.validate_mods or args.export_mod_templates):
        raise SystemExit("--seasons must be positive")
    if args.load:
        state = load_game(args.load)
        modding.ensure_mod_defaults(state)
        if args.mods and not args.no_mods:
            report = modding.apply_mods(state, args.mods, mode="existing")
            for warning in report["warnings"]: print("Mod warning:", warning)
        if args.seed is not None:
            random.seed(args.seed)
    else:
        state = new_franchise(seed=args.seed, start_year=args.start_year, mods_dir=None if (args.validate_mods or args.export_mod_templates) else mods_dir)
    if args.export_mod_templates:
        print("Templates written to", modding.export_mod_templates(state, args.export_mod_templates))
        return 0
    if args.validate_mods:
        report = modding.validate_mods(state, mods_dir or "mods")
        print("Mods OK:", ", ".join(report["enabled"]) or "none enabled")
        for warning in report["warnings"]: print("Warning:", warning)
        return 0
    run_franchise(state, args.seasons, verbose=args.verbose, quiet=args.quiet,
                  save_path=args.save)
    if not args.quiet and args.seasons > 1:
        print_history(state["history"])
    return 0

if __name__ == "__main__":
    raise SystemExit(main())

manage_practice_squads = _manage_practice_squads  # public AI: elevations, poaching, IR cover
practice_squad_ai = _manage_practice_squads
