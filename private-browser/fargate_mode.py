"""Running as one AWS Fargate task: a single browser profile next to the
dashboard, gateway and tunnel, all sharing one network address.

There is no Docker to talk to here. The task lives exactly as long as the
dashboard does, so stopping the browser means ending this process. That's
also how it switches itself off when nobody is watching.
"""

import json
import os
import re
import threading
import time

PROFILES = json.loads(open(os.path.join(os.path.dirname(__file__), "fargate", "profiles.json")).read())
STREAM_PORT = 6901


def profile(environ=os.environ):
    name = environ["TOAST_PROFILE"]
    return {"name": name, **{k: PROFILES[name][k] for k in ("browser", "color", "icon", "lang", "tz")},
            "port": str(STREAM_PORT), "container": f"toast_{name}", "ip": "127.0.0.1",
            "deployed": True, "running": True, "status": "running", "vnc_pw": environ["VNC_PW"]}


def watching(tables=None):
    """How many live views are open: established connections to KasmVNC."""
    if tables is None:
        tables = []
        for path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                tables.append(open(path).read())
            except OSError:
                pass
    want = f":{STREAM_PORT:04X}"
    rows = [line.split() for t in tables for line in t.splitlines()[1:]]
    return sum(1 for r in rows if len(r) > 3 and r[1].endswith(want) and r[3] == "01")


class IdleTimer:
    def __init__(self, idle, longest, clock=time.monotonic):
        self._idle, self._longest, self._clock = idle, longest, clock
        self._started = self._last_seen = clock()

    def reason_to_stop(self, viewers):
        now = self._clock()
        if viewers:
            self._last_seen = now
        if now - self._last_seen >= self._idle:
            return "nobody watching"
        if now - self._started >= self._longest:
            return "reached the longest session"
        return None


def shut_down(reason, delay=0):
    def leave():
        time.sleep(delay)
        print(f"[fargate] stopping: {reason}", flush=True)
        os._exit(0)
    threading.Thread(target=leave, daemon=True).start()


def watch(environ=os.environ):
    timer = IdleTimer(int(environ.get("TOAST_IDLE_MINUTES", "15")) * 60,
                      int(environ.get("TOAST_LONGEST_HOURS", "4")) * 3600)

    def loop():
        while True:
            time.sleep(15)
            reason = timer.reason_to_stop(watching())
            if reason:
                shut_down(reason)
                return
    threading.Thread(target=loop, daemon=True).start()


class PasswordFile:
    """The login password's hash, kept on the encrypted profile storage and
    chosen by the owner on the first visit."""

    def __init__(self, path):
        self._path = path

    def read(self):
        try:
            return open(self._path).read().strip()
        except FileNotFoundError:
            return ""

    def create(self, hashed):
        """False if a password is already set: it never replaces one."""
        try:
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w") as f:
            f.write(hashed)
        return True


def unlock_profile(home):
    """Browsers leave a lock naming the machine they ran on. Every task is a
    new machine, so a leftover lock would stop the profile from opening. Only
    one task uses a profile at a time, which makes this safe."""
    removed = []
    for folder, dirs, files in os.walk(home):
        if folder.count(os.sep) - home.count(os.sep) >= 5:
            dirs[:] = []
        for name in files + dirs:
            path = os.path.join(folder, name)
            if re.fullmatch(r"Singleton(Lock|Cookie|Socket)|\.parentlock", name) or (name == "lock" and os.path.islink(path)):
                os.unlink(path)
                removed.append(name)
    return removed


if __name__ == "__main__":
    print("cleared old locks:", unlock_profile(os.environ["PROFILE_HOME"]))
