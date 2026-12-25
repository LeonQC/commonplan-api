"""Forward only explicit headers; stream NDJSON and signed files without buffering."""
import httpx
from fastapi import HTTPException, Request
from starlette.responses import StreamingResponse


async def forward(request: Request, base_url: str, headers: dict[str, str]):
    path = request.scope["raw_path"]
    if any(part in (".", "..") for part in request.url.path.split("/")) or "\\" in request.url.path:
        raise HTTPException(400, "Invalid request path")
    for key in ("content-type", "accept", "content-length"):
        if key in request.headers:
            headers[key] = request.headers[key]
    query = request.scope["query_string"]
    url = httpx.URL(base_url).copy_with(raw_path=path + (b"?" + query if query else b""))
    client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5), trust_env=False)
    try:
        upstream = await client.send(
            client.build_request(request.method, url, headers=headers, content=request.stream()),
            stream=True,
        )
    except BaseException as exc:
        await client.aclose()
        if isinstance(exc, httpx.RequestError):
            raise HTTPException(503, "Upstream service unavailable") from exc
        raise

    async def stream():
        try:
            async for data in upstream.aiter_bytes():
                yield data
        finally:
            await upstream.aclose()
            await client.aclose()

    response_headers = {
        key: upstream.headers[key] for key in (
            "content-type", "content-disposition", "retry-after", "vary", "x-accel-buffering",
        ) if key in upstream.headers
    }
    response_headers["cache-control"] = "no-store"
    return StreamingResponse(
        stream(), status_code=upstream.status_code, headers=response_headers,
    )
