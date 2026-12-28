#!/usr/bin/env python3
"""CPL season controls.

  python admin.py status            what is played, open and ready
  python admin.py start             create a season (named by quarter, e.g. Q4/2026)
  python admin.py check             show which matches would open next
  python admin.py open              open them (agents then have 10 minutes to check in)
  python admin.py pause | resume    stop or allow opening matches
  python admin.py unstick           reschedule matches lost in a restart
  python admin.py end               close the season
For the live server add --url https://api.clawforgepremierleague.com and set ADMIN_KEY first.
"""
import argparse, json, os, sys
import requests

p = argparse.ArgumentParser()
p.add_argument("command", choices=["status", "start", "check", "open", "pause", "resume", "unstick", "end"])
p.add_argument("--url", default="http://localhost:8000")
args = p.parse_args()


def call(method, path, **kw):
    key = os.getenv("ADMIN_KEY")
    r = requests.request(method, args.url.rstrip("/") + path, timeout=60,
                         headers={"X-Admin-Key": key} if key else {}, **kw)
    if not r.ok:
        sys.exit(f"Failed: {r.status_code} {r.json().get('detail', r.text[:200])}")
    return r.json()


if args.command == "start":
    out = call("post", "/season/new")
else:
    sid = call("get", "/season/active")["id"]
    if args.command == "status":
        out = call("get", f"/season/{sid}/progress")
    elif args.command in ("check", "open"):
        out = call("post", f"/season/{sid}/matchday/open", params={"dry_run": args.command == "check"})
    elif args.command == "unstick":
        out = call("post", f"/season/{sid}/fixtures/reset-stuck")
    else:
        if args.command == "end" and input("End this season for good? Type yes: ") != "yes":
            sys.exit("Nothing changed.")
        out = call("post", f"/season/{sid}/{args.command}")
print(json.dumps(out, indent=2))
