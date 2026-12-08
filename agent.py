#!/usr/bin/env python3
"""
SRP Powerwall + Nest Energy Agent
Mesa, AZ — Customer Generation Plan
------------------------------------
Runs every 5–15 min via cron. On each cycle it:
  1. Reads Powerwall state (battery %, solar kW, grid draw)
  2. Reads Nest thermostat temps for Family Room + Guest Wing
  3. Determines the current operating phase
  4. Applies two-lever logic (Lever 1: grid charge, Lever 2: temperature)
  5. Pushes thermostat commands if needed
  6. Records daily depletion data for the learning model
  7. Logs everything to agent.log and state.json

Requirements:
  pip install teslapy requests google-auth google-auth-oauthlib pytz schedule
"""

import csv
import json
import logging
import math
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from tesla_fleet import TeslaFleet
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow

# ─── PATHS ───────────────────────────────────────────────────────────────────
BASE_DIR    = Path(__file__).parent
CONFIG_FILE = BASE_DIR / "config.json"
STATE_FILE  = BASE_DIR / "state.json"
HISTORY_FILE= BASE_DIR / "day_history.json"
COMFORT_LOG = BASE_DIR / "comfort_log.csv"
LOG_FILE    = BASE_DIR / "agent.log"
TOKEN_FILE  = BASE_DIR / "nest_token.json"

# ─── LOGGING ─────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("srp-agent")

# ─── TIMEZONE ────────────────────────────────────────────────────────────────
TZ = ZoneInfo("America/Phoenix")   # Mesa AZ — no DST

# ═══════════════════════════════════════════════════════════════════════════
# SYSTEM CONSTANTS  (mirror of the dashboard)
# ═══════════════════════════════════════════════════════════════════════════
BATTERY_KWH   = 13.5   # Powerwall 3 usable capacity
BATTERY_FLOOR = 15     # % — never drain below this

# Comfort setpoints — cooling (thermostats in COOL)
DAY_COMFORT   = 76     # 5am–9pm
NIGHT_COMFORT = 73     # 9pm–5am
MAX_SETBACK   = 4      # °F above baseline, normal peak
CRIT_SETBACK  = 6      # °F above baseline, critical
MAX_PRECOOL   = 3      # °F below baseline, pre-peak → 73°F (Steve 2026-12-07:
                       # same whether or not the battery is full). Also the
                       # comfort score's overshoot limit.

# Manual-change detection (Steve 2026-12-07): ≥ 1.5°F. Jason's replay showed a
# 1°F threshold can't work: setpoints go out in 0.1°C steps (76°F → 24.4°C,
# read back 75.9°F), so the Nest's own 0.5°C blip reads exactly 1.0°F off at
# 76/78/80°F — the same reading as a real 1°F press. 1°F presses are now
# ignored; 2°F and up are honoured. All holds still drop at each peak start.
OVERRIDE_MIN_F = 1.5

# Comfort setpoints — heating (thermostats in HEAT; Steve 2026-12-06).
# Heat pump, so heating draws on the battery exactly like cooling does.
# A "setback" in heat mode LOWERS the setpoint; pre-conditioning RAISES it.
HEAT_DAY_COMFORT   = 70   # 5am–9pm
HEAT_NIGHT_COMFORT = 68   # 9pm–5am
MAX_PREHEAT        = 0    # °F above baseline before a winter peak. Steve 2026-12-07:
                          # pre-heat target 70°F for now (72°F too warm to start);
                          # the morning "pre-heat" is the 68→70°F step at 4:30am.
                          # Also the comfort score's overshoot limit in HEAT.
MORNING_PREHEAT_HRS = 0.5 # Steve 2026-12-07: morning pre-heat only 4:30–5am

# SRP Customer Generation Plan peak windows (weekdays only; weekends always off-peak)
# Season determined by month:
#   WINTER      = Nov–Apr  → peaks 5–9am & 5–9pm
#   SUMMER      = May,Jun,Sep,Oct → peak 2–8pm
#   SUMMER_PEAK = Jul–Aug  → peak 2–8pm, highest demand charge

# Powerwall 3 AC charge rate from grid
GRID_CHARGE_KW = 5.0

# Safety buffer added on top of predicted depletion for targetPrePeak
SAFETY_BUFFER_PCT = 12

# Minimum days of history before learning model activates
MIN_LEARNING_SAMPLES = 5

# ── Early pre-peak top-off (Steve 2026-12-06) ─────────────────────────────────
# Measured June 2026: the TBC grid charge adds ~35%/hr (5 kW cap), so a noon
# start cannot fill a battery that is under ~30% by 2pm (6/12 → 85%, 6/24 →
# 84%, 6/25 → 94% at peak start). On low mornings, start charging earlier.
# Off-peak energy only; peak-hour grid use is unchanged (none).
TBC_CHARGE_PCT_PER_HR   = 35     # measured fill rate, % per hour
EARLY_TOPOFF_EARLIEST_H = 9      # never start before 9am
EARLY_TOPOFF_BUFFER_HRS = 0.5    # aim to be full ~30 min before peak

# ── Summer peak energy budget — Option A (Steve 2026-12-06) ──────────────────
# Priority is comfort (the dashboard comfort score); the battery is the
# constraint. No grid energy during peak, ever.
#
# Every peak cycle the agent simulates the battery from now to 8pm under
# candidate plans ("hold 76°F until time T, then +d°F") and picks the most
# comfortable plan that still ends at the 8pm target. Solar above the house
# load refills the battery in the simulation, so the AC can lean on the
# battery while the sun is strong; setbacks land at the last responsible
# moment, usually as solar fades, not at 2–3pm.
#
# The simulation uses a learned "typical peak day" (hourly load at 76°F and
# solar) scaled by what has been measured since 2pm today. After each peak
# the daily review compares plan vs outcome, nudges the typical day toward
# what happened, and moves the 8pm target within limits. Everything it
# learns and every change it makes is kept in data/learned_params.json.
LEARNED_FILE             = BASE_DIR / "data" / "learned_params.json"
PEAK_END_TARGET_DEFAULT  = 20    # % at 8pm (Steve 2026-12-06)
PEAK_END_TARGET_MIN      = 18    # self-adjust limits
PEAK_END_TARGET_MAX      = 28
TARGET_LOWER_AFTER_DAYS  = 5     # days in a row on plan before lowering 1 pt
PROFILE_LEARN_RATE       = 0.2   # how far each day moves the typical day
REVIEW_KEEP              = 120   # reviews/changes kept in learned_params.json
# The three SRP peak windows the planner manages (weekdays only). Winter
# (Steve 2026-12-06) uses the same planner with the thermostats in HEAT.
PEAKS = {
    "summer":    {"start": 14, "end": 20, "label": "2–8pm"},
    "winter_am": {"start": 5,  "end": 9,  "label": "5–9am"},
    "winter_pm": {"start": 17, "end": 21, "label": "5–9pm"},
}
# Starting typical day per peak (hourly kW at the comfort setpoint, solar kW).
# Summer = June 2026 weekday averages (measured). Winter = first estimates for
# a heat pump in Mesa (no winter data extracted yet); the daily review
# replaces them with measured values within a few weeks.
DEFAULT_PROFILES = {
    "summer": {
        "load":  {14: 2.58, 15: 2.93, 16: 2.51, 17: 2.24, 18: 2.31, 19: 2.13},
        "solar": {14: 3.46, 15: 2.49, 16: 1.34, 17: 0.37, 18: 0.18, 19: 0.01},
    },
    "winter_am": {
        "load":  {5: 2.5, 6: 2.6, 7: 2.3, 8: 1.8},
        "solar": {5: 0.0, 6: 0.0, 7: 0.2, 8: 1.2},
    },
    "winter_pm": {
        "load":  {17: 1.6, 18: 2.0, 19: 2.2, 20: 2.3},
        "solar": {17: 0.2, 18: 0.0, 19: 0.0, 20: 0.0},
    },
}
PROFILE_REF_HIGH_F       = 106   # approx. typical June weekday high behind the summer profile
WINTER_TOPOFF_HOURS      = (3, 5)  # winter weekdays: TBC grid top-off before the 5am peak
PROFILE_PRIOR_HRS        = 1.0   # weight of the forecast-based prior, in hours of data
PLAN_STEP_HRS            = 0.25  # simulation / plan time step
NON_HVAC_KW              = 0.5   # house load that a setback does not reduce
SETBACK_LOAD_CUT         = 0.06  # share of cooling load saved per °F of setback
SETBACK_MAX_STEP_UP      = 2     # °F per cycle, so the house warms gradually
SETBACK_MIN_HOLD_MIN     = 30    # brake: hold a setback level ≥ 30 min before lowering it
SETBACK_RELAX_MARGIN_PCT = 5     # brake: lower only if the end-of-peak forecast clears target + 5
POWER_SAMPLE_KEEP_MIN    = 480   # sample history kept in state.json (covers 2–8pm + review)

# ═══════════════════════════════════════════════════════════════════════════
# SRP SCHEDULE HELPERS
# ═══════════════════════════════════════════════════════════════════════════

def get_season(month: int) -> str:
    if month in (7, 8):          return "SUMMER_PEAK"
    if month in (5, 6, 9, 10):   return "SUMMER"
    return "WINTER"

