# SRP Energy Agent — Handoff Package

**Prepared by:** Jason Holland (Holland IT)
**Prepared for:** Steve Waechter (canon owner) and Jeffrey Peebles (Tesla account holder)
**Date:** 2026-08-31
**Companion documents:** `srp-energy-agent-guide.md` (owner-facing) · `srp-energy-agent-technical.md` (engineer/AI reference)

---

## 1. What this document is

The SRP Energy Agent has run since April 2026 under a split-ownership arrangement: Steve owns the canon spec and the decisions, Jason owns the code, the server, the deployment and the auth. That arrangement was never written down as a transfer plan, and it has one structural weakness — **every piece of infrastructure the agent depends on belongs to Holland IT or to Jason personally.** If Jason steps back, the agent stops.

This package is what it takes to move the project so it can run without Holland IT. It covers what transfers, what has to be rebuilt rather than transferred, what is currently broken, and what decisions are still outstanding.

**The recommended outcome is not a full infrastructure move.** Holland IT is willing to keep hosting the agent indefinitely at no cash cost; what is missing is not a new home but *access* — Steve currently cannot see logs, restart the stack, or recover the agent without going through Jason. §4.1.2 sets out a scoped-access model that closes that gap without moving anything, and without giving Steve the ability to disturb the other workloads on that server. The full-migration paths are documented because Steve should know what leaving looks like, not because leaving is being recommended.

Read §4 before anything else. Three dependencies cannot simply be handed over if a full move does happen — they have to be re-created under Steve's or Jeffrey's accounts, and two of them will take the agent offline briefly.

## 2. Current state as of 2026-08-31

Be aware of this before accepting the handoff. The system is running but is not currently doing half its job.

| Component | State |
|---|---|
| Agent + tunnel containers | Running, uptime 5 weeks, no crashes |
| Poll cadence | Healthy — 5-minute cycles during peak, exact-time triggers firing |
| Tesla Fleet API | Working. Powerwall reads + mode writes succeeding |
| Powerwall control (Lever 1) | **Working.** Mode flips to `autonomous`/`self_consumption` on schedule |
| Nest reads | Working |
| Thermostat control (Lever 2) | **Dormant since approximately 2026-07-01.** Both thermostats have been in ECO MODE continuously; the agent is correctly standing down and has not written a setpoint in two months |
| Dashboard | Reachable at https://srp.hollandit.work |
| Monitoring | Uptime Kuma push monitor for Nest auth, alerting to Jason's phone only |
| Deployed code | Last changed 2026-06-05. Nothing has shipped since |

The ECO dormancy is the agent behaving exactly as specified — ECO MODE is the agreed "leave me alone" signal. But it means the thermostat half of the system has gone unexercised through the hottest stretch of the year, including 114.9°F on 8/26. **Whoever takes this over should expect Lever 2 to be effectively untested since June.**

Indoor temperatures have tracked outdoor temperatures closely (87.6°F indoor against 88.1°F outdoor on 8/31) with whole-house load at 0.2 kW, which is consistent with the house being unoccupied. If that is wrong, and someone has been living with ECO on, that is worth knowing.

## 3. Ownership — today and after transfer

| Asset | Today | After transfer |
|---|---|---|
| Canon spec / what the agent should do | Steve | Steve (unchanged) |
| Deployed source code | Jason's fork, `github.com/chumpy36/srp-energy-agent` | Steve's repo, or a fork Steve controls |
| Server / compute | ghppoolserver — Holland IT hardware | **Must move.** See §4.1 |
| Public URL + TLS | `srp.hollandit.work` — Holland IT domain, Jason's Cloudflare | **Must move.** See §4.3 |
| Cloudflare Access gate | Jason's Cloudflare Zero Trust tenant | Rebuilt or dropped. See §4.3 |
| Tesla Fleet developer app | Jeffrey's account, Holland IT partner domain | Partner domain must be re-registered. See §4.2 |
| Google Nest SDM project | Steve's GCP already | Stays with Steve — the one clean piece |
| Monitoring + alerting | Jason's Uptime Kuma + ntfy | Rebuilt on Steve's side, or dropped |
| Auth maintenance (token re-auth) | Jason | Steve |
| Deployment | Jason (scp + compose cycle from his Mac) | Steve |

