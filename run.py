"""Single entrypoint: runs the strategies listed in STRATEGIES, each with its own env.

Each agent keeps its own start.sh, wallet and data dir; this only wires them together.
Per-agent settings: AGENT_<ID>_<VAR> becomes <VAR> for that agent only
(e.g. AGENT_DCA_PRIVATE_KEY -> PRIVATE_KEY, AGENT_LP_TRADING_INTERVAL -> TRADING_INTERVAL).
"""

import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
AGENTS_DIR = ROOT / "agents"

# Dashboard ports match the coordinator's AGENT_<ID>_URL defaults.
PORTS = {"coordinator": 3000, "perp": 3001, "yield": 3002, "lp": 3004, "dca": 3005, "degen": 3006}
INITIAL_PAPER_ALLOCS = {"yield": 3500, "dca": 2500, "lp": 1500, "perp": 700, "degen": 300}

# Never inherited from the global env: each agent must get its own via AGENT_<ID>_<VAR>,
# otherwise strategies would share a wallet or overwrite each other's state files.
PER_AGENT_ONLY = {
    "PRIVATE_KEY", "WALLET_ADDRESS", "SYNFUTURES_PRIVATE_KEY", "SYNFUTURES_WALLET",
    "SQLITE_DB_PATH", "PAPER_STATE_PATH", "POSITIONS_PATH", "PORTFOLIO_PATH",
    "POSITION_STATE_PATH", "POSITION_META_FILE", "PORT", "DASHBOARD_PORT",
    "DASHBOARD_HOST", "TELEGRAM_LISTENER",
}


# Dropped from the suite: still listed in existing deploys, must not stop the other bots at startup.
RETIRED = {"neutral"}


def parse_strategies(raw):
    names = [s.strip().lower() for s in raw.split(",") if s.strip()]
    for name in sorted(RETIRED.intersection(names)):
        print(f"[run] {name} no longer exists, ignoring it: remove it from STRATEGIES", flush=True)
    names = [n for n in names if n not in RETIRED]
    unknown = [n for n in names if n not in PORTS]
    if not names or unknown:
        raise SystemExit(f"STRATEGIES must list some of {sorted(PORTS)}; got {raw!r}")
    return list(dict.fromkeys(names))


def build_env(agent, base, active):
    prefix = f"AGENT_{agent.upper()}_"
    env = {k: v for k, v in base.items() if k not in PER_AGENT_ONLY}
    if agent != "coordinator":
        # Sub-agents must not see other agents' keys; only the coordinator needs them.
        env = {k: v for k, v in env.items() if not k.startswith("AGENT_") and k not in ("MASTER_PRIVATE_KEY", "SUB_AGENTS_PRIVATE_KEY")}
        env["COORDINATOR_PAPER_LEDGER"] = str(AGENTS_DIR / "coordinator" / "data" / "paper_treasury.json")
        # Each sub-agent starts with its own initial paper allocation instead of inheriting global PAPER_START_USDC.
        env["PAPER_START_USDC"] = str(INITIAL_PAPER_ALLOCS.get(agent, 1000))
        # Paper books created before per-agent budgets started from the global value.
        if base.get("PAPER_START_USDC"):
            env["PAPER_LEGACY_START_USDC"] = base["PAPER_START_USDC"]
    env["PORT"] = env["DASHBOARD_PORT"] = str(PORTS[agent])
    # Sub-agents stay loopback-only: the coordinator reads them on localhost and
    # proxies their dashboards at /agent/<id>/ on port 3000 (single HTTPS surface).
    env["DASHBOARD_HOST"] = (base.get("DASHBOARD_HOST") or "0.0.0.0") if agent == "coordinator" else "127.0.0.1"
    if agent == "coordinator":
        # First cycle waits for the agents (they report empty status right after boot); dashboard starts at once.
        env.setdefault("COORDINATOR_START_DELAY", "180")
        env["SQLITE_DB_PATH"] = str(AGENTS_DIR / "coordinator" / "data" / "coordinator.db")
        for other in active:
            if other != "coordinator":
                # Forced: AGENT_<ID>_URL left over from the one-app-per-agent setup points to old apps.
                env[f"AGENT_{other.upper()}_URL"] = f"http://localhost:{PORTS[other]}"
    # One Telegram token allows one getUpdates consumer: listen only with a dedicated token.
    env["TELEGRAM_LISTENER"] = "true" if base.get(prefix + "TELEGRAM_BOT_TOKEN") else "false"
    for k, v in base.items():
        if k.startswith(prefix) and len(k) > len(prefix):
            env[k[len(prefix):]] = v
    # AGENT_<ID>_WALLET is what the coordinator uses for this agent: same address.
    if agent != "coordinator" and base.get(prefix + "WALLET") and not env.get("WALLET_ADDRESS"):
        env["WALLET_ADDRESS"] = base[prefix + "WALLET"]
    return env


def missing_settings(agent, env):
    """Warn-only preflight: agents re-check at every cycle, this just says it once, up front."""
    if agent == "coordinator":
        return []
    missing = []
    if not (env.get("PRIVATE_KEY") or env.get("WALLET_ADDRESS") or env.get("SYNFUTURES_WALLET")):
        p = f"AGENT_{agent.upper()}_"
        missing.append(f"{p}WALLET_ADDRESS or {p}PRIVATE_KEY")
    if agent == "perp" and env.get("PAPER_TRADING", "").lower() != "true" and not (
            env.get("PRIVATE_KEY") or env.get("SYNFUTURES_PRIVATE_KEY")):
        missing.append("AGENT_PERP_PRIVATE_KEY")
    if not (env.get("OPENROUTER_API_KEY") or env.get("GEMINI_API_KEY")):
        missing.append("OPENROUTER_API_KEY or GEMINI_API_KEY")
    return missing


def _pipe(agent, stream):
    for line in iter(stream.readline, ""):
        sys.stdout.write(f"[{agent}] {line}")
        sys.stdout.flush()


def start(agent, env):
    proc = subprocess.Popen(
        ["bash", "start.sh"], cwd=AGENTS_DIR / agent, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    )
    threading.Thread(target=_pipe, args=(agent, proc.stdout), daemon=True).start()
    return proc


def main():
    active = parse_strategies(os.getenv("STRATEGIES", ""))
    base = dict(os.environ)
    # New at every boot: lets the coordinator read the agents even without DASHBOARD_RUN_TOKEN. Read-only.
    base["DASHBOARD_INTERNAL_TOKEN"] = secrets.token_hex(32)
    procs = {}
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True
        for p in procs.values():
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    for agent in active:
        old_url = base.get(f"AGENT_{agent.upper()}_URL")
        if agent != "coordinator" and old_url:
            print(f"[run] ignoring AGENT_{agent.upper()}_URL={old_url}: the coordinator uses the local {agent}. "
                  f"If that URL is an old separate app, stop it: it trades on its own.", flush=True)
        env = build_env(agent, base, active)
        for m in missing_settings(agent, env):
            print(f"[run] WARNING {agent}: {m} not set, its cycles will fail", flush=True)
        procs[agent] = start(agent, env)
        print(f"[run] started {agent} on port {PORTS[agent]}", flush=True)

    # start.sh loops forever; if the script itself dies, restart only that strategy.
    while not stopping:
        time.sleep(5)
        for agent, p in list(procs.items()):
            if p.poll() is not None and not stopping:
                print(f"[run] {agent} exited ({p.returncode}), restarting in 30s", flush=True)
                time.sleep(30)
                if stopping:
                    break
                procs[agent] = start(agent, build_env(agent, base, active))
    for p in procs.values():
        p.wait()


if __name__ == "__main__":
    main()
