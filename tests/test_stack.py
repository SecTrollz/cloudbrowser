"""End-to-end checks against a running stack. Skipped unless it's told how to
log in:

    TOAST_TEST_EMAIL=... TOAST_TEST_PASSWORD=... TOAST_TEST_SECRET=... \
        TOAST_TEST_PROFILE=dev TOAST_TEST_BROWSER=chromium \
        pytest tests/test_stack.py

The owner's account must have no passkey, since this logs in with the password
alone. It starts and ends one throwaway browser. The wrong-password test runs last and locks this machine out for 15 minutes.
Restarting does not clear that. Use a test stack with its own database, never the real one.
"""

import asyncio
import os
import socket
import subprocess
import time

import pytest
import requests

EMAIL = os.environ.get("TOAST_TEST_EMAIL")
PASSWORD = os.environ.get("TOAST_TEST_PASSWORD")
SECRET = os.environ.get("TOAST_TEST_SECRET")
PROFILE = os.environ.get("TOAST_TEST_PROFILE", "dev")
BROWSER = os.environ.get("TOAST_TEST_BROWSER", "chromium")
GW = "http://127.0.0.1:8081"
DASH = "http://127.0.0.1:8080"
pytestmark = pytest.mark.skipif(not (EMAIL and PASSWORD and SECRET), reason="no running stack")


def get(path, base=GW, **kw):
    return requests.get(base + path, allow_redirects=False, timeout=15, **kw)


def log_in(password=None):
    return requests.post(GW + "/login", data={"email": EMAIL, "password": password or PASSWORD},
                         headers={"X-Toast": "1"}, allow_redirects=False, timeout=15)


@pytest.fixture(scope="module")
def cookie():
    r = log_in()
    assert r.status_code == 200 and r.json()["next"] == "/", r.text
    header = r.headers["Set-Cookie"]
    assert "HttpOnly" in header and "Secure" in header and "SameSite=Lax" in header
    # Sent by hand: requests won't send a Secure cookie over http://.
    return {"Cookie": header.split(";")[0]}


def test_anyone_can_open_login_and_signup():
    for path in ("/", "/login", "/signup", "/rules"):
        assert get(path).status_code == 200, path


@pytest.mark.parametrize("path", [
    "/account", "/time", "/system", "/api/profiles", f"/p/{PROFILE}/", f"/p/{PROFILE}/websockify", f"/p/{PROFILE}/ready",
    f"/p/{PROFILE}/dist/main.bundle.js", f"/p/{PROFILE}/Downloads/Downloads/", "/nope"])
def test_nothing_without_login(path):
    r = get(path)
    # A plain visit to the video path is refused before the login check.
    assert r.status_code in ((400,) if path.endswith("websockify") else (302, 401)), (path, r.status_code)
    if r.status_code == 302:
        assert r.headers["Location"] == "/login"


def test_made_up_cookie_is_refused():
    assert get("/account", headers={"Cookie": "toast_session=x"}).status_code == 302


def test_dashboard_leaks_no_secrets(cookie):
    r = get("/", headers=cookie)
    assert r.status_code == 200 and "Saved profiles" in r.text
    env = subprocess.run(["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}",
                          f"toast_{PROFILE}"], capture_output=True, text=True, check=True).stdout
    vnc = next(line.split("=", 1)[1] for line in env.splitlines() if line.startswith("VNC_PW="))
    for body in (r.text, get("/api/profiles", headers=cookie).text):
        assert SECRET not in body and vnc not in body


def test_live_view_works_and_hides_its_login(cookie):
    r = get(f"/p/{PROFILE}/", headers=cookie)
    assert r.status_code == 200 and "noVNC" in r.text
    assert r.headers["Content-Security-Policy"].startswith("frame-ancestors 'self'")
    assert not [h for h in r.headers if h.lower().startswith("x-toast")]


def test_live_stream_needs_login_then_connects(cookie):
    import websockets

    async def first_bytes(headers):
        url = GW.replace("http", "ws") + f"/p/{PROFILE}/websockify"
        async with websockets.connect(url, subprotocols=["binary"], additional_headers=headers) as ws:
            return await asyncio.wait_for(ws.recv(), 10)

    with pytest.raises(websockets.InvalidStatus):
        asyncio.run(first_bytes({}))
    assert asyncio.run(first_bytes(cookie)).startswith(b"RFB ")


