"""End-to-end checks against a running stack. Skipped unless it's told how to
log in:

    TOAST_TEST_PASSWORD=... TOAST_TEST_SECRET=... TOAST_TEST_PROFILE=dev \
        pytest tests/test_stack.py

The wrong-password test runs last and locks this machine out for 15 minutes.
Restart the dashboard to clear that.
"""

import asyncio
import os
import subprocess

import pytest
import requests

PASSWORD = os.environ.get("TOAST_TEST_PASSWORD")
SECRET = os.environ.get("TOAST_TEST_SECRET")
PROFILE = os.environ.get("TOAST_TEST_PROFILE", "dev")
GW = "http://127.0.0.1:8081"
DASH = "http://127.0.0.1:8080"
pytestmark = pytest.mark.skipif(not (PASSWORD and SECRET), reason="no running stack")


def get(path, base=GW, **kw):
    return requests.get(base + path, allow_redirects=False, timeout=15, **kw)


def log_in(password=None):
    return requests.post(GW + "/login", data={"password": password or PASSWORD},
                         allow_redirects=False, timeout=15)


@pytest.fixture(scope="module")
def cookie():
    r = log_in()
    assert r.status_code == 302, r.text
    header = r.headers["Set-Cookie"]
    assert "HttpOnly" in header and "Secure" in header and "SameSite=Lax" in header
    # Sent by hand: requests won't send a Secure cookie over http://.
    return {"Cookie": header.split(";")[0]}


@pytest.mark.parametrize("path", [
    "/", "/api/profiles", f"/p/{PROFILE}/", f"/p/{PROFILE}/websockify",
    f"/p/{PROFILE}/dist/main.bundle.js", f"/p/{PROFILE}/Downloads/Downloads/", "/nope"])
def test_nothing_without_login(path):
    r = get(path)
    assert r.status_code in (302, 401), (path, r.status_code)
    if r.status_code == 302:
        assert r.headers["Location"] == "/login"


def test_made_up_cookie_is_refused():
    assert get("/", headers={"Cookie": "toast_session=x"}).status_code == 302


def test_dashboard_leaks_no_secrets(cookie):
    r = get("/", headers=cookie)
    assert r.status_code == 200 and "Browser Profiles" in r.text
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
    subprocess.run(["docker", "exec", f"toast_{PROFILE}", "sh", "-c",
                    "mkdir -p ~/Downloads; echo '<script>1</script>' > ~/Downloads/toast-test.html"], check=True)
    r = get(f"/p/{PROFILE}/Downloads/Downloads/toast-test.html", headers=cookie)
    subprocess.run(["docker", "exec", f"toast_{PROFILE}", "rm", "-f",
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
    r = requests.post(GW + "/login", data={"user": "' OR 1=1-- "}, allow_redirects=False, timeout=15)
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


def test_nothing_listens_publicly():
    ports = subprocess.run(["docker", "ps", "--filter", "name=toast_", "--format", "{{.Ports}}"],
                           capture_output=True, text=True).stdout
    assert "0.0.0.0" not in ports and "[::]" not in ports


def test_logout_ends_the_session():
    c = {"Cookie": log_in().headers["Set-Cookie"].split(";")[0]}
    assert get("/", headers=c).status_code == 200
    requests.post(GW + "/logout", headers={**c, "X-Toast": "1"}, timeout=15)
    assert get("/", headers=c).status_code == 302


def test_zz_guessing_gets_locked_out():
    codes = [log_in("wrong password").status_code for _ in range(7)]
    assert 429 in codes and 302 not in codes
    assert log_in().status_code == 429
    logs = subprocess.run("docker logs toast_gateway 2>&1; docker logs toast_dashboard 2>&1",
                          shell=True, capture_output=True, text=True).stdout
    assert PASSWORD not in logs and "wrong password&" not in logs and "toast_session=" not in logs
