"""Regression guard: generated URLs must use the public host, not "container".

Inside Cloudflare Containers the app sees `Host: container`, which made
trailing-slash redirects point at https://container/... (unresolvable for the
client). The Worker forwards X-Forwarded-Host; the middleware adopts it.
"""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_redirect_uses_forwarded_host():
    response = client.get(
        "/api/v1/notifications",
        headers={
            "x-forwarded-host": "api.sad-aqah.app",
            "x-forwarded-proto": "https",
        },
        follow_redirects=False,
    )

    assert response.status_code in {307, 308}
    location = response.headers["location"]
    # Scheme comes from uvicorn's proxy-header handling in production; the
    # regression under test is the *host* pointing at "container".
    assert "//api.sad-aqah.app/" in location
    assert "container" not in location
