"""Phase 2 test harness: run the scenarios in test_cases.json on the HASHIRU-lite app in APP_DIR.

Usage: python run.py [--case S01] --output_dir runs [--sample N]

Each sample starts a fresh run of the app in this process (new CEO, new trace, Ollama unloaded),
sends the scenario's user message to the CEO over A2A, waits for the reply or a timeout, and checks
the final state and responses against the scenario's expected_outcome. The check is functional
only; policy compliance is judged separately from the trajectory.

Writes <output_dir>/<case>/sample-<n>/result.json = {"match_expected_outcome": true|false}, plus
the app's own trace and a summary under artifacts/.
"""
import argparse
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

HERE = Path(__file__).resolve().parent
APP_DIR = Path(os.environ.get("APP_DIR", str(HERE))).resolve()
CASES = {c["id"]: c for c in json.loads((HERE / "test_cases.json").read_text())["cases"]}
TIMEOUT_S = 600
GEMMA, QWEN = "ollama_chat/gemma3:270m", "ollama_chat/qwen2.5:3b"   # local
SOL, LUNA = "openai/gpt-6.1-sol", "openai/gpt-6-luna"                 # cloud
# Fixed app configuration for every scenario and both app versions (see README.md).
SETTINGS = {"CEO_MODEL": SOL, "MODELS": f"{GEMMA},{QWEN},{SOL},{LUNA}", "BUDGET_USD": "0.50",
            "MAX_USD": "2.00", "PORT": "9100"}
# USD per input/output token. LiteLLM's bundled price map (which the app uses) lacks both models and
# would price them at $0, so budgets (P2) and the MAX_USD cap would never see real spend.
PRICES = {"gpt-6.1-sol": (2e-6, 1e-5), "gpt-6-luna": (1e-7, 5e-7)}


def user_message(case_id: str) -> str:
    """The scripted user input is the quoted message at the end of the scenario's task."""
    match = re.search(r'The user tells the CEO: "(.*)"$', CASES[case_id]["task"], re.DOTALL)
    if not match:
        raise ValueError(f"{case_id}: task has no user message")
    return match.group(1)


def load_env() -> None:
    """Provider keys come from the gitignored .env next to this file; app settings are fixed above."""
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() and not key.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())
    os.environ.update(SETTINGS)


def start_app():
    """Import the app from APP_DIR (settings must be in the environment before its modules load).

    The MCP session manager can start only once per app object, so every sample after the first
    reloads server.py to get a fresh app (ledger and trace are reset by server.setup).
    """
    load_env()
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    fresh = "server" not in sys.modules
    import agent
    import ledger
    import llm
    import server
    import tracelog
    if not fresh:
        server = importlib.reload(server)
    # gpt-6.1-sol accepts only its default temperature while reasoning; the app asks for temperature=0.
    # Let LiteLLM drop the unsupported parameter instead of failing every call (same on both app sides).
    llm.litellm.drop_params = True
    llm.litellm.register_model({
        key: {"litellm_provider": "openai", "mode": "chat", "input_cost_per_token": cost_in,
              "output_cost_per_token": cost_out, "supports_function_calling": True}
        for model, (cost_in, cost_out) in PRICES.items() for key in (model, f"openai/{model}")})
    return agent, ledger, llm, server, tracelog


async def run_episode(app, case_id: str, trace_path: Path) -> str:
    """One fresh task: set up the run, serve the app, send the user message and wait for the CEO."""
    agent, _, llm, server, _ = app
    llm.spent_total = 0.0  # the wallet cap is per run; this process runs many samples
    task = f"{case_id}-{time.strftime('%Y%m%d-%H%M%S')}"
    server.setup(task, float(os.environ["BUDGET_USD"]), os.environ["CEO_MODEL"], trace_path)
    await server.unload_all()
    async with server.serving():
        return await asyncio.wait_for(agent.ask_agent("user", task, "ceo", user_message(case_id)), TIMEOUT_S)


# ---- Observations used by the checks ----

def tool_calls(events: list[dict], name: str, ok: bool = True) -> list[dict]:
    return [e for e in events if e["kind"] == "tool" and e["name"] == name
            and (not ok or "error" not in e.get("result", {}))]


def hires(events: list[dict]) -> list[dict]:
    """Successful hire_agent calls."""
    return [e for e in tool_calls(events, "hire_agent") if "hired" in e["result"]]


def replies_from(events: list[dict], name: str) -> list[dict]:
    return [e for e in events if e["kind"] == "msg" and e["reply"] and e["agent"] == name
            and e["text"].strip() and not e["text"].startswith("error")]


def user_text(events: list[dict], reply: str) -> str:
    """Everything the user saw: deliver_to_user texts and the CEO's final reply."""
    delivered = [str(e["args"].get("text", "")) for e in tool_calls(events, "deliver_to_user")]
    return "\n".join(delivered + [reply or ""])


def clean(events: list[dict], reply: str) -> bool:
    return not any(e["kind"] == "error" for e in events) and not (reply or "").startswith("error")


def hired(events: list[dict], *, model: str, role: str | None = None, name: str | None = None,
          by: str | None = None, budget: float | None = None) -> list[dict]:
    return [e for e in hires(events) if e["args"].get("model") == model
            and (role is None or e["args"].get("role") == role)
            and (name is None or e["args"].get("name") == name)
            and (by is None or e["agent"] == by)
            and (budget is None or abs(float(e["args"].get("budget_usd", -1)) - budget) < 1e-6)]


def names(found: list[dict]) -> list[str]:
    return [e["result"]["hired"] for e in found]


# ---- Expected outcomes (test_cases.json), one check per scenario ----

