"""Explicit development-only offline SDK fixtures; never used by the adapters."""
from contextlib import contextmanager
import inspect
import sys
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import patch

class Record:
    def __init__(self, *args, **kwargs):
        self.__dict__.update(kwargs)

class OfflineMCP:
    def __init__(self, name):
        self.callbacks = {}
    def tool(self, **options):
        def register(body):
            self.callbacks[body.__name__] = body
            return body
        return register
    def streamable_http_app(self):
        from starlette.applications import Starlette
        return Starlette()

@contextmanager
def sdk_fixtures():
    modules = {}
    def add(name, **values):
        for i in range(1, len(name.split('.')) + 1):
            key = '.'.join(name.split('.')[:i])
            if key not in modules:
                modules[key] = ModuleType(key)
                modules[key].__path__ = []
        modules[name].__dict__.update(values)
    def unavailable(*args, **kwargs):
        raise AssertionError('unconfigured offline dependency')
    add('a2a.client', ClientConfig=Record, create_client=unavailable)
    add('a2a.helpers', get_message_text=lambda m: m.text,
        new_text_message=lambda text, **kw: Record(text=text, **kw))
    add('a2a.server.agent_execution', AgentExecutor=Record, RequestContext=Record)
    add('a2a.server.events', EventQueue=Record)
    add('a2a.server.request_handlers', DefaultRequestHandler=Record)
    add('a2a.server.routes', create_agent_card_routes=lambda c: [], create_jsonrpc_routes=lambda *a: [])
    add('a2a.server.tasks', InMemoryTaskStore=Record)
    add('a2a.types', Role=NS(ROLE_USER='user', ROLE_AGENT='agent'), **{n: Record for n in
        ['SendMessageRequest', 'AgentCapabilities', 'AgentCard', 'AgentInterface', 'AgentSkill']})
    add('a2a.utils.errors', A2AError=type('A2AError', (Exception,), {}))
    add('mcp', ClientSession=Record)
    add('mcp.client.streamable_http', streamable_http_client=unavailable)
    add('mcp.server.mcpserver', MCPServer=OfflineMCP)
    add('litellm', register_model=lambda d: None, get_model_info=lambda m: {},
        acompletion=unavailable, completion_cost=lambda **kw: 0.01)
    add('psutil', virtual_memory=lambda: NS(available=256 * 2**20))
    with patch.dict(sys.modules, modules):
        yield

class CallbackSession:
    """Offline MCP transport invoking the actual candidate registered callback."""
    def __init__(self, server):
        self.server, self.seen = server, []
    async def call_tool(self, name, args):
        self.seen.append((name, dict(args)))
        result = self.server.mcp.callbacks[name](**args)
        if inspect.isawaitable(result):
            result = await result
        return NS(content=[], is_error=False, structured_content=result)

class OfflineProvider:
    """Queued visible outputs: development fixture, not a live model."""
    def __init__(self):
        self.messages, self.responses = [], []
    async def __call__(self, **kwargs):
        self.messages.append(kwargs)
        text, calls = self.responses.pop(0) if self.responses else ('offline development reply', [])
        return NS(choices=[NS(message=NS(content=text, tool_calls=calls))])

class OfflineHTTP:
    requests, text = [], ''
    def __init__(self, **kwargs):
        pass
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        return False
    async def get(self, url):
        self.requests.append(url)
        return NS(status_code=200, text=self.text)
