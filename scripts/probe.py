"""Direct localhost checks, also usable as a process-compose exec probe."""
import sys
from http.client import HTTPConnection, HTTPException

CAMERAS = ("sentry", "hand")


def get(port, path):
    # No proxy or redirect handling. Only a 200 from this exact endpoint counts.
    conn = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path)
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"{path} HTTP {response.status}")
            return response.headers, response.read()
    finally:
        conn.close()


def snapshot(port, camera="sentry"):
    path = f"/api/cameras/{camera}/snapshot.jpg"
    try:
        headers, body = get(port, path)
    except (ConnectionError, TimeoutError, HTTPException):
        # One fresh connection for a transport failure only. A received HTTP
        # error, placeholder or empty frame must fail this probe immediately.
        headers, body = get(port, path)
    if any(value.strip() == "1" for value in headers.get_all("X-Loom-Frame-Placeholder", [])):
        raise ValueError(f"{camera} placeholder")
    if not body:
        raise ValueError(f"{camera} empty frame")
    return f"{camera}#{headers.get('X-Loom-Frame-Id', '?')} ({len(body)} B)"


if __name__ == "__main__":
    try:
        port = int(sys.argv[1])
        print("HTTP 200 non-placeholder", ", ".join(snapshot(port, cam) for cam in CAMERAS))
    except (HTTPException, OSError, ValueError, IndexError) as exc:
        print(f"Not ready: {exc}", file=sys.stderr)
        sys.exit(1)