The only dependency that needs no work is the Nest integration — the GCP project and Device Access project are already Steve's.

## 4. The three transfer blockers

### 4.1 Hosting — the agent lives on Holland IT's pool server

**Current:** `ghppoolserver` (192.168.1.32, Ubuntu), path `/home/jholland/srp-energy-agent/`, Docker Compose with two containers. This host also runs the GHPPA pool chemistry monitor; it is not a machine that can be handed to Steve.

**Target options, in order of preference:**

1. **Stay on ghppoolserver, with scoped access for Steve. ← recommended.** Nothing moves, nothing breaks, no outage, no re-registration, no rewrite. Holland IT continues to host at no cash cost; Steve gains the ability to watch, diagnose and restart the agent himself. The access design is §4.1.2 — it matters, because that server runs several unrelated systems.
2. **A small always-on machine at Steve's house.** A Raspberry Pi 4/5, an Intel N100 mini-PC, or any spare box running Ubuntu. The agent talks only to cloud APIs (Tesla, Google, open-meteo), so it does not need to be on the same network as the Powerwall or the Nests, but keeping it on-site puts everything under one roof. This is the right answer if Steve wants genuine independence.
3. **A cheap cloud VM** (Hetzner, DigitalOcean, Lightsail). Removes the "is the machine on?" failure mode, adds a monthly cost and an account to maintain.
4. **Cloudflare Workers + Cron Triggers.** Free tier, no machine to own or keep powered. **This is a rewrite, not a migration** — see §4.1.1 for what it actually costs and where it strains.

**What moving involves:** install Docker + Compose on the new host, copy the deploy directory including the `data/` payload, re-point DNS/tunnel, restart. The full procedure is §6. The agent is stateless apart from `data/` and `logs/`, so the move is low-risk — but the Tesla and Nest OAuth redirect URIs are tied to the hostname, which is why §4.2 and §4.3 have to move at the same time.

#### 4.1.1 The Cloudflare option, honestly assessed

Worth understanding before anyone gets attached to "free forever, no hardware."

**It is Workers, not Pages.** Cloudflare Pages hosts static sites and request-triggered functions; it cannot run this agent, and Cloudflare is in the process of folding Pages into Workers regardless. The product that fits is Workers with Cron Triggers, backed by D1 (SQL), KV (key/value) or R2 (object storage) for state.

**Why it is a rewrite.** The agent today is a persistent Python process — FastAPI serving the dashboard and OAuth callbacks, APScheduler driving the poll loop, and mutable files on local disk. Workers has no persistent process and no writable filesystem. Every one of these has to be re-homed:

| Today | On Workers |
|---|---|
| APScheduler interval + exact-time jobs | Cron Triggers, plus time checks inside the handler |
| `data/tesla_tokens.json` (rewritten on every refresh) | KV or D1 — tokens rotate, so the store must be writable |
| `data/nest_token.json`, `data/config.json` | KV or D1; secrets via Workers secrets, not files |
| `data/state.json`, `data/day_history.json` | KV or D1 |
| `data/comfort_log.csv` (append-only, thousands of rows) | D1 table, or R2 object |
| FastAPI + Jinja2 dashboard | Rewritten as Worker routes + templates |
| `logs/agent.log` | Workers Logs / Logpush, or a D1 table |

**Three constraints specific to this workload:**

