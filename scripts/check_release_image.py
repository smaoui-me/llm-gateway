"""Exercise a built release image without host ports, real secrets or provider calls."""

import argparse
import json
import subprocess
import time
from uuid import uuid4


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, text=True, capture_output=True)


def check_image(image):
    name = "gateway-release-check-" + uuid4().hex
    try:
        docker(
            "run",
            "--detach",
            "--name",
            name,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--tmpfs",
            "/tmp:size=16m,mode=1777",
            "--env",
            "GATEWAY_ENVIRONMENT=development",
            image,
        )
        probe = (
            "import urllib.request; "
            "urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"
        )
        deadline = time.monotonic() + 30
        while docker("exec", name, "python", "-c", probe, check=False).returncode:
            if time.monotonic() >= deadline:
                raise RuntimeError("Image failed liveness check")
            time.sleep(0.2)
        uid = docker("exec", name, "python", "-c", "import os; print(os.getuid())").stdout.strip()
        if uid != "10001":
            raise RuntimeError("Image did not use the intended non-root UID")
        write = docker(
            "exec", name, "python", "-c", "open('/app/should-not-write', 'w')", check=False
        )
        if write.returncode == 0:
            raise RuntimeError("Application directory unexpectedly writable")
        # No teams/provider keys configured: liveness must not imply readiness.
        readiness = (
            "import urllib.request, urllib.error\n"
            "try: urllib.request.urlopen("
            "'http://127.0.0.1:8000/readyz?private=secret', timeout=3)\n"
            "except urllib.error.HTTPError as e: assert e.code == 503\n"
            "else: raise AssertionError('Unconfigured gateway reported ready')"
        )
        docker("exec", name, "python", "-c", readiness)
        docker("stop", "--time", "45", name)
        exit_code = docker("inspect", "--format", "{{.State.ExitCode}}", name).stdout.strip()
        if exit_code != "0":
            raise RuntimeError("Gateway did not shut down cleanly")
        logs = docker("logs", name)
        entries = [json.loads(line) for line in (logs.stdout + logs.stderr).splitlines() if line]
        if not any(e.get("event") == "gateway_request" for e in entries):
            raise RuntimeError("Missing structured request logs")
        if "private=secret" in logs.stdout + logs.stderr:
            raise RuntimeError("Request query leaked into logs")
        return {
            "non_root": True,
            "read_only": True,
            "liveness": 200,
            "unconfigured_readiness": 503,
            "shutdown_exit_code": 0,
            "json_log_records": len(entries),
        }
    finally:
        docker("rm", "--force", name, check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="llm-gateway:release-check")
    args = parser.parse_args()
    print(json.dumps(check_image(args.image)))
