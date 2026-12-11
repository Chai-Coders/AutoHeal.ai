"""Run the mock vendor in a background thread and configure it through /admin/config."""
import os
import socket
import threading
import time

import httpx
import uvicorn


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class VendorServer:
    """ Context manager: starts mock_vendor on a free local port with the admin endpoint enabled. """

    def __init__(self):
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.pay_url = f"{self.url}/pay"
        self._server = None
        self._thread = None
        self._old_admin = None

    def __enter__(self):
        self._old_admin = os.environ.get("AUTOHEAL_VENDOR_ADMIN")
        os.environ["AUTOHEAL_VENDOR_ADMIN"] = "1"
        import mock_vendor
        config = uvicorn.Config(mock_vendor.app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                if httpx.get(f"{self.url}/admin/config", timeout=1).status_code == 200:
                    return self
            except httpx.HTTPError:
                time.sleep(0.05)
        raise RuntimeError("mock vendor did not start")

    def __exit__(self, *exc):
        self._server.should_exit = True
        self._thread.join(timeout=5)
        if self._old_admin is None:
            os.environ.pop("AUTOHEAL_VENDOR_ADMIN", None)
        else:
            os.environ["AUTOHEAL_VENDOR_ADMIN"] = self._old_admin

    def configure(self, **config) -> dict:
        resp = httpx.post(f"{self.url}/admin/config", json=config, timeout=5)
        resp.raise_for_status()
        return resp.json()

    def reset(self) -> dict:
        return self.configure(reset=True)