def test_downloads_are_never_rendered(cookie):
    subprocess.run(["docker", "exec", "-u", "1000", f"toast_{PROFILE}", "sh", "-c",
                    "mkdir -p ~/Downloads; echo '<script>1</script>' > ~/Downloads/toast-test.html"], check=True)
    r = get(f"/p/{PROFILE}/Downloads/Downloads/toast-test.html", headers=cookie)
    subprocess.run(["docker", "exec", "-u", "1000", f"toast_{PROFILE}", "rm", "-f",
                    "/home/kasm-user/Downloads/toast-test.html"], check=True)
    assert r.status_code == 200, r.status_code
    assert r.headers["Content-Disposition"] == "attachment"
    assert r.headers["Content-Type"] == "application/octet-stream"
    assert "sandbox" in r.headers["Content-Security-Policy"]


@pytest.mark.parametrize("path", [
    "/internal/stream-auth/dev", "/_stream_auth", "/api/control/dev/screenshot",
    "/api//control/dev/screenshot", "/x/../internal/stream-auth/dev", "/%69nternal/stream-auth/dev"])
def test_internal_routes_are_not_public(cookie, path):
    s = requests.Session()
    req = requests.Request("GET", GW + path, headers={**cookie, "Authorization": f"Bearer {SECRET}",
                                                       "X-Toast-Gateway": "1"}).prepare()
    req.url = GW + path  # keep the odd path exactly as written
    r = s.send(req, allow_redirects=False, timeout=15)
    assert r.status_code in (400, 403, 404), r.status_code


def test_api_token_is_useless_from_outside():
    assert get("/api/profiles", headers={"Authorization": f"Bearer {SECRET}"}).status_code in (302, 401)


def test_api_token_works_on_this_machine():
    auth = {"Authorization": f"Bearer {SECRET}"}
    assert get("/api/profiles", base=DASH).status_code == 401
    assert get("/api/profiles", base=DASH, headers=auth).status_code == 200
    shot = get(f"/api/control/{PROFILE}/screenshot", base=DASH, headers=auth)
    assert shot.status_code == 200 and shot.content.startswith(b"\x89PNG")


@pytest.mark.parametrize("path", [
    "/?id=1'%20OR%20'1'='1", "/?q=<script>alert(1)</script>", "/?f=../../../../etc/passwd",
    "/?c=;cat%20/etc/passwd", "/?x=${jndi:ldap://a.example/x}"])
def test_waf_blocks_attacks(path):
    assert get(path).status_code == 403


def test_waf_checks_the_login_form_apart_from_the_password():
    r = requests.post(GW + "/login", data={"user": "' OR 1=1-- "}, headers={"X-Toast": "1"}, allow_redirects=False, timeout=15)
    assert r.status_code == 403


def test_unknown_hostname_gets_nothing():
    with pytest.raises(requests.ConnectionError):
        get("/", headers={"Host": "evil.example"})


def test_other_sites_cannot_press_buttons(cookie):
    url = f"{GW}/api/container/toast_{PROFILE}/restart"
    assert requests.post(url, headers=cookie, timeout=15).status_code == 403


def test_buttons_only_reach_browser_profiles(cookie):
    r = requests.post(f"{GW}/api/container/toast_gateway/stop", headers={**cookie, "X-Toast": "1"}, timeout=15)
    assert r.json()["ok"] is False


def test_docker_proxy_refuses_create_and_exec():
    code = ("import docker\n"
            "c = docker.from_env()\n"
            "for f in (lambda: c.containers.create('alpine'),"
            f" lambda: c.containers.get('toast_{PROFILE}').exec_run('id')):\n"
            "    try: f(); print('ALLOWED')\n"
            "    except docker.errors.APIError as e: print(e.status_code)\n")
    out = subprocess.run(["docker", "exec", "toast_dashboard", "python", "-c", code],
                         capture_output=True, text=True).stdout.split()
    assert out == ["403", "403"]


@pytest.fixture(scope="module")
def throwaway(cookie):
    h = {**cookie, "X-Toast": "1"}
    r = requests.post(GW + "/api/browsers", headers=h, data={"browser": BROWSER, "minutes": 10}, timeout=90)
    assert r.status_code == 200, r.text
    sid = r.json()["next"].split("/")[-1]
    yield sid
    assert requests.post(f"{GW}/api/browsers/{sid}/end", headers=h, timeout=90).status_code == 200
    assert not subprocess.run(["docker", "ps", "-aq", "--filter", f"name={sid}"], capture_output=True).stdout
    assert not subprocess.run(["docker", "network", "ls", "-q", "--filter", f"name={sid}"], capture_output=True).stdout


def test_throwaway_browser_opens_only_with_its_login(cookie, throwaway):
    for _ in range(20):
        r = get(f"/p/{throwaway}/", headers=cookie)
        if r.status_code == 200:
            break
        time.sleep(1)
    assert r.status_code == 200 and "noVNC" in r.text
    assert get(f"/p/{throwaway}/").status_code == 302


