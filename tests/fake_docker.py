"""Stands in for the docker command. Its folder says how it should behave, and keeps what it was asked."""
import json
import sys
from pathlib import Path

folder, args = Path(sys.argv[1]), sys.argv[2:]
plan = json.loads((folder / "plan.json").read_text())
with (folder / "calls").open("a") as f:
    f.write(json.dumps(args) + "\n")
said = " ".join(args)
image = next((Path(a) for a in args if a.endswith("image.json")), None)
version = int(json.loads(image.read_text())["services"]["assistant"]["image"].rpartition(":")[2]) if image else 0
if any(word in said for word in plan["fails"]):
    print("it said no", file=sys.stderr)
    sys.exit(1)
if " config " in f" {said} ":
    print(json.dumps({"services": {
        "assistant": {"volumes": [{"source": plan["updates"], "target": "/updates"}], "environment": {"ASANA_PAT": "secret-pat", "API_HOSTS": "Home.example.ts.net"}},
        "web": {"ports": [{"published": str(plan["port"])}]}}}))
elif "assistant.keys new updater" in said:
    print("Key for the updater on main, shown only this once.\nthe-updaters-key")
elif "pg_dump" in said:
    sys.stdout.write(plan["dump"])
elif "pg_restore" in said:
    print("3; 0 1 TABLE DATA public tasks assistant" if sys.stdin.read().startswith("PGDMP") else "")
elif " up " in said and plan.get("does_nothing"):   # but says that all is well, as after it was cut off
    (folder / "plan.json").write_text(json.dumps({**plan, "does_nothing": plan["does_nothing"] - 1}))
elif said.endswith("start db"):
    (folder / "plan.json").write_text(json.dumps({**plan, "db_stopped": False}))
elif " up " in said and plan.get("db_stopped"):
    (folder / "running").write_text("")
elif " up " in said:
    (folder / "running").write_text("" if version in plan["broken"] else str(version))
