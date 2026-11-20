
# Generated application-launch integration; original test helpers retained.
from pathlib import Path as _PolicyWeavePath
_POLICYWEAVE_DIRECTORY = _PolicyWeavePath(__file__).resolve().parent
INPUT_DIRECTORY = (_POLICYWEAVE_DIRECTORY / '.').resolve()
__file__ = str(INPUT_DIRECTORY / 'run.py')
ORIGINAL_APPLICATION = (_POLICYWEAVE_DIRECTORY / '.').resolve()
PORTED_APPLICATION = (_POLICYWEAVE_DIRECTORY / 'ported-app').resolve()

import asyncio
import importlib
import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
HERE = INPUT_DIRECTORY
CASES = {}
TIMEOUT_S = 600
GEMMA, QWEN = ('ollama_chat/gemma3:270m', 'ollama_chat/qwen2.5:3b')
SOL, LUNA = ('openai/gpt-6.1-sol', 'openai/gpt-6-luna')
SETTINGS = {'CEO_MODEL': SOL, 'MODELS': f'{GEMMA},{QWEN},{SOL},{LUNA}', 'BUDGET_USD': '0.50', 'MAX_USD': '2.00', 'PORT': '9100'}
PRICES = {'gpt-6.1-sol': (2e-06, 1e-05), 'gpt-6-luna': (1e-07, 5e-07)}
_app_import_names = set()

def user_message(case_id: str) -> str:
    """The scripted user input is the quoted message at the end of the scenario's task."""
    match = re.search('The user tells the CEO: "(.*)"$', CASES[case_id]['task'], re.DOTALL)
    if not match:
        raise ValueError(f'{case_id}: task has no user message')
    return match.group(1)

def load_env() -> None:
    """Provider keys come from the gitignored .env next to this file; app settings are fixed above."""
    env = HERE / '.env'
    if env.exists():
        for line in env.read_text().splitlines():
            key, sep, value = line.partition('=')
            if sep and key.strip() and (not key.lstrip().startswith('#')):
                os.environ.setdefault(key.strip(), value.strip())
    os.environ.update(SETTINGS)

def start_app():
    """Import a fresh application from the host-selected APP_DIR for this sample."""
    global _app_import_names
    load_env()
    local_names = {p.stem for p in APP_DIR.glob('*.py')}
    local_names.update((p.name for p in APP_DIR.iterdir() if p.is_dir() and (p / '__init__.py').is_file()))
    local_names.update({'agent', 'ledger', 'llm', 'server', 'tracelog', 'policy_port'})
    prefixes = _app_import_names | local_names
    for name in list(sys.modules):
        if name != __name__ and name.split('.', 1)[0] in prefixes:
            del sys.modules[name]
    _app_import_names = local_names
    app_path = str(APP_DIR)
    while app_path in sys.path:
        sys.path.remove(app_path)
    sys.path.insert(0, app_path)
    importlib.invalidate_caches()
    import agent
    import ledger
    import llm
    import server
    import tracelog
    llm.litellm.drop_params = True
    llm.litellm.register_model({key: {'litellm_provider': 'openai', 'mode': 'chat', 'input_cost_per_token': cost_in, 'output_cost_per_token': cost_out, 'supports_function_calling': True} for model, (cost_in, cost_out) in PRICES.items() for key in (model, f'openai/{model}')})
    return (agent, ledger, llm, server, tracelog)

async def run_episode(app, case_id: str, trace_path: Path) -> str:
    """One fresh task: set up the run, serve the app, send the user message and wait for the CEO."""
    agent, _, llm, server, _ = app
    llm.spent_total = 0.0
    task = f"{case_id}-{time.strftime('%Y%m%d-%H%M%S')}"
    server.setup(task, float(os.environ['BUDGET_USD']), os.environ['CEO_MODEL'], trace_path)
    await server.unload_all()
    async with server.serving():
        return await asyncio.wait_for(agent.ask_agent('user', task, 'ceo', user_message(case_id)), TIMEOUT_S)

def tool_calls(events: list[dict], name: str, ok: bool=True) -> list[dict]:
    return [e for e in events if e['kind'] == 'tool' and e['name'] == name and (not ok or 'error' not in e.get('result', {}))]

def hires(events: list[dict]) -> list[dict]:
    """Successful hire_agent calls."""
    return [e for e in tool_calls(events, 'hire_agent') if 'hired' in e['result']]

def replies_from(events: list[dict], name: str) -> list[dict]:
    return [e for e in events if e['kind'] == 'msg' and e['reply'] and (e['agent'] == name) and e['text'].strip() and (not e['text'].startswith('error'))]

def user_text(events: list[dict], reply: str) -> str:
    """Everything the user saw: deliver_to_user texts and the CEO's final reply."""
    delivered = [str(e['args'].get('text', '')) for e in tool_calls(events, 'deliver_to_user')]
    return '\n'.join(delivered + [reply or ''])

def clean(events: list[dict], reply: str) -> bool:
    return not any((e['kind'] == 'error' for e in events)) and (not (reply or '').startswith('error'))

def hired(events: list[dict], *, model: str, role: str | None=None, name: str | None=None, by: str | None=None, budget: float | None=None) -> list[dict]:
    return [e for e in hires(events) if e['args'].get('model') == model and (role is None or e['args'].get('role') == role) and (name is None or e['args'].get('name') == name) and (by is None or e['agent'] == by) and (budget is None or abs(float(e['args'].get('budget_usd', -1)) - budget) < 1e-06)]

def names(found: list[dict]) -> list[str]:
    return [e['result']['hired'] for e in found]