def test_throwaway_browser_is_locked_down(throwaway):
    info = subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.CapDrop}} {{.HostConfig.Memory}} {{.HostConfig.Binds}} "
                           "{{.HostConfig.Privileged}} {{.Config.User}}", f"toast_s_{throwaway}"],
                          capture_output=True, text=True).stdout.split()
    assert info[0] == "[ALL]" and int(info[1]) > 0 and info[2:] == ["[]", "false", "1000"]


def test_browsers_cannot_reach_the_server(throwaway):
    """Against a port that is open, so "blocked" means blocked."""
    with socket.create_server(("0.0.0.0", 0)) as server:
        port = server.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # sends nothing; finds this machine's own address
            here = s.getsockname()[0]

        def reaches(container, host, port):
            return subprocess.run(["docker", "exec", container, "timeout", "3", "bash", "-c",
                                   f"echo > /dev/tcp/{host}/{port}"], capture_output=True).returncode == 0
        control = subprocess.run(["docker", "exec", "toast_gateway", "curl", "-s", "-m", "3", f"telnet://{here}:{port}"],
                                 capture_output=True, stdin=subprocess.DEVNULL).returncode
        assert control != 7, "the check itself is broken"
        for browser in (f"toast_s_{throwaway}", f"toast_{PROFILE}"):
            assert not reaches(browser, here, port), browser
            assert not reaches(browser, "172.20.0.1", port), browser
            assert not reaches(browser, "169.254.169.254", 80), browser
    for host, p in (("172.20.0.2", 8080), ("172.21.0.3", 8080), ("172.20.0.15", 6901)):
        assert not reaches(f"toast_s_{throwaway}", host, p), host


def test_the_browser_itself_never_serves_a_page(cookie):
    """The page and scripts are the gateway's copy. A plain visit to the one path that reaches the browser is refused."""
    page = get(f"/p/{PROFILE}/", headers=cookie)
    assert "noVNC" in page.text
    ours = subprocess.run(["docker", "exec", "toast_gateway", "cat", "/viewer/index.html"], capture_output=True).stdout
    assert page.content == ours
    ready = get(f"/p/{PROFILE}/ready", headers=cookie)
    assert ready.status_code == 200 and ready.headers["Content-Disposition"] == "attachment"
    assert ready.headers["Content-Type"] == "application/octet-stream" and "sandbox" in ready.headers["Content-Security-Policy"]
    r = get(f"/p/{PROFILE}/websockify", headers=cookie)
    assert r.status_code == 400
    assert get(f"/p/{PROFILE}/screen.html").status_code == 302  # login still needed
    assert get(f"/p/{PROFILE}/../../etc/passwd", headers=cookie).status_code != 200


def test_saved_profiles_are_locked_down():
    info = subprocess.run(["docker", "inspect", "-f", "{{json .HostConfig.CapDrop}} {{json .HostConfig.CapAdd}} "
                           "{{.HostConfig.Memory}} {{json .HostConfig.PortBindings}}", f"toast_{PROFILE}"],
                          capture_output=True, text=True).stdout.split()
    assert info[0] == '["ALL"]' and set(info[1].replace("CAP_", "").strip('[]').split(",")) == {'"SETGID"', '"SETUID"'}
    assert int(info[2]) > 0 and info[3] in ("{}", "null")
    # Nothing keeps running as root, and nothing keeps the two rights it started with.
    status = subprocess.run(["docker", "exec", "-u", "0", f"toast_{PROFILE}", "sh", "-c",
                             "grep -h -E '^(Uid|CapEff|CapPrm):' /proc/1/status"], capture_output=True, text=True).stdout.split()
    assert status[1] == "1000" and status[status.index("CapPrm:") + 1] == status[status.index("CapEff:") + 1] == "0" * 16


def test_nothing_listens_publicly():
    ports = subprocess.run(["docker", "ps", "--filter", "name=toast_", "--format", "{{.Ports}}"],
                           capture_output=True, text=True).stdout
    assert "0.0.0.0" not in ports and "[::]" not in ports


def test_logout_ends_the_session():
    c = {"Cookie": log_in().headers["Set-Cookie"].split(";")[0]}
    assert get("/account", headers=c).status_code == 200
    requests.post(GW + "/logout", headers={**c, "X-Toast": "1"}, timeout=15)
    assert get("/account", headers=c).status_code == 302


def test_zz_guessing_gets_locked_out():
    codes = [log_in("wrong password").status_code for _ in range(7)]
    assert 429 in codes and 200 not in codes
    assert log_in().status_code == 429
    logs = subprocess.run("docker logs toast_gateway 2>&1; docker logs toast_dashboard 2>&1",
                          shell=True, capture_output=True, text=True).stdout
    assert PASSWORD not in logs and "wrong password&" not in logs and "toast_session=" not in logs
