from __future__ import annotations

import argparse
import os
import re
import webbrowser
from pathlib import Path


def load_local_env(path: Path) -> None:
    if not path.exists():
        return
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Invalid .env entry on line {line_number}; expected KEY=VALUE.")
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"Invalid .env variable name on line {line_number}.")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(name, value)


def main() -> None:
    project_dir = Path(__file__).resolve().parent
    load_local_env(project_dir / ".env")

    parser = argparse.ArgumentParser(description="Run the StatTrack local prototype.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("STATTRACK_PORT", "8765")))
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser window.")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535.")
    os.environ["STATTRACK_PORT"] = str(args.port)

    from stattrack.web import StatTrackApp, create_server

    app = StatTrackApp()
    server = create_server(app, port=args.port)
    address = f"http://127.0.0.1:{args.port}"
    print(f"StatTrack is running at {address}")
    print("Only this computer can connect. Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping StatTrack.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

