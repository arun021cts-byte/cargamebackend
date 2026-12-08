import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "backend"))

from server import BackendState  # noqa: E402


class Phase9RelationshipBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = BackendState(Path(self.tmp.name))
        _, r1 = self.state.register("racer_one", "secret123")
        _, r2 = self.state.register("racer_two", "secret123")
        self.acc1 = self.state._load_account(r1["account"]["player_id"])
        self.acc2 = self.state._load_account(r2["account"]["player_id"])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_human_to_human_friendship_and_sync(self) -> None:
        st, req = self.state.friendship_request(self.acc1, {"target_id": self.acc2["player_id"], "reason": "Great race"})
        self.assertEqual(st, 200)
        req_id = req["request"]["request_id"]

        # Duplicate blocked
        st_dup, _ = self.state.friendship_request(self.acc1, {"target_id": self.acc2["player_id"]})
        self.assertEqual(st_dup, 409)

        # Sync shows pending request for acc2
        st_sync, sync_data = self.state.social_sync(self.acc2)
        self.assertEqual(st_sync, 200)
        self.assertEqual(len(sync_data["pending_friendship_requests"]), 1)

        # Respond accept
        st_acc, resp = self.state.friendship_respond(self.acc2, {"request_id": req_id, "accept": True})
        self.assertEqual(st_acc, 200)
        self.assertTrue(resp["accepted"])

    def test_02_canister_purchase_drop_and_recipient_only_collect(self) -> None:
        st_p, p_res = self.state.canister_purchase(self.acc1, {
            "tx_id": "can_tx_900",
            "recipient_id": self.acc2["player_id"],
            "canister_type": "medium",
            "race_id": "race_mp_1",
        })
        self.assertEqual(st_p, 200)
        cid = p_res["canister"]["canister_id"]

        # Duplicate purchase blocked
        st_dup, _ = self.state.canister_purchase(self.acc1, {
            "tx_id": "can_tx_900",
            "recipient_id": self.acc2["player_id"],
            "canister_type": "medium",
            "race_id": "race_mp_1",
        })
        self.assertEqual(st_dup, 409)

        st_d, _ = self.state.canister_drop(self.acc1, {"canister_id": cid, "position": [10.0, 1.0, 20.0]})
        self.assertEqual(st_d, 200)

        # Wrong player blocked
        st_wrong, _ = self.state.canister_collect(self.acc1, {"canister_id": cid})
        self.assertEqual(st_wrong, 403)

        # Recipient collects once
        st_ok, col_res = self.state.canister_collect(self.acc2, {"canister_id": cid})
        self.assertEqual(st_ok, 200)
        self.assertEqual(col_res["fuel_value"], 40.0)

        # Duplicate collect blocked
        st_col_dup, _ = self.state.canister_collect(self.acc2, {"canister_id": cid})
        self.assertEqual(st_col_dup, 409)

    def test_03_gift_send_and_single_claim(self) -> None:
        bal1_before = self.acc1["wallet"]["cash"]
        bal2_before = self.acc2["wallet"]["cash"]
        st_s, _ = self.state.gift_send(self.acc1, {
            "gift_tx_id": "mtx_1",
            "receiver_id": self.acc2["player_id"],
            "gift_type": "cash",
            "gift_amount": 500,
        })
        self.assertEqual(st_s, 200)

        st_c, _ = self.state.gift_claim(self.acc2, {"gift_tx_id": "mtx_1"})
        self.assertEqual(st_c, 200)

        # Duplicate claim blocked
        st_c_dup, _ = self.state.gift_claim(self.acc2, {"gift_tx_id": "mtx_1"})
        self.assertEqual(st_c_dup, 409)

        acc1_after = self.state._load_account(self.acc1["player_id"])
        acc2_after = self.state._load_account(self.acc2["player_id"])
        self.assertEqual(acc1_after["wallet"]["cash"], bal1_before - 500)
        self.assertEqual(acc2_after["wallet"]["cash"], bal2_before + 500)

    def test_04_canister_refund_fuel_transfer_and_truck(self) -> None:
        bal_before = self.acc1["wallet"]["cash"]
        st_p, p_res = self.state.canister_purchase(self.acc1, {
            "tx_id": "can_ref_tx_1",
            "recipient_id": self.acc2["player_id"],
            "canister_type": "medium",
            "race_id": "race_mp_2",
        })
        self.assertEqual(st_p, 200)
        cid = p_res["canister"]["canister_id"]

        st_r, _ = self.state.canister_refund(self.acc1, {"canister_id": cid})
        self.assertEqual(st_r, 200)
        st_r_dup, _ = self.state.canister_refund(self.acc1, {"canister_id": cid})
        self.assertEqual(st_r_dup, 409)
        self.assertEqual(self.state._load_account(self.acc1["player_id"])["wallet"]["cash"], bal_before)

        st_t, _ = self.state.fuel_transfer_complete(self.acc1, {"tx_id": "ftx_1", "recipient_id": self.acc2["player_id"], "fuel_amount": 10.0})
        self.assertEqual(st_t, 200)
        st_t_dup, _ = self.state.fuel_transfer_complete(self.acc1, {"tx_id": "ftx_1", "recipient_id": self.acc2["player_id"], "fuel_amount": 10.0})
        self.assertEqual(st_t_dup, 409)

        st_td, td_res = self.state.fuel_truck_dispatch(self.acc2, {"race_id": "race_mp_2"})
        self.assertEqual(st_td, 200)
        tid = td_res["truck"]["truck_id"]
        st_tdel, _ = self.state.fuel_truck_deliver(self.acc2, {"truck_id": tid})
        self.assertEqual(st_tdel, 200)
        st_tdel_dup, _ = self.state.fuel_truck_deliver(self.acc2, {"truck_id": tid})
        self.assertEqual(st_tdel_dup, 409)


if __name__ == "__main__":
    unittest.main(verbosity=2)
