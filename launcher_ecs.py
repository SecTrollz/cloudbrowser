"""launcher.py for AWS Fargate: every throwaway browser is its own Fargate
task, on its own virtual machine, deleted when it stops.

It answers only on this task's own address, takes an ID, a browser name and a
password, and can only use the task definitions made by fargate/customers.py.
"""

import hmac
import os
import re
import sys
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, jsonify, request

BROWSERS = ("chrome", "firefox", "brave", "edge", "chromium", "vivaldi", "tor-browser")
TOKEN = os.environ.get("TOAST_LAUNCHER_TOKEN", "")
CLUSTER = os.environ.get("TOAST_CLUSTER", "")
SUBNETS = os.environ.get("TOAST_SUBNETS", "").split(",")
SECURITY_GROUP = os.environ.get("TOAST_SECURITY_GROUP", "")
FAMILY = "cloud-browser-guest-"
SID = r"s[0-9a-f]{16}"
WAIT = 60  # seconds for AWS to give a browser its address

app = Flask(__name__)
ecs = boto3.client("ecs", region_name=os.environ.get("AWS_REGION", "us-east-2"))


@app.before_request
def only_the_dashboard():
    if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {TOKEN}".encode()):
        return jsonify(error="no"), 401


@app.errorhandler(ClientError)
@app.errorhandler(BotoCoreError)
def aws_error(e):
    print(f"[launcher] {e}", flush=True)
    return jsonify(error="AWS refused or timed out"), 502


def address(task):
    for a in task.get("attachments", []):
        for d in a.get("details", []):
            if d["name"] == "privateIPv4Address":
                return d["value"]
    return None


def remove(sid):
    for arn in ecs.list_tasks(cluster=CLUSTER, startedBy=sid)["taskArns"]:
        ecs.stop_task(cluster=CLUSTER, task=arn, reason="ended")


@app.get("/browsers")
def browsers():
    return jsonify(BROWSERS)


@app.get("/sessions")
def sessions():
    out = {}
    for page in ecs.get_paginator("list_tasks").paginate(cluster=CLUSTER, desiredStatus="RUNNING"):
        if not page["taskArns"]:
            continue
        for t in ecs.describe_tasks(cluster=CLUSTER, tasks=page["taskArns"])["tasks"]:
            sid = t.get("startedBy", "")
            if re.fullmatch(SID, sid) and t["desiredStatus"] == "RUNNING":
                out[sid] = "running" if t["lastStatus"] == "RUNNING" else "starting"
    return jsonify(out)


@app.post("/sessions")
def create():
    body = request.get_json()
    sid, browser, password = str(body.get("id")), body.get("browser"), str(body.get("password"))
    if not re.fullmatch(SID, sid) or browser not in BROWSERS or not re.fullmatch(r"[0-9a-f]{48}", password):
        return jsonify(error="bad request"), 400
    made = ecs.run_task(
        cluster=CLUSTER, taskDefinition=FAMILY + browser, launchType="FARGATE", count=1, startedBy=sid, clientToken=sid,
        networkConfiguration={"awsvpcConfiguration": {
            "subnets": SUBNETS, "securityGroups": [SECURITY_GROUP], "assignPublicIp": "ENABLED"}},
        overrides={"containerOverrides": [{"name": "browser", "environment": [{"name": "VNC_PW", "value": password}]}]})
    if not made["tasks"]:
        print(f"[launcher] {made['failures']}", flush=True)
        return jsonify(error="could not start"), 502
    arn, until = made["tasks"][0]["taskArn"], time.monotonic() + WAIT
    try:
        while time.monotonic() < until:
            found = ecs.describe_tasks(cluster=CLUSTER, tasks=[arn])["tasks"]
            if found and found[0]["desiredStatus"] == "STOPPED":
                break
            if found and address(found[0]):
                return jsonify(ip=address(found[0]), state="starting")
            time.sleep(1.5)
    except (ClientError, BotoCoreError):
        ecs.stop_task(cluster=CLUSTER, task=arn, reason="could not start")
        raise
    ecs.stop_task(cluster=CLUSTER, task=arn, reason="could not start")
    return jsonify(error="could not start"), 502


@app.delete("/sessions/<sid>")
def delete(sid):
    if not re.fullmatch(SID, sid):
        return jsonify(error="bad request"), 400
    remove(sid)
    return jsonify(ok=True)


if __name__ == "__main__":
    from waitress import serve
    if len(TOKEN) < 32:
        sys.exit("TOAST_LAUNCHER_TOKEN must be a random string of 32+ characters")
    serve(app, host="127.0.0.1", port=8091, threads=8)
