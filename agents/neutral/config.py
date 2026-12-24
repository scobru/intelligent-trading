"""
Configurazione del bot delta-neutral su Base (chain id 8453).

La strategia: per ogni asset (ETH, BTC) si compra lo spot su Uniswap V3 e
si apre uno short della stessa quantita' su un perpetual. Il
prezzo si annulla (quello che guadagna una gamba lo perde l'altra) e resta
il funding: quando i long pagano gli short, lo short incassa.

SynFutures V3, dove si aprivano gli short, e' stato tolto dopo l'exploit del
21/12/2026: finche' non si collega un'altra piattaforma il bot resta fermo.

Come nei bot fratelli, gli indirizzi dei token vengono verificati on-chain
all'avvio (symbol e decimals) prima di muovere un solo dollaro.
"""

import os

from dotenv import load_dotenv

load_dotenv()


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


def _i(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, default)))
    except (TypeError, ValueError):
        return int(default)


def _b(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "y", "on", "si")


# ---------------------------------------------------------------- rete
CHAIN_ID = 8453
BASE_RPC_URL = os.getenv("BASE_RPC_URL") or os.getenv("BASE_RPC") or "https://mainnet.base.org"
WALLET_ADDRESS = os.getenv("WALLET_ADDRESS", "")
PRIVATE_KEY = os.getenv("PRIVATE_KEY", "")

# ---------------------------------------------------------------- contratti Base
WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBBTC = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"

UNISWAP_V3_FACTORY = "0x33128a8fC17869897dcE68Ed026d694621f6FDfD"
UNISWAP_V3_QUOTER_V2 = "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a"
UNISWAP_V3_SWAP_ROUTER_02 = "0x2626664c2603336E57B271c5C0b26F421741e481"
FEE_TIERS = (100, 500, 3000, 10000)

# Motivo mostrato quando il bot non puo' operare
NO_VENUE_MSG = "nessuna piattaforma per gli short configurata: il bot resta fermo"

KNOWN_ASSETS = {
    "USDC": {"address": USDC, "decimals": 6, "stable": True},
    "WETH": {"address": WETH, "decimals": 18, "stable": False},
    "CBBTC": {"address": CBBTC, "decimals": 8, "stable": False},
}

# Coppie gestite: nome -> gamba spot (token su Base) e gamba perp
MARKETS = {
    "ETH": {"spot_symbol": "WETH", "spot": WETH, "decimals": 18, "perp_base": "ETH"},
    "BTC": {"spot_symbol": "CBBTC", "spot": CBBTC, "decimals": 8, "perp_base": "BTC"},
}
NEUTRAL_ASSETS = [
    a.strip().upper() for a in os.getenv("NEUTRAL_ASSETS", "ETH,BTC").split(",")
    if a.strip().upper() in MARKETS
] or ["ETH"]

# ---------------------------------------------------------------- modalita'
# Di default NON firma nulla: mettere DRY_RUN=false per operare davvero.
DRY_RUN = _b("DRY_RUN", True)

# Paper: portafoglio virtuale, funding e prezzi reali
PAPER_TRADING = _b("PAPER_TRADING", False)
PAPER_START_USDC = _f("PAPER_START_USDC", 1000.0)
PAPER_GAS_USD = _f("PAPER_GAS_USD", 0.02)
if PAPER_TRADING:
    DRY_RUN = True

# ---------------------------------------------------------------- esecuzione
MIN_ETH_RESERVE = _f("MIN_ETH_RESERVE", 0.001)
MAX_SLIPPAGE_BPS = _i("MAX_SLIPPAGE_BPS", 100)
DEFAULT_SLIPPAGE_BPS = _i("DEFAULT_SLIPPAGE_BPS", 50)
MAX_GAS_PRICE_GWEI = _f("MAX_GAS_PRICE_GWEI", 0.5)
TX_DEADLINE_SECONDS = _i("TX_DEADLINE_SECONDS", 300)
TX_TIMEOUT_SECONDS = _i("TX_TIMEOUT_SECONDS", 180)
HTTP_TIMEOUT = _i("HTTP_TIMEOUT", 30)

