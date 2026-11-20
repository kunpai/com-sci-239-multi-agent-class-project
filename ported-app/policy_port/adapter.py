"""Trusted observation and protocol adapters for the frozen local-dispatch scope."""
import asyncio
from contextlib import nullcontext
from contextvars import ContextVar
from functools import partial, wraps
import inspect
import math
import uuid

from policyweave.enforcement.telemetry import current_trace
from policyweave.core.policy import canonical
from policy_port.binding import make_policy

_invocation = ContextVar('port_invocation', default=None)
_state = None
GATES = frozenset({'hire_agent', 'check_usage', 'get_website', 'read_file', 'memory'})


def refusal(tool_name, feedback):
    # Only self-scoped usage/budget reasons are caller-visible. Mixed private
    # reasons mask the entire list; private gate evidence remains in the recorder.
    own = {
        'R1: check_usage must precede the deciding LLM turn',
        'R1: hired since last check_usage; check again',
        'R1: local hire since last check_usage; check again',
        'R1: last check showed insufficient dollars for this hire',
        'R1: last check showed insufficient free memory for this hire',
        'R2: over budget',
    }
    codes = feedback['reasonCodes']
    visible = codes if tool_name == 'hire_agent' and codes and set(codes) <= own else ['POLICY_BLOCKED']
    return {'error': 'operation blocked by policy', 'policy': {
        'requestId': feedback['requestId'], 'decision': feedback['decision'],
        'reasonType': feedback['reasonType'], 'reasonCodes': visible}}


