"""The Fargate launcher and stack, with a fake AWS."""

import importlib.util
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(__file__))
sys.path.insert(0, ROOT)
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

import accounts  # noqa: E402
import launcher_ecs as le  # noqa: E402
from test_app import customer, post, site, world  # noqa: E402,F401

_spec = importlib.util.spec_from_file_location("customers", os.path.join(ROOT, "fargate", "customers.py"))
stack = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stack)

SID, PW = "s" + "a" * 16, "b" * 48
AUTH = {"Authorization": "Bearer " + "t" * 40}


class FakeECS:
    def __init__(self):
        self.tasks, self.ran, self.polls, self.full = {}, [], 0, False

    def run_task(self, **kw):
        self.ran.append(kw)
        if self.full:
            return {"tasks": [], "failures": [{"reason": "limit"}]}
        self.tasks["arn1"] = {"taskArn": "arn1", "startedBy": kw["startedBy"], "desiredStatus": "RUNNING",
                              "lastStatus": "PROVISIONING", "attachments": []}
        return {"tasks": [self.tasks["arn1"]], "failures": []}

    def describe_tasks(self, cluster, tasks):
        self.polls += 1
        if self.polls > 1:
            for t in self.tasks.values():
                t["attachments"] = [{"details": [{"name": "privateIPv4Address", "value": "10.90.0.9"}]}]
        return {"tasks": [self.tasks[a] for a in tasks]}

    def list_tasks(self, cluster, startedBy):
        return {"taskArns": [a for a, t in self.tasks.items() if t["startedBy"] == startedBy]}

    def get_paginator(self, _):
        return self

    def paginate(self, **_):
        return [{"taskArns": list(self.tasks)}]

    def stop_task(self, cluster, task, reason):
        self.tasks.pop(task)


@pytest.fixture
def aws(monkeypatch):
    fake = FakeECS()
    monkeypatch.setattr(le, "ecs", fake)
    monkeypatch.setattr(le, "TOKEN", "t" * 40)
    monkeypatch.setattr(le.time, "sleep", lambda s: None)
    return fake


def test_only_the_dashboard_can_ask(aws):
    c = le.app.test_client()
    assert c.get("/sessions").status_code == 401
    assert c.post("/sessions", json={"id": SID, "browser": "chrome", "password": PW}).status_code == 401
    assert aws.ran == []


def test_a_browser_starts_and_ends(aws):
    c = le.app.test_client()
    r = c.post("/sessions", json={"id": SID, "browser": "chrome", "password": PW}, headers=AUTH)
    assert r.json == {"ip": "10.90.0.9", "state": "starting"}
    assert aws.ran[0]["taskDefinition"] == "cloud-browser-guest-chrome" and "taskRoleArn" not in aws.ran[0]["overrides"]
    assert c.get("/sessions", headers=AUTH).json == {SID: "starting"}
    aws.tasks["arn1"]["lastStatus"] = "RUNNING"
    aws.tasks["site"] = {"startedBy": "ecs-svc/1", "desiredStatus": "RUNNING", "lastStatus": "RUNNING"}
    assert c.get("/sessions", headers=AUTH).json == {SID: "running"}  # the site's own task isn't listed
    assert c.delete("/sessions/ecs-svc", headers=AUTH).status_code == 400
    c.delete("/sessions/" + SID, headers=AUTH)
    assert list(aws.tasks) == ["site"]


@pytest.mark.parametrize("bad", [{"browser": "bash"}, {"id": "../x"}, {"password": "short"}])
def test_nothing_else_can_be_started(aws, bad):
    body = {"id": SID, "browser": "chrome", "password": PW, **bad}
    assert le.app.test_client().post("/sessions", json=body, headers=AUTH).status_code == 400 and aws.ran == []


def test_no_room(aws):
    aws.full = True
    body = {"id": SID, "browser": "chrome", "password": PW}
    assert le.app.test_client().post("/sessions", json=body, headers=AUTH).status_code == 502


def warming(monkeypatch, states):
    monkeypatch.setattr(site, "_warming", {})
    monkeypatch.setattr(site, "launcher", lambda method, path, **kw:
                        ["chrome"] if path == "/browsers" else dict(states) if method == "GET" else
                        {"ip": "10.90.0.9", "state": "starting"} if method == "POST" else {"ok": True})
    monkeypatch.setattr(site, "_catalog", {"at": -1000.0, "list": []})
    clock = [time.time()]
    monkeypatch.setattr(site.time, "time", lambda: clock[0])
    return clock


def test_waiting_for_a_browser_to_start_is_free(world, monkeypatch):  # noqa: F811
    states = {}
    clock = warming(monkeypatch, states)
    c, _ = customer(seconds=3600)
    assert post(c, "/api/browsers", browser="chrome", minutes=60).status_code == 200
    sid = accounts.one("SELECT id FROM browsers WHERE status='open'")["id"]
    states[sid] = "starting"
    for _ in range(6):
        clock[0] += 15
        site.housekeeping()
    assert round(accounts.one("SELECT ends FROM browsers WHERE id=?", sid)["ends"] - clock[0]) == 3600
    states[sid] = "running"
    clock[0] += 15
    site.housekeeping()
    clock[0] += 100
    site.housekeeping()
    assert round(accounts.one("SELECT ends FROM browsers WHERE id=?", sid)["ends"] - clock[0]) == 3500


@pytest.mark.parametrize("state", ["starting", None])
def test_a_browser_that_never_starts_costs_nothing(world, monkeypatch, state):  # noqa: F811
    states = {}
    clock = warming(monkeypatch, states)
    c, _ = customer(seconds=3600)
    post(c, "/api/browsers", browser="chrome", minutes=60)
    row = accounts.one("SELECT id,user_id FROM browsers WHERE status='open'")
    if state:
        states[row["id"]] = state
    for _ in range(25):
        clock[0] += 15
        site.housekeeping()
    assert accounts.one("SELECT status FROM browsers WHERE id=?", row["id"])["status"] == "ended"
    assert accounts.balance(row["user_id"]) == 3600


def test_the_stack_keeps_customers_contained():
    r = {k: v["Properties"] for k, v in stack.template("abc", "x.example.com", "price_1:5", True)["Resources"].items()}
    assert "SecurityGroupIngress" not in r["SiteGroup"]
    for g in ("GuestGroup", "StorageGroup"):
        assert [i.get("SourceSecurityGroupId") for i in r[g]["SecurityGroupIngress"]] == [{"Ref": "SiteGroup"}]
    assert not {25, 465, 587} & {e["FromPort"] for e in r["GuestGroup"]["SecurityGroupEgress"]}
    guests = [v for k, v in r.items() if k.startswith("Guest") and "Family" in v]
    assert {g["Family"].removeprefix(le.FAMILY) for g in guests} == set(le.BROWSERS)
    for g in guests:
        assert "TaskRoleArn" not in g and "ExecutionRoleArn" not in g and "Volumes" not in g
    site_rights = str(r["SiteRole"])
    assert "PassRole" not in site_rights and "ssm" not in site_rights
    assert r["Service"]["DeploymentConfiguration"]["MaximumPercent"] == 100  # one database, one writer
    keys = {e["Name"] for c in r["Site"]["ContainerDefinitions"] for e in c.get("Environment", [])}
    assert not keys & (set(stack.DASHBOARD_KEYS) | {"TUNNEL_TOKEN"})  # secrets are never plain settings
