"""
Replay harness: run agent.py, unmodified, against every cycle in a production
agent.log.

Usage (Python 3.10+, no extra packages needed):

    python3 tools/replay/replay.py path/to/agent.log [START] [END]

START / END are YYYY-MM-DD (END exclusive); default is the whole log.
Runs the agent.py at the repo root; set AGENT=/path/to/agent.py for another.
Set SEED=/dir to start from copies of state.json / day_history.json /
comfort_log.csv instead of from empty state.

Writes to tools/replay/out/ (git-ignored):
    replay.csv         one row per cycle: logged inputs, simulated setpoints,
                       the agent's targets, commands and holds
    replay_agent.log   the agent's own log, with simulated timestamps
    crashes.json       any exception that escaped a cycle
and prints a summary (crashes, override detections, commands, setback
reversals per peak day).

The log is NOT in the repo: it contains device and project IDs. Copy it from
the server (logs/agent.log).

Real code that runs: _run_cycle, get_nest_state, set_nest_temp,
detect_manual_override, run_agent, planner, reviews, comfort log, state files.
Faked: the clock, Tesla client, HTTP to Google (requests.get/post), weather,
time.sleep.

Inputs per cycle come from the log: Powerwall reading, indoor temps, outside
temp, forecast, thermostat mode/ECO.  Thermostat SETPOINTS are simulated: each
Nest holds whatever the NEW agent last sent it, plus any change in the log that
the OLD agent did not cause (the +0.5C blips, hand changes).

Open loop: the battery/load readings are what really happened under the old
agent. They do not respond to the new agent's choices.
"""
import csv, json, re, sys, types, logging, shutil
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import os
HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
RUN = OUT / "run"
if len(sys.argv) < 2:
    sys.exit(__doc__)
LOGFILE = Path(sys.argv[1])
AGENT = Path(os.environ.get("AGENT") or HERE.parent.parent / "agent.py")
TZ = ZoneInfo("America/Phoenix")
START = sys.argv[2] if len(sys.argv) > 2 else "0000-00-00"
END = sys.argv[3] if len(sys.argv) > 3 else "9999-99-99"

# ---------------------------------------------------------------- parse log
TS = r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \[(\w+)\] "
re_cycle = re.compile(TS + r"=== Agent cycle")
re_pw = re.compile(r"Powerwall: (\d+)% \| Solar ([\d.]+)kW \| Load ([\d.]+)kW \| Grid ([+-][\d.]+)kW")
re_nest = re.compile(r"Nest \[(\w+)\] .*?: current ([\d.]+)°F, set ([\d.]+)°F, mode (\w+)( \[ECO\])?")
re_out = re.compile(r"Current outside temp: ([\d.-]+)°F")
re_fc = re.compile(r"Tomorrow forecast high: ([\d.-]+)°F")
re_cmd = re.compile(r"Nest \[(\w+)\] → ([\d.]+)°F \(([\d.]+)°C\)")
re_ovr = re.compile(r"Manual override detected \[(\w+)\]: set ([\d.]+)°F vs agent ([\d.]+)°F")


def parse():
    cycles, cur = [], None
    with open(LOGFILE, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = re_cycle.match(line)
            if m:
                if cur:
                    cycles.append(cur)
                cur = {"t": datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ),
                       "pw": None, "nest": {}, "out": None, "fc": None, "cmd": {}, "ovr": {}}
                continue
            if cur is None:
                continue
            if (m := re_pw.search(line)):
                cur["pw"] = dict(batt=float(m[1]), solar=float(m[2]), load=float(m[3]), grid=float(m[4]))
            elif (m := re_nest.search(line)):
                cur["nest"][m[1]] = dict(cur=float(m[2]), set=float(m[3]), mode=m[4], eco=bool(m[5]))
            elif (m := re_out.search(line)):
                cur["out"] = float(m[1])
            elif (m := re_fc.search(line)):
                cur["fc"] = float(m[1])
            elif (m := re_cmd.search(line)):
                cur["cmd"][m[1]] = float(m[3])          # Celsius actually sent
            elif (m := re_ovr.search(line)):
                cur["ovr"][m[1]] = (float(m[2]), float(m[3]))
    if cur:
        cycles.append(cur)
    return cycles