1. **The free plan allows three Cron Triggers per Worker.** The agent currently fires exact-time triggers at six hours (00, 05, 09, 12, 20, 21) on top of an adaptive interval that tightens to 5 minutes during peak. That has to collapse into a single frequent cron with the transition logic moved inside the handler. Workable, but it is real design work, and it inverts how the scheduler is written today.
2. **A failed scheduled run is not retried.** If the handler errors, exceeds CPU time, or the upstream API returns a 500, that tick is simply lost until the next one. Today a transient Tesla failure is absorbed by the next 5-minute cycle; a missed 2 PM pre-peak tick on Workers is a missed pre-peak charge.
3. **Python on Workers runs under Pyodide, not CPython.** The dependency list — `google-auth`, `google-auth-oauthlib`, `httpx`, `requests`, `apscheduler`, `fastapi`, `uvicorn`, `jinja2` — has not been tested against it. `apscheduler` and `uvicorn` disappear by design, but the Google auth libraries are load-bearing for Nest and their compatibility is unknown. **Nobody should commit to this path before that is verified with a throwaway Worker that completes one Nest token refresh.** The honest alternative is a port to JavaScript/TypeScript, which is the well-trodden Workers path but means rewriting the decision logic in a second language.

**Where it genuinely wins:** no hardware to buy, power or replace; no OS patching; no "is the machine on?" failure mode; and the tunnel and Access layers in §4.3 largely disappear, because the Worker is already a public HTTPS endpoint with TLS — the OAuth callbacks and the Tesla `.well-known` key can be served directly as routes, which also solves the re-auth problem that makes option 2 in §4.3 awkward.

**Recommendation:** treat this as the strong long-term option and the weak short-term one. Moving to a small on-site machine (§4.1 option 1) is a copy-and-restart that preserves working code; moving to Workers is a rewrite that has to be re-validated against real peak days before anyone trusts it with the Powerwall. If Steve wants to get there, the low-risk sequence is to move to a box first, run unchanged, and port to Workers as a separate project with the old deployment still available to fall back to.

#### 4.1.2 Scoped access on ghppoolserver — the recommended model

Holland IT keeps hosting; Steve gets enough access to operate the agent without being able to touch anything else on the machine. This section exists because **ghppoolserver is not a single-purpose box.**

**What else runs there.** Any access grant has to be judged against this list, not against the SRP agent alone:

| Workload | Why it matters |
|---|---|
| `pool-monitor` + `pool-logger` | GHPPA pool chemistry monitoring and chemical dosing at a public pool. Safety-adjacent. |
| `homeassistant` + `zwave-js-ui` | Home automation including the pool facility's smart lock |
| `wg-easy` | WireGuard VPN — network access to the pool site |
| `uptime-kuma` | Monitoring and alerting for everything above, plus the SRP Nest-auth monitor |
| `storyfield-web`, `legal-pages` | Unrelated web properties |
| `piper`, `whisper` | Voice services |

**The rule that governs everything below: do not add Steve to the `docker` group, and do not grant general `sudo`.** Membership in `docker` is equivalent to root on the host — a container can bind-mount the host filesystem and write anything. Broad `sudo docker compose -f <any file>` has the same problem, because the compose file itself can request a root bind mount. Neither is a partial grant; both hand over the pool chemistry controller and the lock.

**Tiered access, smallest first. Most likely only Tier 0 and Tier 1 are ever needed.**

**Tier 0 — dashboard (already in place).** Steve already reaches https://srp.hollandit.work through Cloudflare Access under the "SRP Project Users" policy. The dashboard shows live state, the recent cycle log, the comfort-log peak table, the poll-interval control and the Manual Override card. This covers the large majority of what "access" actually means day to day, and it carries zero host risk. **Start here and see whether anything more is genuinely required.**

**Tier 1 — read-only logs and non-secret data.** If Steve wants to pull the raw log or the comfort CSV himself rather than asking:
- Expose them read-only through the dashboard as authenticated download routes — no shell account at all. This is the safest option and is a small change to `web.py`.
- Or, if shell is preferred: a dedicated `steve` Unix user, SSH by key only, **reachable over Tailscale rather than an open port**, with read access granted by ACL to `logs/agent.log`, `data/comfort_log.csv`, `data/day_history.json` and `data/state.json` only.
- **Never grant read access to `data/config.json`, `data/tesla_tokens.json`, `data/tesla_private_key.pem`, `data/nest_token.json` or `data/client_secrets.json`.** Those are mode 600 for a reason and include Jeffrey's Tesla client secret. Keep them out of any ACL.

**Tier 2 — restart and recover.** If Steve should be able to bring the agent back without waiting on Jason, do it with fixed root-owned wrapper scripts and a narrow sudoers rule — never with direct Docker access:

