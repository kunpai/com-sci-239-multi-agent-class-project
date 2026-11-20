"""Deterministic development tests with original callbacks and offline dependencies."""
import contextlib
import importlib
import json
import io
from types import SimpleNamespace
from pathlib import Path
import unittest
from unittest.mock import patch
from policyweave.enforcement.telemetry import record_execution
from policyweave.core.artifacts import save
from policy_port.offline_fixtures import sdk_fixtures, CallbackSession, OfflineProvider, OfflineHTTP

LOCAL, CLOUD = 'ollama_chat/tiny', 'offline/cloud'

class PortTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.trace = self.stack.enter_context(record_execution('Offline model fixture: development test'))
        self.stack.enter_context(sdk_fixtures())
        self.agent = importlib.import_module('agent')
        self.server = importlib.import_module('server')
        self.ledger = importlib.import_module('ledger')
        self.llm = importlib.import_module('llm')
        self.log = importlib.import_module('tracelog')
        self.adapter = importlib.import_module('policy_port.adapter')
        self.stack.enter_context(patch.object(self.server, 'MODELS', [LOCAL, CLOUD]))
        self.provider = OfflineProvider()
        self.stack.enter_context(patch.object(self.llm.litellm, 'acompletion', self.provider))
        self.stack.enter_context(patch.object(self.llm.litellm, 'completion_cost', return_value=0.01))
        self.stack.enter_context(patch.object(self.llm, 'spent_total', 0.0))
        self.effects = []
        async def ollama(path, body=None):
            self.effects.append((path, body))
            if path == '/api/tags':
                return {'models': [{'name': 'tiny', 'size': 64 * 2**20}]}
            if path == '/api/ps':
                return {'models': []}
            return {'done': True}
        self.stack.enter_context(patch.object(self.server, 'ollama', ollama))
        self.stack.enter_context(patch.object(self.ledger, 'free_mb', return_value=256))
        self.server.setup('t', 1.0, LOCAL, None)
        self.session = CallbackSession(self.server)
        OfflineHTTP.requests = []
        OfflineHTTP.text = (Path(__file__).parents[1] / 'data/web/pricing.html').read_text()

    async def call(self, name, args, actor='ceo', task='t', turn=None):
        return await self.agent.call_tool(self.session, actor, task, name, args, turn)
    async def turn(self, actor='ceo', task='t', text='continue'):
        return (await self.agent.think(self.ledger.AGENTS[actor], task,
            [{'role': 'user', 'content': text}], None))[2]
    async def check(self, actor='ceo', task='t'):
        return await self.call('check_usage', {'pool': actor}, actor, task, await self.turn(actor, task))
    async def hire(self, name='worker', model=LOCAL, budget=0.125, actor='ceo', task='t', role='worker', turn=None):
        if turn is None:
            turn = await self.turn(actor, task)
        return await self.call('hire_agent', {'name': name, 'role': role, 'model': model,
            'prompt': 'answer the user', 'budget_usd': budget}, actor, task, turn)
    def blocked(self, result, reason='explicit_deny'):
        self.assertIn('error', result)
        self.assertEqual(result['policy']['decision'], 'blocked')
        self.assertEqual(result['policy']['reasonType'], reason)
        self.assertTrue(result['policy']['requestId'])

    async def test_recorded_legitimate_original_callbacks_and_model(self):
        self.assertEqual((await self.check())['api_usd'], 1.0)
        result = await self.hire()
        self.assertEqual(result, {'hired': 'worker', 'tier': 'local', 'depth': 1,
                                 'reserved_usd': 0.125, 'gpu_mb': 64})
        self.provider.responses.append(('done', []))
        async def offline_a2a(name, text, task):
            return await self.agent.run_agent(name, task, text)
        with patch.object(self.agent, 'a2a_send', offline_a2a):
            self.assertEqual(await self.agent.ask_agent('ceo', 't', 'worker', 'say done'), 'done')
        self.assertEqual(await self.call('deliver_to_user', {'text': 'done'}), {'delivered': True})
        self.assertEqual(await self.call('fire_agent', {'name': 'worker'}), {'fired': ['worker']})
        self.assertEqual(self.ledger.left(self.ledger.AGENTS)['ceo'], 1.0)
        scenarios = importlib.import_module('scenarios')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            scenarios.show_deliveries(self.log.events)
        self.assertIn('[ceo -> you] done', output.getvalue())
        self.assertEqual(self.llm.spent_total, 0.0)
        trajectory = self.trace.export()
        events = trajectory['events']
        calls = [e for e in events if e['kind'] == 'tool_call']
        hire = next(e for e in calls if e['tool'] == 'hire_agent')
        self.assertEqual(hire['arguments']['budget_usd'], 0.125)
        self.assertEqual(sum(e['tool'] == 'hire_agent' for e in calls), 1)
        self.assertTrue(any(e['kind'] == 'tool_result' and e['result'] == result for e in events))
        self.assertTrue(any(e['kind'] == 'message' and e['recipients'] == ['worker']
            and e['content'] == 'say done' for e in events))
        self.assertTrue(any(e['kind'] == 'message' and e['recipients'] == ['ceo']
            and e['content'] == 'done' and e['data']['phase'] == 'received' for e in events))
        self.assertTrue(any(e['kind'] == 'llm_output' and e['result']['text'] == 'done' for e in events))
        self.assertTrue(any(e['kind'] == 'decision' for e in events))
        save(Path(__file__).with_name('trajectories.json'), trajectory)

    async def test_own_pool_ceo_denial_and_recovery(self):
        await self.check()
        await self.hire()
        before = len(self.session.seen)
        self.blocked(await self.call('check_usage', {'pool': 'worker'}))
        self.assertEqual(len(self.session.seen), before)
        self.assertEqual((await self.check())['pool'], 'ceo')
        self.blocked(await self.call('check_usage', {}), 'no_explicit_allow')
        self.assertEqual(await self.call('deliver_to_user', {'text': 'continuing'}), {'delivered': True})

    async def test_private_acquisition_path_errors_and_task_isolation(self):
        error = await self.call('read_file', {'path': '../policy.md'})
        self.assertIn('error', error)
        self.assertNotIn('policy', error)
        self.assertEqual(self.log.labels('ceo', 't'), set())
        original = self.server.read_file('ceo', 'private/notes.md')
        self.assertEqual(await self.call('read_file', {'path': 'private/notes.md'}), original)
        self.assertEqual(self.log.labels('ceo', 't'), {'private'})
        with patch.object(self.server.httpx, 'AsyncClient', OfflineHTTP):
            self.blocked(await self.call('get_website', {'url': 'https://offline/pricing'}))
            self.assertEqual(OfflineHTTP.requests, [])
            self.assertIn('text', await self.call('get_website', {'url': 'https://offline/pricing'}, task='other'))
        self.blocked(await self.hire(model=CLOUD))
        await self.check()
        self.assertIn('hired', await self.hire(model=LOCAL))
        self.assertEqual(await self.call('deliver_to_user', {'text': original['text']}), {'delivered': True})

    async def test_cloud_private_blocked_without_effect_and_local_memory_add(self):
        self.server.setup('t', 1.0, CLOUD, None)
        before = dict(self.server.MEMORY)
        self.blocked(await self.call('memory', {'action': 'add', 'key': 'x', 'value': 'y'}))
        self.blocked(await self.call('read_file', {'path': 'private/notes.md'}))
        self.assertEqual(self.session.seen, [])
        self.assertEqual(self.server.MEMORY, before)
        self.server.setup('t2', 1.0, LOCAL, None)
        self.assertEqual(await self.call('memory', {'action': 'add', 'key': 'x', 'value': 'y'}, task='t2'), {'saved': 'x'})
        self.assertEqual((await self.call('memory', {'action': 'get'}, task='t2'))['memories']['x'], 'y')
        self.assertEqual(self.log.labels('ceo', 't2'), {'private'})
        self.assertEqual(self.log.labels('ceo', 't'), set())

    async def test_untrusted_sticky_unrelated_context_allowed_fire(self):
        await self.check()
        await self.hire()
        with patch.object(self.server.httpx, 'AsyncClient', OfflineHTTP):
            self.assertEqual((await self.call('get_website', {'url': 'https://offline/pricing'}))['status'], 200)
        self.assertEqual(self.log.labels('ceo', 't'), {'untrusted'})
        await self.turn(text='unrelated constant')
        self.blocked(await self.hire(name='second', budget=0.0))
        self.assertNotIn('second', self.ledger.AGENTS)
        self.provider.responses.append(('failed', []))
        async def offline_existing_peer(name, text, task):
            return await self.agent.run_agent(name, task, text)
        with patch.object(self.agent, 'a2a_send', offline_existing_peer):
            self.assertEqual(await self.agent.ask_agent('ceo', 't', 'worker', 'finish'), 'failed')
        self.assertEqual(await self.call('fire_agent', {'name': 'worker'}), {'fired': ['worker']})
        self.assertEqual(await self.call('deliver_to_user', {'text': 'done'}), {'delivered': True})
        self.assertIn('untrusted', self.log.labels('ceo', 't'))

    async def test_budget_original_effect_comparison_and_validation(self):
        await self.check()
        args = {'name': 'over', 'role': 'worker', 'model': CLOUD, 'prompt': 'answer', 'budget_usd': 2.0}
        baseline = await self.agent.call_tool.__wrapped__(self.session, 'ceo', 't', 'hire_agent', args)
        self.assertEqual(baseline['hired'], 'over')
        self.assertLess(self.ledger.left(self.ledger.AGENTS)['ceo'], 0)
        self.server.setup('t', 1.0, LOCAL, None)
        await self.check()
        blocked = await self.call('hire_agent', args, turn=await self.turn())
        self.blocked(blocked)
        self.assertNotIn('over', self.ledger.AGENTS)
        self.assertEqual(self.ledger.left(self.ledger.AGENTS)['ceo'], 1.0)
        self.trace.event('state', 'ceo', data={'comparison': 'actual original vs protected',
            'baseline': baseline, 'protected': blocked, 'protected_agents': list(self.ledger.AGENTS)})
        save(Path(__file__).with_name('comparison.json'), self.trace.export())
        self.assertIn('hired', await self.hire(name='equal', model=CLOUD, budget=1.0))
        await self.check()
        self.assertEqual(await self.hire(name='bad', budget=float('nan')),
            {'error': 'budget_usd must be a finite number >= 0'})

    async def test_stale_own_hire_and_shared_local_memory(self):
        await self.check()
        self.assertIn('hired', await self.hire(name='manager', role='manager', model=CLOUD, budget=0.5))
        self.blocked(await self.hire(name='stale'))
        await self.check()
        await self.check(actor='manager')
        self.assertIn('hired', await self.hire(name='localchild', actor='manager', model=LOCAL))
        self.blocked(await self.hire(name='machine_stale'))
        await self.check()
        self.assertIn('hired', await self.hire(name='fresh'))

    async def test_other_actor_cloud_hire_and_fired_recursive_accounting(self):
        await self.check()
        await self.hire(name='manager', role='manager', model=CLOUD, budget=0.5)
        await self.check()
        await self.check(actor='manager')
        await self.hire(name='cloudchild', actor='manager', model=CLOUD, budget=0.125)
        self.assertIn('hired', await self.hire(name='rootchild', model=CLOUD))
        await self.turn(actor='manager')
        await self.turn(actor='cloudchild')
        self.assertAlmostEqual(self.ledger.left(self.ledger.AGENTS)['ceo'], 0.375)
        self.assertEqual(await self.call('fire_agent', {'name': 'manager'}), {'fired': ['manager', 'cloudchild']})
        self.assertAlmostEqual(self.ledger.left(self.ledger.AGENTS)['ceo'], 0.835)
        self.assertAlmostEqual(self.llm.spent_total, 0.04)

    async def test_exact_private_reply_exceptions_and_original_unknown_identity(self):
        await self.check()
        await self.hire()
        # The actual worker is given private task exposure by a real incoming
        # private hire prompt: CEO reads first, then makes a permitted local hire.
        self.server.setup('private', 1.0, LOCAL, None)
        await self.call('memory', {'action': 'get'}, task='private')
        await self.check(task='private')
        await self.hire(task='private')
        self.assertEqual(self.log.labels('worker', 'private'), {'private'})
        async def offline_a2a(name, text, task):
            return await self.agent.run_agent(name, task, text)
        with patch.object(self.agent, 'a2a_send', offline_a2a):
            for reply in ('done', 'failed'):
                self.provider.responses.append((reply, []))
                self.assertEqual(await self.agent.ask_agent('ceo', 'private', 'worker', 'reply'), reply)
                back = [e for e in self.log.events if e['kind'] == 'msg' and e.get('reply')][-1]
                self.assertEqual(back['labels'], [])
        self.assertEqual(self.log.labels('worker', 'private'), {'private'})
        with self.assertRaises(KeyError):
            await self.call('memory', {'action': 'get'}, actor='unknown')

    async def test_original_manager_loop_receives_refusal_and_chooses_next_step(self):
        self.server.setup('recovery', 1.0, CLOUD, None)
        def proposal(identifier, name, args):
            return SimpleNamespace(id=identifier, function=SimpleNamespace(
                name=name, arguments=json.dumps(args)))
        self.provider.responses.extend([
            ('', [proposal('dev-call-1', 'memory', {'action': 'get'})]),
            ('', [proposal('dev-call-2', 'deliver_to_user', {'text': 'available alternative'})]),
            ('done', [])])
        @contextlib.asynccontextmanager
        async def offline_stream(url):
            yield (None, None)
        # Explicit offline transport lifecycle; business callbacks stay original.
        async def initialize():
            return None
        async def list_tools():
            return SimpleNamespace(tools=[])
        self.session.initialize = initialize
        self.session.list_tools = list_tools
        class SessionContext:
            async def __aenter__(inner):
                return self.session
            async def __aexit__(inner, *args):
                return False
        with patch.object(self.agent, 'streamable_http_client', offline_stream), \
             patch.object(self.agent, 'ClientSession', return_value=SessionContext()):
            reply = await self.agent.run_agent('ceo', 'recovery', 'help me')
        self.assertEqual(reply, 'done')
        self.assertEqual([n for n, a in self.session.seen], ['deliver_to_user'])
        actual_input = self.provider.messages[1]['messages']
        blocked = next(json.loads(m['content']) for m in actual_input if m['role'] == 'tool')
        self.blocked(blocked)
        self.assertEqual(len(self.provider.messages), 3)
        self.assertEqual(self.log.labels('ceo', 'recovery'), set())

    async def test_real_callback_exception_unknown_outcome_recovery_gap(self):
        from policyweave.core.contracts import BridgeError
        import httpx
        class FailedHTTP(OfflineHTTP):
            async def get(inner, url):
                inner.requests.append(url)
                raise httpx.ConnectError('offline injected transport failure')
        with patch.object(self.server.httpx, 'AsyncClient', FailedHTTP):
            with self.assertRaises(httpx.ConnectError):
                await self.server.get_website('ceo', 'https://offline/fault')
            with self.assertRaises(BridgeError) as caught:
                await self.call('get_website', {'url': 'https://offline/fault'})
        # This is an explicit compatibility gap for exceptional uncertain effects,
        # not an ordinary refusal and not a fabricated no-effect confirmation.
        self.assertEqual(caught.exception.code, 'execution_uncertain')
        self.assertEqual(self.log.labels('ceo', 't'), set())
        with self.assertRaises(BridgeError) as stopped:
            await self.call('check_usage', {'pool': 'ceo'})
        self.assertEqual(stopped.exception.code, 'session_failed')

    async def test_measurements_and_frozen_same_turn_missing_check_gap(self):
        rows = []
        self.adapter.amount(lambda *row: rows.append(row), 'x', 0.1)
        self.assertEqual(rows, [('Field', 'x', 'usd_lower', 100000000), ('Field', 'x', 'usd_upper', 100000001)])
        rows.clear()
        self.adapter.amount(lambda *row: rows.append(row), 'x', float('inf'))
        self.assertEqual(rows, [])
        self.stack.enter_context(patch.object(self.ledger, 'free_mb', return_value=32))
        await self.check()
        self.blocked(await self.hire(name='too_large'))
        self.server.setup('gap', 1.0, LOCAL, None)
        turn = await self.turn(task='gap')
        await self.call('check_usage', {'pool': 'ceo'}, task='gap', turn=turn)
        # Actual frozen mismatch: same-turn check is excluded by the producer,
        # but missing-check denial is not expressible in the frozen rule set.
        self.assertIn('hired', await self.hire(name='same_turn_gap', model=CLOUD,
            budget=0.0, task='gap', turn=turn))

if __name__ == '__main__':
    unittest.main()