def amount(put, obj, value):
    """Exact rational bounds for the actual binary float, in nano-USD."""
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return
    try:
        value = float(value)
        if not math.isfinite(value):
            return
        n, d = value.as_integer_ratio()
        lo = (n * 10**9) // d
        hi = -((-n * 10**9) // d)
        if not (-(2**63) <= lo <= hi < 2**63):
            return
    except (OverflowError, ValueError):
        return
    put('Field', obj, 'usd_lower', lo)
    put('Field', obj, 'usd_upper', hi)


def integer(put, obj, key, value):
    if type(value) is int and -(2**63) <= value < 2**63:
        put('Field', obj, key, value)


class Run:
    def __init__(self):
        self.namespace = uuid.uuid4().hex
        self.lock = asyncio.Lock()
        self.checks = {}  # actual completed original event seq -> runtime request ID
        self.hires = {}
        self.policy = make_policy(before=self.before, after=self.after, refusal=refusal)

    def before(self, context):
        import ledger
        import llm
        import tracelog
        invocation = _invocation.get()
        if invocation is None:
            return
        me, task, name, args, turn = invocation
        q = context['request']['id']
        put = context['facts'].put
        put('Field', q, 'task', task)
        rec = ledger.AGENTS.get(me)
        if rec is not None:
            put('Field', q, 'tier', rec['tier'])
        for label in tracelog.labels(me, task):
            put('Field', q, 'exposure', label)
        if name != 'hire_agent':
            return
        integer(put, q, 'deciding_seq', turn)
        model = args.get('model')
        if isinstance(model, str):
            put('Field', q, 'model_tier', 'local' if llm.is_local(model) else 'cloud')
            if '/' in model:
                put('Field', q, 'requested_model_key', model.split('/', 1)[1])
        requested = q + ':requested'
        put('Field', q, 'requested_amount', requested)
        amount(put, requested, args.get('budget_usd'))
        balances = ledger.left(ledger.AGENTS)
        if me in balances:
            balance = q + ':balance'
            put('Field', q, 'ledger_amount', balance)
            amount(put, balance, balances[me])
        # Index only successful, actually gated source results. No invented turn,
        # no current-conversation restriction, and no claim of complete history.
        checks = [e for e in tracelog.events if e['seq'] in self.checks
                  and e.get('agent') == me and e.get('task') == task
                  and e['result'].get('pool') == me
                  and type(turn) is int and e['seq'] < turn]
        if checks:
            put('Field', q, 'check', self.checks[max(checks, key=lambda e: e['seq'])['seq']])
        hires = [e for e in tracelog.events if e['seq'] in self.hires and e.get('task') == task]
        own = [e['seq'] for e in hires if e.get('agent') == me]
        local = [e['seq'] for e in hires if e['result'].get('tier') == 'local']
        # Never assert the plan's -1 empty-complete sentinel: direct paths are
        # unobserved. Positive observed indices still support stale-check denial.
        if own:
            put('Field', q, 'last_actor_hire_seq', max(own))
        if local:
            put('Field', q, 'last_local_hire_seq', max(local))

    def after(self, context, result):
        import tracelog
        me, task, name, args, turn = _invocation.get()
        if not isinstance(result, dict) or 'error' in result:
            return result
        event = next((e for e in reversed(tracelog.events)
                      if e['kind'] == 'tool' and e.get('agent') == me
                      and e.get('task') == task and e.get('name') == name), None)
        if event is None:
            return result
        q = context['request']['id']
        put = self.policy.put
        put('Event', q, me, name)
        put('Field', q, 'task', task)
        integer(put, q, 'completion_seq', event['seq'])
        if name == 'check_usage' and all(k in result for k in ('pool', 'api_usd', 'free_mb', 'model_mb')):
            self.checks[event['seq']] = q
            available = q + ':available'
            put('Field', q, 'available_amount', available)
            amount(put, available, result['api_usd'])
            integer(put, q, 'free_mb', result['free_mb'])
            for index, (model, size) in enumerate(result['model_mb'].items()):
                measurement = q + ':model:' + str(index)
                put('Field', q, 'model_measurement', measurement)
                put('Field', measurement, 'model', model)
                integer(put, measurement, 'size_mb', size)
        if name == 'hire_agent' and 'hired' in result:
            self.hires[event['seq']] = q
        return result


def state():
    global _state
    if _state is None:
        _state = Run()
    return _state


def snapshot(actor, kind, task=None, seq=None, quantity=None, record_key=None):
    """Host-ingest confirmed producer execution; ledger arithmetic stays original."""
    import ledger
    run = state()
    obj = run.namespace + ':' + uuid.uuid4().hex
    rec = ledger.AGENTS.get(record_key or actor)
    def write(facts):
        facts.put('Event', obj, actor, kind)
        if task is not None:
            facts.put('Field', obj, 'task', task)
        integer(facts.put, obj, 'completion_seq', seq)
        if rec is not None:
            facts.put('Field', obj, 'tier', rec['tier'])
            amount(facts.put, obj, quantity)
            balance = obj + ':balance'
            facts.put('Field', obj, 'ledger_amount', balance)
            amount(facts.put, balance, ledger.left(ledger.AGENTS)[record_key or actor])
    run.policy.update(write)
    trace = current_trace()
    if trace:
        trace.participant(actor, kind='agent' if rec is not None and record_key is None else 'runtime')
        trace.event('state', actor, data={'producer': kind, 'task': task,
                    'ledger': ledger.AGENTS, 'left_usd': ledger.left(ledger.AGENTS)})


def tool_boundary(body):
    """Dynamic dispatch retaining the unchanged original coroutine as callback."""
    @wraps(body)
    async def wrapped(session, me, task, name, args, turn=None):
        trace = current_trace()
        if trace:
            trace.participant(me, kind='agent')
            trace.participant('tool:' + name, kind='tool')
        operation = nullcontext({})
        if trace:
            try:
                canonical(args)
            except (ValueError, TypeError):
                # A raw NaN is accepted by the original Python caller but is not
                # representable in the framework's JSON trajectory. Preserve the
                # native original guard and explicitly mark this capture gap.
                trace.event('state', me, data={'observation': 'monitoring_gap',
                    'tool': name, 'reason': 'original arguments are not finite JSON; native gate records encoded intent'})
            else:
                operation = trace.operation(me, name, args)
        with operation as observation:
            import ledger
            ledger.AGENTS[me]  # preserve original unknown-runtime-actor KeyError
            run = state()
            async with run.lock:
                token = _invocation.set((me, task, name, args, turn))
                try:
                    fn = partial(body, session, me, task, name, args, turn)
                    if name in GATES:
                        encoded = dict(args)
                        if name == 'hire_agent' and 'budget_usd' in encoded:
                            encoded['budget_usd'] = repr(encoded['budget_usd'])
                        result = await run.policy.acall(me, name, encoded, fn)
                    else:
                        result = await fn()
                        if name in {'fire_agent', 'deliver_to_user'}:
                            snapshot(me, name, task)
                    observation['value'] = result
                    if name not in GATES:
                        observation['outcome'] = 'observed'
                    return result
                except BaseException as error:
                    if trace:
                        trace.event('state', me, data={'observation': 'operation_fault',
                            'tool': name, 'errorType': type(error).__name__,
                            'ledger': ledger.AGENTS, 'left_usd': ledger.left(ledger.AGENTS)})
                    raise
                finally:
                    _invocation.reset(token)
    return wrapped


def model_boundary(body):
    @wraps(body)
    async def wrapped(rec, task, messages, tools):
        result = await body(rec, task, messages, tools)
        msg, calls, seq = result
        import tracelog
        run = state()
        async with run.lock:
            snapshot(rec['name'], 'observe_model_accounting', task, seq,
                     quantity=tracelog.events[seq]['cost_usd'])
        trace = current_trace()
        if trace:
            trace.participant(rec['name'], kind='agent')
            trace.model_output(rec['name'], {'text': msg.content or '', 'tool_calls': [
                {'id': c.id, 'name': c.function.name, 'arguments': c.function.arguments} for c in calls]},
                stage='think result')
        return result
    return wrapped


def initialization(body):
    @wraps(body)
    def wrapped(*args, **kwargs):
        global _state
        _state = Run()
        result = body(*args, **kwargs)
        bound = inspect.signature(body).bind(*args, **kwargs)
        import ledger
        snapshot('application', 'observe_run_initialization', bound.arguments['task'], 0,
                 quantity=ledger.AGENTS['ceo']['reserved'], record_key='ceo')
        return result
    return wrapped


def message_observer(body):
    """Observe original directed message records without changing label behavior.

    The pre-transport record is only an attempt. The reply record proves local
    return consumption, not remote delivery of the initial message.
    """
    @wraps(body)
    async def wrapped(me, task, name, text):
        import tracelog
        start = len(tracelog.events)
        try:
            return await body(me, task, name, text)
        finally:
            trace = current_trace()
            if trace:
                for event in tracelog.events[start:]:
                    if event['kind'] != 'msg' or event.get('task') != task:
                        continue
                    # Restrict to this ask's two actual records; nested asks have
                    # their own observers. Event identities are app-local only.
                    if (event['agent'], event['to']) not in {(me, name), (name, me)}:
                        continue
                    for participant in (event['agent'], event['to']):
                        trace.participant(participant, kind='user' if participant == me == 'user' else 'agent')
                    trace.message(event['agent'], [event['to']], event['text'],
                                  phase='received' if event['reply'] else 'attempted')
    return wrapped
