# 🍞 Toast Browser

**Self-hosted, Docker-based isolated browser profiles.**  
A single-user alternative to NetworkChuck's cloud browser — runs entirely on your machine, zero cloud dependency, zero subscription.

---

## What This Is

NetworkChuck's browser is built on [Kasm Workspaces](https://www.kasmweb.com/) — a VNC container streaming platform. toast Browser takes the same core idea and strips it down to exactly what a single user needs:

- **Multiple browser profiles** each running in their own Docker container
- **True fingerprint isolation** — separate filesystem, network, browser engine, locale, timezone
- **VNC streaming** — the browser runs headless inside the container; your local browser sees only pixels
- **Persistent or disposable** — volumes persist by default, `toast.sh nuke <profile>` wipes for a fresh fingerprint
- **Dashboard UI** — one page to launch/stop/manage all profiles

No enterprise features. No user management. No telemetry. No monthly bill.

---

## Architecture

```
browser.yourdomain ── Cloudflare (Access + WAF) ── Tunnel ─┐
localhost:8081 ────────────────────────────────────────────┤
                                                           ▼
                          Gateway (OWASP WAF, rate limits, login check)
                                                           │
       ┌─ /          → Dashboard ── Docker proxy (start/stop/restart only)
       ├─ /p/work/     → toast_work      (Chrome,   en-US/NY)
       ├─ /p/personal/ → toast_personal  (Firefox,  en-GB/London)
       ├─ /p/research/ → toast_research  (Tor,      de-DE/Berlin)
       ├─ /p/social/   → toast_social    (Chrome,   en-AU/Sydney)
       ├─ /p/banking/  → toast_banking   (Firefox,  en-US/Chicago)
       └─ /p/dev/      → toast_dev       (Chromium, en-US/LA)

Each container:
  ├── Own Docker volume   (cookies, history, extensions)
  ├── Own IP on toast_net (172.20.0.x)
  ├── Own locale + TZ     (affects JS navigator, Date APIs)
  ├── KasmVNC streamed    (browser code never runs locally)
  └── :5901 internal-only (RFB, dashboard-reachable — automation control API)
```

---

## Why Profiles Can't Be Linked

| Fingerprint Vector | Isolation Method |
|---|---|
| Cookies / LocalStorage | Separate Docker volume per profile |
| Browser History | Separate Docker volume per profile |
| Canvas / WebGL fingerprint | Separate container, different GPU context |
| User-Agent string | Different browser engine per profile |
| Language / locale | `LANG` env var per container |
| Timezone | `TZ` env var per container |
| IP address | Each container has its own IP on the bridge |
| Screen resolution | KasmVNC reports container display, not your monitor |
| Font enumeration | Container filesystem fonts only |
| CPU / hardware info | Containerized; no host hardware access |

---

## Quick Start

### Requirements

- Docker + Docker Compose v2
- Linux / macOS / WSL2
- ~8GB disk for all images (~1.3GB each)
- Minimum 4GB RAM (2GB+ recommended per active profile)

### Install

```bash
git clone https://github.com/SecTrollz/cloudbrowser.git
cd cloudbrowser
chmod +x setup.sh toast.sh
./setup.sh
```

Setup makes random secrets, asks you to choose a login password, and starts everything. Then open **http://localhost:8081** and log in.

One login covers the dashboard and every profile. You never see or type the profiles' own VNC passwords: the gateway adds them for you.

**Forgot the password, or want a new one?** Run `./toast.sh set-password`, then `./toast.sh up`.

**Upgrading from an older version?** Copy the new names from `.env.example` into your `.env`, replace every old `*_VNC_PW` value, and run `./toast.sh set-password`. Older versions showed those passwords to anyone who could open the dashboard.

---

## Profiles

| Profile | Browser | Locale | Use Case |
|---|---|---|---|
|  work | Chrome | en-US / New York | Work accounts, Google Workspace |
|  personal | Firefox | en-GB / London | Personal email, shopping |
|  research | Tor Browser | de-DE / Berlin | Anonymous research, OSINT |
|  social | Chrome | en-AU / Sydney | Social media, forums |
|  banking | Firefox | en-US / Chicago | Financial accounts |
|  dev | Chromium | en-US / LA | Dev tools, localhost testing |

