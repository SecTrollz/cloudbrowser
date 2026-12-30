import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

import fargate_mode as fm  # noqa: E402


def test_counts_only_open_views():
    row = "0: 0100007F:{} 0100007F:C001 {} 0"
    head = "sl local rem st"
    table = "\n".join([head, row.format("1AF5", "01"), row.format("1AF5", "0A"), row.format("1F90", "01")])
    assert fm.watching([table]) == 1


def test_stops_when_idle_or_too_old():
    now = [0]
    t = fm.IdleTimer(900, 14400, clock=lambda: now[0])
    now[0] = 800
    assert t.reason_to_stop(1) is None
    now[0] = 1600
    assert t.reason_to_stop(0) is None
    now[0] = 1700
    assert t.reason_to_stop(0) == "nobody watching"
    now[0] = 14400
    assert t.reason_to_stop(1) == "reached the longest session"


def test_password_is_set_once(tmp_path):
    f = fm.PasswordFile(str(tmp_path / "h"))
    assert f.read() == "" and f.create("one") and not f.create("two") and f.read() == "one"
    assert oct(os.stat(tmp_path / "h").st_mode)[-3:] == "600"


def test_clears_locks_and_nothing_else(tmp_path):
    p = tmp_path / ".config" / "chromium"
    p.mkdir(parents=True)
    (p / "SingletonLock").symlink_to("old-host-12")
    (p / "Cookies").write_text("keep")
    ff = tmp_path / ".mozilla" / "firefox" / "x.default"
    ff.mkdir(parents=True)
    (ff / "lock").symlink_to("172.17.0.2:+33")
    (ff / ".parentlock").write_text("")
    (ff / "lockbox.json").write_text("keep")
    assert sorted(fm.unlock_profile(str(tmp_path))) == [".parentlock", "SingletonLock", "lock"]
    assert (p / "Cookies").exists() and (ff / "lockbox.json").exists()
