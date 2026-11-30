import webbrowser

import httpx
import httpx2
import pytest


@pytest.fixture(autouse=True)
def no_network_or_browser(request, monkeypatch, tmp_path):
    """Unit tests never reach a real HTTP endpoint, open a browser or read the user's state file; MockTransport
    still works."""
    monkeypatch.setenv("MIRQAB_STATE", str(tmp_path / "default-state.db"))
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **kw: opened.append(url) or True)
    if request.node.get_closest_marker("integration") is None:
        def refuse(self, request):
            raise AssertionError(f"unit test tried to reach {request.url}")

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
        monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", refuse)
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "MIRQAB_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    return opened
