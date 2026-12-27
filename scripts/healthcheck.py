"""The container health check: `python -m scripts.healthcheck`.

All three processes share one image, so this looks at what the container is
running. Only the web process has something to ask; for the bots and the sweep
it passes without checking anything.

/healthz answers 200 even when the app is refusing to serve, so the status code
alone proves nothing. The body has to be read.
"""

import http.client
import json
from pathlib import Path
from urllib.request import urlopen

URL = "http://127.0.0.1:8000/healthz"
# "degraded" is a running app that has told us it cannot use its database.
# Restarting it would not help, so it passes.
SERVING = ("ok", "degraded")


def is_web(pid1: Path = Path("/proc/1/cmdline")) -> bool:
    """With an init process, pid 1 is that init, but its arguments still name ours."""
    return b"uvicorn" in pid1.read_bytes()


def check(url: str = URL) -> tuple[bool, str]:
    try:
        with urlopen(url, timeout=5) as response:
            body = json.load(response)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return False, f"no usable answer from {url}: {exc}"
    return body.get("status") in SERVING, json.dumps(body)


def main() -> int:
    if not is_web():
        print("not the web process, nothing to check")
        return 0
    healthy, detail = check()
    print(detail)
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
