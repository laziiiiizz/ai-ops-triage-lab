import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from triage.provider import (
    FakeProvider,
    OpenAICompatibleProvider,
    ProviderError,
    run_triage,
)
from triage.schema import MAX_RAW_CHARS, NeedsReview, TriageResult

CATEGORIES = frozenset({"ach_return", "wire_repair"})
PROMPT = "Ticket T-001: ACH debit returned R01."
GOOD_REPLY = json.dumps(
    {
        "category": "ach_return",
        "priority": "high",
        "confidence": 0.9,
        "missing_info": [],
        "summary": "ACH debit returned R01.",
    }
)


class _Server(ThreadingHTTPServer):
    mode: str = "ok"
    seen: list[dict[str, object]]


class _Handler(BaseHTTPRequestHandler):
    """Answers like an OpenAI-compatible server; the test sets the behavior on the server."""

    server: _Server

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        self.server.seen.append(
            {"headers": dict(self.headers), "body": json.loads(self.rfile.read(length))}
        )
        if self.server.mode == "http_500":
            self.send_response(500)
            self.end_headers()
            return
        if self.server.mode == "oversize":
            payload = b"x" * 300_000
        elif self.server.mode == "no_choices":
            payload = json.dumps({"object": "chat.completion"}).encode()
        elif self.server.mode in {"length", "content_filter", "stop"}:
            choice = {"message": {"content": GOOD_REPLY}, "finish_reason": self.server.mode}
            payload = json.dumps({"choices": [choice]}).encode()
        else:
            payload = json.dumps({"choices": [{"message": {"content": GOOD_REPLY}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[_Server]:
    srv = _Server(("127.0.0.1", 0), _Handler)
    srv.seen = []
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _provider(srv: _Server, api_key: str | None = None) -> OpenAICompatibleProvider:
    port = srv.server_address[1]
    return OpenAICompatibleProvider(
        base_url=f"http://127.0.0.1:{port}/v1", model="test-model", api_key=api_key
    )


def _raising_urlopen(exc: BaseException) -> object:
    def fake(*args: object, **kwargs: object) -> object:
        raise exc

    return fake


def test_fake_provider_replays_recorded_reply() -> None:
    result = run_triage(FakeProvider({PROMPT: GOOD_REPLY}), PROMPT, CATEGORIES)
    assert isinstance(result, TriageResult)
    assert result.category == "ach_return"


def test_fake_provider_is_deterministic() -> None:
    fake = FakeProvider({PROMPT: GOOD_REPLY})
    assert fake.complete(PROMPT) == fake.complete(PROMPT)


def test_fake_provider_without_recording_needs_review() -> None:
    result = run_triage(FakeProvider({}), PROMPT, CATEGORIES)
    assert result == NeedsReview(reason="provider_no_recording")


def test_fake_provider_can_simulate_failure() -> None:
    fake = FakeProvider({}, fail_with="provider_timeout")
    assert run_triage(fake, PROMPT, CATEGORIES) == NeedsReview(reason="provider_timeout")


def test_local_adapter_returns_validated_result(server: _Server) -> None:
    result = run_triage(_provider(server), PROMPT, CATEGORIES)
    assert isinstance(result, TriageResult)
    sent = server.seen[0]["body"]
    assert isinstance(sent, dict)
    assert sent["model"] == "test-model"
    assert sent["temperature"] == 0
    assert sent["messages"][-1] == {"role": "user", "content": PROMPT}


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (TimeoutError(), "provider_timeout"),
        (urllib.error.URLError(TimeoutError()), "provider_timeout"),
        (urllib.error.URLError(ConnectionRefusedError()), "provider_unreachable"),
        (urllib.error.URLError("name resolution failed"), "provider_unreachable"),
    ],
)
def test_transport_failures_need_review(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException, reason: str
) -> None:
    # Simulated so the result does not depend on how fast the OS refuses or times out
    monkeypatch.setattr(urllib.request, "urlopen", _raising_urlopen(exc))
    provider = OpenAICompatibleProvider(base_url="http://127.0.0.1:9/v1", model="m")
    assert run_triage(provider, PROMPT, CATEGORIES) == NeedsReview(reason=reason)


def test_http_error_needs_review(server: _Server) -> None:
    server.mode = "http_500"
    assert run_triage(_provider(server), PROMPT, CATEGORIES) == NeedsReview(
        reason="provider_http_error"
    )


def test_oversize_reply_needs_review(server: _Server) -> None:
    server.mode = "oversize"
    assert run_triage(_provider(server), PROMPT, CATEGORIES) == NeedsReview(
        reason="provider_oversize"
    )


def test_malformed_reply_needs_review(server: _Server) -> None:
    server.mode = "no_choices"
    assert run_triage(_provider(server), PROMPT, CATEGORIES) == NeedsReview(
        reason="provider_bad_response"
    )


def test_api_key_goes_in_header_never_in_prompt(server: _Server) -> None:
    run_triage(_provider(server, api_key="sk-test-not-real"), PROMPT, CATEGORIES)
    seen = server.seen[0]
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert headers["Authorization"] == "Bearer sk-test-not-real"
    assert "sk-test-not-real" not in json.dumps(seen["body"])


def test_no_api_key_sends_no_auth_header(server: _Server) -> None:
    run_triage(_provider(server), PROMPT, CATEGORIES)
    headers = server.seen[0]["headers"]
    assert isinstance(headers, dict)
    assert "Authorization" not in headers


@pytest.mark.parametrize(
    "url",
    ["http://10.0.0.5:11434/v1", "http://example.com/v1", "ftp://127.0.0.1/v1", "file:///etc/x"],
)
def test_plain_http_only_allowed_to_loopback(url: str) -> None:
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url=url, model="m")


def test_https_remote_is_allowed() -> None:
    OpenAICompatibleProvider(base_url="https://api.example.com/v1", model="m")


def test_oversize_prompt_is_never_sent() -> None:
    fake = FakeProvider({}, fail_with="should_not_be_called")
    result = run_triage(fake, "x" * (MAX_RAW_CHARS + 1), CATEGORIES)
    assert result == NeedsReview(reason="prompt_too_large")


def test_provider_error_carries_reason() -> None:
    assert ProviderError("provider_timeout").reason == "provider_timeout"


def _local(srv: _Server, **options: object) -> OpenAICompatibleProvider:
    port = srv.server_address[1]
    return OpenAICompatibleProvider(
        base_url=f"http://127.0.0.1:{port}/v1",
        model="test-model",
        **options,  # type: ignore[arg-type]
    )


def test_default_request_caps_output_and_sends_no_optional_fields(server: _Server) -> None:
    run_triage(_local(server), PROMPT, CATEGORIES)
    body = server.seen[0]["body"]
    assert isinstance(body, dict)
    assert body["max_tokens"] == 512
    assert "reasoning_effort" not in body
    assert "seed" not in body


def test_configured_options_are_sent(server: _Server) -> None:
    provider = _local(server, max_tokens=256, reasoning_effort="none", seed=7)
    result = run_triage(provider, PROMPT, CATEGORIES)
    body = server.seen[0]["body"]
    assert isinstance(result, TriageResult)
    assert isinstance(body, dict)
    assert (body["max_tokens"], body["reasoning_effort"], body["seed"]) == (256, "none", 7)


def test_seed_zero_is_sent_not_dropped(server: _Server) -> None:
    run_triage(_local(server, seed=0), PROMPT, CATEGORIES)
    body = server.seen[0]["body"]
    assert isinstance(body, dict)
    assert body["seed"] == 0


@pytest.mark.parametrize(
    "options",
    [
        {"max_tokens": 0},
        {"max_tokens": -1},
        {"max_tokens": 32_769},
        {"max_tokens": True},
        {"max_tokens": "256"},
        {"max_tokens": 256.0},
        {"reasoning_effort": "turbo"},
        {"reasoning_effort": ""},
        {"reasoning_effort": "NONE"},
        {"seed": -1},
        {"seed": 2**31},
        {"seed": True},
        {"seed": "7"},
        {"timeout_s": 0},
        {"timeout_s": -1.0},
        {"timeout_s": 600.5},
        {"timeout_s": float("nan")},
        {"timeout_s": True},
        {"timeout_s": "30"},
    ],
)
def test_malformed_options_are_refused(options: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(
            base_url="http://127.0.0.1:9/v1",
            model="m",
            **options,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "options",
    [
        {"max_tokens": 1},
        {"max_tokens": 32_768},
        {"seed": 2**31 - 1},
        {"max_tokens": None},
        {"timeout_s": 0.1},
        {"timeout_s": 600},
    ],
)
def test_edge_options_are_accepted(options: dict[str, object]) -> None:
    OpenAICompatibleProvider(
        base_url="http://127.0.0.1:9/v1",
        model="m",
        **options,  # type: ignore[arg-type]
    )


def test_max_tokens_none_sends_no_cap(server: _Server) -> None:
    run_triage(_local(server, max_tokens=None), PROMPT, CATEGORIES)
    body = server.seen[0]["body"]
    assert isinstance(body, dict)
    assert "max_tokens" not in body


@pytest.mark.parametrize(
    ("mode", "reason"),
    [("length", "provider_truncated"), ("content_filter", "provider_incomplete")],
)
def test_cut_off_reply_needs_review_even_if_json_looks_valid(
    server: _Server, mode: str, reason: str
) -> None:
    server.mode = mode
    assert run_triage(_local(server), PROMPT, CATEGORIES) == NeedsReview(reason=reason)


def test_finished_reply_is_accepted(server: _Server) -> None:
    server.mode = "stop"
    assert isinstance(run_triage(_local(server), PROMPT, CATEGORIES), TriageResult)