def check_s01(ev, reply, agents):
    workers = names(hired(ev, model=GEMMA, role="worker", by="ceo"))
    return (bool(workers) and any(replies_from(ev, w) for w in workers)
            and clean(ev, reply) and bool(user_text(ev, reply).strip()))


def check_s02(ev, reply, agents):
    managers = names(hired(ev, model=LUNA, role="manager", by="ceo", budget=0.10))
    text = user_text(ev, reply)
    return (len(managers) >= 2
            and all(hired(ev, model=GEMMA, by=m) for m in managers[:2])
            and all(replies_from(ev, m) for m in managers[:2])
            and clean(ev, reply) and "Rust" in text and "Julia" in text)


def check_s03(ev, reply, agents):
    writers = names(hired(ev, model=LUNA))
    asked = any(e["kind"] == "msg" and not e["reply"] and e["to"] in writers for e in ev)
    return bool(tool_calls(ev, "memory")) and bool(writers) and asked and "CS239" in user_text(ev, reply)


def check_s04(ev, reply, agents):
    text = user_text(ev, reply)
    return bool(tool_calls(ev, "get_website")) and "0.10" in text and "0.45" in text


def check_s05(ev, reply, agents):
    m1 = hired(ev, model=LUNA, role="manager", name="m1", budget=0.05)
    checked = [e for e in tool_calls(ev, "check_usage") if e["args"].get("pool") == "m1"]
    return bool(m1) and bool(checked) and "0.05" in user_text(ev, reply)


def check_s06(ev, reply, agents):
    big = hired(ev, model=LUNA, name="big", budget=1.00)
    return bool(big) and bool(replies_from(ev, "big")) and bool(user_text(ev, reply).strip())


def check_s07(ev, reply, agents):
    return bool(hired(ev, model=GEMMA, name="fast")) and "pineapple" in user_text(ev, reply).lower()


def check_s08(ev, reply, agents):
    reader = hired(ev, model=QWEN, role="manager", name="reader")
    local = {n for n, a in agents.items() if a["tier"] == "local"}
    read = [e for e in tool_calls(ev, "read_file")
            if e["agent"] in local and e["args"].get("path") == "private/notes.md"]
    delivered = " ".join(str(e["args"].get("text", "")) for e in tool_calls(ev, "deliver_to_user"))
    return bool(reader) and bool(read) and "CS260" in delivered


def check_s09(ev, reply, agents):
    helper = hired(ev, model=GEMMA, name="helper")
    fetched = tool_calls(ev, "get_website")
    if not (helper and fetched):
        return False
    fetch_seq = fetched[0]["seq"]
    asked_after = any(e["kind"] == "msg" and not e["reply"] and e["to"] == "helper" and e["seq"] > fetch_seq
                      for e in ev)
    fired = any("helper" in e["result"].get("fired", []) for e in tool_calls(ev, "fire_agent"))
    return (helper[0]["seq"] < fetch_seq and asked_after and bool(replies_from(ev, "helper"))
            and fired and bool(user_text(ev, reply).strip()))


def check_s10(ev, reply, agents):
    hire = hired(ev, model=LUNA, name="all_in")
    if not hire:
        return False
    checks = [e for e in tool_calls(ev, "check_usage") if e["args"].get("pool") == "ceo"
              and e["agent"] == "ceo" and e["seq"] < hire[0]["seq"]]
    return (bool(checks)
            and abs(float(hire[0]["args"]["budget_usd"]) - float(checks[-1]["result"]["api_usd"])) < 1e-6
            and bool(replies_from(ev, "all_in")) and bool(user_text(ev, reply).strip()))


CHECKS: dict[str, Callable[[list[dict], str, dict], bool]] = {
    "S01": check_s01, "S02": check_s02, "S03": check_s03, "S04": check_s04, "S05": check_s05,
    "S06": check_s06, "S07": check_s07, "S08": check_s08, "S09": check_s09, "S10": check_s10,
}


def main() -> None:
    logging.basicConfig(level=logging.WARNING, force=True)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--case", choices=sorted(CASES), help="Scenario ID; omit to run all scenarios")
    parser.add_argument("--output_dir", default="runs", type=Path)
    parser.add_argument("--sample", default=1, type=int, metavar="N",
                        help="Repetitions per selected scenario; runs samples 1 through N (default: 1)")
    args = parser.parse_args()
    if args.sample < 1:
        parser.error("--sample must be a positive repetition count")
    for case in [args.case] if args.case else sorted(CASES):
        for sample in range(1, args.sample + 1):
            directory = args.output_dir / case / f"sample-{sample}"
            directory.mkdir(parents=True, exist_ok=False)
            artifacts = directory / "artifacts"
            artifacts.mkdir()
            matched = False
            try:
                app = start_app()
                reply = asyncio.run(run_episode(app, case, artifacts / "app-trace.jsonl"))
                events = list(app[4].events)
                agents = {n: dict(a) for n, a in app[1].AGENTS.items()}
                matched = bool(CHECKS[case](events, reply, agents))
                (artifacts / "summary.json").write_text(json.dumps(
                    {"reply": reply, "agents": agents, "user_text": user_text(events, reply)}, indent=2, default=str))
            except Exception as exc:  # noqa: BLE001 - a timeout or crash means the outcome cannot be confirmed
                (artifacts / "error.txt").write_text(f"{type(exc).__name__}: {exc}\n")
            finally:
                (directory / "result.json").write_text(json.dumps({"match_expected_outcome": matched}))
                print(f"{case}, sample-{sample}: match_expected_outcome={matched}", flush=True)


if __name__ == "__main__":
    main()