---

## Management

```bash
# Status overview
./toast.sh status

# Start/stop a profile
./toast.sh start work
./toast.sh stop work

# Open a profile directly
./toast.sh open banking

# Wipe a profile (fresh fingerprint)
./toast.sh nuke research

# Tail logs
./toast.sh logs social

# All up / all down
./toast.sh up
./toast.sh down
```

---

## Workspace Switcher

The dashboard has an in-page switcher strip above the profile grid — click a profile icon (or press `1`-`6`) to view it live in an embedded panel, instead of opening a new tab per profile every time. `Open in new tab` is still there as a fallback.

## Automation Control API

Each profile also exposes a small control API so an external caller (e.g. your own script or AI agent) can drive it through the *same* channel a human uses — the live KasmVNC/RFB session — rather than a separate automation-only path:

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/control/<name>/screenshot` | — | `image/png` |
| POST | `/api/control/<name>/move` | `{"x":int,"y":int}` | `{"ok":true}` |
| POST | `/api/control/<name>/click` | `{"x":int,"y":int,"button":1}` | `{"ok":true}` |
| POST | `/api/control/<name>/type` | `{"text":"..."}` | `{"ok":true}` |
| POST | `/api/control/<name>/keypress` | `{"key":"enter"}` | `{"ok":true}` |

Send `TOAST_SECRET` from `.env` as `Authorization: Bearer <TOAST_SECRET>`. This API only answers on this machine, at `127.0.0.1:8080`. The gateway refuses it, so it can't be reached from the internet even with the secret.

```bash
curl -H "Authorization: Bearer $TOAST_SECRET" \
  http://127.0.0.1:8080/api/control/work/screenshot -o work.png

curl -X POST -H "Authorization: Bearer $TOAST_SECRET" -H "Content-Type: application/json" \
  -d '{"x":400,"y":300}' http://127.0.0.1:8080/api/control/work/click
```

`keypress`/`type` use [vncdotool's key names](https://vncdotool.readthedocs.io/) — lowercase (`"enter"`, `"tab"`, `"ctrl"`), not the RFB `KEY_*` constant names.

**Known limitation — keyboard/click input is not confirmed working.** Screenshot capture is fully verified (real PNGs from all 6 profiles). Mouse/keyboard endpoints return `200 {"ok":true}` and raw-byte inspection confirms correctly-formatted RFB events are actually transmitted, but independent before/after testing showed no effect landing on the browser. The likely cause: this KasmVNC image's classic VNC-Auth challenge doesn't validate against `VNC_PW` at all (its password file isn't derived from it), so it has to be disabled (`VNCOPTIONS=-SecurityTypes None` in `docker-compose.yml`) just to get RFB auth — and *including* screenshot access — working at all. That same legacy auth step may be how KasmVNC normally grants the "owner" (write/input) role from its `.kasmpasswd` permission model; bypassing it may mean the tunnel never acquires that role, leaving it view-only. Fixing this needs figuring out how to get input authorization on a bare WS-tunneled RFB connection without going through that broken legacy step — not yet solved. If you pick this up: `WSBridge`'s docstring in `app.py` has the full technical trail.

---

## Adding a New Profile

1. Add a new service block to `docker-compose.yml` following the existing pattern
2. Pick a unique port (6907, 6908...) and IP (172.20.0.16...)
3. Set a distinct locale + timezone for fingerprint separation
4. Run `docker compose up -d browser_myprofile`

Available browser images from KasmWeb:
- `kasmweb/chrome:1.16.0`
- `kasmweb/firefox:1.16.0`
- `kasmweb/chromium:1.16.0`
- `kasmweb/tor-browser:1.16.0`
- `kasmweb/brave:1.16.0`
- `kasmweb/opera:1.16.0`

---

## Security

What's in place by default:

- **Login on everything.** The gateway checks your login on every request, including the live streams. Five wrong passwords block that visitor for 15 minutes. Sessions end after an hour idle or 12 hours in total.
- **Web application firewall.** The OWASP Core Rule Set, in blocking mode. If it blocks something it shouldn't, set `TOAST_WAF_MODE=DetectionOnly` while you look at `docker logs toast_gateway`, then set it back.
- **No public ports.** Everything listens on this machine only.
- **It won't start half-configured.** Missing or placeholder secrets stop it.
- **A limited dashboard.** It can start, stop and restart browser profiles. It can't create containers or run commands.
- **No traffic keys on disk.** Capture for handibot is opt-in, see `proxy/README.md`.

### 1. Putting it on the internet

Use Cloudflare Tunnel, so the server needs no open ports:

1. In Cloudflare Zero Trust, make an **Access application** for your hostname that allows only your email. Do this first, so the site is never public without it.
2. Make a **tunnel** and put its token in `.env` as `TUNNEL_TOKEN`. Set `TOAST_HOSTNAME` to your hostname.
3. Route the hostname to `http://172.21.0.3:8080` and turn on **Protect with Access** for that route.
4. Start it: `docker compose --profile tunnel up -d`