```bash
# /usr/local/bin/srp-restart  (root:root, 0755)
#!/bin/bash
set -e
cd /home/jholland/srp-energy-agent
/usr/bin/docker compose down
/usr/bin/docker compose up -d --build

# /usr/local/bin/srp-logs  (root:root, 0755)
#!/bin/bash
exec /usr/bin/tail -n "${1:-200}" /home/jholland/srp-energy-agent/logs/agent.log
```

```
# /etc/sudoers.d/steve-srp   (visudo -f, mode 0440)
steve ALL=(root) NOPASSWD: /usr/local/bin/srp-restart, /usr/local/bin/srp-logs
```

The scripts take no arguments that select a target, so there is no path from them to another compose project. They must be **root-owned and not writable by `steve`** — a writable wrapper script under `sudo` is the same as full root. `srp-restart` deliberately cycles the whole stack, which is also the correct fix for the tunnel-namespace footgun in §6.

**Tier 3 — full shell with sudo. Not recommended and not necessary.** Deploying code changes stays with Jason under this model. If Steve's own assistant produces a patch, the path is: send the file, Jason reviews and deploys. That keeps one person accountable for what runs next to the pool chemistry controller.

**Before granting anything:** confirm the host's backup is current, and note that Steve's access is auditable — `sudo` invocations land in the system log, and the agent's own log records every restart.

**What this model does and does not solve.** It removes the day-to-day dependency on Jason for visibility and recovery, which is most of the pain. It does **not** remove the bus factor: if Jason disappears, the server, the domain, the tunnel and the Access policy all still sit with Holland IT. Only options 2–4 in §4.1 address that, and the cheap partial mitigation is the documentation-only handoff in §10.

### 4.2 Tesla Fleet API — partner domain is `srp.hollandit.work`

**This is the hard one.** Tesla's Fleet API requires a registered *partner domain* with a public EC P-256 key served at `https://<domain>/.well-known/appspecific/com.tesla.3p.public-key.pem`. The registered domain today is `srp.hollandit.work` — a Holland IT domain. The developer application itself sits under Jeffrey's account (`jdpeebles25@gmail.com`) with pay-as-you-go billing, currently inside the $10/month free credit.

Two moving parts, and they are separable:

- **The developer app / billing** stays with Jeffrey. Nothing to do unless Jeffrey wants out, in which case a new Tesla developer account is needed and the client ID changes.
- **The partner domain must be re-registered** against whatever hostname the agent ends up on. Steps: choose the new hostname, generate a new EC P-256 keypair (or move the existing `data/tesla_private_key.pem`), serve the public half at the `.well-known` path on the new host, call Tesla's partner-registration endpoint for the new domain, then update `tesla_partner_domain` and `tesla_redirect_uri` in `data/config.json` and re-run the OAuth flow at `/oauth/tesla/login`.

**Expect an outage window.** Between the DNS cutover and a successful partner re-registration plus re-auth, the agent cannot write to the Powerwall. Do this outside a peak window — a weekend morning is ideal, since weekends have no peak.

**Do not skip the re-registration.** Tesla validates the domain against the served key. Pointing a new hostname at the app without registering it produces auth failures that look like token problems and waste a lot of diagnostic time.

### 4.3 Ingress — Cloudflare tunnel and Access on a Holland IT domain

**Current:** a named Cloudflare tunnel (`srp-energy-agent`, ID `ebd74f87-03e4-424b-8fa5-7a2e12737139`) running as a sidecar container that shares the agent container's network namespace. The zone `hollandit.work` is in Jason's Cloudflare account. A Cloudflare Access application gates the dashboard to a two-person policy (Jason + Steve), with three path bypasses so the OAuth callbacks and the Tesla `.well-known` key can be reached without authentication.

**The tunnel token is embedded in plaintext in `docker-compose.yml`.** It is a bearer credential for that tunnel. On transfer it should be treated as compromised-by-disclosure and the tunnel re-created rather than copied — do not simply move the compose file to a machine Holland IT no longer controls, and do not email it.

**Target options:**

