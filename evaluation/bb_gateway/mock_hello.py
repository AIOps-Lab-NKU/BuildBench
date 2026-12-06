"""Synthetic hello model responses, used only before real API authorization."""
import copy
import json
from .core import encode
from .mock import MemoryResponse


class HelloMockTransport:
    def __init__(self):
        self.calls = []

    def open(self, route, payload, deadline):
        self.calls.append((route, copy.deepcopy(payload)))
        if route != '/v1/responses':
            raise ValueError('Responses-only hello probe')
        history = payload['input']
        if payload['tool_choice'] != 'none':
            args = json.dumps({'path': 'input/buildbench-hello.spec',
                               'old_text': 'echo "intentional Build-Bench demo failure" >&2\nexit 1\n', 'new_text': ''})
            item = {'type': 'function_call', 'id': 'fc_hello_mock', 'call_id': 'call_hello_mock',
                    'name': 'edit_text', 'arguments': args}
            events = [{'type': 'response.created', 'response': {'model': payload['model']}},
                      {'type': 'response.output_item.added', 'item': {**item, 'arguments': ''}},
                      {'type': 'response.function_call_arguments.delta', 'item_id': item['id'], 'delta': args[:40]},
                      {'type': 'response.function_call_arguments.delta', 'item_id': item['id'], 'delta': args[40:]},
                      {'type': 'response.function_call_arguments.done', 'item_id': item['id'], 'arguments': args}]
        else:
            result = json.loads(history[-1]['output'])
            if history[-1]['call_id'] != history[-2]['call_id']:
                raise ValueError('Wrong native tool ID')
            text = 'REPAIR_WRITTEN ' + result['receipt']
            item = {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': text}]}
            events = [{'type': 'response.created', 'response': {'model': payload['model']}},
                      {'type': 'response.output_text.delta', 'delta': text[:10]},
                      {'type': 'response.output_text.delta', 'delta': text[10:]}]
        body = {'model': payload['model'], 'status': 'completed', 'output': [item],
                'usage': {'input_tokens': 128, 'output_tokens': 64, 'input_tokens_details': {'cached_tokens': 0}}}
        events.append({'type': 'response.completed', 'response': body})
        raw = b''.join(b'event: ' + event['type'].encode() + b'\ndata: ' +
                       encode({**event, 'sequence_number': index}) + b'\n\n' for index, event in enumerate(events))
        return MemoryResponse(raw, content_type='text/event-stream')
