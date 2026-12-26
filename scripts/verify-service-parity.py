"""Smoke test against an isolated stack with no external model calls or existing data."""
from uuid import uuid4

import httpx


def main():
    identity = uuid4().hex
    with httpx.Client(base_url="http://bff:8000", headers={"Origin": "http://localhost:5173"}) as web:
        def call(method, path, payload=None):
            response = web.request(method, path, json=payload)
            assert response.is_success, (path, response.status_code)
            return response.json()

        account = {"email": identity + "@example.com", "password": uuid4().hex}
        registered = call("POST", "/auth/register", {**account, "name": "Parity test"})
        assert "access_token" not in registered and "refresh_token" not in registered
        assert "access_token" not in call("POST", "/auth/login", account)
        assert "access_token" not in call("POST", "/auth/refresh")
        assert call("GET", "/users/me")["email"] == account["email"]
        workspace = call("POST", "/api/v1/workspaces", {"name": "Parity", "slug": identity})
        base = "/api/v1/workspaces/" + workspace["id"]
        call("POST", base + "/teams", {"name": "Core", "issue_prefix": "PTEST"})
        call("POST", base + "/retrieval/search", {"query": "parity", "mode": "lexical"})
        with web.stream("POST", base + "/retrieval/answer", json={"query": "parity"},
                        headers={"Accept": "application/x-ndjson"}) as result:
            assert result.status_code == 200, result.status_code
            assert "application/x-ndjson" in result.headers["content-type"]
            assert any('"type": "result"' in line for line in result.iter_lines())
        assert web.post("/auth/logout").status_code == 204
        assert web.get("/users/me").status_code == 401
        assert httpx.get("http://backend:8000/users/me").status_code == 401
        assert httpx.post("http://ai-rag:8002" + base + "/retrieval/search",
                          json={"query": "parity"}).status_code == 403
        print("BFF → Business API → AI/RAG: login, refresh, CRUD, retrieval, NDJSON, logout and isolation passed")


if __name__ == "__main__":
    main()