1. **Steve registers his own domain** (or uses one he has), adds it to a free Cloudflare account, creates his own tunnel and his own Access application. Closest to like-for-like; keeps the dashboard off the public internet and keeps TLS working without certificate management. The three Access bypass paths must be recreated — they are listed in the technical reference §4.
2. **Drop remote access entirely.** If the agent lives on Steve's LAN and nobody needs the dashboard from outside the house, the tunnel can go away and the dashboard can be reached at `http://<host>:8080` locally. **Caveat: the OAuth callbacks still need to be publicly reachable at a stable HTTPS URL** for Tesla and Nest consent flows, at minimum during initial auth and any future re-auth. A tunnel that is brought up only for re-auth is workable but fiddly.
3. **Keep the URL on `hollandit.work` under a support arrangement.** Same status-quo option as §4.1.

Option 1 is the recommendation for a container-based host. Option 2 looks simpler than it is, because of the re-auth requirement. Note that a Workers port (§4.1.1) makes this whole section largely moot — a Worker is already a public HTTPS endpoint, so the tunnel disappears and the OAuth callbacks become ordinary routes.

## 5. Credentials and accounts inventory

No secrets appear in this document. This is the map of what exists, where it lives, and what has to be rotated or re-issued at transfer.

| Credential | Location today | On transfer |
|---|---|---|
| Tesla client ID + secret | `data/config.json` on the server (mode 600) | Stays valid if Jeffrey keeps the developer app; re-issue if not |
| Tesla OAuth tokens | `data/tesla_tokens.json` (mode 600) | Re-auth after domain change |
| Tesla EC P-256 private key | `data/tesla_private_key.pem` (mode 600) | Move with the app, or generate fresh and re-register |
| Nest OAuth client secrets | `data/client_secrets.json` (mode 600) | Stays — the GCP project is already Steve's |
| Nest OAuth tokens | `data/nest_token.json` (mode 600) | Re-auth after redirect-URI change |
| Cloudflare tunnel token | Plaintext in `docker-compose.yml` | **Rotate. Do not transfer.** Create a new tunnel under the receiving account |
| ghppoolserver SSH access | Jason's keys | Not transferred — the host stays with Holland IT |
| Uptime Kuma push URL | Heartbeat script on ghppoolserver | Not transferred — monitoring is rebuilt |

Holland IT stores its copies in Keeper. Anything Steve needs long-term should live in a password manager he controls, not in email.

## 6. Standing the agent up on a new host

The deployed directory is **not** a git checkout — code is shipped by `scp`. A rebuild is therefore a file copy plus a compose build.

**Prerequisites on the new host:** Ubuntu (or any Docker-capable Linux), Docker Engine + Compose plugin, outbound HTTPS. No inbound ports are required if a Cloudflare tunnel is used.

```bash
# 1. Copy the deploy directory (code + data + logs) to the new host
rsync -av --exclude 'logs/*' \
    ghppoolserver:/home/jholland/srp-energy-agent/ \
    newhost:/home/steve/srp-energy-agent/

# 2. On the new host, verify sensitive file modes survived the copy
cd /home/steve/srp-energy-agent
chmod 600 data/config.json data/tesla_tokens.json \
          data/tesla_private_key.pem data/nest_token.json data/client_secrets.json

# 3. Replace the tunnel token in docker-compose.yml with a NEW tunnel's token
#    (create the tunnel in the receiving Cloudflare account first)

# 4. Update hostname-bound settings in data/config.json:
#      tesla_partner_domain, tesla_redirect_uri, nest_redirect_uri

# 5. Build and start the whole stack together
sudo docker compose up -d --build

# 6. Re-register the Tesla partner domain (see §4.2), then complete both OAuth flows:
#      https://<new-host-url>/oauth/tesla/login
#      https://<new-host-url>/oauth/nest/login
```

**Two footguns that have bitten before, carried over from the technical reference:**

