import importlib.util
import sys
from pathlib import Path

import httpx
import pytest


@pytest.mark.parametrize("mode", ["inspect", "denied", "stream_error", "incomplete_stream"])
def test_manual_client_reports_failures_and_does_not_send_without_flag(mode, monkeypatch, capsys):
    script = Path(__file__).resolve().parents[2] / "scripts" / "check_budget.py"
    spec = importlib.util.spec_from_file_location("check_budget", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"available_tokens": 2000})
        if mode == "denied":
            return httpx.Response(429, json={"error": {"code": "team_budget_exhausted"}})
        body = b'data: {"error": {"code": "budget_settlement_pending"}}\n\n'
        if mode == "stream_error":
            body += b"data: [DONE]\n\n"
        else:
            body = b'data: {"choices": []}\n\n'
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    original_client = httpx.Client
    monkeypatch.setattr(module, "dotenv_values", lambda path: {"GATEWAY_DEMO_API_KEY": "test-key"})
    monkeypatch.setattr(
        module.httpx,
        "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    args = [str(script)]
    if mode != "inspect":
        args.append("--send")
    if mode in ("stream_error", "incomplete_stream"):
        args.append("--stream")
    monkeypatch.setattr(sys, "argv", args)
    if mode == "inspect":
        module.main()
        assert calls == ["GET"]
    else:
        with pytest.raises(SystemExit) as error:
            module.main()
        assert error.value.code == 1
        assert calls == ["GET", "POST", "GET"]
    assert "test-key" not in capsys.readouterr().out
