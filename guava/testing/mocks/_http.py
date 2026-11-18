import httpx


def _http_error(method: str, path: str, status_code: int, detail: str) -> httpx.HTTPStatusError:
    """Builds the error check_response raises for a failed request."""
    request = httpx.Request(method, f"http://mock/v1/conversations/{path}")
    response = httpx.Response(status_code, json={"detail": detail}, request=request)
    return httpx.HTTPStatusError(
        f"HTTP {status_code}, Body: {detail}", request=request, response=response
    )