def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """Return the date of the nth occurrence of `weekday` (0=Mon..6=Sun) in (year, month)."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))

def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """Return the date of the last occurrence of `weekday` (0=Mon..6=Sun) in (year, month)."""
    if month == 12:
        next_first = date(year + 1, 1, 1)
    else:
        next_first = date(year, month + 1, 1)
    last_day = next_first - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)

def is_srp_holiday(dt: datetime) -> bool:
    """True if dt falls on an SRP-observed holiday.

    SRP treats six federal holidays as off-peak days — peak rates do not
    apply at all. Per Steve 2026-05-11: grid is usable any time on these days.

    Fixed dates: New Year's, Independence Day, Christmas.
    Floating: Memorial Day (last Mon May), Labor Day (1st Mon Sep),
    Thanksgiving (4th Thu Nov).
    """
    y, m, d = dt.year, dt.month, dt.day
    if (m, d) in {(1, 1), (7, 4), (12, 25)}:
        return True
    if m == 5 and dt.date() == _last_weekday_of_month(y, 5, 0):
        return True
    if m == 9 and dt.date() == _nth_weekday_of_month(y, 9, 0, 1):
        return True
    if m == 11 and dt.date() == _nth_weekday_of_month(y, 11, 3, 4):
        return True
    return False

def is_weekend_or_holiday(dt: datetime) -> bool:
    """Saturday, Sunday, or SRP holiday — days when no peak applies."""
    return dt.weekday() >= 5 or is_srp_holiday(dt)

def is_peak(dt: datetime) -> bool:
    """True if dt falls in an SRP on-peak window (weekdays only, non-holiday)."""
    if is_weekend_or_holiday(dt):
        return False
    h = dt.hour
    s = get_season(dt.month)
    if s == "WINTER":
        return (5 <= h < 9) or (17 <= h < 21)
    return 14 <= h < 20          # SUMMER and SUMMER_PEAK

def is_pre_peak(dt: datetime) -> bool:
    """True if dt is in the 2-hour preparation window before a peak."""
    if is_weekend_or_holiday(dt) or is_peak(dt):
        return False
    h = dt.hour
    s = get_season(dt.month)
    if s == "WINTER":
        return (3 <= h < 5) or (15 <= h < 17)
    return 12 <= h < 14

def is_top_off_window(dt: datetime) -> bool:
    """True if dt is in the post-peak grid top-off window.

    9–11pm every night (weekday + weekend + holiday) — aligned with the 9pm
    day→night comfort drop (76°F → 73°F) so grid assists during the heavy
    cooling stage.
    """
    return 21 <= dt.hour < 23

def early_topoff_due(dt: datetime, battery_pct: float) -> bool:
    """True if the summer pre-peak charge should start before noon today.

    Steve 2026-12-06: start the top-off early on low-battery mornings. The
    charge needs (100 - battery%) / TBC_CHARGE_PCT_PER_HR hours plus a buffer;
    if that no longer fits before 2pm, start now. Summer weekdays only,
    9am–noon (noon onward the regular pre-peak window takes over).
    """
    if is_weekend_or_holiday(dt) or get_season(dt.month) == "WINTER":
        return False
    hour_frac = dt.hour + dt.minute / 60
    if not (EARLY_TOPOFF_EARLIEST_H <= hour_frac < 12):
        return False
    hrs_to_peak = 14 - hour_frac
    hrs_needed  = max(0.0, 100 - battery_pct) / TBC_CHARGE_PCT_PER_HR + EARLY_TOPOFF_BUFFER_HRS
    return hrs_needed >= hrs_to_peak

def is_nighttime(dt: datetime) -> bool:
    return dt.hour >= 21 or dt.hour < 5

def comfort_temp(dt: datetime, mode: str = "COOL") -> int:
    """Comfort setpoint for the time of day and thermostat mode."""
    if mode == "HEAT":
        return HEAT_NIGHT_COMFORT if is_nighttime(dt) else HEAT_DAY_COMFORT
    return NIGHT_COMFORT if is_nighttime(dt) else DAY_COMFORT

def house_hvac_mode(nest_devs: dict, dt: datetime) -> str:
    """HEAT or COOL, from what the thermostats are actually set to.

    Thermostats in ECO are ignored. If they disagree or are OFF/HEATCOOL,
    fall back to the season (winter → HEAT, otherwise COOL).
    """
    modes = {d.get("hvac_mode") for d in (nest_devs or {}).values() if not d.get("eco_active")}
    if modes == {"HEAT"}:
        return "HEAT"
    if modes == {"COOL"}:
        return "COOL"
    return "HEAT" if get_season(dt.month) == "WINTER" else "COOL"

def current_peak(dt: datetime) -> str | None:
    """Key into PEAKS for the peak window dt falls in, or None."""
    if not is_peak(dt):
        return None
    if get_season(dt.month) == "WINTER":
        return "winter_am" if dt.hour < 12 else "winter_pm"
    return "summer"

def winter_morning_topoff(dt: datetime) -> bool:
    """Winter weekdays 3–5am: grid top-off before the 5am peak (Steve 2026-12-06).

    Overnight the Powerwall runs on battery (self-consumption) while the heat
    pump holds the night setpoint, so it reaches the 5am peak partly drained.
    TBC mode for these two off-peak hours lets Tesla refill it first.
    """
    start, end = WINTER_TOPOFF_HOURS
    return (get_season(dt.month) == "WINTER" and not is_weekend_or_holiday(dt)
            and start <= dt.hour < end)

def get_peak_sub_phase(dt: datetime) -> str | None:
    """Classify the current sub-phase within a peak window."""
    if not is_peak(dt):
        return None
    s = get_season(dt.month)
    if s == "WINTER":
        return "morning_peak" if dt.hour < 9 else "evening_peak"
    return "solar_supported_peak" if dt.hour < 17 else "solar_gone_peak"

def poll_interval_minutes(dt: datetime) -> int:
    """How often the agent should run checks given current phase."""
    sub = get_peak_sub_phase(dt)
    if sub == "solar_gone_peak":   return 5
    if sub == "solar_supported_peak": return 10
    if sub in ("morning_peak", "evening_peak"): return 10
    if is_pre_peak(dt):            return 15
    if is_nighttime(dt):           return 60
    return 15

def hours_until_next_peak(dt: datetime) -> float:
    """Scan forward up to 24h to find hours until next peak starts."""
    for i in range(1, 145):          # 10-min steps × 144 = 24h
        candidate = dt + timedelta(minutes=i * 10)
        if is_peak(candidate) and not is_peak(dt):
            return i * 10 / 60
    return 24.0

# ═══════════════════════════════════════════════════════════════════════════
# SOLAR OUTPUT MODEL  (Silfab 400HC+ × 16, Mesa AZ)
# ═══════════════════════════════════════════════════════════════════════════
DC_CAPACITY_KW = 6.4      # 16 × 400W
TEMP_COEFF     = -0.0036  # -0.36%/°C
SOLAR_START    = 7.5      # effective generation start (decimal hour)
SOLAR_END      = 17.5     # effective generation end

def calc_solar_kw(hour_frac: float, outside_f: float) -> float:
    """Estimate solar output at a given fractional hour and outside temperature."""
    if hour_frac < SOLAR_START or hour_frac >= SOLAR_END:
        return 0.0
    progress    = (hour_frac - SOLAR_START) / (SOLAR_END - SOLAR_START)
    curve       = math.sin(progress * math.pi)
    outside_c   = (outside_f - 32) * 5 / 9
    panel_c     = outside_c + 25
    temp_derate = 1 + TEMP_COEFF * (panel_c - 25)
    return max(0.0, round(DC_CAPACITY_KW * curve * temp_derate * 0.80, 2))

def theoretical_peak_solar_kwh(outside_f: float) -> float:
    """Clear-sky solar kWh expected during the 2–8pm peak window."""
    total = sum(calc_solar_kw(h, outside_f) for h in range(14, 20))
    return max(0.1, total)

# ═══════════════════════════════════════════════════════════════════════════
# LEARNING MODEL  (linear regression, temperature → net depletion)
# ═══════════════════════════════════════════════════════════════════════════

def linear_regression(points: list[dict]) -> dict | None:
    """Fit y = slope*x + intercept. points = [{"x": ..., "y": ...}, ...]"""
    n = len(points)
    if n < 2:
        return None
    sx  = sum(p["x"] for p in points)
    sy  = sum(p["y"] for p in points)
    sxy = sum(p["x"] * p["y"] for p in points)
    sx2 = sum(p["x"] ** 2 for p in points)
    d   = n * sx2 - sx * sx
    if abs(d) < 1e-10:
        return None
    slope     = (n * sxy - sx * sy) / d
    intercept = (sy - slope * sx) / n
    y_mean    = sy / n
    ss_tot = sum((p["y"] - y_mean) ** 2 for p in points)
    ss_res = sum((p["y"] - (slope * p["x"] + intercept)) ** 2 for p in points)
    r2 = 1 - ss_res / ss_tot if ss_tot > 1e-10 else 1.0
    return {"slope": round(slope, 4), "intercept": round(intercept, 3), "r2": round(r2, 3)}

def build_regressions(history: list[dict], season: str) -> dict:
    """Return {"net": regression|None, "solar": regression|None, "n": int}"""
    relevant = [
        d for d in history
        if d.get("season") == season
        and d.get("net_kwh_depleted") is not None
        and d.get("solar_kwh_peak") is not None
    ]
    if len(relevant) < MIN_LEARNING_SAMPLES:
        return {"net": None, "solar": None, "n": len(relevant)}
    return {
        "net":   linear_regression([{"x": d["day_high_f"], "y": d["net_kwh_depleted"]} for d in relevant]),
        "solar": linear_regression([{"x": d["day_high_f"], "y": d["solar_kwh_peak"]}   for d in relevant]),
        "n":     len(relevant),
    }

def predict_target(regressions: dict, forecast_f: float, season: str) -> int:
    """Predict targetPrePeak % for tomorrow given forecast temperature."""
    fallback = {"SUMMER_PEAK": 92, "SUMMER": 85, "WINTER": 78}[season]
    if not regressions.get("net"):
        return fallback
    reg = regressions["net"]
    proj_kwh = max(0, reg["slope"] * forecast_f + reg["intercept"])
    proj_pct = proj_kwh / BATTERY_KWH * 100
    target   = proj_pct + SAFETY_BUFFER_PCT
    return round(max(70, min(97, target)))

# ═══════════════════════════════════════════════════════════════════════════
# MARGIN TIERS  (maps kWh buffer → thermostat setback delta)
# ═══════════════════════════════════════════════════════════════════════════

def calc_margin_tier(kwh_margin: float, battery_pct: float) -> dict:
    if battery_pct <= BATTERY_FLOOR + 5:
        return {"setback": CRIT_SETBACK,  "label": "Critical",    "color": "RED"}
    if kwh_margin < 0.5:
        return {"setback": MAX_SETBACK,   "label": "Tight",       "color": "RED"}
    if kwh_margin < 1.5:
        return {"setback": 3,             "label": "Watchful",    "color": "ORANGE"}
    if kwh_margin < 3.0:
        return {"setback": 2,             "label": "Cautious",    "color": "YELLOW"}
    if kwh_margin < 5.0:
        return {"setback": 1,             "label": "Comfortable", "color": "YELLOW"}
    return          {"setback": 0,        "label": "Ample",       "color": "GREEN"}

# Steve 2026-05-12: comfort-first canon. Tier table alone fires "Tight" at
# t=0 on hot days even when solar is still carrying the load. Ceiling rises
# +1°F per elapsed peak hour and clamps the tier's setback. Summer peak only;
# winter peak left unconstrained for now.
def peak_setback_ceiling(dt: datetime) -> int:
    if not is_peak(dt) or get_season(dt.month) == "WINTER":
        return CRIT_SETBACK
    hours_elapsed = dt.hour - 14   # summer peak starts at 14:00
    return min(MAX_SETBACK, max(0, hours_elapsed))
# Steve 2026-12-06 (Option A): the ceiling above is no longer used in summer
# peak. On 6/25 it held the setback down for ~2.5h while the battery drained
# to the floor. Summer peak now uses the comfort-first planner below. Kept for the
# dashboard/history and as reference.

# ═══════════════════════════════════════════════════════════════════════════
# SUMMER PEAK PLANNER  (comfort first, Option A — no grid during peak)
# ═══════════════════════════════════════════════════════════════════════════

def default_learned_params() -> dict:
    """Starting point for the self-tuning peak planner (Steve 2026-12-06).

    One 8pm/9am/9pm battery target and one typical-day profile per peak
    window (summer 2–8pm, winter 5–9am, winter 5–9pm), each learned
    separately by the daily review.
    """
    return {
        "end_target_pct": {k: PEAK_END_TARGET_DEFAULT for k in PEAKS},
        "profiles": {
            k: {"load":  {str(h): v for h, v in p["load"].items()},
                "solar": {str(h): v for h, v in p["solar"].items()}}
            for k, p in DEFAULT_PROFILES.items()
        },
        "reviews": [],
        "changes": [],
        "created": datetime.now(TZ).date().isoformat(),
    }

def load_learned_params() -> dict:
    params = default_learned_params()
    if LEARNED_FILE.exists():
        try:
            saved = json.loads(LEARNED_FILE.read_text())
            for k in ("reviews", "changes", "created"):
                if k in saved:
                    params[k] = saved[k]
            if isinstance(saved.get("end_target_pct"), dict):
                params["end_target_pct"].update(saved["end_target_pct"])
            for key, prof in (saved.get("profiles") or {}).items():
                if key in params["profiles"]:
                    params["profiles"][key]["load"].update(prof.get("load", {}))
                    params["profiles"][key]["solar"].update(prof.get("solar", {}))
        except Exception as e:
            log.warning(f"learned_params.json unreadable, using defaults: {e}")
    for k, t in params["end_target_pct"].items():
        params["end_target_pct"][k] = max(PEAK_END_TARGET_MIN, min(PEAK_END_TARGET_MAX, t))
    return params

def save_learned_params(params: dict) -> None:
    LEARNED_FILE.parent.mkdir(parents=True, exist_ok=True)
    params["reviews"] = params.get("reviews", [])[-REVIEW_KEEP:]
    params["changes"] = params.get("changes", [])[-REVIEW_KEEP:]
    LEARNED_FILE.write_text(json.dumps(params, indent=2, default=str))

def peak_samples_for(samples: list[dict], day: date, until: datetime, key: str) -> list[dict]:
    """Measured reads inside peak window `key` on `day`, up to `until`.

    samples: [{"t", "load", "solar", "batt", "delta"}, ...] from state.json.
    Pre-peak reads are excluded so pre-conditioning load doesn't leak in.
    """
    start, end = PEAKS[key]["start"], PEAKS[key]["end"]
    rows = []
    for s in samples or []:
        try:
            t = datetime.fromisoformat(s["t"])
        except (KeyError, ValueError):
            continue
        if t.date() == day and start <= t.hour < end and t <= until:
            rows.append({**s, "dt": t})
    return rows

def baseline_load(load_kw: float, delta: float) -> float:
    """Undo the effect of a setback: what the load would have been at the
    comfort setpoint (works the same for heating and cooling)."""
    cut = max(0.3, 1 - SETBACK_LOAD_CUT * max(0.0, delta or 0))
    return NON_HVAC_KW + max(0.0, load_kw - NON_HVAC_KW) / cut

def peak_prior_load(key: str, season: str, forecast_f: float) -> float:
    """Load scale before any of today's peak has been measured.

    Summer: forecast high vs the profile's reference high. Winter: 1.0
    (the learned profile already reflects typical winter mornings/evenings).
    """
    if key == "summer":
        return hvac_load_kw(season, forecast_f) / hvac_load_kw(season, PROFILE_REF_HIGH_F)
    return 1.0

def peak_scales(rows: list[dict], now: datetime, key: str, prior_load: float, params: dict) -> dict:
    """Today's load and solar compared with the learned typical peak.

    Measured ÷ profile over the reads so far, blended with the prior by hours
    elapsed so one heavy or cloudy half-hour doesn't swing the projection.
    Measured load is converted back to its comfort-setpoint equivalent first.
    """
    prof = params["profiles"][key]
    lp, sp = prof["load"], prof["solar"]
    elapsed = max(0.0, now.hour + now.minute / 60 - PEAKS[key]["start"])
    if len(rows) < 3 or elapsed < 0.4:
        return {"load": prior_load, "solar": 1.0, "src": "prior"}
    meas_load  = sum(baseline_load(r["load"], r.get("delta", 0)) for r in rows) / len(rows)
    meas_solar = sum(r["solar"] for r in rows) / len(rows)
    prof_load  = sum(lp[str(r["dt"].hour)] for r in rows) / len(rows)
    prof_solar = sum(sp[str(r["dt"].hour)] for r in rows) / len(rows)
    w = elapsed / (elapsed + PROFILE_PRIOR_HRS)
    load_scale = w * (meas_load / max(0.1, prof_load)) + (1 - w) * prior_load
    if prof_solar > 0.3:
        solar_scale = w * max(0.05, min(1.5, meas_solar / prof_solar)) + (1 - w)
    else:
        solar_scale = 1.0
    return {"load": load_scale, "solar": solar_scale,
            "src": f"{len(rows)} peak reads, {elapsed:.1f}h"}

def simulate_peak(start_h: float, end_h: float, soc: float, plan, scales: dict, prof: dict) -> dict:
    """Step the battery forward to the end of the peak under a setback plan.

    plan(hour_frac) → °F of setback (in the energy-saving direction). Solar
    above the house load refills the battery (capped at 100%) — the HVAC can
    lean on the battery while the sun is strong because the sun puts it back.
    """
    lp, sp = prof["load"], prof["solar"]
    t, min_soc, degree_hrs, max_d, hot_hrs = start_h, soc, 0.0, 0, 0.0
    while t < end_h - 1e-9:
        dt_h  = min(PLAN_STEP_HRS, end_h - t)
        hr    = str(int(t))
        d     = plan(t)
        cut   = max(0.3, 1 - SETBACK_LOAD_CUT * d)
        load  = lp.get(hr, 0) * scales["load"]
        load  = NON_HVAC_KW + max(0.0, load - NON_HVAC_KW) * cut
        solar = sp.get(hr, 0) * scales["solar"]
        soc   = min(100.0, soc - (load - solar) * dt_h / BATTERY_KWH * 100)
        min_soc     = min(min_soc, soc)
        degree_hrs += d * dt_h
        max_d       = max(max_d, d)
        hot_hrs    += dt_h if d > 2 else 0.0
        t += dt_h
    return {"end_soc": soc, "min_soc": min_soc, "degree_hrs": degree_hrs,
            "max_d": max_d, "hot_hrs": hot_hrs}

def comfort_cost(sim: dict, hours: float) -> float:
    """Expected comfort-score loss of a plan, using the dashboard score's own
    weights: 10 pts per °F of average discomfort over the peak, 5 per °F of
    worst moment, up to 15 for time spent more than 2°F off."""
    return sim["degree_hrs"] / hours * 10 + sim["max_d"] * 5 + sim["hot_hrs"] / hours * 15

def plan_peak(now: datetime, key: str, soc: float, scales: dict, params: dict,
              max_setback: int = CRIT_SETBACK) -> dict:
    """Most comfortable plan that still ends the peak at its battery target.

    Candidates: hold the comfort setpoint until time T, then a setback of d
    °F to the end of the peak (T in 15-min steps, d 1–6), plus "never set
    back". Feasible plans end at ≥ the target and never dip within 2% of the
    floor. The cheapest by comfort_cost wins; its setback for right now is
    applied. Setbacks land at the last responsible moment.
    """
    end    = float(PEAKS[key]["end"])
    hours  = float(PEAKS[key]["end"] - PEAKS[key]["start"])
    prof   = params["profiles"][key]
    start  = now.hour + now.minute / 60
    target = params["end_target_pct"][key]
    best   = None
    times  = [start]
    t = math.floor(start / PLAN_STEP_HRS + 1) * PLAN_STEP_HRS
    while t < end - 1e-9:
        times.append(t)
        t += PLAN_STEP_HRS
    candidates = [(end, 0)] + [(T, d) for T in times for d in range(1, max_setback + 1)]
    for T, d in candidates:
        sim = simulate_peak(start, end, soc, lambda h, T=T, d=d: d if h >= T - 1e-9 else 0, scales, prof)
        if sim["end_soc"] < target or sim["min_soc"] < BATTERY_FLOOR + 2:
            continue
        cost = comfort_cost(sim, hours)
        if best is None or cost < best["cost"] - 1e-9:
            best = {"T": T, "d": d, "cost": cost, **sim}
    if best is None:
        sim = simulate_peak(start, end, soc, lambda h: max_setback, scales, prof)
        return {"now_delta": max_setback, "feasible": False, "T": start, "d": max_setback,
                "cost": comfort_cost(sim, hours), **sim}
    best["now_delta"] = best["d"] if best["T"] <= start + 1e-9 else 0
    best["feasible"]  = True
    return best

def rate_limit_setback(target: int, prev: int) -> int:
    """Up at most SETBACK_MAX_STEP_UP °F per cycle, down 1 °F per cycle."""
    if target > prev:
        return min(target, prev + SETBACK_MAX_STEP_UP)
    if target < prev:
        return max(target, prev - 1)
    return target

def budget_tier(delta: int) -> dict:
    """Dashboard label/color for a chosen peak setback."""
    if delta <= 0: return {"setback": delta, "label": "Ample",       "color": "GREEN"}
    if delta == 1: return {"setback": delta, "label": "Comfortable", "color": "YELLOW"}
    if delta == 2: return {"setback": delta, "label": "Cautious",    "color": "YELLOW"}
    if delta == 3: return {"setback": delta, "label": "Watchful",    "color": "ORANGE"}
    if delta == 4: return {"setback": delta, "label": "Tight",       "color": "RED"}
    return              {"setback": delta, "label": "Critical",    "color": "RED"}

def clock(h: float) -> str:
    """15.25 → '3:15pm'."""
    hh, mm = int(h), int(round((h % 1) * 60))
    if mm == 60:
        hh, mm = hh + 1, 0
    return f"{hh % 12 or 12}:{mm:02d}{'am' if hh < 12 else 'pm'}"

# ═══════════════════════════════════════════════════════════════════════════
# DAILY PEAK REVIEW  (self-tuning, Steve 2026-12-06)
# ═══════════════════════════════════════════════════════════════════════════

def review_peak_day(state: dict, params: dict, day: date, now: datetime,
                    key: str, mode: str) -> dict | None:
    """After a peak: what went right, what went wrong, and adjust.

    Learns two things per peak window, within limits, and records every change:
      1. The typical hourly load (at the comfort setpoint) and solar shape —
         nudged 20% toward what was measured today.
      2. The end-of-peak battery target (default 20%, limits 18–28%) — raised
         1 point after a day that ran lower than planned; lowered 1 point
         after five straight days on plan.
    """
    rows = peak_samples_for(state.get("power_samples", []), day, now, key)
    if len(rows) < 6:
        return None
    spec     = PEAKS[key]
    fkey     = f"{day.isoformat()}:{key}"
    forecast = (state.get("peak_forecasts") or {}).get(fkey, {})
    target   = params["end_target_pct"][key]
    start_b  = rows[0].get("batt")
    end_b    = rows[-1].get("batt")
    min_b    = min((r.get("batt") for r in rows if r.get("batt") is not None), default=None)
    deltas   = [r.get("delta", 0) or 0 for r in rows]
    avg_d    = sum(deltas) / len(deltas)
    max_d    = max(deltas)
    first_up = next((r["dt"] for r in rows if (r.get("delta") or 0) > 0), None)
    late_h   = spec["start"] + (spec["end"] - spec["start"]) / 2
    base     = HEAT_DAY_COMFORT if mode == "HEAT" else DAY_COMFORT
    score    = compute_comfort_score(day.isoformat(), baseline=base, heat=(mode == "HEAT"),
                                     hours=(spec["start"], spec["end"]))
    right, wrong, changes = [], [], []

    # ── Battery outcome vs plan ──────────────────────────────────────────
    if end_b is not None:
        if min_b is not None and min_b < target - 3:
            wrong.append(f"battery fell to {min_b:.0f}% (target {target}%): projection too optimistic")
        elif end_b > target + 10 and avg_d > 0.5:
            wrong.append(f"ended at {end_b:.0f}% with avg {avg_d:.1f}°F setback: comfort given up with "
                         f"{(end_b - target) / 100 * BATTERY_KWH:.1f}kWh unused")
        elif end_b >= target - 3:
            right.append(f"ended at {end_b:.0f}% vs target {target}%")
        if forecast.get("end_soc_pred") is not None:
            err = end_b - forecast["end_soc_pred"]
            (right if abs(err) <= 5 else wrong).append(
                f"forecast at {forecast.get('at')} said {forecast['end_soc_pred']:.0f}%, actual {end_b:.0f}% ({err:+.0f})")
    if max_d == 0:
        right.append(f"held {base}°F through the whole peak")
    elif first_up:
        first_h = first_up.hour + first_up.minute / 60
        (right if first_h >= late_h else wrong).append(
            f"first setback at {clock(first_h)}, max {max_d}°F")
    if score:
        (right if score["comfort_score"] >= 90 else wrong).append(
            f"comfort score {score['comfort_score']:.0f}")

    # Steve 2026-12-07: if a thermostat was in ECO at any point in this peak,
    # the load isn't what the house uses at the comfort setpoint — log the
    # review, but learn nothing from it.
    eco_peak = any(r.get("eco") for r in rows)
    if eco_peak:
        changes.append("learning skipped: thermostat in ECO during peak")
        review = {
            "date": day.isoformat(), "peak": key, "mode": mode, "eco": True,
            "start_batt": start_b, "end_batt": end_b, "min_batt": min_b, "target": target,
            "forecast_end": forecast.get("end_soc_pred"),
            "avg_setback": round(avg_d, 2), "max_setback": max_d,
            "first_setback": first_up.strftime("%H:%M") if first_up else None,
            "comfort_score": score["comfort_score"] if score else None,
            "on_plan": None, "right": right, "wrong": wrong, "changes": changes,
        }
        params["reviews"].append(review)
        return review

    # ── Learn the typical peak (comfort-setpoint load, solar) ───────────────
    prof = params["profiles"][key]
    by_hour: dict[int, list[dict]] = {}
    for r in rows:
        by_hour.setdefault(r["dt"].hour, []).append(r)
    for h, hr_rows in by_hour.items():
        if len(hr_rows) < 2:
            continue
        hk = str(h)
        m_load  = sum(baseline_load(r["load"], r.get("delta", 0)) for r in hr_rows) / len(hr_rows)
        m_solar = sum(r["solar"] for r in hr_rows) / len(hr_rows)
        old_l, old_s = prof["load"][hk], prof["solar"][hk]
        prof["load"][hk]  = round(min(10.0, max(0.3, old_l + PROFILE_LEARN_RATE * (m_load - old_l))), 2)
        prof["solar"][hk] = round(min(6.5, max(0.0, old_s + PROFILE_LEARN_RATE * (m_solar - old_s))), 2)
    changes.append("typical-peak profile nudged 20% toward today")

    # ── Adjust the end-of-peak target, within limits ──────────────────────
    recent = [r for r in params.get("reviews", [])
              if r.get("peak") == key and not r.get("eco")][-(TARGET_LOWER_AFTER_DAYS - 1):]
    on_plan_today = (min_b is not None and min_b >= target - 3 and end_b is not None
                     and (forecast.get("end_soc_pred") is None
                          or abs(end_b - forecast["end_soc_pred"]) <= 5))
    new_target = target
    if min_b is not None and min_b < target - 3:
        new_target = min(PEAK_END_TARGET_MAX, target + 1)
    elif (on_plan_today and len(recent) == TARGET_LOWER_AFTER_DAYS - 1
          and all(r.get("on_plan") for r in recent)):
        new_target = max(PEAK_END_TARGET_MIN, target - 1)
    if new_target != target:
        changes.append(f"{spec['label']} end target {target}% → {new_target}%")
        params["changes"].append({"date": day.isoformat(), "peak": key,
                                  "end_target_pct": [target, new_target],
                                  "why": "ran lower than planned" if new_target > target
                                         else f"{TARGET_LOWER_AFTER_DAYS} days on plan"})
        params["end_target_pct"][key] = new_target

    review = {
        "date": day.isoformat(), "peak": key, "mode": mode,
        "start_batt": start_b, "end_batt": end_b, "min_batt": min_b, "target": target,
        "forecast_end": forecast.get("end_soc_pred"),
        "avg_setback": round(avg_d, 2), "max_setback": max_d,
        "first_setback": first_up.strftime("%H:%M") if first_up else None,
        "comfort_score": score["comfort_score"] if score else None,
        "on_plan": on_plan_today, "right": right, "wrong": wrong, "changes": changes,
    }
    params["reviews"].append(review)
    return review

# ═══════════════════════════════════════════════════════════════════════════
# OVERNIGHT VIABILITY
# ═══════════════════════════════════════════════════════════════════════════

def assess_overnight(battery_pct: float, season: str) -> dict:
    hrs_to_solar  = 24 - 21 + SOLAR_START   # 9pm → 7:30am ≈ 10.5h
    night_load_kw = 0.9 if season == "WINTER" else 1.3
    kwh_needed    = hrs_to_solar * night_load_kw
    kwh_avail     = ((battery_pct - BATTERY_FLOOR) / 100) * BATTERY_KWH
    margin        = kwh_avail - kwh_needed
    return {
        "can_go_off_grid": margin > 1.5,
        "kwh_needed":  round(kwh_needed, 1),
        "kwh_avail":   round(kwh_avail, 1),
        "margin":      round(margin, 1),
        "hrs_to_solar": round(hrs_to_solar, 1),
    }

# ═══════════════════════════════════════════════════════════════════════════
# AGENT DECISION ENGINE
# ═══════════════════════════════════════════════════════════════════════════

def hvac_load_kw(season: str, outside_f: float | None = None) -> float:
    """Whole-house HVAC load (kW) during peak, temperature-scaled.

    Calibrated 2026-06-01 against 20 days of day_history battery-depletion data
    + 96 peak comfort_log rows. The previous flat per-zone model (SUMMER 2.0 →
    4.0 kW for two zones) overestimated real draw by ~4-8×: measured whole-house
    peak load is ~0.5 kW median on mild days, rising to ~1.3 kW average on
    105-107°F days (5/11, 5/12). That flat model pinned calc_margin_tier to
    "Tight" on 65/96 peak rows even with the battery at 70-100% — comfort was
    only preserved because Option B's ceiling clamped the bogus setback.

    Model: 0.7 kW floor + 0.06 kW per °F above 85°F. Winter unchanged-ish.
    Returns WHOLE-HOUSE load (both zones), not per-zone — callers multiply by
    duration, not by zone count.
    """
    if season == "WINTER":
        base = 0.9
    else:  # SUMMER, SUMMER_PEAK
        base = 0.7
    if outside_f is not None and outside_f > 85:
        base += (outside_f - 85) * 0.06
    return base

def run_agent(state: dict, config: dict, history: list[dict],
              learned: dict | None = None) -> dict:
    """
    Core decision function. Returns a dict with:
      thermostat_targets   — {zone_id: temp_f}
      grid_allowed         — bool
      lever                — "grid" | "temp" | "both" | "none"
      decisions            — list of human-readable strings
      poll_interval_mins   — int
      target_pre_peak      — int (%)
    """
    now            = datetime.now(TZ)
    season         = get_season(now.month)
    sub_phase      = get_peak_sub_phase(now)
    peak           = is_peak(now)
    pre_peak       = is_pre_peak(now)
    top_off_win    = is_top_off_window(now)
    night          = is_nighttime(now)
    hour_frac      = now.hour + now.minute / 60
    # HEAT or COOL, from the thermostats (Steve 2026-12-06). In HEAT a setback
    # lowers the setpoint, so every "+d°F setback" is applied as base − d.
    hvac_mode      = state.get("hvac_mode") or ("HEAT" if season == "WINTER" else "COOL")
    direction      = -1 if hvac_mode == "HEAT" else 1

    battery_pct  = state["battery_pct"]
    outside_f    = state["outside_temp_f"]
    solar_kw     = state.get("solar_kw", calc_solar_kw(hour_frac, outside_f))
    forecast_f   = state.get("forecast_temp_f", outside_f)
    hold_state   = state.get("hold_state", {
        "family": {"type": "agent", "held_temp": comfort_temp(now, hvac_mode)},
        "guest":  {"type": "agent", "held_temp": comfort_temp(now, hvac_mode)},
    })

    # Baseline comfort
    default_comfort = comfort_temp(now, hvac_mode)

    # Per-zone baselines (held temp or schedule default)
    zone_baselines = {
        z: (hold_state[z]["held_temp"]
            if hold_state.get(z, {}).get("type", "agent") != "agent"
            else default_comfort)
        for z in ("family", "guest")
    }
    effective_comfort = (zone_baselines["family"] + zone_baselines["guest"]) / 2

    # Whole-house HVAC load, temperature-scaled (calibrated 2026-06-01).
    hvac_base = hvac_load_kw(season, outside_f)
    # Hold load extra — extra kW vs schedule default. hvac_base is whole-house,
    # so split per zone (÷2) before scaling each zone's hold delta.
    hold_load_extra = sum(
        max(0, (default_comfort - zone_baselines[z]) * (hvac_base / 2) * 0.05)
        for z in ("family", "guest")
    )

    # Steve 2026-05-12: regression scrapped. TBC noon-to-midnight charges to
    # 100% via TOU schedule naturally; agent's job is just to flip the mode
    # and pre-cool. target_pp = 100 keeps the batt_good gate honest so the
    # pre-peak Lever 1 log line stays accurate until the battery is full.
    regressions = build_regressions(history, season)  # kept for dashboard history
    base_target = predict_target(regressions, forecast_f, season)  # informational only
    hold_adj    = round(min(10, hold_load_extra * 5))
    target_pp   = 100

    # Battery math
    batt_floor  = BATTERY_FLOOR
    batt_usable = ((battery_pct - batt_floor) / 100) * BATTERY_KWH
    batt_low    = battery_pct <= batt_floor + 5
    batt_good   = battery_pct >= target_pp

    # Whole-house load at a given setback delta from baseline. hvac_base is
    # already whole-house (both zones), so do NOT sum over zones. A positive
    # delta (warmer setpoint) reduces load ~5%/°F.
    def total_load(delta: float) -> float:
        return max(0.3, hvac_base * (1 + delta * 0.05))

    decisions     = []
    thermo_delta  = 0       # °F above/below each zone's baseline
    grid_allowed  = False
    lever         = "none"
    # Steve 2026-05-12: Powerwall sits in TBC (autonomous) from noon through
    # midnight — covers pre-peak charge, peak hold, post-peak coast, top-off,
    # and late evening as one continuous TOU-driven block. Self-consumption
    # midnight→noon lets the battery coast overnight and recharge from solar
    # in the morning.
    # Steve 2026-12-06: on low-battery summer mornings the TBC block starts
    # early (see early_topoff_due). Latched for the rest of the day so the
    # mode doesn't flip back and forth before noon.
    today_str     = now.date().isoformat()
    early_topoff  = (state.get("early_topoff_date") == today_str and now.hour < 12) \
                    or early_topoff_due(now, battery_pct)
    # Steve 2026-12-06: winter weekdays 3–5am also run TBC so Tesla refills the
    # battery (off-peak) before the 5am peak instead of starting it drained.
    winter_topoff  = winter_morning_topoff(now)
    powerwall_mode = "autonomous" if (12 <= now.hour < 24 or early_topoff or winter_topoff) else "self_consumption"
    margin_tier   = {"setback": 0, "label": "Ample", "color": "GREEN"}
    peak_plan     = None
    setback_since = None
    if learned is None:
        learned = load_learned_params()
    poll_mins     = poll_interval_minutes(now)

    hold_note = (
        f" | Hold: family={zone_baselines['family']}°F guest={zone_baselines['guest']}°F"
        if any(hold_state.get(z, {}).get("type", "agent") != "agent" for z in ("family", "guest"))
        else ""
    )

    # ── PEAK ────────────────────────────────────────────────────────────────
    if peak:
        grid_allowed = False
        lever        = "temp"

        # Comfort-first planner, Option A (Steve 2026-12-06): no grid during
        # peak. Same planner for the summer 2–8pm peak (COOL) and the winter
        # 5–9am / 5–9pm peaks (HEAT); only the direction of a setback differs.
        pkey   = current_peak(now)
        p_end  = clock(PEAKS[pkey]["end"])
        rows   = peak_samples_for(state.get("power_samples", []), now.date(), now, pkey)
        scales = peak_scales(rows, now, pkey, peak_prior_load(pkey, season, forecast_f), learned)
        # Largest setback the Nest will actually accept from the comfort
        # setpoint: cooling 76→80°F = 4°F; heating 70→64°F = 6°F.
        max_sb = (min(CRIT_SETBACK, HEAT_DAY_COMFORT - SETPOINT_HEAT_MIN) if hvac_mode == "HEAT"
                  else min(CRIT_SETBACK, SETPOINT_COOL_MAX - DAY_COMFORT))
        plan   = plan_peak(now, pkey, battery_pct, scales, learned, max_sb)
        target = learned["end_target_pct"][pkey]

        last = state.get("last_decision") or {}
        # Setback in effect last cycle, same peak today; at the first read of a
        # peak start from 0 (pre-conditioning deltas are negative) so the first
        # step is also ≤ 2°F.
        same_peak  = (last.get("is_peak") and last.get("peak_key") == pkey
                      and str(last.get("timestamp", ""))[:10] == today_str)
        prev_delta = max(0, last.get("thermo_delta", 0) or 0) if same_peak else 0
        prev_since = last.get("setback_since") if same_peak else None

        # Brake (Steve 2026-12-08, from Jason's replay: on 11 of 155 peak days
        # the setback reversed 2+ times, e.g. 6/26 80→76→80°F in 35 min). A
        # setback shuts the compressors off, load drops, the plan sees spare
        # battery and lowers the setpoint, the compressors restart, and the
        # setback comes back. So once a setback is applied it is only lowered
        # after holding ≥ SETBACK_MIN_HOLD_MIN, and only if holding the lower
        # level to the end of peak still clears the target by
        # SETBACK_RELAX_MARGIN_PCT. Raising stays immediate (≤ 2°F per cycle).
        desired    = plan["now_delta"]
        brake_note = ""
        if desired < prev_delta:
            held_min = 0.0
            if prev_since:
                try:
                    held_min = (now - datetime.fromisoformat(prev_since)).total_seconds() / 60
                except ValueError:
                    held_min = 0.0
            lower = prev_delta - 1
            relax = simulate_peak(hour_frac, float(PEAKS[pkey]["end"]), battery_pct,
                                  lambda h, d=lower: d, scales, learned["profiles"][pkey])
            clears = (relax["end_soc"] >= target + SETBACK_RELAX_MARGIN_PCT
                      and relax["min_soc"] >= BATTERY_FLOOR + 2)
            if held_min < SETBACK_MIN_HOLD_MIN or not clears:
                desired    = prev_delta
                brake_note = (f" | brake: holding {prev_delta}°F ("
                              + (f"held {held_min:.0f}/{SETBACK_MIN_HOLD_MIN} min"
                                 if held_min < SETBACK_MIN_HOLD_MIN
                                 else f"{lower}°F ends {relax['end_soc']:.0f}% < {target + SETBACK_RELAX_MARGIN_PCT}%")
                              + ")")
        if batt_low:
            thermo_delta = max_sb
        else:
            thermo_delta = rate_limit_setback(desired, prev_delta)
        setback_since = prev_since if (same_peak and thermo_delta == prev_delta and prev_since)                         else now.isoformat()
        margin_tier = budget_tier(thermo_delta)
        peak_plan   = {
            "peak": pkey, "end_soc_pred": round(plan["end_soc"], 1),
            "min_soc_pred": round(plan["min_soc"], 1), "plan_T": plan["T"], "plan_d": plan["d"],
            "feasible": plan["feasible"], "target": target,
            "load_scale": round(scales["load"], 3), "solar_scale": round(scales["solar"], 3),
        }

        word   = "cooler" if hvac_mode == "HEAT" else "warmer"
        indoor = state.get("indoor_temps", {})
        indoor_note = " | inside " + ", ".join(
            f"{z} {indoor[z]:.0f}°F" for z in ("family", "guest") if indoor.get(z) is not None
        ) if indoor else ""
        if plan["feasible"] and plan["d"] == 0:
            plan_txt = f"hold {default_comfort}°F to {p_end}"
        elif plan["feasible"]:
            plan_txt = f"hold {default_comfort}°F until {clock(plan['T'])}, then {plan['d']}°F {word}"
        else:
            plan_txt = f"no plan reaches {target}% — max setback"
        decisions.append(
            f"{'🔥' if hvac_mode == 'HEAT' else '☀️ '} Peak plan ({hvac_mode.lower()}, {PEAKS[pkey]['label']}): {plan_txt} | "
            f"battery {battery_pct:.0f}% → {plan['end_soc']:.0f}% at {p_end} (target {target}%, "
            f"low {plan['min_soc']:.0f}%) | load ×{scales['load']:.2f}, solar ×{scales['solar']:.2f} vs typical "
            f"({scales['src']}) | now {state.get('load_kw', 0):.1f}kW load/{solar_kw:.1f}kW solar, "
            f"out {outside_f:.0f}°F{indoor_note} → {margin_tier['label']}{brake_note}{hold_note}"
        )
        if not plan["feasible"]:
            decisions.append(
                f"⚠️  Battery can't reach {target}% at {p_end} even {max_sb}°F {word}. "
                f"Option A: no grid; protecting the floor."
            )
        decisions.append(f"🌡️  {thermo_delta}°F {word} → family {zone_baselines['family']+direction*thermo_delta}°F, guest {zone_baselines['guest']+direction*thermo_delta}°F | Every {poll_mins}min")

    # ── PRE-PEAK ─────────────────────────────────────────────────────────────
    elif pre_peak:
        if hvac_mode == "HEAT":
            # Pre-heat (Steve 2026-12-06): bank warmth before the peak so the
            # heat pump can coast into it. Morning (Steve 2026-12-07): only in
            # the last 30 min before the 5am peak (4:30–5am); 3–4:30am stays at
            # the 68°F night setpoint while the battery tops off. The morning
            # pre-heat starts from the 70°F daytime setpoint, so the house is
            # 70°F+ when the peak starts. Evening pre-heat: the full 3–5pm.
            morning      = now.hour < 12
            preheat_now  = (not morning) or hour_frac >= 5 - MORNING_PREHEAT_HRS
            if preheat_now:
                for z in ("family", "guest"):
                    if hold_state.get(z, {}).get("type", "agent") == "agent":
                        zone_baselines[z] = HEAT_DAY_COMFORT
                thermo_delta = -MAX_PREHEAT
            else:
                thermo_delta = 0
            lever        = "both" if not batt_good else "temp"
            grid_allowed = not batt_good
            charge_note  = (f"🔋 TBC top-off toward {target_pp}% | {battery_pct:.0f}% now | "
                            f"{(target_pp - battery_pct) / 100 * BATTERY_KWH:.1f}kWh needed | "
                            if not batt_good else f"✅ Battery ready ({battery_pct:.0f}%) | ")
            decisions.append(f"{charge_note}" + (f"pre-heat to {HEAT_DAY_COMFORT + MAX_PREHEAT}°F" if preheat_now
                             else f"holding night setpoint; pre-heat starts {clock(5 - MORNING_PREHEAT_HRS)}") + hold_note)
            decisions.append(f"🌡️  family {zone_baselines['family']+direction*thermo_delta}°F, guest {zone_baselines['guest']+direction*thermo_delta}°F")
        elif not batt_good:
            lever        = "both"
            grid_allowed = True
            pre_cool_deg = MAX_PRECOOL                      # 73°F (Steve 2026-12-06)
            thermo_delta = -pre_cool_deg
            kwh_deficit  = (target_pp - battery_pct) / 100 * BATTERY_KWH
            decisions.append(f"🔋 Lever 1 (TBC): Charging toward {target_pp}% | {battery_pct:.0f}% now | {kwh_deficit:.1f}kWh needed{hold_note}")
            decisions.append(f"🌡️  Lever 2 (pre-cool): family {zone_baselines['family']+direction*thermo_delta}°F, guest {zone_baselines['guest']+direction*thermo_delta}°F ({pre_cool_deg}°F below baseline)")
        else:
            # Steve 2026-12-07: same 73°F pre-cool whether or not the battery
            # is full. Pre-cool runs on grid/solar before 2pm, never on the
            # battery, so its state doesn't change what the house should bank.
            lever        = "temp"
            thermo_delta = -MAX_PRECOOL                     # 73°F
            decisions.append(f"✅ Battery ready ({battery_pct:.0f}%) — pre-cool to {zone_baselines['family']-MAX_PRECOOL}°F{hold_note}")
            decisions.append(f"🌡️  family {zone_baselines['family']+direction*thermo_delta}°F, guest {zone_baselines['guest']+direction*thermo_delta}°F")

    # ── DAILY TOP-OFF ────────────────────────────────────────────────────────
    elif top_off_win:
        top_off_done = battery_pct >= 99.5
        lever        = "none" if top_off_done else "grid"
        thermo_delta = 0
        if not top_off_done:
            grid_allowed   = True
            kwh_to_full    = max(0, (100 - battery_pct) / 100 * BATTERY_KWH)
            mins_to_full  = math.ceil(kwh_to_full / GRID_CHARGE_KW * 60)
            energy_rate   = 7.30 if season != "WINTER" else 7.38
            decisions.append(f"🔌 Daily top-off (TBC) | {battery_pct:.0f}% now | {kwh_to_full:.1f}kWh | ~{mins_to_full}min | {energy_rate}¢/kWh")
        else:
            og = assess_overnight(battery_pct, season)
            grid_allowed = not og["can_go_off_grid"]
            if og["can_go_off_grid"]:
                decisions.append(f"✅ Top-off complete | Off-grid overnight GO | {og['margin']}kWh margin")
            else:
                decisions.append(f"🔌 Top-off complete | Grid overnight (margin only {og['margin']}kWh)")

    # ── EARLY TOP-OFF (summer, low-battery mornings) ─────────────────────────
    # Steve 2026-12-06. Replaces the reasoning of the 2026-05-09 removal below:
    # June showed the 12–2pm window can't fill a battery under ~30%.
    elif early_topoff:
        lever        = "grid"
        grid_allowed = True
        thermo_delta = 0
        hrs_needed   = max(0.0, 100 - battery_pct) / TBC_CHARGE_PCT_PER_HR
        decisions.append(
            f"🔌 Early top-off (TBC from {now.strftime('%H:%M')}) | {battery_pct:.0f}% now | "
            f"~{hrs_needed:.1f}h to full at ~{TBC_CHARGE_PCT_PER_HR}%/h vs {14 - hour_frac:.1f}h to peak | off-peak grid{hold_note}"
        )

    # ── NIGHTTIME ────────────────────────────────────────────────────────────
    # Steve 2026-05-12: overnight assist scrapped. Battery coasts from midnight
    # to ~5am in self_consumption mode (set by the noon→midnight default rule);
    # solar recharges in the morning. Tesla still pulls grid as needed when the
    # battery hits the reserve floor, but the agent never forces it.
    elif night:
        thermo_delta = 0
        lever        = "none"
        grid_allowed = False
        og = assess_overnight(battery_pct, season)  # informational only
        decisions.append(f"🌙 Overnight idle | battery {battery_pct:.0f}% | margin {og['margin']}kWh | levers idle{hold_note}")

    # ── SOLAR WINDOW ─────────────────────────────────────────────────────────
    # Solar-only — no grid trigger here. Pre-peak (12–2pm) backstops if solar
    # falls short; on low summer mornings the EARLY TOP-OFF branch above starts
    # it sooner (2026-12-06). Steve approved removing this branch's grid-charge arm 2026-05-09:
    # the Self-Powered → autonomous mode flip would cap import at ~1.7 kW anyway,
    # and pre-peak has the time and headroom to refill at full TBC rate.
    elif solar_kw > 0:
        thermo_delta = 0
        lever = "none"
        decisions.append(f"☀️  Solar {solar_kw:.1f}kW | {battery_pct:.0f}% → {target_pp}% | {'on track' if not batt_good else 'battery ready'}{hold_note}")

    # ── OFF-PEAK DEFAULT ──────────────────────────────────────────────────────
    # Steve 2026-05-12: post-peak 8pm gap covered by TBC default — falls through here.
    # Idle only — active grid-charge arm removed 2026-05-09 (Steve approved).
    # Pre-peak (12–2pm) and top-off (9–11pm) handle all forced charging via TBC.
    else:
        thermo_delta = 0
        lever = "none"
        grid_allowed = False
        decisions.append(f"😌 Off-peak | battery {battery_pct:.0f}% | {'on track' if not batt_good else 'ready'} | levers idle{hold_note}")

    # ── Build per-zone thermostat targets ─────────────────────────────────────
    thermostat_targets = {}
    for zone_id in ("family", "guest"):
        base = zone_baselines[zone_id]
        raw  = base + direction * thermo_delta
        if hvac_mode == "HEAT":
            # Heat: never below night comfort − critical setback (62°F), never
            # above the daytime pre-heat (72°F) unless a manual hold is higher.
            lo, hi = HEAT_NIGHT_COMFORT - CRIT_SETBACK, max(HEAT_DAY_COMFORT + MAX_PREHEAT, round(base))
            lo, hi = max(lo, SETPOINT_HEAT_MIN), min(hi, SETPOINT_HEAT_MAX)
        else:
            lo, hi = NIGHT_COMFORT - 1, DAY_COMFORT + CRIT_SETBACK
            lo, hi = max(lo, SETPOINT_COOL_MIN), min(hi, SETPOINT_COOL_MAX)
        # Steve 2026-12-06: clamp to the Nest limits HERE, so the stored target
        # is what the Nest actually gets. Storing 82°F while the Nest held 80°F
        # was read as a manual change and re-sent every cycle.
        thermostat_targets[zone_id] = max(lo, min(hi, round(raw)))

    return {
        "thermostat_targets":  thermostat_targets,
        "thermo_delta":        thermo_delta,
        "zone_baselines":      zone_baselines,
        "grid_allowed":        grid_allowed,
        "lever":               lever,
        "margin_tier":         margin_tier,
        "decisions":           decisions,
        "poll_interval_mins":  poll_mins,
        "target_pre_peak":     target_pp,
        "powerwall_mode":      powerwall_mode,
        "base_target":         base_target,
        "hold_adj":            hold_adj,
        "season":              season,
        "sub_phase":           sub_phase,
        "is_peak":             peak,
        "is_pre_peak":         pre_peak,
        "is_top_off":          top_off_win,
        "early_topoff":        early_topoff,
        "peak_plan":           peak_plan,
        "peak_key":            current_peak(now),
        "setback_since":       setback_since,
        "hvac_mode":           hvac_mode,
        "winter_topoff":       winter_topoff,
        "is_night":            night,
        "solar_kw":            solar_kw,
        "timestamp":           now.isoformat(),
    }

# ═══════════════════════════════════════════════════════════════════════════
# TESLA POWERWALL API
# ═══════════════════════════════════════════════════════════════════════════

def get_powerwall_state(tesla: TeslaFleet, config: dict) -> dict:
    """
    Fetch live Powerwall state. Returns:
      battery_pct, solar_kw, load_kw, grid_kw, grid_active
    """
    if tesla is None:
        return {}
    try:
        products = tesla.api("PRODUCT_LIST")["response"]
        site_id  = None
        for p in products:
            if p.get("resource_type") == "battery":
                site_id = p["energy_site_id"]
                break

        if site_id is None:
            # Fall back to config
            site_id = config.get("tesla_site_id")

        data = tesla.api("SITE_DATA", path_vars={"site_id": site_id})["response"]

        battery_pct = data.get("percentage_charged", 0)
        solar_kw    = data.get("solar_power", 0) / 1000
        load_kw     = data.get("load_power", 0) / 1000
        grid_kw     = data.get("grid_power", 0) / 1000   # positive = importing
        grid_active = data.get("grid_status") == "Active"

        log.info(f"Powerwall: {battery_pct:.0f}% | Solar {solar_kw:.1f}kW | Load {load_kw:.1f}kW | Grid {grid_kw:+.1f}kW")
        return {
            "battery_pct":  round(battery_pct, 1),
            "solar_kw":     round(solar_kw, 2),
            "load_kw":      round(load_kw, 2),
            "grid_kw":      round(grid_kw, 2),
            "grid_active":  grid_active,
        }
    except Exception as e:
        log.error(f"Powerwall API error: {e}")
        return {}

def set_powerwall_mode(tesla: TeslaFleet, config: dict, powerwall_mode: str) -> None:
    """
    Set Powerwall operating mode.

    Steve 2026-05-12 redesign — two states, time-based:
      - autonomous (Time-Based Control), noon to midnight. Tesla follows the
        homeowner's TOU schedule end-to-end: grid-charges pre-peak to 100%,
        discharges through peak (refuses grid import per TOU), tops off at 9–11pm,
        idles late evening. Agent's only peak-window job is thermostat (Lever 2).
      - self_consumption, midnight to noon. Battery coasts overnight; solar
        recharges through the morning. Tesla still pulls grid when the battery
        hits the reserve floor, but the agent doesn't force overnight charging.

    Reserve floor (BATTERY_FLOOR, 15%) is set manually once in the Tesla app
    by the homeowner. Agent never writes backup_reserve_percent; setting reserve
    and autonomous mode simultaneously made Tesla revert to Self-Powered behavior
    and throttle grid import to ~1.7 kW (verified 2026-05-09).
    """
    if tesla is None:
        log.warning("Tesla not authorized — skipping Powerwall mode set")
        return
    try:
        site_id = config.get("tesla_site_id")
        if not site_id:
            products = tesla.api("PRODUCT_LIST")["response"]
            for p in products:
                if p.get("resource_type") == "battery":
                    site_id = p["energy_site_id"]
                    break
        if not site_id:
            log.error("Powerwall site_id not found — cannot set mode")
            return

        tesla.api("BATTERY_OPERATION_MODE",
                  path_vars={"site_id": site_id},
                  default_real_mode=powerwall_mode)

        log.info(f"Powerwall mode → {powerwall_mode}")
    except Exception as e:
        log.error(f"Powerwall set mode error: {e}")

# ═══════════════════════════════════════════════════════════════════════════
# GOOGLE NEST SDM API
# ═══════════════════════════════════════════════════════════════════════════
NEST_SCOPES = ["https://www.googleapis.com/auth/sdm.service"]

def get_nest_credentials(config: dict) -> Credentials:
    """Load or refresh OAuth2 credentials for Nest SDM."""
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), NEST_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                config["nest_client_secrets_file"], NEST_SCOPES
            )
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return creds

def get_nest_state(config: dict) -> dict:
    """
    Fetch current thermostat state for all Nest devices.
    Returns {zone_id: {"current_temp_f": float, "set_temp_f": float, "device_name": str}}
    """
    try:
        creds    = get_nest_credentials(config)
        headers  = {"Authorization": f"Bearer {creds.token}"}
        project  = config["nest_project_id"]
        url      = f"https://smartdevicemanagement.googleapis.com/v1/enterprises/{project}/devices"
        resp     = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()

        devices  = resp.json().get("devices", [])
        result   = {}
        zone_map = config.get("nest_zone_map", {})  # {"device_name_fragment": "family"|"guest"}

        for device in devices:
            traits    = device.get("traits", {})
            temp_trait = traits.get("sdm.devices.traits.Temperature", {})
            heat_trait = traits.get("sdm.devices.traits.ThermostatTemperatureSetpoint", {})
            info_trait = traits.get("sdm.devices.traits.Info", {})
            eco_trait  = traits.get("sdm.devices.traits.ThermostatEco", {})
            mode_trait = traits.get("sdm.devices.traits.ThermostatMode", {})
            hvac_trait = traits.get("sdm.devices.traits.ThermostatHvac", {})
            hum_trait  = traits.get("sdm.devices.traits.Humidity", {})
            eco_active = eco_trait.get("mode", "OFF") != "OFF"
            hvac_mode  = mode_trait.get("mode", "OFF")
            hvac_status = hvac_trait.get("status", "")   # HEATING / COOLING / OFF
            humidity   = hum_trait.get("ambientHumidityPercent")

            name_display = info_trait.get("customName") or ""
            if not name_display:
                # Fall back to the parent room's displayName (e.g. "Family Room")
                for rel in device.get("parentRelations", []):
                    if rel.get("displayName"):
                        name_display = rel["displayName"]
                        break
            if not name_display:
                name_display = device["name"]
            ambient_c    = temp_trait.get("ambientTemperatureCelsius", 0)
            heat_c       = heat_trait.get("heatCelsius", heat_trait.get("coolCelsius", 0))

            ambient_f = round(ambient_c * 9/5 + 32, 1)
            set_f     = round(heat_c * 9/5 + 32, 1)

            # Map device to zone id via config
            zone_id = None
            for fragment, zid in zone_map.items():
                if fragment.lower() in name_display.lower():
                    zone_id = zid
                    break

            if zone_id:
                result[zone_id] = {
                    "current_temp_f": ambient_f,
                    "set_temp_f":     set_f,
                    "device_name":    name_display,
                    "device_id":      device["name"],
                    "eco_active":     eco_active,
                    "hvac_mode":      hvac_mode,
                    "hvac_status":    hvac_status,
                    "humidity_pct":   humidity,
                }
                eco_tag = " [ECO]" if eco_active else ""
                log.info(f"Nest [{zone_id}] {name_display}: current {ambient_f}°F, set {set_f}°F, mode {hvac_mode}{eco_tag}")

        return result
    except Exception as e:
        log.error(f"Nest GET error: {e}")
        return {}

SETPOINT_COOL_MIN = 65
SETPOINT_COOL_MAX = 80
SETPOINT_HEAT_MIN = 62
SETPOINT_HEAT_MAX = 78

def set_nest_temp(config: dict, device_id: str, target_f: float, zone_label: str, hvac_mode: str = "") -> bool:
    """
    Push a new setpoint to a Nest thermostat — Steve's canon season-based logic.
    SetCool in summer, SetHeat in winter, SetRange in shoulder months.
    User is expected to manually keep the thermostat in COOL or HEAT mode
    matching the SRP season.

    Setpoints are clamped (Option C) to keep Nest from auto-flipping to ECO
    when the agent commands a far-from-room-temp setpoint:
      cool:  65–80°F   (caps Critical tier at 80°F instead of canon's 82°F)
      heat:  62–78°F
    """
    try:
        creds    = get_nest_credentials(config)
        headers  = {
            "Authorization": f"Bearer {creds.token}",
            "Content-Type":  "application/json",
        }
        season    = get_season(datetime.now(TZ).month)
        # Steve 2026-12-06: follow the thermostat's actual mode when it is
        # HEAT or COOL; fall back to the season otherwise.
        if hvac_mode == "COOL":
            season = "SUMMER"
        elif hvac_mode == "HEAT":
            season = "WINTER"
        # Clamp by mode/season (matches the command we're about to send)
        if season in ("SUMMER", "SUMMER_PEAK"):
            clamped_f = max(SETPOINT_COOL_MIN, min(SETPOINT_COOL_MAX, target_f))
        elif season == "WINTER":
            clamped_f = max(SETPOINT_HEAT_MIN, min(SETPOINT_HEAT_MAX, target_f))
        else:
            clamped_f = max(SETPOINT_HEAT_MIN, min(SETPOINT_COOL_MAX, target_f))
        if clamped_f != target_f:
            log.info(f"Nest [{zone_label}] target {target_f}°F clamped to {clamped_f}°F")
            target_f = clamped_f
        target_c  = round((target_f - 32) * 5 / 9, 1)

        if season in ("SUMMER", "SUMMER_PEAK"):
            command = "sdm.devices.commands.ThermostatTemperatureSetpoint.SetCool"
            body    = {"params": {"coolCelsius": target_c}}
        elif season == "WINTER":
            command = "sdm.devices.commands.ThermostatTemperatureSetpoint.SetHeat"
            body    = {"params": {"heatCelsius": target_c}}
        else:
            command = "sdm.devices.commands.ThermostatTemperatureSetpoint.SetRange"
            body    = {"params": {"heatCelsius": target_c - 1, "coolCelsius": target_c + 1}}

        body["command"] = command
        project = config["nest_project_id"]
        url     = f"https://smartdevicemanagement.googleapis.com/v1/{device_id}:executeCommand"
        resp    = requests.post(url, headers=headers, json=body, timeout=10)
        resp.raise_for_status()
        log.info(f"Nest [{zone_label}] → {target_f}°F ({target_c}°C) via {command.split('.')[-1]}")
        return True
    except Exception as e:
        log.error(f"Nest SET error [{zone_label}]: {e}")
        return False

def detect_manual_override(nest_state: dict, last_agent_targets: dict) -> dict[str, bool]:
    """
    Compare current Nest setpoints against what the agent last commanded.
    Returns {zone_id: True} if a manual override is detected.
    """
    overrides = {}
    for zone_id, state in nest_state.items():
        # Steve 2026-12-06: ECO reports no setpoint (reads as 32°F) — not a
        # manual change, and the agent stays out of ECO anyway.
        if state.get("eco_active"):
            continue
        last_target = last_agent_targets.get(zone_id)
        if last_target is not None:
            current_set = state.get("set_temp_f", last_target)
            # Steve 2026-12-06: a manual change is ≥ 1°F (one press on the
            # Nest). Was > 0.5°F, which caught the Nest's own 0.5°C (0.9°F)
            # setpoint rounding as a "manual hold".
            if abs(current_set - last_target) >= OVERRIDE_MIN_F:
                overrides[zone_id] = True
                log.info(f"Manual override detected [{zone_id}]: set {current_set}°F vs agent {last_target}°F")
    return overrides

# ═══════════════════════════════════════════════════════════════════════════
# WEATHER — Open-Meteo (free, no API key, covers Mesa AZ)
# ═══════════════════════════════════════════════════════════════════════════

def get_forecast_temp(lat: float = 33.4152, lon: float = -111.8315) -> float | None:
    """
    Fetch tomorrow's forecasted high temperature (°F) for Mesa AZ.
    Uses Open-Meteo free API — no key required.
    """
    try:
        url    = "https://api.open-meteo.com/v1/forecast"
        params = {
            "latitude":             lat,
            "longitude":            lon,
            "daily":                "temperature_2m_max",
            "temperature_unit":     "fahrenheit",
            "timezone":             "America/Phoenix",
            "forecast_days":        2,
        }
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        # Index 0 = today, index 1 = tomorrow
        tomorrow_high = data["daily"]["temperature_2m_max"][1]
        log.info(f"Tomorrow forecast high: {tomorrow_high}°F")
        return tomorrow_high
    except Exception as e:
        log.error(f"Weather API error: {e}")
        return None

def get_current_temp(lat: float = 33.4152, lon: float = -111.8315) -> float | None:
    """Fetch current outside temperature for Mesa AZ."""
    try:
        url    = "https://api.open-meteo.com/v1/forecast"
        params = {
            "latitude":         lat,
            "longitude":        lon,
            "current_weather":  True,
            "temperature_unit": "fahrenheit",
            "timezone":         "America/Phoenix",
        }
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        temp = resp.json()["current_weather"]["temperature"]
        log.info(f"Current outside temp: {temp}°F")
        return temp
    except Exception as e:
        log.error(f"Current weather error: {e}")
        return None

# ═══════════════════════════════════════════════════════════════════════════
# LEARNING DATA RECORDING
# ═══════════════════════════════════════════════════════════════════════════

def load_history() -> list[dict]:
    if HISTORY_FILE.exists():
        return json.loads(HISTORY_FILE.read_text())
    return []

def save_history(history: list[dict]) -> None:
    # Keep last 60 days
    HISTORY_FILE.write_text(json.dumps(history[-60:], indent=2))

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}

def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))

COMFORT_LOG_COLUMNS = [
    "timestamp", "season", "sub_phase", "is_peak", "is_pre_peak", "is_top_off",
    "family_temp_f", "family_set_f", "family_hvac", "family_humidity_pct",
    "guest_temp_f", "guest_set_f", "guest_hvac", "guest_humidity_pct",
    "outside_f", "battery_pct", "solar_kw", "load_kw", "grid_kw",
    "margin_tier", "lever", "powerwall_mode",
]

def write_comfort_log(now: datetime, nest_devs: dict, state: dict, decision: dict) -> None:
    """Append one row per cycle to comfort_log.csv.

    Schema is COMFORT_LOG_COLUMNS. Missing trait values write empty cells
    so the file stays valid even when Nest is unreachable or returns partial data.
    """
    def z(zone, key):
        return nest_devs.get(zone, {}).get(key, "")

    row = {
        "timestamp":           now.isoformat(timespec="seconds"),
        "season":              decision.get("season", ""),
        "sub_phase":           decision.get("sub_phase") or "",
        "is_peak":             decision.get("is_peak", False),
        "is_pre_peak":         decision.get("is_pre_peak", False),
        "is_top_off":          decision.get("is_top_off", False),
        "family_temp_f":       z("family", "current_temp_f"),
        "family_set_f":        z("family", "set_temp_f"),
        "family_hvac":         z("family", "hvac_status"),
        "family_humidity_pct": z("family", "humidity_pct"),
        "guest_temp_f":        z("guest", "current_temp_f"),
        "guest_set_f":         z("guest", "set_temp_f"),
        "guest_hvac":          z("guest", "hvac_status"),
        "guest_humidity_pct":  z("guest", "humidity_pct"),
        "outside_f":           state.get("outside_temp_f", ""),
        "battery_pct":         state.get("battery_pct", ""),
        "solar_kw":            state.get("solar_kw", ""),
        "load_kw":             state.get("load_kw", ""),
        "grid_kw":             state.get("grid_kw", ""),
        "margin_tier":         (decision.get("margin_tier") or {}).get("label", ""),
        "lever":               decision.get("lever", ""),
        "powerwall_mode":      decision.get("powerwall_mode", ""),
    }

    write_header = not COMFORT_LOG.exists()
    try:
        with open(COMFORT_LOG, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=COMFORT_LOG_COLUMNS)
            if write_header:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        log.warning(f"comfort_log write failed: {e}")

def update_daily_record(state: dict, pwall: dict, dt: datetime) -> dict:
    """
    Update the in-progress day record with peak entry/exit battery data
    and accumulated solar during peak.
    """
    dr     = state.get("day_record", {})
    season = get_season(dt.month)
    in_pk  = is_peak(dt)
    batt   = pwall.get("battery_pct")
    sol_kw = pwall.get("solar_kw", 0)

    # Track daily high temp
    outside_f = state.get("outside_temp_f", 70)
    dr["day_high_f"]  = max(dr.get("day_high_f", 0), outside_f)
    dr["season"]      = season

    # Peak entry
    was_in_peak = state.get("was_in_peak", False)
    if in_pk and not was_in_peak and batt is not None:
        dr["batt_at_peak_start"] = batt
        dr["solar_kwh_peak"]     = 0.0
        dr["solar_kwh_phase1"]   = 0.0
        log.info(f"Peak entry recorded: battery {batt:.0f}%")

    # Accumulate solar during peak (every tick ≈ poll_interval / 60 hours)
    if in_pk and batt is not None:
        step_hrs = state.get("poll_interval_mins", 15) / 60
        dr["solar_kwh_peak"]  = dr.get("solar_kwh_peak", 0) + sol_kw * step_hrs
        if dt.hour < 17:   # phase 1 = 2–5pm
            dr["solar_kwh_phase1"] = dr.get("solar_kwh_phase1", 0) + sol_kw * step_hrs

    # Peak exit — compute depletion
    if not in_pk and was_in_peak and batt is not None:
        start = dr.get("batt_at_peak_start")
        if start is not None:
            gross = max(0, start - batt)
            gross_kwh = round(gross / 100 * BATTERY_KWH, 2)
            solar_kwh = round(dr.get("solar_kwh_peak", 0), 2)
            net_kwh   = round(max(0, gross_kwh - solar_kwh), 2)
            theor     = theoretical_peak_solar_kwh(outside_f)
            cloud     = round(min(1, solar_kwh / theor), 3)
            coverage  = round(solar_kwh / gross_kwh * 100, 1) if gross_kwh > 0 else 0
            dr.update({
                "batt_at_peak_end":    batt,
                "gross_kwh_depleted":  gross_kwh,
                "solar_kwh_peak":      solar_kwh,
                "solar_kwh_phase1":    round(dr.get("solar_kwh_phase1", 0), 2),
                "net_kwh_depleted":    net_kwh,
                "cloud_factor":        cloud,
                "peak_solar_coverage": coverage,
            })
            log.info(f"Peak exit: gross {gross_kwh}kWh, solar {solar_kwh}kWh, net {net_kwh}kWh, cloud {cloud:.0%}")

    state["day_record"]  = dr
    state["was_in_peak"] = in_pk
    return state

def compute_comfort_score(date_str: str, baseline: float | None = None,
                          heat: bool | None = None,
                          hours: tuple[int, int] | None = None) -> dict | None:
    """Passive comfort score (0-100) for one day's peak window, from comfort_log.

    PURE MEASUREMENT — drives no decisions. Added 2026-06-01 (Sprint 2 Item 4
    Step 2) so every change to the agent can be judged against an objective
    comfort metric before any learning model is built. Penalizes drift to the
    uncomfortable side (too warm cooling / too cold heating, averaged over the
    whole peak), overshoot beyond the designed pre-conditioning, worst moment,
    time well off, volatility, and zone equity (both zones weigh equally).
    Since 2026-12-06 the planner and daily review optimize against it.

    Reads the peak rows for date_str directly from comfort_log.csv. Returns None
    if there aren't enough peak samples to score (e.g. a weekend with no peak).
    """
    if heat is None:
        # Steve 2026-12-06: winter is heating season — score against 70°F, and
        # too COLD is the heavily penalised side. `hours` limits to one peak.
        heat = get_season(int(date_str[5:7])) == "WINTER"
    if baseline is None:
        baseline = HEAT_DAY_COMFORT if heat else DAY_COMFORT
    if not COMFORT_LOG.exists():
        return None
    fam_t, fam_s, gst_t, gst_s, window = [], [], [], [], []
    try:
        with COMFORT_LOG.open() as f:
            for row in csv.DictReader(f):
                if not row.get("timestamp", "").startswith(date_str):
                    continue
                if row.get("is_peak") != "True":
                    continue
                if hours is not None:
                    try:
                        hr = int(row["timestamp"][11:13])
                    except (ValueError, KeyError):
                        continue
                    if not (hours[0] <= hr < hours[1]):
                        continue
                try:
                    ft = float(row["family_temp_f"])
                    fs_ = float(row["family_set_f"])
                    gt = float(row["guest_temp_f"])
                    gs = gt if not row.get("guest_set_f") else float(row["guest_set_f"])
                except (ValueError, KeyError):
                    continue
                fam_t.append(ft); fam_s.append(fs_); gst_t.append(gt); gst_s.append(gs)
                # Which peak window (winter has a morning and an evening one).
                window.append(row.get("timestamp", "")[11:13] < "12")
    except Exception as e:
        log.warning(f"comfort score read failed: {e}")
        return None

    n = len(fam_t)
    if n < 2:
        return None

    # "Above" = the uncomfortable side: too warm when cooling, too cold when
    # heating. Field names (cs_avg_above, …) kept for the dashboard.
    if heat:
        temps_dir = lambda t: baseline - t
    else:
        temps_dir = lambda t: t - baseline
    temps    = fam_t + gst_t   # both zones count equally (Steve 2026-12-06)

    # Steve 2026-12-06: averages are over the WHOLE peak, so discomfort is
    # weighted by how long it lasted (1°F warm for 5 min ≠ 1°F warm all peak).
    avg_above = sum(max(0.0, temps_dir(t)) for t in temps) / len(temps)
    # Steve 2026-12-06: pre-cooling / pre-heating that carries into the peak
    # is the designed float, not a fault. Only the part BEYOND the designed
    # pre-conditioning (MAX_PRECOOL below 76°F cooling, MAX_PREHEAT above 70°F
    # heating) counts as overshoot.
    precond = MAX_PREHEAT if heat else MAX_PRECOOL
    avg_below = sum(max(0.0, -temps_dir(t) - precond) for t in temps) / len(temps)
    max_above = max((temps_dir(t) for t in temps), default=0.0)
    max_above = max(0.0, max_above)
    # Fraction of peak samples more than 2°F above baseline. Was previously a
    # raw count × hardcoded 30-min cadence (poll_min), deducted unbounded at
    # 5 pts/hr — which zeroed the whole score on hot days the agent *intends*
    # to let drift toward the Option B ceiling. Now a bounded 15-pt component
    # (its intended weight): cadence-independent and not double-weighted by zone.
    frac_above2 = sum(1 for t in temps if temps_dir(t) > 2) / len(temps)
    # Steve 2026-12-06: swings only count once a zone has reached the comfort
    # temperature (76°F cooling / 70°F heating) — the drift up from
    # pre-cooling (or down from pre-heating) is the designed float. Measured
    # per zone (zone differences are already scored by zone equity) and
    # averaged by reading count; a zone that never reaches the comfort
    # temperature during peak adds no swing penalty. 0.5°F tolerance for the
    # thermostat's reporting resolution.
    def _from_comfort(series: list[float]) -> list[float]:
        for i, t in enumerate(series):
            if temps_dir(t) >= -0.5:
                return series[i:]
        return []
    swing_sq, swing_n = 0.0, 0
    # Each peak window starts its own float (winter: 5–9am and 5–9pm).
    blocks = []
    for zone in (fam_t, gst_t):
        for w in sorted(set(window)):
            blocks.append(_from_comfort([t for t, x in zip(zone, window) if x == w]))
    for series in blocks:
        if len(series) >= 2:
            m = sum(series) / len(series)
            swing_sq += sum((t - m) ** 2 for t in series)
            swing_n  += len(series)
    std  = (swing_sq / swing_n) ** 0.5 if swing_n else 0.0
    fam_avg = sum(fam_t) / len(fam_t)
    gst_avg = sum(gst_t) / len(gst_t)
    zone_diff = abs(fam_avg - gst_avg)

    score = (
        100
        - avg_above * 10          # each 1°F on the uncomfortable side, averaged over the peak
        - avg_below * 5           # each 1°F of overshoot beyond designed pre-conditioning
        - max_above * 5           # worst hot moment
        - frac_above2 * 15        # time above baseline+2°F (capped at 15-pt weight)
        - std * 3                 # swings, counted from when comfort temp is reached
        - zone_diff * 5           # zone equity
    )
    return {
        "comfort_score":   round(max(0.0, min(100.0, score)), 1),
        "cs_avg_above":    round(avg_above, 2),
        "cs_avg_below":    round(avg_below, 2),
        "cs_max_above":    round(max_above, 2),
        "cs_pct_above2":   round(frac_above2 * 100, 1),
        "cs_std":          round(std, 2),
        "cs_zone_diff":    round(zone_diff, 2),
        "cs_samples":      n,
    }

def maybe_commit_day(state: dict, history: list[dict], dt: datetime) -> tuple[dict, list[dict]]:
    """Commit yesterday's day_record on the first cycle of any new calendar day.

    Cadence-tolerant: works regardless of scheduler clock alignment, restart
    timing, or missed midnight wake-ups. The scheduler runs at HH:20:42 and
    HH:50:42, so the prior wall-clock window (`hour==0 and minute<20`) was
    unreachable.
    """
    last_commit = state.get("last_day_commit", "")
    today_str   = dt.strftime("%Y-%m-%d")
    prev_str    = (dt - timedelta(days=1)).strftime("%Y-%m-%d")

    if last_commit != today_str:
        dr = state.get("day_record", {})
        if dr.get("net_kwh_depleted") is not None:
            dr["date"] = prev_str
            cs = compute_comfort_score(prev_str)
            if cs:
                dr.update(cs)
                log.info(f"Comfort score for {prev_str}: {cs['comfort_score']} "
                         f"(avg_above {cs['cs_avg_above']}°F, max {cs['cs_max_above']}°F, "
                         f"{cs['cs_samples']} peak samples)")
            history.append(dr)
            save_history(history)
            log.info(f"Day record committed: {prev_str} | {dr}")
        state["last_day_commit"] = today_str
        state["day_record"]      = {"day_high_f": 0}  # reset for new day

    return state, history

# ═══════════════════════════════════════════════════════════════════════════
# MAIN CYCLE
# ═══════════════════════════════════════════════════════════════════════════

LOCK_FILE = BASE_DIR / "agent.lock"

def run_cycle(config: dict) -> None:
    """One complete agent cycle: read → decide → act → log."""
    if LOCK_FILE.exists():
        log.warning("Lock file exists — previous cycle still running, skipping")
        return
    LOCK_FILE.touch()
    try:
        _run_cycle(config)
    finally:
        LOCK_FILE.unlink(missing_ok=True)


def _run_cycle(config: dict) -> None:
    now     = datetime.now(TZ)
    log.info(f"=== Agent cycle {now.strftime('%Y-%m-%d %H:%M')} ===")

    # ── Load persistent state ────────────────────────────────────────────────
    state   = load_state()
    history = load_history()

    # ── Authenticate ─────────────────────────────────────────────────────────
    tesla = TeslaFleet(
        client_id=config["tesla_client_id"],
        client_secret=config["tesla_client_secret"],
        redirect_uri=config["tesla_redirect_uri"],
        tokens_file=str(BASE_DIR / "data" / "tesla_tokens.json"),
    )
    if not tesla.authorized:
        log.error("Tesla Fleet API not authorized — visit /oauth/tesla/login. Skipping Tesla actions this cycle.")
        # Continue with Nest only — agent decisions degrade gracefully
        tesla = None

    # ── Read sensors ─────────────────────────────────────────────────────────
    lat = config.get("latitude", 33.4152)
    lon = config.get("longitude", -111.8315)
    pwall     = get_powerwall_state(tesla, config)
    nest_devs = get_nest_state(config)
    outside_f = get_current_temp(lat, lon) or state.get("outside_temp_f", 90)
    forecast_f = get_forecast_temp(lat, lon) or state.get("forecast_temp_f", outside_f)

    state["outside_temp_f"]  = outside_f
    state["forecast_temp_f"] = forecast_f

    if not pwall:
        log.warning("Powerwall data unavailable — skipping cycle")
        return

    # ── Detect manual overrides from Nest ────────────────────────────────────
    last_targets    = state.get("last_agent_targets", {})
    overrides       = detect_manual_override(nest_devs, last_targets)
    hold_state      = state.get("hold_state", {
        "family": {"type": "agent", "held_temp": comfort_temp(now)},
        "guest":  {"type": "agent", "held_temp": comfort_temp(now)},
    })

    # Day→Night (9pm) and Night→Day (5am) resets
    prev_hour = state.get("prev_hour", now.hour)
    if (prev_hour < 21 and now.hour >= 21) or ((prev_hour >= 21 or prev_hour < 5) and now.hour >= 5 and now.hour < 21):
        log.info("Day/Night boundary — releasing all manual holds")
        hold_state = {
            z: {"type": "agent", "held_temp": comfort_temp(now)}
            for z in ("family", "guest")
        }

    # Apply detected overrides as guest holds
    for zone_id, is_overridden in overrides.items():
        if is_overridden and zone_id in nest_devs:
            held_temp = nest_devs[zone_id]["set_temp_f"]
            hold_state[zone_id] = {
                "type":      "guest",
                "held_temp": held_temp,
                "set_at":    now.strftime("%H:%M"),
                "note":      f"Auto-detected override → {held_temp}°F",
            }
            log.info(f"Auto-hold applied [{zone_id}]: {held_temp}°F")

    # Steve 2026-12-06: every peak starts from the comfort setpoint — all holds
    # are released at the first cycle of each peak (summer 2pm, winter 5am and
    # 5pm), so a hold picked up during pre-cool/pre-heat can't anchor the
    # peak at 72–73°F (what happened 6/25 and 6/26). Changes made during the
    # peak itself are still detected and held.
    last_dec  = state.get("last_decision") or {}
    peak_now  = current_peak(now)
    if peak_now and not (last_dec.get("is_peak") and last_dec.get("peak_key") == peak_now
                         and str(last_dec.get("timestamp", ""))[:10] == now.date().isoformat()):
        if any(h.get("type", "agent") != "agent" for h in hold_state.values()):
            log.info(f"Peak start ({PEAKS[peak_now]['label']}) — releasing all holds")
        hold_state = {
            z: {"type": "agent", "held_temp": comfort_temp(now)}
            for z in ("family", "guest")
        }

    state["hold_state"] = hold_state
    state["prev_hour"]  = now.hour

    # ── Merge sensor data into state ─────────────────────────────────────────
    state.update({
        "battery_pct": pwall["battery_pct"],
        "solar_kw":    pwall["solar_kw"],
        "load_kw":     pwall.get("load_kw", 0),
        "grid_kw":     pwall.get("grid_kw", 0),
    })

    # Rolling power samples for the peak energy budget (Steve 2026-12-06).
    # Instantaneous load swings 0.3–9 kW as compressors cycle; the budget
    # averages these instead.
    samples = state.get("power_samples", [])
    # "delta" = setback in effect since the last cycle (what shaped this load).
    last_dec = state.get("last_decision") or {}
    samples.append({"t": now.isoformat(), "load": pwall.get("load_kw", 0) or 0,
                    "solar": pwall.get("solar_kw", 0) or 0,
                    "batt": pwall.get("battery_pct"),
                    "eco": any(d.get("eco_active") for d in nest_devs.values()),
                    "delta": max(0, last_dec.get("thermo_delta", 0) or 0) if last_dec.get("is_peak") else 0})
    keep_after = now - timedelta(minutes=POWER_SAMPLE_KEEP_MIN)
    state["power_samples"] = [
        s for s in samples
        if datetime.fromisoformat(s["t"]) >= keep_after
    ]
    state["indoor_temps"] = {
        z: d.get("current_temp_f") for z, d in nest_devs.items()
        if d.get("current_temp_f")
    }
    # HEAT or COOL from the thermostats themselves (Steve 2026-12-06).
    state["hvac_mode"] = house_hvac_mode(nest_devs, now)

    # ── Update learning day record ────────────────────────────────────────────
    state   = update_daily_record(state, pwall, now)
    state, history = maybe_commit_day(state, history, now)

    # ── Run agent decision engine ─────────────────────────────────────────────
    learned  = load_learned_params()
    decision = run_agent(state, config, history, learned)

    # First plan of each peak = the forecast its review grades.
    forecasts = {k: v for k, v in (state.get("peak_forecasts") or {}).items()
                 if k[:10] >= (now.date() - timedelta(days=2)).isoformat()}
    if decision.get("peak_plan"):
        fkey = f"{now.date().isoformat()}:{decision['peak_plan']['peak']}"
        if fkey not in forecasts:
            forecasts[fkey] = {"at": now.strftime("%H:%M"), **decision["peak_plan"]}
    state["peak_forecasts"] = forecasts

    # Review each peak once it's over (weekdays): right / wrong / adjust.
    # Summer 2–8pm → reviewed from 8pm; winter 5–9am → from 9am; 5–9pm → 9pm.
    done = state.get("reviews_done") or {}
    if not is_weekend_or_holiday(now):
        keys = ("summer",) if get_season(now.month) != "WINTER" else ("winter_am", "winter_pm")
        for key in keys:
            rkey = f"{now.date().isoformat()}:{key}"
            if now.hour < PEAKS[key]["end"] or rkey in done:
                continue
            done[rkey] = True
            try:
                review = review_peak_day(state, learned, now.date(), now, key, state["hvac_mode"])
                if review:
                    save_learned_params(learned)
                    log.info(f"📋 Review {review['date']} {PEAKS[key]['label']} ({review['mode'].lower()}): "
                             f"battery {review['start_batt']}% → {review['end_batt']}% "
                             f"(low {review['min_batt']}%, target {review['target']}%), "
                             f"avg setback {review['avg_setback']}°F, max {review['max_setback']}°F, "
                             f"comfort {review['comfort_score']}")
                    for item in review["right"]:
                        log.info(f"   ✅ {item}")
                    for item in review["wrong"]:
                        log.info(f"   ❌ {item}")
                    for item in review["changes"]:
                        log.info(f"   🔧 {item}")
            except Exception as e:
                log.error(f"Peak review failed ({key}): {e}", exc_info=True)
    state["reviews_done"] = {k: v for k, v in done.items()
                             if k[:10] >= (now.date() - timedelta(days=2)).isoformat()}

    for msg in decision["decisions"]:
        log.info(f"  {msg}")

    log.info(f"  Lever: {decision['lever']} | Grid: {decision['grid_allowed']} | "
             f"targetPrePeak: {decision['target_pre_peak']}% "
             f"(base {decision['base_target']}% + hold adj {decision['hold_adj']}%)")

    # ── Act: set Powerwall mode ───────────────────────────────────────────────
    set_powerwall_mode(
        tesla, config,
        powerwall_mode=decision["powerwall_mode"],
    )

    # ── Act: push thermostat commands ─────────────────────────────────────────
    # What each Nest was actually left at this cycle (ECO zones keep their
    # previous value; they are skipped by override detection).
    delivered = dict(state.get("last_agent_targets", {}))
    for zone_id, target_f in decision["thermostat_targets"].items():
        if zone_id in nest_devs:
            if nest_devs[zone_id].get("eco_active"):
                log.info(f"Nest [{zone_id}] in ECO mode — agent stays out (user override)")
                continue
            device_id = nest_devs[zone_id]["device_id"]
            current   = nest_devs[zone_id]["set_temp_f"]
            # Only push if the target differs from current by more than 0.5°F
            if abs(target_f - current) > 0.5:
                # Stagger Family Room and Guest Wing by 3 min to avoid simultaneous
                # compressor startups (demand charge spike prevention)
                if zone_id == "guest":
                    time.sleep(180)
                if set_nest_temp(config, device_id, target_f, zone_id, nest_devs[zone_id].get("hvac_mode", "")):
                    delivered[zone_id] = target_f
                else:
                    # Steve 2026-12-06: a failed write is not recorded as
                    # delivered — remember what the Nest actually has, so the
                    # next cycle neither flags a false override nor assumes
                    # the change landed.
                    delivered[zone_id] = current
            else:
                delivered[zone_id] = target_f
                log.info(f"Nest [{zone_id}] already at {current}°F — no command needed")
        else:
            log.warning(f"Nest zone [{zone_id}] not found in device list")

    # ── Persist state ─────────────────────────────────────────────────────────
    state["last_agent_targets"] = delivered
    state["last_decision"]      = decision
    state["poll_interval_mins"] = decision["poll_interval_mins"]
    if decision.get("early_topoff") and now.hour < 12:
        if state.get("early_topoff_date") != now.date().isoformat():
            log.info("Early top-off started — watch grid_kw: should reach ~9–12 kW like the noon start, not ~1.7 kW")
        state["early_topoff_date"] = now.date().isoformat()
    save_state(state)

    write_comfort_log(now, nest_devs, state, decision)

    log.info(f"=== Cycle complete — next poll in {decision['poll_interval_mins']} min ===\n")

# ═══════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════

def main():
    if not CONFIG_FILE.exists():
        log.error(f"config.json not found at {CONFIG_FILE}")
        log.error("Copy config.example.json → config.json and fill in your credentials")
        return

    config = json.loads(CONFIG_FILE.read_text())
    log.info("SRP Energy Agent starting")
    log.info(f"Tesla site: {config.get('tesla_site_id', 'auto-detect')}")
    log.info(f"Nest project: {config.get('nest_project_id', '?')}")

    run_cycle(config)

if __name__ == "__main__":
    main()
