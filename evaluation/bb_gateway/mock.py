"""Explicit offline test transport. Never contacts a provider."""
import copy
import io
from .core import encode


class MemoryResponse:
    def __init__(self, body, status=200, content_type="application/json"):
        self.stream = io.BytesIO(body)
        self.status, self.content_type = status, content_type
    def read(self, size):
        return self.stream.read(size)
    def readline(self, size):
        return self.stream.readline(size)
    def close(self):
        self.stream.close()


class MockTransport:
    def __init__(self, missing_usage=False, status=200, tokens=64):
        self.calls = []
        self.missing_usage, self.status, self.tokens = missing_usage, status, tokens
    def open(self, route, payload, deadline):
        self.calls.append((route, copy.deepcopy(payload)))
        chat = route.endswith("completions")
        usage = ({"prompt_tokens": self.tokens, "completion_tokens": 5, "total_tokens": self.tokens+5,
                  "prompt_tokens_details": {"cached_tokens": 32}} if chat else
                 {"input_tokens": self.tokens, "output_tokens": 5, "total_tokens": self.tokens+5,
                  "input_tokens_details": {"cached_tokens": 32}})
        if self.missing_usage:
            usage = None
        body = ({"id": "mock-chat", "model": payload["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}], "usage": usage} if chat else
                {"id": "mock-response", "model": payload["model"], "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}], "usage": usage})
        if not payload.get("stream"):
            return MemoryResponse(encode(body), self.status)
        if chat:
            chunks = [
                {"id": "mock-chat", "object": "chat.completion.chunk", "model": payload["model"], "choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]},
                {"id": "mock-chat", "object": "chat.completion.chunk", "model": payload["model"], "choices": [], "usage": usage},
            ]
            raw = b"".join(b"data: " + encode(c) + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"
        else:
            raw = b"event: response.output_text.delta\ndata: " + encode({"type": "response.output_text.delta", "delta": "OK"}) + b"\n\nevent: response.completed\ndata: " + encode({"type": "response.completed", "response": body}) + b"\n\n"
        return MemoryResponse(raw, self.status, "text/event-stream")
