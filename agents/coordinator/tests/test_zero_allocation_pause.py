from coordinator import Coordinator


class FakeClient:
    def __init__(self):
        self.calls = []

    def pause_agent(self, aid, reason=""):
        self.calls.append(("pause", aid))

    def resume_agent(self, aid):
        self.calls.append(("resume", aid))


def test_zero_allocation_pauses_and_funding_resumes_only_own_pauses():
    c = Coordinator.__new__(Coordinator)
    c.agent_client = FakeClient()
    R = Coordinator.ZERO_ALLOCATION_PAUSE_REASON
    c._sync_zero_allocation_pauses({
        "degen": {"online": True, "paper_allocation_usd": 0.0, "is_paused": False},
        "dca": {"online": True, "paper_allocation_usd": 5000.0, "is_paused": False},
        "perp": {"online": True, "paper_allocation_usd": 700.0, "is_paused": True,
                 "pause_info": {"reason": R}},
        "lp": {"online": True, "paper_allocation_usd": 900.0, "is_paused": True,
               "pause_info": {"reason": "pausa manuale"}},
        "yield": {"online": False, "paper_allocation_usd": 0.0, "is_paused": False},
    })
    assert c.agent_client.calls == [("pause", "degen"), ("resume", "perp")]
