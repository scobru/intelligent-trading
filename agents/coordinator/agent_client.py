"""
Client HTTP per l'interazione con i 6 agenti subordinati.
Esegue query concorrenti agli endpoint /api/status e invia comandi di esecuzione via POST /api/run.
Supporta fallback su file locali (SQLite/JSON) se un agent HTTP e' momentaneamente offline.
"""

import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional
import requests
from urllib.parse import urlparse

import config

logger = logging.getLogger(__name__)

# Agents build /api/status from RPC and price APIs: a few seconds is normal; they are polled in parallel.
TIMEOUT_SECONDS = 15.0

# Il release vende i token on-chain in modo sincrono (fino a TX_TIMEOUT_SECONDS=180 per tx lato agente).
RELEASE_TIMEOUT_SECONDS = 300.0


class AgentClient:
    def __init__(self):
        self.agents_config = config.AGENTS
        self.run_token = config.AGENT_RUN_TOKEN
        self.http_user = getattr(config, "AGENT_HTTP_USER", "scobru")
        self.http_pass = getattr(config, "AGENT_HTTP_PASS", self.run_token or "francos88")
        self.auth = (self.http_user, self.http_pass) if (self.http_user and self.http_pass) else None

    def get_agent_status(self, agent_id: str) -> Dict[str, Any]:
        """Interroga un singolo agente via HTTP /api/status con fallback locale."""
        cfg = self.agents_config.get(agent_id)
        if not cfg:
            return {"online": False, "error": f"Agente '{agent_id}' non configurato"}

        url = f"{cfg['url'].rstrip('/')}/api/status"
        res_data = {
            "id": agent_id,
            "name": cfg["name"],
            "repo": cfg["repo"],
            "color": cfg["color"],
            "icon": cfg["icon"],
            "type": cfg["type"],
            "online": False,
            "balance_usd": 0.0,
            "equity_usd": 0.0,
            "gas_eth": 0.0,
            "wallet": cfg.get("wallet", ""),
            "url": cfg.get("public_url", ""),
            # The browser builds http://<host it is on>:<port> when no public URL is set.
            "port": urlparse(cfg["url"]).port,
            "positions_count": 0,
            "positions": [],
            "status": "offline",
            "is_paused": False,
            "pause_info": {},
            "raw": {}
        }

        try:
            resp = requests.get(url, auth=self.auth, timeout=TIMEOUT_SECONDS)
            if resp.status_code == 200:
                raw = resp.json()
                res_data["online"] = True
                res_data["raw"] = raw
                res_data["status"] = "online"
                self._extract_metrics(res_data, raw, agent_id)
                return res_data
            elif resp.status_code == 401 and not self.auth and self.run_token:
                resp = requests.get(url, auth=("scobru", self.run_token), timeout=TIMEOUT_SECONDS)
                if resp.status_code == 200:
                    raw = resp.json()
                    res_data["online"] = True
                    res_data["raw"] = raw
                    res_data["status"] = "online"
                    self._extract_metrics(res_data, raw, agent_id)
                    return res_data
        except Exception as exc:
            logger.debug("Agente %s non raggiungibile via HTTP (%s). Tento fallback locale.", agent_id, exc)

        # Fallback locale se il processo HTTP e' spento ma i dati su disco esistono
        self._local_disk_fallback(res_data, agent_id)
        return res_data

    def _extract_metrics(self, res: Dict[str, Any], raw: Dict[str, Any], agent_id: str) -> None:
        """Estrae in modo uniforme balance, equity e gas dalle diverse strutture delle dashboard."""
        meta = raw.get("meta", {}) if isinstance(raw.get("meta"), dict) else {}
        wallet_info = meta.get("wallet", {}) if isinstance(meta.get("wallet"), dict) else {}
        st = raw.get("status", {}) if isinstance(raw.get("status"), dict) else {}
        balances = raw.get("balances", {}) if isinstance(raw.get("balances"), dict) else {}
        paper = raw.get("paper", {}) if isinstance(raw.get("paper"), dict) else {}
        if not paper and "paper" in meta and isinstance(meta["paper"], dict):
            paper = meta["paper"]

        # Stato pausa
        res["is_paused"] = bool(raw.get("is_paused", False) or st.get("is_paused", False))
        res["pause_info"] = raw.get("pause_info", {}) or st.get("pause_info", {})

        # Estrazione wallet
        if not res["wallet"]:
            res["wallet"] = (
                wallet_info.get("address", "")
                or raw.get("wallet", "")
                or st.get("wallet", "")
                or raw.get("wallet_address", "")
                or ""
            )

        # Estrazione Gas ETH
        gas = None
        if "eth" in wallet_info and wallet_info["eth"] is not None:
            gas = wallet_info["eth"]
        elif "eth_balance" in raw and raw["eth_balance"] is not None:
            gas = raw["eth_balance"]
        elif "eth_balance" in st and st["eth_balance"] is not None:
            gas = st["eth_balance"]
        elif "ETH" in balances and balances["ETH"] is not None:
            gas = balances["ETH"]
        elif "gas_eth" in raw and raw["gas_eth"] is not None:
            gas = raw["gas_eth"]
        elif "gas_eth" in st and st["gas_eth"] is not None:
            gas = st["gas_eth"]
        elif paper and "eth" in paper and paper["eth"] is not None:
            gas = paper["eth"]
        elif paper and "eth_balance" in paper and paper["eth_balance"] is not None:
            gas = paper["eth_balance"]
        elif paper and "balances" in paper and isinstance(paper["balances"], dict) and "ETH" in paper["balances"]:
            gas = paper["balances"]["ETH"]

        if gas is not None:
            try:
                res["gas_eth"] = float(gas)
            except (ValueError, TypeError):
                pass

        # Estrazione Balance & Equity in base alla specifica implementazione del bot
        if agent_id == "perp":
            # intelligent-trading-agent
            # Chiavi: balance, total_value, meta.paper.value_usd
            bal = float(raw.get("balance", 0.0) or 0.0)
            tot = float(raw.get("total_value", 0.0) or 0.0)
            if not tot and paper:
                tot = float(paper.get("value_usd", 0.0) or bal)
            res["balance_usd"] = bal
            res["equity_usd"] = tot if tot > 0 else bal
            pos = raw.get("positions", [])
            res["positions"] = pos
            res["positions_count"] = len(pos)

        elif agent_id == "yield":
            # intelligent-trading-agent-yield
            # Chiavi: status.idle_usd, status.usdc_balance, status.total_value_usd, status.positions
            bal = float(st.get("idle_usd", 0.0) or st.get("usdc_balance", 0.0) or raw.get("balance_usd", 0.0) or 0.0)
            tot = float(st.get("total_value_usd", 0.0) or raw.get("total_value_usd", 0.0) or bal)
            if not tot and paper:
                tot = float(paper.get("value_usd", 0.0) or bal)
            res["balance_usd"] = bal
            res["equity_usd"] = tot
            pos = st.get("positions", []) or raw.get("positions", [])
            res["positions"] = pos
            res["positions_count"] = len(pos)

        elif agent_id == "neutral":
            # intelligent-trading-agent-neutral
            # Chiavi: status.idle_usd, status.usdc_balance, status.total_value_usd, status.positions
            bal = float(st.get("idle_usd", 0.0) or st.get("usdc_balance", 0.0) or raw.get("balance_usd", 0.0) or 0.0)
            tot = float(st.get("total_value_usd", 0.0) or raw.get("total_value_usd", 0.0) or bal)
            res["balance_usd"] = bal
            res["equity_usd"] = tot
            pos = st.get("positions", []) or raw.get("positions", [])
            res["positions"] = pos
            res["positions_count"] = len(pos)

        elif agent_id == "lp":
            # intelligent-trading-agent-lp
            # Chiavi: balances (USDC, WETH, ETH), position (current_lp_value_usd), current_price
            usdc_bal = float(balances.get("USDC", 0.0) or 0.0)
            res["balance_usd"] = usdc_bal
            pos_eval = raw.get("position", {}) if isinstance(raw.get("position"), dict) else {}
            has_pos = bool(pos_eval.get("has_position", False))
            lp_val = float(pos_eval.get("current_lp_value_usd", 0.0) or 0.0) if has_pos else 0.0
            px = float(raw.get("current_price", 0.0) or 0.0)
            weth_val = float(balances.get("WETH", 0.0) or 0.0) * px
            if "total_equity_usd" in raw:
                res["equity_usd"] = float(raw["total_equity_usd"])
            elif "total_value_usd" in raw:
                res["equity_usd"] = float(raw["total_value_usd"])
            elif paper:
                res["equity_usd"] = float(paper.get("equity_usd", 0.0) or (usdc_bal + lp_val + weth_val))
            else:
                res["equity_usd"] = usdc_bal + lp_val + weth_val
            pos_list = [pos_eval] if has_pos else []
            res["positions"] = pos_list
            res["positions_count"] = len(pos_list)

        elif agent_id == "dca":
            # intelligent-trading-agent-dca
            # Chiavi: total_value_usd, balances (USDC, WETH, ...), portfolio.assets
            bal = float(balances.get("USDC", 0.0) or 0.0)
            res["balance_usd"] = bal
            res["equity_usd"] = float(raw.get("total_value_usd", 0.0) or bal)
            assets = raw.get("portfolio", {}).get("assets", {}) if isinstance(raw.get("portfolio"), dict) else {}
            pos_list = [v for k, v in assets.items() if float(v.get("value_usd", 0.0)) > 1.0]
            res["positions"] = pos_list
            res["positions_count"] = len(pos_list)

        elif agent_id == "degen":
            # intelligent-trading-agent-degen
            # Chiavi: total_value, balance, usdc_balance, tokens_value_usd, positions
            bal = float(raw.get("usdc_balance", 0.0) or raw.get("balance", 0.0) or 0.0)
            is_paper = meta.get("mode") == "paper" or bool(raw.get("paper_trading"))
            if is_paper and raw.get("tokens_value_usd") is not None and raw.get("usdc_balance") is not None:
                # In paper mode, total_value includes virtual gas ETH; operational equity is USDC + tokens
                tot = float(raw.get("usdc_balance") or 0.0) + float(raw.get("tokens_value_usd") or 0.0)
            else:
                tot = float(raw.get("total_value", 0.0) or raw.get("balance", 0.0) or bal)
                if is_paper and raw.get("eth_balance") is not None:
                    eth_px = float(wallet_info.get("eth_usd") or 0.0)
                    if eth_px > 0 and tot > eth_px:
                        tot -= eth_px
            res["balance_usd"] = bal
            res["equity_usd"] = tot
            pos = raw.get("positions", [])
            res["positions"] = pos
            res["positions_count"] = len(pos)

        else:
            res["balance_usd"] = float(raw.get("balance_usd", raw.get("balance", 0.0)) or 0.0)
            res["equity_usd"] = float(raw.get("total_value_usd", raw.get("total_value", res["balance_usd"])) or res["balance_usd"])

        self._apply_paper_ledger(res, paper)

    @staticmethod
    def _apply_paper_ledger(res: Dict[str, Any], paper: Dict[str, Any]) -> None:
        """In paper every agent trades its own virtual book (initial_usdc), so summing their
        equities double-counts capital and the coordinator's transfers never reach them.
        The coordinator's ledger (virtual_allocations) is the capital each agent holds;
        the agent's paper return is applied to it.
        shortcut: the agent still sizes trades on its own book, not on the allocation;
        upgrade by letting agents read their allocation if paper sizing matters."""
        if not config.PAPER_TRADING:
            return
        try:
            with open(config.PAPER_ACCOUNT_FILE, encoding="utf-8") as fh:
                allocs = json.load(fh).get("virtual_allocations", {})
        except (OSError, ValueError):
            return
        reported_start = float(paper.get("initial_usdc") or paper.get("initial_usd") or 0.0)
        start = reported_start or config.PAPER_START_USDC
        if start <= 0:
            return
        if reported_start > 0:
            # Agent's book return since its start: the treasury converts transfers with it.
            res["paper_return"] = res["equity_usd"] / reported_start
        alloc_usd = float(allocs.get(res["id"], 0.0))
        scale = alloc_usd / start
        res["paper_allocation_usd"] = round(alloc_usd, 2)
        res["paper_scale"] = scale  # risk engine scales position exposure the same way
        res["equity_usd"] = round(res["equity_usd"] * scale, 2)
        res["balance_usd"] = round(res["balance_usd"] * scale, 2)

    def _local_disk_fallback(self, res: Dict[str, Any], agent_id: str) -> None:
        """Legge lo stato dai file persistenti se la dashboard HTTP del bot e' offline."""
        repo_name = res.get("repo", "")
        if not repo_name:
            return

        repo_dir = config.BASE_DIR.parent / repo_name
        if not repo_dir.exists():
            return

        # Cerca file tipici di stato paper o live
        paper_candidates = ["paper_account.json", "paper_portfolio.json", "paper_lp.json"]
        pos_file = repo_dir / "positions.json"

        for p_name in paper_candidates:
            p_file = repo_dir / p_name
            if p_file.exists():
                try:
                    with open(p_file, "r", encoding="utf-8") as f:
                        pdata = json.load(f)
                        b_val = float(pdata.get("balance", pdata.get("collateral", pdata.get("initial_usdc", 0.0))))
                        if "balances" in pdata and isinstance(pdata["balances"], dict):
                            b_val = float(pdata["balances"].get("USDC", b_val))
                            if "ETH" in pdata["balances"] and pdata["balances"]["ETH"] is not None:
                                try:
                                    res["gas_eth"] = float(pdata["balances"]["ETH"])
                                except (ValueError, TypeError):
                                    pass
                        if "eth" in pdata and pdata["eth"] is not None:
                            try:
                                res["gas_eth"] = float(pdata["eth"])
                            except (ValueError, TypeError):
                                pass
                        elif "initial_eth" in pdata and res.get("gas_eth", 0.0) == 0.0:
                            try:
                                res["gas_eth"] = float(pdata["initial_eth"])
                            except (ValueError, TypeError):
                                pass
                        res["balance_usd"] = b_val
                        res["equity_usd"] = float(pdata.get("equity", pdata.get("total_value_usd", b_val)))
                        res["status"] = "offline (cached state)"
                        break
                except Exception:
                    pass

        if pos_file.exists():
            try:
                with open(pos_file, "r", encoding="utf-8") as f:
                    pos = json.load(f)
                    if isinstance(pos, list):
                        res["positions"] = pos
                        res["positions_count"] = len(pos)
                    elif isinstance(pos, dict):
                        res["positions"] = list(pos.values())
                        res["positions_count"] = len(pos)
            except Exception:
                pass

        # Verifica stato pausa da SQLite locale
        db_candidates = ["trading.db", "yield_agent.db", "neutral_agent.db", "lp_agent.db", "dca_agent.db", "degen_agent.db"]
        for db_name in db_candidates:
            db_file = repo_dir / db_name
            if db_file.exists():
                try:
                    import sqlite3
                    with sqlite3.connect(str(db_file), timeout=1.0) as conn:
                        cur = conn.cursor()
                        cur.execute("SELECT value FROM bot_control WHERE key = 'is_paused';")
                        row = cur.fetchone()
                        if row:
                            res["is_paused"] = str(row[0]).lower() in ("1", "true", "yes")
                except Exception:
                    pass
                break

    def get_all_statuses(self) -> Dict[str, Dict[str, Any]]:
        """Recupera contemporaneamente lo stato di tutti i 6 agenti in parallelo."""
        statuses = {}
        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = {
                executor.submit(self.get_agent_status, agent_id): agent_id
                for agent_id in self.agents_config.keys()
            }
            for fut in as_completed(futures):
                agent_id = futures[fut]
                try:
                    statuses[agent_id] = fut.result()
                except Exception as exc:
                    logger.error("Eccezione durante il fetch per %s: %s", agent_id, exc)
                    statuses[agent_id] = {
                        "id": agent_id,
                        "name": self.agents_config[agent_id]["name"],
                        "online": False,
                        "error": str(exc),
                        "balance_usd": 0.0,
                        "equity_usd": 0.0,
                        "gas_eth": 0.0,
                        "positions_count": 0,
                        "positions": []
                    }
        return statuses

    def trigger_agent_run(self, agent_id: str) -> Dict[str, Any]:
        """Invia un POST /api/run all'agente specificato."""
        cfg = self.agents_config.get(agent_id)
        if not cfg:
            return {"status": "error", "message": f"Agente '{agent_id}' inesistente"}

        url = f"{cfg['url'].rstrip('/')}/api/run"
        headers = {}
        if self.run_token:
            headers["Authorization"] = f"Bearer {self.run_token}"
            headers["X-Run-Token"] = self.run_token
            headers["X-Admin-Token"] = self.run_token

        try:
            resp = requests.post(url, headers=headers, auth=self.auth, timeout=TIMEOUT_SECONDS)
            if resp.status_code in (200, 202):
                data = {}
                try:
                    data = resp.json()
                except Exception:
                    pass
                return {"status": "success", "message": data.get("message", f"Ciclo avviato per {agent_id}"), "data": data}
            return {"status": "error", "code": resp.status_code, "message": resp.text}
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def trigger_all_runs(self) -> Dict[str, Any]:
        """Triggera l'esecuzione su tutti i 6 agenti."""
        results = {}
        for agent_id in self.agents_config.keys():
            results[agent_id] = self.trigger_agent_run(agent_id)
        return results

    def pause_agent(self, agent_id: str, reason: str = "") -> Dict[str, Any]:
        """Invia un POST /api/pause all'agente specificato per sospenderne l'attivita'."""
        cfg = self.agents_config.get(agent_id)
        if not cfg:
            return {"status": "error", "message": f"Agente '{agent_id}' inesistente"}

        url = f"{cfg['url'].rstrip('/')}/api/pause"
        headers = {"Content-Type": "application/json"}
        if self.run_token:
            headers["Authorization"] = f"Bearer {self.run_token}"
            headers["X-Run-Token"] = self.run_token
            headers["X-Admin-Token"] = self.run_token

        payload = {"reason": reason or "Pausa richiesta dal Coordinator"}
        try:
            resp = requests.post(url, json=payload, headers=headers, auth=self.auth, timeout=TIMEOUT_SECONDS)
            if resp.status_code == 200:
                return {"status": "success", "agent_id": agent_id, "is_paused": True, "message": f"Bot {agent_id} in pausa"}
            return {"status": "error", "code": resp.status_code, "message": resp.text}
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def resume_agent(self, agent_id: str) -> Dict[str, Any]:
        """Invia un POST /api/resume all'agente specificato per ripristinarne l'attivita'."""
        cfg = self.agents_config.get(agent_id)
        if not cfg:
            return {"status": "error", "message": f"Agente '{agent_id}' inesistente"}

        url = f"{cfg['url'].rstrip('/')}/api/resume"
        headers = {}
        if self.run_token:
            headers["Authorization"] = f"Bearer {self.run_token}"
            headers["X-Run-Token"] = self.run_token
            headers["X-Admin-Token"] = self.run_token

        try:
            resp = requests.post(url, headers=headers, auth=self.auth, timeout=TIMEOUT_SECONDS)
            if resp.status_code == 200:
                return {"status": "success", "agent_id": agent_id, "is_paused": False, "message": f"Bot {agent_id} riattivato"}
            return {"status": "error", "code": resp.status_code, "message": resp.text}
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def emergency_stop_all(self, reason: str = "Circuit Breaker attivato dal Coordinator") -> Dict[str, Any]:
        """Invia /api/pause a tutti i bot simultaneamente (Circuit Breaker / Emergency Stop)."""
        logger.warning("🚨 EMERGENCY STOP su tutti i bot! Motivo: %s", reason)
        results = {}
        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = {
                executor.submit(self.pause_agent, aid, reason): aid
                for aid in self.agents_config.keys()
            }
            for fut in as_completed(futures):
                aid = futures[fut]
                try:
                    results[aid] = fut.result()
                except Exception as exc:
                    results[aid] = {"status": "error", "message": str(exc)}
        return results

    def resume_all(self) -> Dict[str, Any]:
        """Invia /api/resume a tutti i bot simultaneamente per riattivare l'ecosistema."""
        logger.info("🟢 Ripresa attivita' (resume_all) su tutti i bot.")
        results = {}
        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = {
                executor.submit(self.resume_agent, aid): aid
                for aid in self.agents_config.keys()
            }
            for fut in as_completed(futures):
                aid = futures[fut]
                try:
                    results[aid] = fut.result()
                except Exception as exc:
                    results[aid] = {"status": "error", "message": str(exc)}
        return results

    def release_agent_funds(self, agent_id: str, amount_usd: float = 0.0) -> Dict[str, Any]:
        """
        Invia un POST /api/release_funds all'agente subordinato per vendere token allocati
        (es. Degen) o chiudere posizioni e ritirare margine da Gate (es. SynFutures/Perp),
        rendendo disponibile liquidita' USDC nel wallet.
        """
        cfg = self.agents_config.get(agent_id)
        if not cfg:
            return {"status": "error", "message": f"Agente '{agent_id}' inesistente"}

        url = f"{cfg['url'].rstrip('/')}/api/release_funds"
        headers = {"Content-Type": "application/json"}
        if self.run_token:
            headers["Authorization"] = f"Bearer {self.run_token}"
            headers["X-Run-Token"] = self.run_token
            headers["X-Admin-Token"] = self.run_token

        payload = {"amount_usd": round(amount_usd, 2)}
        try:
            resp = requests.post(url, json=payload, headers=headers, auth=self.auth, timeout=RELEASE_TIMEOUT_SECONDS)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("status") == "error":
                    logger.warning("⚠️ Svincolo fondi fallito per %s: %s", agent_id, data.get("message", data))
                    return {"status": "error", "agent_id": agent_id, "data": data}
                logger.info("✅ Svincolo fondi riuscito per %s: %s", agent_id, data)
                return {"status": "success", "agent_id": agent_id, "data": data}
            return {"status": "error", "code": resp.status_code, "message": resp.text}
        except Exception as exc:
            logger.error("Eccezione durante svincolo fondi per %s: %s", agent_id, exc)
            return {"status": "error", "message": str(exc)}

    def deposit_agent_gate(self, agent_id: str, amount_usd: float = 0.0) -> Dict[str, Any]:
        """
        POST /api/deposit_gate: sposta gli USDC appena ricevuti dal wallet del bot al Gate SynFutures,
        cosi' il margine e' subito utilizzabile per aprire posizioni a leva (Perp/Neutral)
        senza attendere il deposito automatico del ciclo successivo.
        """
        cfg = self.agents_config.get(agent_id)
        if not cfg:
            return {"status": "error", "message": f"Agente '{agent_id}' inesistente"}

        url = f"{cfg['url'].rstrip('/')}/api/deposit_gate"
        headers = {"Content-Type": "application/json"}
        if self.run_token:
            headers["Authorization"] = f"Bearer {self.run_token}"
            headers["X-Run-Token"] = self.run_token
            headers["X-Admin-Token"] = self.run_token

        try:
            resp = requests.post(url, json={"amount_usd": round(amount_usd, 2)}, headers=headers,
                                 auth=self.auth, timeout=RELEASE_TIMEOUT_SECONDS)
            if resp.status_code == 200:
                logger.info("✅ Deposito Gate riuscito per %s: $%.2f", agent_id, amount_usd)
                return {"status": "success", "agent_id": agent_id, "data": resp.json()}
            return {"status": "error", "code": resp.status_code, "message": resp.text}
        except Exception as exc:
            logger.error("Eccezione durante deposito Gate per %s: %s", agent_id, exc)
            return {"status": "error", "message": str(exc)}