# ---------------------------------------------------------------- auto-refuel USDC da ETH
AUTO_SWAP_ETH_TO_USDC = _b("AUTO_SWAP_ETH_TO_USDC", True)
ETH_GAS_RESERVE = _f("ETH_GAS_RESERVE", 0.003)          # Riserva di ETH nativo per gas fee
MIN_ETH_SWAP_AMOUNT = _f("MIN_ETH_SWAP_AMOUNT", 0.002)   # Soglia minima di ETH spendibile
USDC_AUTO_SWAP_THRESHOLD = _f("USDC_AUTO_SWAP_THRESHOLD", 5.0)  # Attiva swap se USDC < soglia

# Stime dei costi per i conti di convenienza (andata + ritorno)
EST_SWAP_COST_BPS = _f("EST_SWAP_COST_BPS", 10.0)    # fee del pool 0.05% + slippage
EST_PERP_FEE_BPS = _f("EST_PERP_FEE_BPS", 5.0)       # taker del perp per lato
EST_TX_COST_USD = _f("EST_TX_COST_USD", 0.05)        # una transazione su Base
TX_PER_ROUND_TRIP = _i("TX_PER_ROUND_TRIP", 8)       # approve+swap, deposit, trade x2

# ---------------------------------------------------------------- dimensionamento
# Leva dello short: con 2x il capitale va 2/3 in spot e 1/3 in margine,
# e lo short regge circa un +40% del prezzo prima di essere a rischio.
PERP_LEVERAGE = _f("PERP_LEVERAGE", 2.0)
MAX_ASSET_PCT = _f("MAX_ASSET_PCT", 0.60)          # quota massima su un solo asset
MIN_POSITION_USD = _f("MIN_POSITION_USD", 150.0)   # capitale totale per coppia
MAX_POSITION_USD = _f("MAX_POSITION_USD", 5000.0)
MIN_NOTIONAL_USD = _f("MIN_NOTIONAL_USD", 70.0)    # nozionale minimo dello short

# ---------------------------------------------------------------- funding
FUNDING_LOOKBACK_HOURS = _f("FUNDING_LOOKBACK_HOURS", 24.0)
FUNDING_MIN_OBSERVATIONS = _i("FUNDING_MIN_OBSERVATIONS", 3)
MIN_ENTRY_APR = _f("MIN_ENTRY_APR", 10.0)          # % annuo medio per entrare
EXIT_APR = _f("EXIT_APR", 0.0)                     # sotto questa media si esce
PANIC_EXIT_APR = _f("PANIC_EXIT_APR", -30.0)       # funding istantaneo molto negativo
MAX_BREAKEVEN_DAYS = _f("MAX_BREAKEVEN_DAYS", 7.0)
MIN_HOLD_HOURS = _f("MIN_HOLD_HOURS", 12.0)

# ---------------------------------------------------------------- rischio
AUTO_RISK_EXITS = _b("AUTO_RISK_EXITS", True)
# leva effettiva dello short (nozionale / equity della posizione) oltre cui
# si chiude tutto prima che il margine diventi un problema
MAX_EFFECTIVE_LEVERAGE = _f("MAX_EFFECTIVE_LEVERAGE", 5.0)
# differenza massima fra quantita' spot e short prima di considerare rotto l'hedge
MAX_HEDGE_DRIFT_PCT = _f("MAX_HEDGE_DRIFT_PCT", 10.0)


def persistent_path(filename: str) -> str:
    """
    Su CapRover/Docker /app/data e' il volume persistente: lo stato va li',
    altrimenti a ogni redeploy si perde lo storico. In locale resta accanto
    al codice.
    """
    project_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(project_dir, "data")
    if os.path.isdir(data_dir) and os.access(data_dir, os.W_OK):
        return os.path.join(data_dir, filename)
    return os.path.join(project_dir, filename)


SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH") or persistent_path("neutral_agent.db")
POSITIONS_PATH = os.getenv("POSITIONS_PATH") or persistent_path("positions.json")
PAPER_STATE_PATH = os.getenv("PAPER_STATE_PATH") or persistent_path("paper_portfolio.json")
