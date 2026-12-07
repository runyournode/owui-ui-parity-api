"""What a saved Open WebUI reply holds, as OpenAI Chat Completions pieces: text, reasoning, tool items, usage.

Open WebUI saves a turn's output as Responses API items (reasoning, function_call, function_call_output, message).
These functions read them; they don't depend on how the reply was fetched.
"""

import time
import uuid
from typing import ClassVar


def _parts_text(parts) -> str:
    if not isinstance(parts, list):
        return ''
    return ''.join(str(part['text']) for part in parts if isinstance(part, dict) and part.get('text') is not None)


def item_text(item: dict) -> str:
    """A message's or reasoning item's text (a reasoning item without text gives its summary)."""
    return _parts_text(item.get('content') or (item.get('summary') if item.get('type') == 'reasoning' else None))


def get_output_text(output) -> str:
    """The text of the output's message items, joined by newlines (as Open WebUI does)."""
    texts = []
    for item in output if isinstance(output, list) else []:
        if isinstance(item, dict) and item.get('type') == 'message':
            text = _parts_text(item.get('content') or [])
            if text and not text.isspace():
                texts.append(text)
    return '\n'.join(texts)


def get_reply_text(message: dict) -> str:
    return get_output_text(message.get('output')) or (
        message.get('content') if isinstance(message.get('content'), str) else ''
    )


def get_reasoning_text(output) -> str:
    """The model's reasoning across the turn, from the output's reasoning items."""
    texts = [
        item_text(item)
        for item in (output if isinstance(output, list) else [])
        if isinstance(item, dict) and item.get('type') == 'reasoning'
    ]
    return '\n'.join(text for text in texts if text.strip())


# The Responses API fields kept for each item type; the rest is Open WebUI's display data.
OUTPUT_ITEM_FIELDS = {
    'reasoning': ('content', 'summary'),
    'function_call': ('call_id', 'name', 'arguments'),
    'function_call_output': ('call_id', 'output'),
    'message': ('role', 'content'),
}


def get_output_items(output) -> list[dict]:
    """The turn as Responses API items, in order: reasoning, tool calls, their results and messages.

    Calls Open WebUI hides in the chat (and their results) are left out, as are other item types.
    """
    items = [item for item in output if isinstance(item, dict)] if isinstance(output, list) else []
    hidden = {item.get('call_id') for item in items if item.get('type') == 'function_call' and item.get('hidden')}
    return [
        {key: item[key] for key in ('type', 'id', *fields, 'status') if item.get(key) is not None}
        for item in items
        if (fields := OUTPUT_ITEM_FIELDS.get(item.get('type'))) is not None
        and (item.get('call_id') is None or item['call_id'] not in hidden)
    ]


def pending_tool_calls(output) -> list[dict]:
    """Tool calls still waiting for an approval or a result (same rule as Open WebUI)."""
    items = [item for item in output if isinstance(item, dict)] if isinstance(output, list) else []
    result_ids = {item.get('call_id') for item in items if item.get('type') == 'function_call_output'}
    return [
        item
        for item in items
        if item.get('type') == 'function_call'
        and (item.get('call_id') or item.get('id')) not in result_ids
        and item.get('status') in {'pending', 'queued', 'requires_approval', 'in_progress'}
    ]


def get_openai_usage(message: dict) -> dict | None:
    usage = message.get('usage')
    if not isinstance(usage, dict):
        return None
    # input/output_tokens add up every model call of the turn; prompt/completion_tokens are only the last one's.
    prompt_tokens = usage.get('input_tokens', usage.get('prompt_tokens'))
    completion_tokens = usage.get('output_tokens', usage.get('completion_tokens'))
    if prompt_tokens is None and completion_tokens is None:
        return None
    details = {
        # Summed over the turn's calls: cached prompt tokens, reasoning tokens…
        key: usage[key]
        for key in ('prompt_tokens_details', 'completion_tokens_details')
        if isinstance(usage.get(key), dict) and usage[key]
    }
    return {
        'prompt_tokens': prompt_tokens or 0,
        'completion_tokens': completion_tokens or 0,
        'total_tokens': usage.get('total_tokens') or (prompt_tokens or 0) + (completion_tokens or 0),
        **details,
    }