- **`--build` is mandatory.** The Dockerfile `COPY`s `agent.py`, `web.py`, `tesla_fleet.py` and `templates/` into the image at build time. `docker compose up -d` without `--build` starts the *old* image while the new code sits unused next to the Dockerfile. This has produced hours of confusion at least once.
- **Never restart the agent container alone.** `cloudflared` runs with `network_mode: "service:srp-agent"` and shares the agent's network namespace. Restarting the agent alone orphans the tunnel and the public URL goes down. Always cycle the stack: `docker compose down && docker compose up -d --build`.

**Verifying the move landed:**
```bash
sudo docker exec srp-energy-agent grep -n "peak_setback_ceiling" /app/agent.py   # code present
sudo tail -f logs/agent.log                                                       # cycles running
```
A healthy cycle logs a Powerwall read, both Nest reads, an outside temperature, a decision line, and `=== Cycle complete ===`.

## 7. Operating runbook

**Daily / passive.** Nothing. The agent polls on its own — every 30 minutes off-peak, every 5 minutes during peak, plus exact-time triggers at 00:00, 05:00, 09:00, 12:00, 20:00 and 21:00.

**Weekly.** Glance at the dashboard's comfort-log table on a hot weekday. On a healthy peak day the Powerwall reads at or near 100% at 2 PM, grid pull sits near zero through peak, thermostats start at 76°F and step up gradually rather than jumping, and the battery still holds a comfortable charge at 8 PM.

**Monthly.** Confirm Nest tokens are still rotating (the agent logs a successful Nest read every cycle; sustained `invalid_grant` means re-auth). Confirm the Tesla free credit still covers usage.

**Every seven days if the Google OAuth consent screen ever slips back to "Testing" status.** Google revokes refresh tokens weekly for Testing-mode apps. The project was moved to "In Production" on 2026-05-22 and must stay there. If Nest auth dies every seven days like clockwork, this is the cause — not the code.

**Recovery procedures** for the common failures — dead Nest token, stale code in the container, tunnel offline, Powerwall throttled to 1.7 kW, season-boundary `SetHeat`/`SetCool` mismatch — are in the technical reference §10 and are unchanged by this handoff.

## 8. Known defects at handoff

Full detail is in the technical reference. Summarised here so nothing is inherited by surprise.

1. **No SOC-aware escape hatch (highest priority, unfixed).** On 2026-06-25, a 107.8°F day with heavy cloud, the agent ran the Powerwall from 93.6% at 2 PM to its 15% floor by roughly 5 PM. Cooling effectively stopped and the house climbed to about 80°F before the family intervened manually. The margin calculation *correctly* escalated to Tight by 2:44 PM, but the Option B time-decayed ceiling — which was the right safeguard when the load model was inaccurate — held the setback down for roughly two and a half hours while the battery drained. The load model was fixed on 2026-06-01, so the ceiling now suppresses a signal that is trustworthy. **This will repeat on the hottest handful of days each year until it is fixed.**
2. **Pre-cool target is a spec conflict, not a bug.** Canon says pre-cool 3–5°F below the 76°F baseline, which yields 72°F; the Sprint 2 brief asked for 74–75°F. The code faithfully executes canon. Steve owes a one-line decision on which target stands. Recommendation on record: the brief's 74–75°F, which banks less slab energy and leaves a smaller hole to climb out of.
3. **ECO-mode setpoint misparse (cosmetic today, latent hazard).** When a thermostat is in ECO MODE the Nest API returns an empty setpoint trait. `agent.py` defaults that to 0°C and converts it, so the log reads `set 32.0°F`, the agent flags it as a manual override, and adopts 32.0°F as the hold baseline every cycle. Writes are skipped in ECO so nothing reaches the thermostat — but the bogus hold is already inflating the pre-peak target calculation, and the behaviour when ECO clears has never been observed. Contained fix: skip override detection when `eco_active` is true.
4. **Margin tier flickers on load noise.** Margin uses instantaneous net power, and household load swings between roughly 0.3 and 8.9 kW as the compressor cycles. A short rolling average would steady it. Optional; no failure attributed to it.
5. **Top-off oscillation.** Top-off completes, battery drifts to 96%, top-off re-fires. Working as designed but chatty in the log. Fix if it becomes annoying: only re-fire below 95%.

