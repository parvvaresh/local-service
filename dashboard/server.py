#!/usr/bin/env python3
"""Local dashboard to start/stop the services in docker-compose.yml.

Run:  python3 dashboard/server.py   then open http://127.0.0.1:7870
"""
import json
import os
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PORT = int(os.environ.get("DASHBOARD_PORT", "7870"))


def find_compose():
    """Prefer the `docker compose` plugin, fall back to `docker-compose`."""
    if shutil.which("docker"):
        probe = subprocess.run(["docker", "compose", "version"], capture_output=True)
        if probe.returncode == 0:
            return ["docker", "compose"]
    if shutil.which("docker-compose"):
        return ["docker-compose"]
    raise SystemExit("Docker Compose not found")


COMPOSE = find_compose()
lock = threading.Lock()
busy = {}    # service -> "start" | "stop"
errors = {}  # service -> last error message


def compose(*args):
    return subprocess.run(
        COMPOSE + list(args), cwd=ROOT, capture_output=True, text=True
    )


def config():
    result = compose("config", "--format", "json")
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)["services"]


def containers():
    result = compose("ps", "-a", "--format", "json")
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    out = result.stdout.strip()
    if not out:
        return {}
    # Newer Compose prints one JSON object per line, older prints an array.
    if out.startswith("["):
        rows = json.loads(out)
    else:
        rows = [json.loads(line) for line in out.splitlines()]
    return {row["Service"]: row for row in rows}


def port_in_use(port):
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def status():
    services = config()
    running = containers()
    result = []
    for name, spec in services.items():
        container = running.get(name, {})
        state = container.get("State", "stopped")
        ports = [
            int(p["published"]) for p in spec.get("ports", []) if p.get("published")
        ]
        up = state in ("running", "restarting")
        result.append({
            "name": name,
            "state": state,
            "health": container.get("Health", ""),
            "ports": ports,
            # A listening port while the service is down means someone else has it.
            "conflicts": [] if up else [p for p in ports if port_in_use(p)],
            "depends_on": list(spec.get("depends_on", {})),
            "busy": busy.get(name, ""),
            "error": errors.get(name, ""),
        })
    return result


def run_action(action, names):
    args = ["up", "-d"] if action == "start" else ["stop"]
    try:
        result = compose(*args, *names)
        if result.returncode != 0:
            message = result.stderr.strip()[-600:]
            for name in names:
                errors[name] = message
    finally:
        with lock:
            for name in names:
                busy.pop(name, None)


def submit(action, service):
    services = config()
    if service == "*":
        # Starting everything at once is deliberately not offered.
        if action != "stop":
            raise ValueError("only stop is allowed for all services")
        names = list(services)
    elif service in services:
        names = [service]
    else:
        raise ValueError("unknown service")

    with lock:
        if any(name in busy for name in names):
            raise ValueError("an operation is already running")
        for name in names:
            busy[name] = action
            errors.pop(name, None)
    threading.Thread(target=run_action, args=(action, names), daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def local_host(self):
        # Blocks DNS rebinding: only accept requests addressed to localhost.
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self):
        if not self.local_host():
            return self.send(403, {"error": "forbidden"})
        if self.path == "/":
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html")
        if self.path == "/api/services":
            try:
                return self.send(200, status())
            except (RuntimeError, OSError) as e:
                return self.send(500, {"error": str(e)})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        # The custom header forces a CORS preflight, so other sites cannot call this.
        if not self.local_host() or self.headers.get("X-Dashboard") != "1":
            return self.send(403, {"error": "forbidden"})
        parts = self.path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "api" or parts[1] not in ("start", "stop"):
            return self.send(404, {"error": "not found"})
        try:
            submit(parts[1], parts[2])
        except ValueError as e:
            return self.send(409, {"error": str(e)})
        except (RuntimeError, OSError) as e:
            return self.send(500, {"error": str(e)})
        self.send(202, {"ok": True})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Dashboard: http://127.0.0.1:{PORT}  (Ctrl+C to quit)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
