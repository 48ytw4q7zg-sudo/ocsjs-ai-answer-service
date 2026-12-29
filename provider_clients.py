"""Text-only OpenAI protocol adapters with the service's Anthropic-shaped interface."""
import math
import os
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from types import SimpleNamespace

import anthropic
import certifi
import httpx


# 不依赖 SDK 的设置常量与校验放在 provider_settings；这里重新导出，原有的导入路径保持可用。
from provider_settings import (  # noqa: F401
    MODEL_SUFFIX_PATTERNS, REASONING_EFFORTS, SETTING_LIMITS, SUPPORTED_PROTOCOLS,
    base_url_problem, sanitize_model_name,
)


class IncompleteResponseError(RuntimeError):
    def __init__(self):
        super().__init__("Provider response was incomplete")


class ProviderResponseError(anthropic.APIConnectionError):
    """上游返回了无法解析的响应（非 JSON 或结构不对），多半是接口地址或协议选错；重试没有意义。"""


def require_final_state(state, allowed):
    """Missing optional markers are compatible; explicit states fail closed."""
    if state is not None and (not isinstance(state, str) or state not in allowed):
        raise IncompleteResponseError()


MAX_RETRY_AFTER_SECONDS = 30.0


def retry_delay_seconds(response, attempt):
    """Bound retries, add jitter, and honor a valid upstream Retry-After header."""
    ceiling = min(0.5 * (2 ** max(0, attempt)), 4.0)
    if response is not None:
        raw = response.headers.get('Retry-After')
        if raw:
            delay = None
            try:
                delay = float(raw.strip())
            except (TypeError, ValueError):
                try:
                    retry_at = parsedate_to_datetime(raw)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    delay = None
            if delay is not None and math.isfinite(delay) and delay >= 0:
                # Do not retry earlier than the provider requested. If the wait is
                # too long for this synchronous service, fail fast instead.
                return delay if delay <= MAX_RETRY_AFTER_SECONDS else None
    return random.uniform(ceiling / 2, ceiling)


def portable_anthropic_headers(api_key):
    """Replace SDK environment headers using its public omission mechanism."""
    required = {
        'x-api-key': api_key,
        'authorization': anthropic.omit,
        'proxy-authorization': anthropic.omit,
        'anthropic-version': '2023-06-01',
        'content-type': 'application/json',
        'accept': 'application/json',
    }
    headers = {}
    # Replace each original spelling, including duplicate case variants, so
    # constructor dictionary ordering cannot restore an ambient credential.
    for line in os.environ.get('ANTHROPIC_CUSTOM_HEADERS', '').split('\n'):
        if ':' in line:
            name = line.split(':', 1)[0].strip()
            headers[name] = required.get(name.lower(), anthropic.omit)
    headers.update(required)
    return headers


class OpenAICompatibleClient:
    def __init__(self, api_key, base_url, protocol, timeout=30, max_retries=2,
                 reasoning_effort='auto', http_client=None):
        if protocol not in ('openai_chat', 'openai_responses'):
            raise ValueError('Unsupported API protocol')
        self.protocol = protocol
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.max_retries = max(0, min(10, int(max_retries)))
        self.reasoning_effort = reasoning_effort
        self._client = http_client or httpx.Client(timeout=timeout, verify=certifi.where(), trust_env=False)

    @property
    def messages(self):
        return self

    def create(self, *, model, max_tokens, temperature, system, messages):
        model = sanitize_model_name(model)
        if self.protocol == 'openai_responses':
            url = self.base_url + '/responses'
            payload = {'model': model, 'input': messages, 'instructions': system,
                       'max_output_tokens': max_tokens, 'store': False}
            if self.reasoning_effort != 'auto':
                payload['reasoning'] = {'effort': self.reasoning_effort}
        else:
            url = self.base_url + '/chat/completions'
            payload = {'model': model, 'messages': [{'role': 'system', 'content': system}, *messages]}
            reasoning_model = model.split('/')[-1].startswith(('gpt-5', 'gpt-6', 'o1', 'o3', 'o4'))
            payload['max_completion_tokens' if reasoning_model else 'max_tokens'] = max_tokens
            if not reasoning_model:
                payload['temperature'] = temperature
            if self.reasoning_effort != 'auto':
                payload['reasoning_effort'] = self.reasoning_effort

        request = httpx.Request('POST', url)
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.post(url, json=payload,
                                             headers={'Authorization': 'Bearer ' + self.api_key})
                if response.status_code >= 400:
                    error = anthropic.APIStatusError(f'Upstream HTTP {response.status_code}',
                                                     response=response, body=None)
                    if attempt < self.max_retries and (response.status_code == 429 or response.status_code >= 500):
                        delay = retry_delay_seconds(response, attempt)
                        if delay is not None:
                            time.sleep(delay)
                            continue
                    raise error
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError('Unexpected response shape')
                text = self._extract_text(data)
                return SimpleNamespace(content=[SimpleNamespace(type='text', text=text)] if text else [])
            except httpx.TimeoutException as exc:
                error = anthropic.APITimeoutError(request=request)
                if attempt == self.max_retries:
                    raise error from exc
            except httpx.RequestError as exc:
                error = anthropic.APIConnectionError(message='Unable to reach the configured provider', request=request)
                if attempt == self.max_retries:
                    raise error from exc
            except ValueError as exc:
                raise ProviderResponseError(message='Provider returned an invalid response', request=request) from exc
            time.sleep(retry_delay_seconds(None, attempt))
        raise anthropic.APIConnectionError(message='Provider request exhausted retries', request=request)

    def _extract_text(self, data):
        if self.protocol == 'openai_chat':
            choices = data.get('choices') or []
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                return ''
            require_final_state(choices[0].get('finish_reason'), ('stop',))
            message = choices[0].get('message') or {}
            if not isinstance(message, dict):
                return ''
            if message.get('tool_calls') or message.get('function_call'):
                raise IncompleteResponseError()
            content = message.get('content')
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                return '\n'.join(part['text'] for part in content
                                 if isinstance(part, dict) and isinstance(part.get('text'), str)).strip()
            return ''
        require_final_state(data.get('status'), ('completed',))
        if data.get('incomplete_details'):
            raise IncompleteResponseError()
        parts = []
        for item in data.get('output') or []:
            if not isinstance(item, dict):
                continue
            require_final_state(item.get('status'), ('completed',))
            # These items hand work back to a caller; completing their arguments
            # does not complete the answer for this text-only adapter.
            if item.get('type') in (
                'function_call', 'custom_tool_call', 'computer_call',
                'local_shell_call', 'shell_call', 'apply_patch_call', 'mcp_approval_request',
            ):
                raise IncompleteResponseError()
            if item.get('type') != 'message':
                continue
            for part in item.get('content') or []:
                if isinstance(part, dict) and part.get('type') == 'output_text' and isinstance(part.get('text'), str):
                    parts.append(part['text'])
        if not parts and isinstance(data.get('output_text'), str):
            parts.append(data['output_text'])
        return '\n'.join(parts).strip()

    def close(self):
        self._client.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
