"""Runs a campaign on the Docker stack, kills the agent in the middle, and checks the results.

Needs API_KEY, short retry times, and the test people from asterisk/etc/extensions.conf.
"""

import json
import os
import subprocess
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

URL = "http://127.0.0.1:8000"
TABLE = Path(__file__).parent.parent / "data" / "customers.csv"
# Whoever was on the phone when the agent died has to be looked at by a person.
EXPECTED = {
    "Anna": "done",
    "Marko": "done",
    "Iryna": "waiting",  # asked to be called tomorrow
    "Pavlo": "review",
    "Olena": "done",  # busy at first
    "Taras": "done",
    "Sofia": "unreached",
    "Bohdan": "opted_out",
    "Yulia": "done",
    "Andriy": "done",  # busy at first
    "Kateryna": "done",
    "Hanna": "unreached",  # voicemail
    "Roman": "unreached",
    "Oksana": "done",
    "Viktor": "review",
    "Daryna": "review",
    "Maksym": "done",
    "Lesia": "unreached",
}


def call(method, path, body=None, kind="application/json"):
    data = body if body is None or isinstance(body, bytes) else json.dumps(body).encode()
    headers = {"X-API-Key": os.environ["API_KEY"], "Content-Type": kind}
    with urlopen(Request(URL + path, data, headers, method=method), timeout=10) as response:
        return json.loads(response.read() or "null")


def people():
    try:
        return call("GET", f"/campaigns/{campaign}/contacts")
    except (URLError, ConnectionError, TimeoutError):
        return []  # restarting


campaign = call(
    "POST",
    "/campaigns",
    {
        "name": "Bikes ready for pickup",
        "purpose": "Tell {name} that their {bike} is repaired and agree on a pickup time",
        "opening": "{name}, your {bike} is ready. When would you like to pick it up?",
        "lines": 4,
        "max_attempts": 2,
        "opens": "00:00:00",
        "closes": "23:59:59",
    },
)["id"]
print(call("POST", f"/campaigns/{campaign}/contacts", TABLE.read_bytes(), "text/csv"))
call("POST", f"/campaigns/{campaign}/start")

killed = False
deadline = time.monotonic() + 300
while time.monotonic() < deadline:
    now = people()
    states = [person["status"] for person in now]
    if not killed and "done" in states and states.count("calling") >= 2:
        subprocess.run(["docker", "compose", "kill", "--signal", "KILL", "agent"], check=True)
        subprocess.run(["docker", "compose", "up", "--detach", "agent"], check=True)
        killed = True
    busy = {"calling", "analysing"} & set(states) or states.count("waiting") > 1
    if now and killed and not busy:
        break
    time.sleep(1)

wrong = lost = 0
for person in people():
    calls = [c["status"] for c in call("GET", f"/contacts/{person['id']}")["calls"]]
    lost += "lost" in calls
    expected = "review" if "lost" in calls else EXPECTED[person["name"]]
    # Nobody who may have been talking to us is called again without a decision.
    fine = person["status"] == expected and "lost" not in calls[:-1]
    wrong += not fine
    print("ok  " if fine else "FAIL", person["name"], person["status"], calls, person["note"])
if wrong or not lost:
    raise SystemExit(f"{wrong} wrong results, {lost} calls lost in the crash")
print(f"OK: the campaign survived a crash, {lost} interrupted calls wait for a person")
