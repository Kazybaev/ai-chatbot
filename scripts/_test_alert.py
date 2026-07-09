"""Fire a Telegram test alert by creating a guaranteed-DOWN monitor.

Usage:
    python scripts/_test_alert.py create    # adds the broken monitor
    python scripts/_test_alert.py cleanup   # removes it
"""
import sys
from pathlib import Path
from uptime_kuma_api import MonitorType, UptimeKumaApi

ROOT = Path(__file__).resolve().parent.parent
TEST_NAME = "_test_alert_DELETE_ME"

env = {}
for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.strip().startswith("#"):
        k, _, v = line.strip().partition("=")
        env[k] = v.strip('"').strip("'")

api = UptimeKumaApi(env["KUMA_BASE_URL"])
api.login(env["KUMA_USERNAME"], env["KUMA_PASSWORD"])
try:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "create"
    if cmd == "create":
        notif_id = [n["id"] for n in api.get_notifications() if n["name"] == "Telegram alerts"][0]
        r = api.add_monitor(
            type=MonitorType.HTTP,
            name=TEST_NAME,
            url="http://nonexistent.invalid/",
            interval=20,
            retryInterval=20,
            maxretries=0,
            notificationIDList=[notif_id],
        )
        print(f"created test monitor id={r['monitorID']} — will fire DOWN in ~20s")
    elif cmd == "cleanup":
        for m in api.get_monitors():
            if m["name"] == TEST_NAME:
                api.delete_monitor(m["id"])
                print(f"deleted test monitor (id={m['id']})")
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        sys.exit(2)
finally:
    api.disconnect()