def c2f(c):
    return round(c * 9 / 5 + 32, 1)


# ---------------------------------------------------------------- fake world
class World:
    now = None
    cyc = None
    sim_c = {}          # zone -> setpoint (Celsius) the simulated Nest holds
    sent = []           # commands the new agent sent this cycle
    slept = 0


W = World


class FakeDT(datetime):
    @classmethod
    def now(cls, tz=None):
        n = W.now
        return cls(n.year, n.month, n.day, n.hour, n.minute, n.second, tzinfo=n.tzinfo)


class FakeTesla:
    authorized = True

    def __init__(self, *a, **k):
        pass

    def api(self, name, path_vars=None, **kw):
        if name == "PRODUCT_LIST":
            return {"response": [{"resource_type": "battery", "energy_site_id": 1}]}
        if name == "SITE_DATA":
            p = W.cyc["pw"]
            if p is None:
                raise RuntimeError("replay: Powerwall read failed in the original log")
            return {"response": {"percentage_charged": p["batt"], "solar_power": p["solar"] * 1000,
                                 "load_power": p["load"] * 1000, "grid_power": p["grid"] * 1000,
                                 "grid_status": "Active"}}
        return {"response": {}}


class Resp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


DEV = {"family": "enterprises/x/devices/FAMILY", "guest": "enterprises/x/devices/GUEST"}
NAME = {"family": "Family Room", "guest": "Guest Wing"}


def fake_get(url, headers=None, params=None, timeout=None):
    if "smartdevicemanagement" not in url:
        raise RuntimeError("unexpected GET " + url)
    if not W.cyc["nest"]:
        raise RuntimeError("replay: Nest read failed in the original log")
    devs = []
    for z, n in W.cyc["nest"].items():
        sp = {}
        if not n["eco"]:
            key = "heatCelsius" if n["mode"] == "HEAT" else "coolCelsius"
            sp = {key: W.sim_c[z]}
            if n["mode"] == "HEATCOOL":
                sp = {"heatCelsius": W.sim_c[z], "coolCelsius": W.sim_c[z] + 2}
        devs.append({"name": DEV[z], "traits": {
            "sdm.devices.traits.Temperature": {"ambientTemperatureCelsius": (n["cur"] - 32) * 5 / 9},
            "sdm.devices.traits.ThermostatTemperatureSetpoint": sp,
            "sdm.devices.traits.Info": {"customName": NAME[z]},
            "sdm.devices.traits.ThermostatEco": {"mode": "MANUAL_ECO" if n["eco"] else "OFF"},
            "sdm.devices.traits.ThermostatMode": {"mode": n["mode"]},
            "sdm.devices.traits.ThermostatHvac": {"status": "OFF"},
            "sdm.devices.traits.Humidity": {"ambientHumidityPercent": 30}}})
    return Resp({"devices": devs})


def fake_post(url, headers=None, json=None, timeout=None):
    z = "family" if "FAMILY" in url else "guest"
    p = json["params"]
    cmd = json["command"].split(".")[-1]
    mode = W.cyc["nest"][z]["mode"]
    # The real API rejects a command that does not match the thermostat's mode.
    ok = {"SetCool": mode == "COOL", "SetHeat": mode == "HEAT", "SetRange": mode == "HEATCOOL"}[cmd]
    W.sent.append((z, cmd, dict(p), ok))
    if not ok:
        raise RuntimeError(f"400 Bad Request: {cmd} while thermostat mode is {mode}")
    W.sim_c[z] = p.get("coolCelsius") if cmd == "SetCool" else p.get("heatCelsius")
    return Resp({})


class FakeCreds:
    token = "x"


def install_fakes():
    for name in ("tesla_fleet", "google", "google.oauth2", "google.oauth2.credentials", "google.auth",
                 "google.auth.transport", "google.auth.transport.requests", "google_auth_oauthlib",
                 "google_auth_oauthlib.flow", "requests"):
        sys.modules[name] = types.ModuleType(name)
    sys.modules["tesla_fleet"].TeslaFleet = FakeTesla
    sys.modules["google.oauth2.credentials"].Credentials = FakeCreds
    sys.modules["google.auth.transport.requests"].Request = object
    sys.modules["google_auth_oauthlib.flow"].InstalledAppFlow = object
    sys.modules["requests"].get = fake_get
    sys.modules["requests"].post = fake_post