## 9. Open decisions Steve owes

Steve sent his policy decisions by email on **2026-06-27** and that message has not been answered. Before or during any transfer, these need to be closed out:

- Pre-cool target: canon's 72°F or the brief's 74–75°F (item 8.2 above).
- Direction on the drain fix: SOC-aware escape hatch alone (Option A), or escape hatch plus a limited emergency grid import at the battery floor (Option B). The second option touches the off-grid-during-peak principle, which is Steve's call to make, not an implementation detail.
- Whether the Nests carry a competing local schedule — something pinned 72°F into early peak on 6/25 while the agent tried to raise its ceiling.

Also outstanding from Sprint 2, none of them blocking: reconciling the holiday calendar (six holidays are hardcoded, the brief lists ten, and observed-date shifting for Saturday/Sunday holidays is not implemented); confirming the Powerwall daily toggle should continue during ECO (both sides believe yes); and researching SRP interval-usage access via Green Button, myAccount or UtilityAPI.

## 10. If no infrastructure moves

This is the expected outcome and it is a legitimate one. The agent keeps running on ghppoolserver at no cash cost, Jason keeps the auth alive and deploys changes, Steve keeps owning the decisions, and Steve gains Tier 0–2 access from §4.1.2 so he is no longer blind or blocked between Jason's working hours.

What that arrangement still lacks is a bus factor. If Jason steps away, the server, the domain, the tunnel and the Access policy all remain with Holland IT, and nobody else can restore the system. The cheap mitigation is a **documentation-only handoff**, which is what this package delivers: Steve holds current copies of all three documents, keeps his own copies of the credentials that are already his (the Nest GCP project), and can rebuild from §6 on any Docker host if he ever has to. That costs nothing, changes nothing operationally, and removes most of the risk.

The remaining decision for Steve is therefore not "where does this live" but "how much access do I want," which is a §4.1.2 question and reversible at any time.

## 11. Acceptance checklist

**For the recommended scoped-access arrangement** (nothing moves):

- [ ] Steve confirmed working access to https://srp.hollandit.work through Cloudflare Access (Tier 0)
- [ ] Decision made on whether Tier 1 read access is needed, and if so whether by dashboard route or by `steve` Unix account over Tailscale
- [ ] If Tier 1 by shell: `steve` account created, key-only SSH, ACLs limited to log + non-secret data files, secrets confirmed unreadable
- [ ] If Tier 2: `srp-restart` / `srp-logs` wrappers installed root-owned and non-writable by `steve`, sudoers rule added via `visudo -f`, tested
- [ ] Confirmed `steve` is **not** in the `docker` group and has no general `sudo`
- [ ] All three documents delivered
- [ ] Open decisions in §9 closed

**For a full infrastructure transfer**, the handoff is complete when every line is true:

- [ ] New host provisioned, Docker + Compose installed, deploy directory copied with `data/` intact and file modes correct
- [ ] New Cloudflare tunnel created under the receiving account; old tunnel deleted and its token treated as retired
- [ ] Cloudflare Access application recreated with the three OAuth/`.well-known` bypass paths, or remote access explicitly dropped with the re-auth caveat in §4.3 understood
- [ ] Tesla partner domain re-registered against the new hostname; `.well-known` key served and fetchable
- [ ] `data/config.json` updated: `tesla_partner_domain`, `tesla_redirect_uri`, `nest_redirect_uri`
- [ ] Nest OAuth redirect URI updated in the Google Cloud console to match the new hostname
- [ ] Both OAuth flows completed; tokens written; one full cycle observed writing to the Powerwall
- [ ] Nest OAuth consent screen confirmed "In Production", not "Testing"
- [ ] Monitoring rebuilt on the receiving side, or explicitly dropped with the owner's acknowledgement
- [ ] Deployed code pushed to a repository Steve controls
- [ ] Old deployment on ghppoolserver stopped and its credential files removed
- [ ] All three documents delivered and the open decisions in §9 closed

---

*Prepared by Jason Holland, Holland IT. Companion to `srp-energy-agent-guide.md` and `srp-energy-agent-technical.md`.*
