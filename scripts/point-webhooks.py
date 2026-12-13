"""Point this machine's app at a new public address (a new Cloudflare tunnel).

    python3 scripts/point-webhooks.py https://something.trycloudflare.com

Sets PUBLIC_BASE_URL in .env, restarts the api and worker, and moves every Kapso webhook
that delivers to /webhooks/whatsapp (the project-level one and the sandbox number's) to the
new address. Reads KAPSO_API_KEY from .env; prints no secrets. Local testing only: on Railway
the address never changes."""

import re
import subprocess
import sys
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
API = "https://api.kapso.ai/platform/v1"


def main(base: str) -> int:
    base = base.rstrip("/")
    if base == "https://api.trycloudflare.com":
        print("That's Cloudflare's own address from an error message: the tunnel didn't start. Start it again.")
        return 2
    if not re.fullmatch(r"https://[\w.-]+", base):
        print("Give the https address only, e.g. https://something.trycloudflare.com")
        return 2
    env_file = ROOT / ".env"
    text = env_file.read_text()
    text = re.sub(r"(?m)^PUBLIC_BASE_URL=.*$", f"PUBLIC_BASE_URL={base}", text)
    env_file.write_text(text)
    print(f".env: PUBLIC_BASE_URL={base}")

    env = dotenv_values(env_file)
    headers = {"X-API-Key": env["KAPSO_API_KEY"]}
    target = f"{base}/webhooks/whatsapp"
    with httpx.Client(headers=headers, timeout=60) as kapso:
        hooks = kapso.get(f"{API}/whatsapp/webhooks").json().get("data", [])
        number_id = env.get("WHATSAPP_PHONE_NUMBER_ID")
        if number_id:
            listed = kapso.get(f"{API}/whatsapp/phone_numbers/{number_id}/webhooks").json().get("data", [])
            hooks += [dict(h, _number=number_id) for h in listed]
        moved, seen = 0, set()
        for hook in hooks:
            if hook["id"] in seen:
                continue
            seen.add(hook["id"])
            if not str(hook.get("url", "")).endswith("/webhooks/whatsapp"):
                continue
            if hook.get("_number"):
                url = f"{API}/whatsapp/phone_numbers/{hook['_number']}/webhooks/{hook['id']}"
            else:
                url = f"{API}/whatsapp/webhooks/{hook['id']}"
            r = kapso.patch(url, json={"whatsapp_webhook": {"url": target}})
            print(f"Kapso webhook {hook['id'][:8]}: {'moved' if r.is_success else f'FAILED {r.status_code}'}")
            moved += r.is_success
    if not moved:
        print("No Kapso webhook was moved: check the Kapso dashboard.")
    subprocess.run(["docker", "compose", "up", "-d", "api", "worker"], cwd=ROOT, check=True)
    print("Restarted. Check:", f"{base}/healthz")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]) if len(sys.argv) == 2 else print(__doc__) or 2)
