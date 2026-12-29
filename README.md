# Intelligent Trading

**AI trading agents built for [Base](https://base.org)**, the Ethereum L2 by Coinbase (chain ID 8453).

[![Built for Base](https://img.shields.io/badge/built%20for-Base-0052FF)](https://base.org)
[![Chain ID 8453](https://img.shields.io/badge/chain%20ID-8453-0052FF)](https://basescan.org)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

> ⚠️ **Experimental software, not financial advice.** These bots trade real money on Base and can lose some or all of the capital you give them. Start with paper trading or dry-run; when you go live, use dedicated wallets and only amounts you can afford to lose. See the **Disclaimer** section at the bottom.

A suite of **autonomous trading agents on [Base](https://base.org)**. Each one
specializes in a single on-chain strategy and is driven by an LLM (through
[OpenRouter](https://openrouter.ai)). A **coordinator** splits capital across
them and watches the overall risk.

Everything is Base-native: contract addresses, protocol integrations, gas
handling and on-chain checks are written for Base mainnet, and every
transaction is signed for chain ID 8453. Every agent
lives in its own repository with its own deployment, and can be used on its
own. The model proposes, the executor decides: every risk limit
is enforced in the executor's code and cannot be bypassed from the prompt.

---

## The suite

| Agent | Strategy | Risk | Protocols on Base |
|---|---|---|---|
| [**perp**](https://github.com/scobru/intelligent-trading-agent-perp) | Directional long/short on BTC/ETH with leverage | High | Aave V3 + Uniswap V3 |
| [**degen**](https://github.com/scobru/intelligent-trading-agent-degen) | Speculative spot on new tokens and memecoins | Very high | Uniswap V3, GoPlus security screening |
| [**yield**](https://github.com/scobru/intelligent-trading-agent-yield) | Passive yield on lending markets and vaults, optional looping | Low | Aave V3, Morpho, Moonwell, Compound, ERC-4626 |
| [**dca**](https://github.com/scobru/intelligent-trading-agent-dca) | DCA scaled by the Fear & Greed index, plus rebalancing | Medium-low | Uniswap V3 |
| [**lp**](https://github.com/scobru/intelligent-trading-agent-lp) | Concentrated liquidity with range re-centering | Medium | Uniswap V3 |
| [**coordinator**](https://github.com/scobru/intelligent-trading-agent-coordinator) | Control room: market regime, capital allocation, circuit breaker, gas | — | reads and commands the agents through their APIs |

```
                    ┌──────────────────────────────┐
                    │         coordinator          │
                    │  regime · allocation · gas   │
                    │  circuit breaker · dashboard │
                    └──────────────┬───────────────┘
            /api/status · pause · resume · release_funds
   ┌────────┬────────┬─────────────┼────────┐
   ▼        ▼        ▼             ▼        ▼
  perp    degen    yield          dca       lp
```

## What they share

- **The same decision cycle.** Market data discovery → portfolio state →
  automatic risk exits (before the model is consulted) → LLM decision as
  JSON → executor checks → execution.
- **Three modes.** `PAPER_TRADING` (virtual portfolio with real prices and
  yields), `DRY_RUN` (reads the chain and prints the plan, signs nothing) and
  live. The dashboard always shows which mode is active.
- **Consistent dashboards.** The same design system (`static/dashboard.css`,
  `static/dashboard.js`) in every repository: mode badge, paper panel, wallet
  and gas with a top-up warning, equity curve, positions, last AI decision,
  operation history, errors. Only the accent color and the icon change.
- **Protected commands.** Every endpoint that acts (`/api/run`, `pause`,
  `resume`, `release_funds`, `reset_stats`, ...) goes through the same check
  (`dashboard_auth.py`, identical in every repository): they stay disabled
  until `DASHBOARD_RUN_TOKEN` is set.
- **Private dashboards.** Pages and read APIs ask for the same token once and remember
  it for 30 days in a read-only cookie; only `/health` and the icons/CSS are open.
  Without `DASHBOARD_RUN_TOKEN` nobody can open them. Over plain `http://` the token and
  the cookie travel unencrypted.
- **Telegram.** A report after every cycle, error alerts, and commands
  accepted only from the configured chat.
- **Deployment.** Python, SQLite, Docker; `captain-definition` for
  [CapRover](https://caprover.com). State persists in `/app/data`.

> The individual agents' READMEs are written in Italian for now.

## Getting started

1. Pick an agent and follow its README (`.env.example` lists every variable).
2. Run it in **paper trading** and let it work for a few days: the dashboard
   shows P&L, simulated costs and decisions.
3. Only then go live, with a **dedicated wallet** for each agent and small
   amounts.
4. Once several agents are running, the
   [coordinator](https://github.com/scobru/intelligent-trading-agent-coordinator)
   brings them together in a single dashboard and moves capital between them.

## Single deploy

Every agent also lives in this repo under `agents/<id>/` (imported with
`git subtree`, history included). `run.py` starts only the strategies you list,
in one container, with one `.env`:

```bash
cp .env.example .env   # set STRATEGIES=coordinator,dca,lp and the keys
docker compose up -d --build
```

- `STRATEGIES`: any of `coordinator, perp, yield, lp, dca, degen`.
- Per-strategy settings use the prefix `AGENT_<ID>_`: `AGENT_DCA_PRIVATE_KEY`
  becomes `PRIVATE_KEY` for dca only. A global `PRIVATE_KEY` is ignored, so
  each strategy keeps its own wallet. Sub-agents never see other agents' keys.
- Each strategy still runs its own `start.sh` as a separate process: one crash
  does not stop the others, and `run.py` restarts it after 30s.
- Ports: only the coordinator (`3000`) is exposed. Sub-agent dashboards (`perp` 3001,
  `yield` 3002, `lp` 3004, `dca` 3005, `degen` 3006) bind `127.0.0.1` inside the container
  so nothing outside the container can reach them directly; the coordinator reads them on
  localhost and reverse-proxies their UIs at `/agent/<id>/` behind the same HTTPS origin.
- State lives in the `/data/<id>` volume. On CapRover add a persistent
  directory with path `/data` (App Configs → Persistent Directories), otherwise
  every redeploy wipes positions, paper books and history.
- Paper mode: each strategy simulates on its own book, but the coordinator
  counts for it only the capital its ledger assigned to it, times the
  strategy's paper return. Transfers between strategies move that ledger, converted
  at the receiving strategy's current return (new capital is not multiplied by past
  gains).
- Coordinator dashboard commands (run, pause/resume, release funds, reset stats, emergency stop)
  ask for `DASHBOARD_RUN_TOKEN` once and remember it in the browser; without that
  variable they stay disabled. Set `MASTER_PRIVATE_KEY` for the coordinator treasury
  (`MASTER_WALLET_ADDRESS` is derived automatically if omitted) and `AUTO_REBALANCE=true`
  when live to allow automatic USDC transfers.
- "Parla della strategia" on the coordinator dashboard is a chat that answers from the
  strategies' live state and can propose a change: DCA tokens and weights, capital shares
  between strategies, pause/resume. Nothing changes until you press Conferma; it then
  applies from the next cycle, without a redeploy, and stays until you ask to go back to
  automatic. Minimum capital and panic rules still apply to the shares you choose. It needs
  `DASHBOARD_RUN_TOKEN` and an AI key.
- The coordinator shows and allocates capital only across the strategies in
  `STRATEGIES`. Each card has an "Apri Dashboard" button that opens
  `/agent/<id>/` on the coordinator's own HTTPS origin (proxied internally to the
  loopback-only strategy dashboard — no extra ports `3001–3006` need to be published).
  Set `AGENT_<ID>_PUBLIC_URL` only if an agent runs on a separate host.
- At startup `run.py` warns, once per strategy, about a missing wallet or
  AI key (`OPENROUTER_API_KEY` or `GEMINI_API_KEY`).
- AI providers: set `OPENROUTER_API_KEY`, `GEMINI_API_KEY` or both. With both, every
  strategy asks Gemini first and switches to OpenRouter when it does not answer within
  60 seconds or the answer is unusable. Models: `OPENROUTER_MODEL`, `GEMINI_MODEL` (default
  `gemini-3.8-flash`).
- Optional local model (LFM3-1.7B, CPU, about 1.5 GB of RAM): when Gemini and OpenRouter
  both fail, it writes the coordinator's market summary and nothing else. Capital shares,
  trades and the strategy chat never use it. Setup on CapRover:
  1. Create an app named `lfm3` and select "Do not expose as web app".
  2. In its Service Update Override cap the memory, so it cannot starve the bots:
     ```yaml
     TaskTemplate:
       Resources:
         Limits:
           MemoryBytes: 1932735283
     ```
  3. In Deployment paste [`local-llm/captain-definition`](local-llm/captain-definition) and
     deploy (the build downloads 1.1 GB).
  4. On the bots' app set `LOCAL_LLM_URL=http://srv-captain--lfm3:8080/v1`. To turn it off,
     remove the variable.
- The coordinator dashboard starts at once; its first cycle waits
  `COORDINATOR_START_DELAY` seconds (default 180) for the strategies. It also
  skips auto-rebalancing while any strategy is offline: an agent that has not
  reported yet reads as $0 and would otherwise be funded.
- Telegram commands: one bot token allows one listener, so a strategy listens
  only if it has its own `AGENT_<ID>_TELEGRAM_BOT_TOKEN`. Notifications work
  with the shared token.

## ⚠️ Disclaimer

This software is experimental and provided "as is", without warranty of any
kind (see the MIT license). It is not financial advice nor an invitation to
invest.

- **You can lose money.** Bugs, wrong model decisions, slippage, protocol
  exploits, manipulated oracles and liquidations can cause the loss of some or
  all of your capital.
- **Decisions are made by an LLM.** It can be wrong or behave unpredictably:
  the executor's limits reduce the damage, they do not eliminate it. Past
  results, paper ones included, do not guarantee future ones.
- **Start with paper or dry-run.** When live, use a wallet dedicated to the
  bot, with amounts you can afford to lose, and never reuse that private key
  elsewhere.
- **Protect your keys.** The private key belongs only in the deployment's
  environment variables: never commit it. Without `DASHBOARD_RUN_TOKEN` the
  dashboard commands stay disabled: set it to a long random value before
  exposing the dashboard to the Internet.
- **Laws and taxes.** You are responsible for complying with the rules and tax
  obligations of your country.

## License

[MIT](LICENSE)
