import json, os, sys
raw = sys.stdin.read()
try:
    d = json.loads(raw)
except Exception:
    d = {"raw": raw[:500]}
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "probe-log.jsonl"), "a") as f:
    f.write(json.dumps(d) + "\n")
sys.exit(0)
