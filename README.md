# ByteSwamp Cloud Browser

Browsers that run on your server. You see the screen; web pages never run on your own device.

There are two kinds:

- **Throwaway browsers**, for customers and for you. Each starts empty, runs for as long as its user chose, and is deleted when it ends.
- **Saved profiles**, for the owner only. They keep their logins and history.

It's built on [KasmVNC](https://github.com/kasmtech/KasmVNC) and [Kasm's browser images](https://hub.docker.com/u/kasmweb), with a layout like NetworkChuck's cloud browser and ByteSwamp's theme.

## Install

You need Linux, Docker with Compose v2, about 4 GB of disk per browser type, and 2 GB of memory per open browser.

```bash
git clone https://github.com/SecTrollz/cloudbrowser.git
cd cloudbrowser
./setup.sh
```

Setup makes random secrets, asks for your email and a password, downloads the browsers and starts everything. Then open http://localhost:8081.

To download fewer browsers: `TOAST_PULL="chrome firefox" ./setup.sh`

**Upgrading?** Run `./setup.sh` again. You now log in with your email as well as your password.

## Time

- Pick how long a browser runs when you start it: 10 minutes to 7 days. Change the maximum with `TOAST_MAX_HOURS`.
- Add time while it's running, from the bar at the top.
- Customers spend time from a balance. Unused time goes back when they end a browser early.
- The owner doesn't spend time, and can choose no limit (0 minutes).
- Saved profiles have no limit unless you set one.
- Everyone chooses how long they stay logged in while away, from 1 hour to 30 days. A login never lasts more than 30 days.

## Accounts

Sign-up needs a verified email, a verified phone, a passkey and accepted rules, the same as every ByteSwamp door. It stays closed until email and texts are set up in `.env`:

- **Email**: any SMTP server that uses TLS on port 465.
- **Texts**: a Twilio account. `TOAST_SMS_PER_DAY` caps the cost.

Customers can change their password, manage passkeys, log out other devices, and download or delete their data. A stolen password isn't enough to log in, because a passkey is needed too. Add a passkey to your owner account as well, from the Account page.

Passkeys belong to one address. One made at `localhost` won't work at your public address.

Accounts, time and payments are in one SQLite database in the `accounts` Docker volume. Back it up with `./toast.sh backup`.

## Payments

Customers buy blocks of time through Stripe Checkout. Card details go to Stripe, never to this server.

1. In Stripe, make a product with a **one-time** price for each block of time.
2. Make a [restricted key](https://dashboard.stripe.com/apikeys) that can write Checkout Sessions and read Prices.
3. In `.env`, set `TOAST_STRIPE_KEY`, and list each price with its hours: `TOAST_STRIPE_PRICES=price_123:10,price_456:50`
4. Run `./toast.sh up`. The System page shows whether it worked.

Start with a test key. The Time page says "Test mode" while you use one.

Time is added when Stripe confirms the payment. The server asks Stripe itself, so this works without a webhook. For refunds and disputes to take time back, add a webhook to `https://<your address>/stripe/webhook` with the events `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.expired`, `charge.refunded` and `charge.dispute.created`, and put its secret in `TOAST_STRIPE_WEBHOOK_SECRET`. If Cloudflare Access protects the site, that one path needs a Bypass policy. The server checks Stripe's signature on every message.

## Free time from ads

This isn't built yet. The front page and Time page say "Watch ads to earn time. Not available yet." and no ads are loaded. When there's an ad company that confirms an ad was watched, add the time with `accounts.post(...)`.

## Commands

```
./toast.sh status              Show your saved profiles
./toast.sh up | down           Start or stop everything
./toast.sh start | stop | restart | logs | open <profile>
./toast.sh nuke <profile>      Wipe a saved profile
./toast.sh pull                Download the browsers
./toast.sh backup              Save accounts, time and payments
./toast.sh set-password        Choose a new owner password
./toast.sh reset-passkeys <email>
```

## Putting it on the internet

Use Cloudflare Tunnel, so the server needs no open ports.

1. In Cloudflare Zero Trust, make an **Access application** for your hostname that allows only your email. Do this first, so the site is never public before you mean it to be.
2. Make a **tunnel** and put its token in `.env` as `TUNNEL_TOKEN`. Set `TOAST_HOSTNAME` to your hostname.
3. Route the hostname to `http://172.21.0.3:8080`.
4. Start it: `docker compose --profile tunnel up -d`

While Access allows only you, customers can't reach the site. To open it to them, change the Access policy.

## How it fits together

```
Cloudflare Tunnel or localhost:8081
        |
     gateway            web application firewall, rate limits, login check on every request
        |
        +-- dashboard   accounts, time, payments, pages
        |     +-- docker proxy   can look at, start, stop and restart containers, nothing else
        |     +-- launcher       can make and delete throwaway browsers from a fixed list, nothing else
        |
        +-- saved profiles       one shared network
        +-- throwaway browsers   each on its own network
```

| Saved profile | Browser | Language and time zone |
|---|---|---|
| work | Chrome | en-US, New York |
| personal | Firefox | en-GB, London |
| research | Tor Browser | de-DE, Berlin |
| social | Chrome | en-AU, Sydney |
| banking | Firefox | en-US, Chicago |
| dev | Chromium | en-US, Los Angeles |

To add one, copy a `browser_*` block in `docker-compose.yml`, give it an unused port and address, and run `docker compose up -d browser_<name>`.

## Security

- **Private by default.** The gateway checks the login on every request, live streams included. Each browser opens only for whoever started it. The owner can't open a customer's.
- **Throwaway browsers are boxed in.** They have no special rights, limited memory and processors, and can reach the internet but not this server, its local network, other containers or cloud credentials.
- **Web application firewall.** The OWASP Core Rule Set, in blocking mode. If it blocks something it shouldn't, set `TOAST_WAF_MODE=DetectionOnly` while you read `docker logs toast_gateway`, then set it back.
- **No public ports, and it won't start half-configured.**
- **Nothing hidden.** handibot can be set up to read a saved profile's traffic (see `proxy/README.md`). It's off unless you turn it on, it never applies to customers' browsers, and if it's on, the Browsers and System pages say so.

What it changes on the server:

- `session_firewall` adds firewall rules for the address range `10.213.0.0/16`, which throwaway browsers use. They only block traffic, and they stay after `./toast.sh down` until the server restarts. If your own network uses that range, change it in `firewall/run.sh` and `launcher.py` before you start.
- `launcher` can control Docker, which is as powerful as root on the server. That's why it has no internet access, answers only to the dashboard, and accepts nothing but a browser name from a fixed list.

Known limits:

- Customers' traffic leaves from your server's address, so complaints about what they do come to you.
- Containers share the server's kernel, and Kasm runs Chrome-based browsers without their own sandbox. For paying strangers, use a server with nothing else on it, and keep it updated.
- Saved profiles share one network with each other.
- Saved profiles are pinned to Kasm 1.16.0, which is old. An old browser is the likeliest way in, so update them after checking they still start.
- On AWS, require IMDSv2 with a hop limit of 1. It protects saved profiles too.

## Automation Control API

Each profile also exposes a small control API so an external caller (e.g. your own script or AI agent) can drive it through the *same* channel a human uses - the live KasmVNC/RFB session - rather than a separate automation-only path:

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/control/<name>/screenshot` | - | `image/png` |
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

`keypress`/`type` use [vncdotool's key names](https://vncdotool.readthedocs.io/) - lowercase (`"enter"`, `"tab"`, `"ctrl"`), not the RFB `KEY_*` constant names.

**Known limitation - keyboard/click input is not confirmed working.** Screenshot capture is fully verified (real PNGs from all 6 profiles). Mouse/keyboard endpoints return `200 {"ok":true}` and raw-byte inspection confirms correctly-formatted RFB events are actually transmitted, but independent before/after testing showed no effect landing on the browser. The likely cause: this KasmVNC image's classic VNC-Auth challenge doesn't validate against `VNC_PW` at all (its password file isn't derived from it), so it has to be disabled (`VNCOPTIONS=-SecurityTypes None` in `docker-compose.yml`) just to get RFB auth - and *including* screenshot access - working at all. That same legacy auth step may be how KasmVNC normally grants the "owner" (write/input) role from its `.kasmpasswd` permission model; bypassing it may mean the tunnel never acquires that role, leaving it view-only. Fixing this needs figuring out how to get input authorization on a bare WS-tunneled RFB connection without going through that broken legacy step - not yet solved. If you pick this up: `WSBridge`'s docstring in `app.py` has the full technical trail.

## Tests

```bash
pip install -r requirements.txt pytest
pytest                    # accounts, time, payments and access rules
```

`tests/test_stack.py` also checks a running stack. See the top of that file.