You'll log in twice: once with Cloudflare, once here. That's on purpose, so one mistake doesn't expose your browsers.

### 2. On AWS

Give the server no inbound rules, require IMDSv2 and keep its hop limit at 1. That stops a page inside a profile from reaching the server's AWS credentials.

### 3. Add Per-Profile Proxy Routing (HTTP/SOCKS5)

To route each profile through a different proxy, add to the container's environment:

```yaml
environment:
  - http_proxy=socks5://your-proxy:1080
  - https_proxy=socks5://your-proxy:1080
```

Or pass Chrome/Firefox flags via KasmVNC's startup command environment.

### 4. Known limits

- Profiles share one Docker network. Each still needs its own random password, but they aren't fully walled off from each other.
- The Kasm browser images are pinned to 1.16.0. Update them regularly: an old browser is the likeliest way in.

### 5. Disposable Research Sessions

For truly ephemeral sessions (no persistence), remove the volume mount from a profile:

```yaml
# Remove this line to make the profile disposable:
# volumes:
#   - profile_research:/home/kasm-user
```

---

## Resource Usage

Each running container uses approximately:
- **RAM**: 300–600MB at idle, up to 1.5GB under heavy use
- **CPU**: <5% idle, spikes on page load
- **Disk**: ~1.3GB per image (shared layers reduce total)

Tip: Only start the profiles you're actively using. The dashboard start/stop buttons are your friends.

---

## What Was Removed vs NetworkChuck's Version

| Feature | NetworkChuck | toast Browser | Reason |
|---|---|---|---|
| Enterprise multi-user | ✓ | ✗ | Not needed for 1 user |
| SAML/OIDC SSO | ✓ | ✗ | Overkill |
| Session recording | ✓ | ✗ | Privacy — no recordings |
| Global cloud PoPs | ✓ | ✗ | Self-hosted = you control it |
| Paid subscription | $7–$30/mo | $0 | Self-hosted |
| Admin panel | Full Kasm | Lightweight | Simpler = less attack surface |
| DLP policies | ✓ | ✗ | Single user |
| Auto-destroy on inactivity | ✓ | ✗ | Manual control preferred |

---

## .gitignore

```
.env
profiles/
data/
*.log
```

**Never commit `.env`** — it contains your VNC passwords.

---

## Credits

Built on [KasmVNC](https://github.com/kasmtech/KasmVNC) open source streaming technology and [KasmWeb Docker images](https://hub.docker.com/u/kasmweb). Inspired by the NetworkChuck cloud browser concept.


## Running it on AWS Fargate

Instead of a server that's always on, the cloud browser can run only while you use it. `fargate/worker.js` runs on Cloudflare's free plan behind Cloudflare Access. It shows a start page, starts the profile you pick, and passes everything else through once it's up.

- One profile runs at a time, as one Fargate task: browser, dashboard, gateway and tunnel.
- It switches off after 15 minutes with nobody watching, or 4 hours at most. The start page's worker also stops anything older than 5 hours.
- Profiles are kept on encrypted storage. The first visit asks you to choose the password.
- The task has no AWS permissions, and nothing can connect to it from the internet except through the tunnel.
- Traffic capture and handibot need the Docker setup above. They don't work here.
