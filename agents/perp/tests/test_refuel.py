import os
import sys
import unittest
from unittest.mock import MagicMock

# Assicura import dalla root del progetto
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from base_client import BaseClient
from tools.refuel import get_wallet_balances
from uniswap import UniswapV3, Route


class TestRefuel(unittest.TestCase):
    def setUp(self):
        config.DRY_RUN = True
        config.AUTO_SWAP_ETH_TO_USDC = True
        config.USDC_AUTO_SWAP_THRESHOLD = 5.0
        config.ETH_GAS_RESERVE = 0.002
        config.MIN_ETH_SWAP_AMOUNT = 0.002

    def test_config_defaults(self):
        self.assertEqual(config.CHAIN_ID, 8453)
        self.assertTrue(config.USDC.startswith("0x"))
        self.assertTrue(config.WETH.startswith("0x"))
        self.assertTrue(config.SYNFUTURES_GATE.startswith("0x"))
        self.assertTrue(config.AUTO_SWAP_ETH_TO_USDC)

    def test_get_wallet_balances_needs_refuel(self):
        client = MagicMock(spec=BaseClient)
        client.address = "0x1111111111111111111111111111111111111111"
        client.eth_balance.return_value = 0.05
        client.balance_of_float.side_effect = lambda token, *args: 0.0 if token == config.WETH else 1.0  # USDC = 1.0

        info = get_wallet_balances(client)
        self.assertEqual(info["eth_balance"], 0.05)
        self.assertEqual(info["usdc_balance"], 1.0)
        self.assertAlmostEqual(info["swappable_native_eth"], 0.048, places=4)
        self.assertTrue(info["needs_refuel"])

    def test_get_wallet_balances_no_refuel_when_sufficient(self):
        client = MagicMock(spec=BaseClient)
        client.address = "0x1111111111111111111111111111111111111111"
        client.eth_balance.return_value = 0.05
        client.balance_of_float.side_effect = lambda token, *args: 0.0 if token == config.WETH else 20.0  # USDC = 20.0

        info = get_wallet_balances(client)
        self.assertEqual(info["usdc_balance"], 20.0)
        self.assertFalse(info["needs_refuel"])

    def test_auto_refuel_usdc_execution(self):
        client = MagicMock(spec=BaseClient)
        client.w3 = MagicMock()
        client.eth_balance.return_value = 0.02
        client.balance_of_float.side_effect = lambda token, *args: 0.0 if token == config.WETH else 2.0  # USDC = 2.0
        client.balance_of.return_value = 0

        uniswap = UniswapV3(client)
        fake_route = Route(
            tokens=[config.WETH, config.USDC],
            fees=[500],
            amount_in=int(0.018 * 1e18),
            amount_out=int(50 * 1e6),
            gas_estimate=150000,
        )
        uniswap.best_route = MagicMock(return_value=fake_route)
        uniswap.swap = MagicMock(return_value={"tx_hash": "0xabc", "description": "swap test"})

        res = uniswap.auto_refuel_usdc()
        self.assertIsNotNone(res)
        self.assertEqual(res["tx_hash"], "0xabc")
        uniswap.swap.assert_called_once()


if __name__ == "__main__":
    unittest.main()