def completion_template(model: str, completion_id: str | None = None) -> dict:
    return {
        'id': completion_id or f'{model}-{uuid.uuid4()}',
        'created': int(time.time()),
        'model': model,
        'choices': [{'index': 0, 'logprobs': None, 'finish_reason': None}],
    }


def completion_message(model: str, completion_id: str, message: dict, include_output: bool) -> dict:
    """The saved reply as a chat.completion."""
    reasoning = get_reasoning_text(message.get('output'))
    response = completion_template(model, completion_id)
    response['object'] = 'chat.completion'
    response['choices'][0]['message'] = {
        'role': 'assistant',
        'content': get_reply_text(message),
        **({'reasoning_content': reasoning} if reasoning else {}),
    }
    response['choices'][0]['finish_reason'] = 'stop'
    usage = get_openai_usage(message)
    if usage:
        response['usage'] = usage
    if include_output:
        response['output'] = get_output_items(message.get('output'))
    return response


class StreamedOutput:
    """What a stream has sent of the turn's output. It goes through the items in order, so the events keep it."""

    TEXT_FIELDS: ClassVar[dict] = {'reasoning': 'reasoning_content', 'message': 'content'}

    def __init__(self, include_items: bool = True):
        self.include_items = include_items  # Whether tool calls and results are sent as output_item.
        self.text = {}  # item id -> text sent
        self.items = set()  # ids of the tool items sent
        self.started = set()  # text fields with text sent
        self.diverged = False

    def events(self, output, final: bool = False) -> list[dict]:
        """What is new, in order: {'delta': ...} for text, {'output_item': ...} for a tool call or result once complete.

        A live item that isn't ready (a tool call without its result, text that was rewritten, e.g. by a reasoning
        tag closing) holds back what follows it. Once the turn is over (final), rewritten text is skipped.
        """
        events = []
        items = get_output_items(output)
        has_output = {item.get('call_id') for item in items if item['type'] == 'function_call_output'}
        for index, item in enumerate(items):
            key = item.get('id') or str(index)
            last = index == len(items) - 1
            if item['type'] in self.TEXT_FIELDS:
                field, text, sent = self.TEXT_FIELDS[item['type']], item_text(item), self.text.get(key, '')
                if not text.startswith(sent) or (not sent and not text.strip()):
                    self.diverged = self.diverged or not text.startswith(sent)
                    if last and not final:
                        break
                    continue
                if len(text) > len(sent):
                    new = text[len(sent) :]
                    # Items are joined with a newline, as in the reply that isn't streamed.
                    events.append({'delta': {field: f'\n{new}' if not sent and field in self.started else new}})
                    self.text[key] = text
                    self.started.add(field)
            elif self.include_items and key not in self.items:
                if not final and (
                    (item['type'] == 'function_call' and item.get('call_id') not in has_output)
                    or item.get('status') == 'in_progress'
                ):
                    break
                events.append({'output_item': item})
                self.items.add(key)
        return merge_deltas(events)

    def final_events(self, message: dict) -> list[dict]:
        """What is left to send of the saved reply."""
        events = self.events(message.get('output'), final=True)
        if 'content' not in self.started and isinstance(message.get('content'), str) and message['content']:
            events.append({'delta': {'content': message['content']}})  # A reply saved without output items.
        return events


def merge_deltas(events: list[dict]) -> list[dict]:
    merged = []
    for event in events:
        if merged and 'delta' in event and 'delta' in merged[-1]:
            delta = merged[-1]['delta']
            for field, text in event['delta'].items():
                delta[field] = delta.get(field, '') + text
        else:
            merged.append(event)
    return merged
