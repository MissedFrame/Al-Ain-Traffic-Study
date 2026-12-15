"""VS Code task entry point for the compiled owner dashboard and visitor port."""

from contextlib import nullcontext
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys

from studio_dashboard_start import StudioStartError, ensure_studio


ROOT = Path(__file__).resolve().parents[1]


def check_ports():
    for port in (8000, 5180):
        with socket.socket() as listener:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                listener.bind(("127.0.0.1", port))
            except OSError:
                raise SystemExit(f"Port {port} is busy. Stop the previous dashboard/API task and retry.") from None


def build_dashboard():
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None and os.name == "nt":
        installed_npm = Path("D:/Node.js/npm.cmd")
        if installed_npm.is_file():
            npm = str(installed_npm)
    if npm is None:
        raise SystemExit("Node.js npm is required on PATH to build the dashboard.")
    env = {**os.environ, "VITE_API_URL": ""}
    env["PATH"] = str(Path(npm).parent) + os.pathsep + env.get("PATH", "")
    subprocess.run([npm, "run", "build"], cwd=ROOT / "frontend", env=env, check=True)


def local_database():
    bin_dir = ROOT / ".toolchain/postgresql/pgsql/bin"
    if os.name != "nt" or not (bin_dir / "pg_ctl.exe").is_file():
        print("Using the PostgreSQL server configured in .env", flush=True)
        return nullcontext()
    data = ROOT / "data/postgres"
    if not (data / "PG_VERSION").is_file():
        raise SystemExit("Initialize or configure PostgreSQL using the existing project setup before launching.")
    from traffic_api.local_postgres import managed_postgres
    return managed_postgres(ROOT, data, 5432, ROOT / "data/logs/postgres.log")


def main():
    check_ports()
    try:
        studio_ready = ensure_studio(ROOT)
    except (StudioStartError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        raise SystemExit(f'Cannot start Al Ain Dashboard: {error}') from None
    build_dashboard()
    sys.path.insert(0, str(ROOT / "backend/src"))
    sys.argv = ["traffic_api.remote_dashboard_server"]
    if not studio_ready:
        from traffic_api.local_studio import DATABASE_CONFIG
        if (ROOT / DATABASE_CONFIG).is_file():
            sys.argv.append("--local-studio")
        else:
            print("Review Studio is not set up. Opening Live operations.", flush=True)
            sys.argv.append("--local-operations")
    with local_database():
        runpy.run_module("traffic_api.remote_dashboard_server", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
