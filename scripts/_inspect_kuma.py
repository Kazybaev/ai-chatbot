"""Quick Kuma diagnostic — list monitors or delete by name. Throwaway."""
import sys
from pathlib import Path
from uptime_kuma_api import UptimeKumaApi

ROOT = Path(__file__).resolve().parent.parent

env = {}
for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.strip().startswith("#"):
        k, _, v = line.strip().partition("=")
        env[k] = v.strip('"').strip("'")

api = UptimeKumaApi(env["KUMA_BASE_URL"])
api.login(env["KUMA_USERNAME"], env["KUMA_PASSWORD"])
try:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "delete":
        names_to_kill = set(sys.argv[2:])
        for m in api.get_monitors():
            if m["name"] in names_to_kill:
                api.delete_monitor(m["id"])
                print(f"deleted {m['name']} (id={m['id']})")
    else:
        status_map = {0: "DOWN", 1: "UP", 2: "PENDING", 3: "MAINT"}
        for m in api.get_monitors():
            mid, name = m["id"], m["name"]
            try:
                beats = api.get_monitor_beats(mid, 1)
                if not beats:
                    print(f"{mid:>2}  {name:<35}  NO_BEATS_YET")
                    continue
                last = beats[-1]
                status = status_map.get(last["status"], str(last["status"]))
                ping = last.get("ping")
                msg = (last.get("msg") or "")[:80]
                print(f"{mid:>2}  {name:<35}  {status:<8}  ping={ping}  msg={msg}")
            except Exception as e:
                print(f"{mid:>2}  {name:<35}  ERR: {e}")
finally:
    api.disconnect()