# ---------------------------------------------------------------- main
def main():
    cycles = [c for c in parse() if START <= c["t"].strftime("%Y-%m-%d") < END]
    print(f"{len(cycles)} logged cycles {START}..{END}", file=sys.stderr)

    if RUN.exists():
        shutil.rmtree(RUN)
    (RUN / "data").mkdir(parents=True)
    shutil.copy(AGENT, RUN / "agent.py")
    if os.environ.get("SEED"):      # start from a copy of the live state files
        for f in ("state.json", "day_history.json", "comfort_log.csv"):
            if (Path(os.environ["SEED"]) / f).exists():
                shutil.copy(Path(os.environ["SEED"]) / f, RUN / f)
    install_fakes()
    sys.path.insert(0, str(RUN))
    import agent
    agent.datetime = FakeDT
    agent.time.sleep = lambda s: setattr(W, "slept", W.slept + s)
    agent.get_nest_credentials = lambda config: FakeCreds()
    agent.get_current_temp = lambda *a, **k: W.cyc["out"]
    agent.get_forecast_temp = lambda *a, **k: W.cyc["fc"]

    # capture the new agent's log with simulated timestamps
    out_log = open(OUT / "replay_agent.log", "w")

    class H(logging.Handler):
        def emit(self, rec):
            msg = rec.getMessage()
            if rec.exc_info:
                import traceback
                msg += "\n" + "".join(traceback.format_exception(*rec.exc_info))
            out_log.write(f"{W.now:%Y-%m-%d %H:%M:%S} [{rec.levelname}] {msg}\n")
            if rec.levelno >= logging.ERROR:
                W.errors.append((W.now, msg))

    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(H())

    config = {"tesla_client_id": "", "tesla_client_secret": "", "tesla_redirect_uri": "",
              "tesla_site_id": 1, "nest_project_id": "x",
              "nest_zone_map": {"Family": "family", "Guest": "guest"}}

    W.errors = []
    rows = []
    crashes = []
    prev_logged = {}          # zone -> last logged setpoint (F)
    prev_eco = {}
    for c in cycles:
        W.now, W.cyc, W.sent = c["t"], c, []
        # --- advance the simulated thermostats with changes the OLD agent didn't make
        exo = {}
        for z, n in c["nest"].items():
            if n["eco"]:
                prev_eco[z] = True
                continue
            L = n["set"]
            if z not in W.sim_c or prev_eco.get(z) or z not in prev_logged:
                W.sim_c[z] = round((L - 32) * 5 / 9, 1)      # first sight / leaving ECO
            else:
                d = round(L - prev_logged[z], 1)             # prev_logged already includes old cmd
                if abs(d) >= 0.05:
                    exo[z] = d
                    if abs(d) <= 1.05:                       # blip or one-degree press: relative
                        W.sim_c[z] = round(W.sim_c[z] + d * 5 / 9, 1)
                    else:                                    # someone set a value: absolute
                        W.sim_c[z] = round((L - 32) * 5 / 9, 1)
            prev_eco[z] = False
            prev_logged[z] = L
        # what the old agent sent this cycle becomes the expected next reading
        for z, cc in c["cmd"].items():
            prev_logged[z] = c2f(cc)

        before = {z: c2f(v) for z, v in W.sim_c.items()}
        try:
            agent._run_cycle(config)
        except Exception as e:
            import traceback
            crashes.append((c["t"], repr(e), traceback.format_exc()))
            out_log.write(f"{W.now:%Y-%m-%d %H:%M:%S} [CRASH] {traceback.format_exc()}\n")
            continue
        st = json.loads((RUN / "state.json").read_text()) if (RUN / "state.json").exists() else {}
        dec = st.get("last_decision") or {}
        fresh = str(dec.get("timestamp", ""))[:19] == c["t"].strftime("%Y-%m-%dT%H:%M:%S")
        hs = st.get("hold_state", {})
        row = {"t": c["t"].strftime("%Y-%m-%d %H:%M:%S"), "batt": c["pw"]["batt"] if c["pw"] else "",
               "load": c["pw"]["load"] if c["pw"] else "", "solar": c["pw"]["solar"] if c["pw"] else "",
               "out": c["out"], "ran": fresh,
               "is_peak": dec.get("is_peak") if fresh else "", "is_pre": dec.get("is_pre_peak") if fresh else "",
               "delta": dec.get("thermo_delta") if fresh else "", "pw_mode": dec.get("powerwall_mode") if fresh else "",
               "hvac": dec.get("hvac_mode") if fresh else ""}
        for z in ("family", "guest"):
            n = c["nest"].get(z, {})
            row[f"{z}_mode"] = n.get("mode", "") + ("/ECO" if n.get("eco") else "")
            row[f"{z}_in"] = n.get("cur", "")
            row[f"{z}_old_set"] = n.get("set", "")
            row[f"{z}_old_cmd"] = c2f(c["cmd"][z]) if z in c["cmd"] else ""
            row[f"{z}_old_ovr"] = 1 if z in c["ovr"] else ""
            row[f"{z}_exo"] = exo.get(z, "")
            row[f"{z}_sim_set"] = before.get(z, "")
            row[f"{z}_new_tgt"] = (dec.get("thermostat_targets") or {}).get(z, "") if fresh else ""
            sent = [s for s in W.sent if s[0] == z]
            row[f"{z}_new_cmd"] = c2f(list(sent[-1][2].values())[0]) if sent and sent[-1][3] else ("FAIL" if sent else "")
            row[f"{z}_hold"] = hs.get(z, {}).get("held_temp", "") if hs.get(z, {}).get("type", "agent") != "agent" else ""
        rows.append(row)

    out_log.close()
    summarize(rows, HERE_LOG=OUT / "replay_agent.log")
    with open(OUT / "replay.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    json.dump([(str(t), e, tb) for t, e, tb in crashes], open(OUT / "crashes.json", "w"), indent=1)
    print(f"cycles run: {len(rows)}  crashes: {len(crashes)}  ERROR log lines: {len(W.errors)}", file=sys.stderr)
    from collections import Counter
    for k, v in Counter(e for _, e, _ in crashes).most_common(10):
        print("CRASH", v, k, file=sys.stderr)
    for k, v in Counter(re.sub(r"\d+(\.\d+)?", "N", m.split("\n")[0])[:160] for _, m in W.errors).most_common(15):
        print("ERR", v, k, file=sys.stderr)


def summarize(rows, HERE_LOG):
    """Headline numbers, printed to stdout."""
    from collections import defaultdict
    idx = {r["t"]: r for r in rows}
    pat = re.compile(r"(\S+ \S+) \[INFO\] Manual override detected \[(\w+)\]")
    small = total = 0
    for line in open(HERE_LOG):
        m = pat.match(line)
        if not m:
            continue
        total += 1
        exo = idx.get(m[1], {}).get(f"{m[2]}_exo", "")
        if exo != "" and abs(float(exo)) <= 1.05:
            small += 1
    cmds = sum(1 for r in rows for z in ("family", "guest") if r[f"{z}_new_cmd"] not in ("", "FAIL"))
    old_cmds = sum(1 for r in rows for z in ("family", "guest") if r[f"{z}_old_cmd"] != "")
    days = defaultdict(list)
    for r in rows:
        if r["is_peak"] is True and r["delta"] != "":
            days[r["t"][:10]].append(int(r["delta"]))
    revs = {}
    changes = 0
    for d, ds in days.items():
        ch = [b - a for a, b in zip(ds, ds[1:]) if b != a]
        changes += len(ch)
        revs[d] = sum(1 for a, b in zip(ch, ch[1:]) if a * b < 0)
    print(f"cycles: {len(rows)}   full decisions: {sum(1 for r in rows if r['ran'])}")
    print(f"override detections: {total}   of which from an outside change of 1.05F or less: {small}")
    print(f"thermostat commands: {cmds}   (agent that produced the log: {old_cmds})")
    print(f"peak days: {len(days)}   with any setback: {sum(1 for ds in days.values() if max(ds) > 0)}")
    print(f"setback changes: {changes}   reversals: {sum(revs.values())}   "
          f"days with 2+ reversals: {sum(1 for v in revs.values() if v >= 2)}")
    for d, v in sorted(revs.items()):
        if v >= 2:
            print(f"   {d}: {v} reversals")


if __name__ == "__main__":
    main()
