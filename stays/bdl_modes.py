"""HTTP client for the bdl_modes AppDaemon endpoint (preheat / vacation)."""


class ModesError(Exception):
    """A bdl_modes call failed."""


class BdlModesClient:
    def __init__(self, url, api_key, timeout=20, session=None):
        import requests

        self.url, self.key, self.timeout = url, str(api_key), timeout
        self._requests = requests
        self.s = session or requests

    def _post(self, body):
        try:
            r = self.s.post(self.url, json=body, timeout=self.timeout,
                            headers={"X-API-Key": self.key})
        except self._requests.RequestException as exc:
            raise ModesError(f"{type(exc).__name__}: {exc}"[:200]) from None
        try:
            payload = r.json()
        except ValueError:
            payload = {}
        if r.status_code != 200:
            error = payload.get("error") if isinstance(payload, dict) else None
            raise ModesError(f"HTTP {r.status_code}: {error or r.text[:200]}")
        return payload

    def status(self):
        return self._post({"cmd": "status"})

    def command(self, cmd, **data):
        body = {k: v for k, v in data.items() if v is not None}
        body["cmd"] = cmd
        return self._post(body)
