"""用途：启动简版工作台本地 HTTP 服务，可选在指定私人 Wi-Fi IPv4 地址开放局域网访问。
参数：--port 指定端口；--data-dir 指定运行数据目录；--no-browser 禁止自动打开浏览器；--lan [IPv4] 启用带一次性口令的局域网访问。
输出：工作台本机访问 URL、可选 Wi-Fi URL/访问口令；运行数据写入 data-dir 或用户默认数据目录。
"""
import argparse
from contextlib import ExitStack, contextmanager
import errno
from hmac import compare_digest
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path
from secrets import token_urlsafe
import socket
import sys
import threading
import time
from urllib.parse import parse_qs
import webbrowser


PRIVATE_NETWORKS = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
LOGIN_PATH = "/__lite_lan_login"
ACCESS_COOKIE = "satagent_lite_wifi"


def login_page(invalid=False):
    from starlette.responses import HTMLResponse

    message = '<p role="alert">口令有误，请核对电脑启动窗口。</p>' if invalid else ""
    return HTMLResponse(f"""<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>局域网访问 · 卫星仿真工作台</title>
<style>
  :root {{ color-scheme: dark; font: 16px system-ui, sans-serif; background: #0e1b29; color: #e6f3f6; }}
  body {{ margin: 0; min-height: 100vh; display: grid; align-content: center; }}
  main {{ width: min(25rem, calc(100% - 2rem)); margin: 1rem auto; }}
  h1 {{ font-size: 1.45rem; }}
  p {{ line-height: 1.5; }}
  input, button {{ box-sizing: border-box; width: 100%; padding: .7rem .8rem; border-radius: .4rem; font: inherit; }}
  input {{ margin: .45rem 0 .9rem; border: 1px solid #607e91; background: #13283a; color: inherit; }}
  button {{ border: 0; background: #abe6da; color: #102932; cursor: pointer; }}
  [role=alert] {{ color: #ffc4a9; }}
</style>
<main>
  <h1>卫星仿真工作台</h1>
  <p>输入电脑启动窗口显示的本次口令。</p>
  {message}
  <form action="{LOGIN_PATH}" method="post">
    <label for="password">访问口令</label>
    <input id="password" type="password" name="password" required maxlength="64"
           autocomplete="off" autocapitalize="none" spellcheck="false">
    <button type="submit">打开工作台</button>
  </form>
</main>
</html>""", status_code=401 if invalid else 200, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def lan_address(value):
    address = IPv4Address(value)
    if not any(address in network for network in PRIVATE_NETWORKS):
        raise ValueError("请输入电脑 Wi-Fi 网卡的局域网 IPv4 地址")
    return str(address)


@contextmanager
def workbench_listeners(lan, port):
    addresses = ["127.0.0.1", lan] if lan else ["127.0.0.1"]
    candidates = (8000, 0) if port is None else (port,)
    for requested in candidates:
        with ExitStack() as stack:
            listeners = []
            candidate = requested
            try:
                for address in addresses:
                    listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    listener.bind((address, candidate))
                    candidate = listener.getsockname()[1]
                    listener.listen()
                    listeners.append(listener)
            except OSError as error:
                if requested != 8000 or port is not None or error.errno not in {errno.EADDRINUSE, 10013, 10048}:
                    raise
                last_error = error
                continue
            yield listeners
            return
    raise last_error


class LanAccess:
    def __init__(self, app, address, port, password):
        self.app = app
        self.origin = f"http://{address}:{port}".encode()
        self.password = password.encode()
        self.session = token_urlsafe(32)

    async def __call__(self, scope, receive, send):
        from starlette.requests import HTTPConnection, Request
        from starlette.responses import PlainTextResponse, RedirectResponse

        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        host = headers.get(b"host", b"").split(b":", 1)[0]
        peer = scope.get("client")
        if peer and peer[0] == "127.0.0.1" and host in {b"127.0.0.1", b"localhost"}:
            await self.app(scope, receive, send)
            return
        origin = headers.get(b"origin")
        if origin is not None and origin != self.origin:
            response = PlainTextResponse("Origin not allowed", status_code=403)
        elif scope["type"] == "http" and scope["path"] == LOGIN_PATH and scope["method"] == "POST":
            size = headers.get(b"content-length", b"")
            if not size.isdigit() or len(size) > 3 or int(size) > 512:
                response = PlainTextResponse("Invalid login request", status_code=400)
            else:
                request = Request(scope, receive)
                body = (await request.body()).decode("utf-8", errors="replace")
                submitted = parse_qs(body).get("password", [""])[0].encode()
                if compare_digest(submitted, self.password):
                    response = RedirectResponse("/", status_code=303)
                    response.headers["Cache-Control"] = "no-store"
                    response.set_cookie(ACCESS_COOKIE, self.session, httponly=True, samesite="strict")
                else:
                    response = login_page(invalid=True)
        elif not compare_digest(HTTPConnection(scope).cookies.get(ACCESS_COOKIE, "").encode(), self.session.encode()):
            if scope["type"] == "http" and scope["method"] == "GET" and b"text/html" in headers.get(b"accept", b""):
                response = login_page()
            else:
                response = PlainTextResponse("LAN access requires login", status_code=401)
        else:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket" and "websocket.http.response" not in scope.get("extensions", {}):
            await send({"type": "websocket.close", "code": 1008})
            return
        await response(scope, receive, send)


def main():
    parser = argparse.ArgumentParser(description="SatAgent Workbench Lite")
    parser.add_argument("--port", type=int, help="Explicit port. The default prefers 8000.")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--v5", action="store_true", help="Open the V5 reinforcement learning page.")
    parser.add_argument("--lan", nargs="?", const="", metavar="IPV4", help="Enable LAN access on the selected private IPv4 address.")
    args = parser.parse_args()
    lan = None
    if args.lan is not None:
        try:
            lan = lan_address(args.lan or input("电脑 Wi-Fi IPv4 地址（可用 ipconfig 查看）> ").strip())
        except (ValueError, EOFError) as error:
            parser.error(str(error))
    data_dir = args.data_dir or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SatAgentWorkbench"
    source = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(source / "src"))
    os.environ["PYTHONPATH"] = str(source / "src")
    os.environ["SAT_SIM_INTERACTIVE_ENABLED"] = "1"
    os.environ["SAT_SIM_SUPERVISED_NATIVE_RUNTIME"] = "0"

    bundled_rl = source.parent / "v5" / "python.exe"
    if (source / "LITE-SOURCE.json").is_file() and bundled_rl.is_file():
        os.environ.setdefault("SAT_SIM_RL_PYTHON", str(bundled_rl))

    import uvicorn
    from sat_sim.api import create_app

    hosts = ["localhost", "127.0.0.1"] + ([lan] if lan else [])
    with workbench_listeners(lan, args.port) as listeners:
        port = listeners[0].getsockname()[1]
        app = create_app(runs_root=data_dir / "runs", artifacts_root=data_dir / "state",
                         auth_mode="disabled", trusted_hosts=hosts)
        password = token_urlsafe(12) if lan else None
        if lan:
            app = LanAccess(app, lan, port, password)
        page = "workbench-v5.html" if args.v5 else "workbench-v2.html#model"
        url = f"http://127.0.0.1:{port}/assets/{page}"
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, proxy_headers=False))

        def ready():
            while not server.started and not server.should_exit:
                time.sleep(.05)
            if server.started:
                print(url, flush=True)
                if lan:
                    print(f"Wi-Fi http://{lan}:{port}/   访问口令 {password}", flush=True)
                if not args.no_browser:
                    webbrowser.open(url)

        threading.Thread(target=ready, daemon=True).start()
        server.run(sockets=listeners)


if __name__ == "__main__":
    from multiprocessing import freeze_support
    freeze_support()
    main()
