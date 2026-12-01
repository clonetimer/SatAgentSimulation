"""Serve the portable workbench over loopback."""
import argparse
import os
from pathlib import Path
import socket
import sys
import threading
import time
import webbrowser


def main():
    parser = argparse.ArgumentParser(description="SatAgent Workbench Lite")
    parser.add_argument("--port", type=int, help="Explicit port. The default prefers 8000.")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    data_dir = args.data_dir or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SatAgentWorkbench"
    source = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(source / "src"))
    os.environ["PYTHONPATH"] = str(source / "src")
    os.environ["SAT_SIM_INTERACTIVE_ENABLED"] = "1"
    os.environ["SAT_SIM_SUPERVISED_NATIVE_RUNTIME"] = "0"

    import uvicorn
    from sat_sim.api import create_app

    app = create_app(runs_root=data_dir / "runs", artifacts_root=data_dir / "state",
                     auth_mode="disabled", trusted_hosts=["localhost", "127.0.0.1"])
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            listener.bind(("127.0.0.1", 8000 if args.port is None else args.port))
        except OSError:
            if args.port is not None:
                raise
            listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}/assets/workbench-v2.html#model"
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port))

        def ready():
            while not server.started and not server.should_exit:
                time.sleep(.05)
            if server.started:
                print(url, flush=True)
                if not args.no_browser:
                    webbrowser.open(url)

        threading.Thread(target=ready, daemon=True).start()
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