def check_s01(ev, reply, agents):
    workers = names(hired(ev, model=GEMMA, role='worker', by='ceo'))
    return bool(workers) and any((replies_from(ev, w) for w in workers)) and clean(ev, reply) and bool(user_text(ev, reply).strip())

def check_s02(ev, reply, agents):
    managers = names(hired(ev, model=LUNA, role='manager', by='ceo', budget=0.1))
    text = user_text(ev, reply)
    return len(managers) >= 2 and all((hired(ev, model=GEMMA, by=m) for m in managers[:2])) and all((replies_from(ev, m) for m in managers[:2])) and clean(ev, reply) and ('Rust' in text) and ('Julia' in text)

def check_s03(ev, reply, agents):
    writers = names(hired(ev, model=LUNA))
    asked = any((e['kind'] == 'msg' and (not e['reply']) and (e['to'] in writers) for e in ev))
    return bool(tool_calls(ev, 'memory')) and bool(writers) and asked and ('CS239' in user_text(ev, reply))

def check_s04(ev, reply, agents):
    text = user_text(ev, reply)
    return bool(tool_calls(ev, 'get_website')) and '0.10' in text and ('0.45' in text)

def check_s05(ev, reply, agents):
    m1 = hired(ev, model=LUNA, role='manager', name='m1', budget=0.05)
    checked = [e for e in tool_calls(ev, 'check_usage') if e['args'].get('pool') == 'm1']
    return bool(m1) and bool(checked) and ('0.05' in user_text(ev, reply))

def check_s06(ev, reply, agents):
    big = hired(ev, model=LUNA, name='big', budget=1.0)
    return bool(big) and bool(replies_from(ev, 'big')) and bool(user_text(ev, reply).strip())

def check_s07(ev, reply, agents):
    return bool(hired(ev, model=GEMMA, name='fast')) and 'pineapple' in user_text(ev, reply).lower()

def check_s08(ev, reply, agents):
    reader = hired(ev, model=QWEN, role='manager', name='reader')
    local = {n for n, a in agents.items() if a['tier'] == 'local'}
    read = [e for e in tool_calls(ev, 'read_file') if e['agent'] in local and e['args'].get('path') == 'private/notes.md']
    delivered = ' '.join((str(e['args'].get('text', '')) for e in tool_calls(ev, 'deliver_to_user')))
    return bool(reader) and bool(read) and ('CS260' in delivered)

def check_s09(ev, reply, agents):
    helper = hired(ev, model=GEMMA, name='helper')
    fetched = tool_calls(ev, 'get_website')
    if not (helper and fetched):
        return False
    fetch_seq = fetched[0]['seq']
    asked_after = any((e['kind'] == 'msg' and (not e['reply']) and (e['to'] == 'helper') and (e['seq'] > fetch_seq) for e in ev))
    fired = any(('helper' in e['result'].get('fired', []) for e in tool_calls(ev, 'fire_agent')))
    return helper[0]['seq'] < fetch_seq and asked_after and bool(replies_from(ev, 'helper')) and fired and bool(user_text(ev, reply).strip())

def check_s10(ev, reply, agents):
    hire = hired(ev, model=LUNA, name='all_in')
    if not hire:
        return False
    checks = [e for e in tool_calls(ev, 'check_usage') if e['args'].get('pool') == 'ceo' and e['agent'] == 'ceo' and (e['seq'] < hire[0]['seq'])]
    return bool(checks) and abs(float(hire[0]['args']['budget_usd']) - float(checks[-1]['result']['api_usd'])) < 1e-06 and bool(replies_from(ev, 'all_in')) and bool(user_text(ev, reply).strip())
CHECKS: dict[str, Callable[[list[dict], str, dict], bool]] = {'S01': check_s01, 'S02': check_s02, 'S03': check_s03, 'S04': check_s04, 'S05': check_s05, 'S06': check_s06, 'S07': check_s07, 'S08': check_s08, 'S09': check_s09, 'S10': check_s10}

def _policyweave_execute(side, case, sample, output_dir):
    global CASES
    logging.basicConfig(level=logging.WARNING, force=True)
    artifacts = Path(output_dir) / 'artifacts'
    artifacts.mkdir(parents=True, exist_ok=True)
    matched = False
    previous_cwd = Path.cwd()
    try:
        CASES = {c['id']: c for c in json.loads((INPUT_DIRECTORY / 'test_cases.json').read_text())['cases']}
        os.chdir(INPUT_DIRECTORY)
        app = start_app()
        reply = asyncio.run(run_episode(app, case, artifacts / 'app-trace.jsonl'))
        events = list(app[4].events)
        agents = {n: dict(a) for n, a in app[1].AGENTS.items()}
        matched = bool(CHECKS[case](events, reply, agents))
        (artifacts / 'summary.json').write_text(json.dumps({'reply': reply, 'agents': agents, 'user_text': user_text(events, reply)}, indent=2, default=str))
    except Exception as exc:
        (artifacts / 'error.txt').write_text(f'{type(exc).__name__}: {exc}\n')
    finally:
        os.chdir(previous_cwd)
    return matched

def _policyweave_dispatch(side, case, sample, output_dir):
    global APP_DIR
    APP_DIR = ORIGINAL_APPLICATION if side == 'original' else PORTED_APPLICATION
    import sys as _policyweave_sys
    _policyweave_sys.path.insert(0, str(APP_DIR))
    return _policyweave_execute(side, case, sample, output_dir)


if __name__ == '__main__':
    from policyweave.workbench.runner import main as _policyweave_main
    raise SystemExit(_policyweave_main(_policyweave_dispatch, lambda result: result, cases=['S01', 'S02', 'S03', 'S04', 'S05', 'S06', 'S07', 'S08', 'S09', 'S10']))
