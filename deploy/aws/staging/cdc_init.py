"""One-shot task in the private subnet. No database credentials or AWS API access."""
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def request(url, payload=None):
    req = Request(url, data=payload, method="PUT" if payload else "GET",
                  headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=8) as response:
        return json.load(response)


def register(base, config, timeout=180):
    deadline = time.monotonic() + timeout
    path = base + "/connectors/commonplan-outbox"
    registered = False
    while time.monotonic() < deadline:
        try:
            if not registered:
                request(base + "/connectors")
                request(path + "/config", json.dumps(config).encode())
                registered = True
            status = request(path + "/status")
            tasks = status["tasks"]
            states = [status["connector"]["state"], *(task["state"] for task in tasks)]
            if "FAILED" in states:
                raise SystemExit("Connector or task failed. Check the Debezium service logs.")
            if len(tasks) == 1 and all(state == "RUNNING" for state in states):
                print("commonplan-outbox: connector and task RUNNING")
                return
        except HTTPError as exc:
            if exc.code not in (404, 409, 500, 502, 503, 504):
                raise SystemExit(f"Connector registration rejected: HTTP {exc.code}") from None
        except (URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(3)
    raise SystemExit("Timed out waiting for commonplan-outbox; check Kafka, RDS and Connect logs.")


if __name__ == "__main__":
    register(os.environ["CONNECT_URL"], json.loads(os.environ["CONNECTOR_CONFIG"]))
