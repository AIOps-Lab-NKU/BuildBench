"""Participant model-only contract layered over the native transport."""
from .core import GatewayError


class ChatTransport:
    def __init__(self, delegate):
        self.delegate = delegate

    def open(self, route, payload, deadline):
        if route != '/v1/chat/completions':
            raise GatewayError(404, 'route_not_enabled', 'Use the documented Chat Completions interface')
        response_format = payload.get('response_format')
        if isinstance(response_format, dict) and response_format.get('type') == 'json_schema':
            raise GatewayError(400, 'strict_schema_unavailable', 'Strict final-answer JSON Schema is not currently supported')
        return self.delegate.open(route, payload, deadline)
