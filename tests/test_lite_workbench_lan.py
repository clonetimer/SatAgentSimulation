import importlib.util
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest


spec = importlib.util.spec_from_file_location(
    "lite_serve", Path(__file__).resolve().parents[1] / "scripts/lite_workbench/serve.py"
)
serve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(serve)


def test_default_and_lan_listeners():
    with serve.workbench_listeners(None, 0) as listeners:
        assert [listener.getsockname()[0] for listener in listeners] == ["127.0.0.1"]
    with serve.workbench_listeners("127.0.0.2", 0) as listeners:
        endpoints = [listener.getsockname() for listener in listeners]
        assert [address for address, _ in endpoints] == ["127.0.0.1", "127.0.0.2"]
        assert len({port for _, port in endpoints}) == 1


@pytest.mark.parametrize("address", ["0.0.0.0", "8.8.8.8", "::", "127.0.0.2", "169.254.1.1"])
def test_lan_requires_a_private_ipv4_address(address):
    with pytest.raises(ValueError):
        serve.lan_address(address)


def test_lan_access_requires_credentials_and_matching_origin():
    app = FastAPI()

    @app.api_route("/sim", methods=["GET", "POST"])
    def simulate():
        return {"ok": True}

    wrapped = serve.LanAccess(app, "10.20.30.40", 8000, "test-password")
    with TestClient(wrapped, base_url="http://10.20.30.40:8000") as client:
        assert client.get("/sim").status_code == 401
        assert "访问口令" in client.get("/", headers={"Accept": "text/html"}).text
        login = client.post("/__lite_lan_login", data={"password": "test-password"}, follow_redirects=False)
        assert login.status_code == 303
        assert "HttpOnly" in login.headers["Set-Cookie"]
        assert client.get("/sim").json() == {"ok": True}
        assert client.post("/sim", headers={"Origin": "http://10.20.30.40:8000"}).status_code == 200
        assert client.post("/sim", headers={"Origin": "https://example.org"}).status_code == 403
    with TestClient(wrapped, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 12345)) as client:
        assert client.get("/sim").json() == {"ok": True}
