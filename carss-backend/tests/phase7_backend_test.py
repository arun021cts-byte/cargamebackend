#!/usr/bin/env python3
"""
Phase 7 Automated Test Suite:
Authoritative multiplayer vehicle specification, upgrade, tampering,
fingerprint, lobby sanitization, and mid-race lock validation.
"""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from backend.server import BackendState, make_handler
from backend.vehicle_validator import CALC_VERSION, SPEC_VERSION


class Phase7BackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = BackendState(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _register_player(self, username: str = "racer1") -> dict:
        st, res = self.state.register(username, "secret123")
        self.assertEqual(st, 200, res)
        token = res["auth_token"]
        acc = self.state.authenticate(token)
        self.assertIsNotNone(acc)
        return {"token": token, "account": acc}

    def test_01_all_22_vehicles_loaded_from_single_source(self) -> None:
        self.assertEqual(len(self.state.vehicle_validator.specs), 22)
        for vid in [
            "tata_nano",
            "nissan_micra",
            "2005_bmw_m3_e46_gtr_nfs_most_wanted",
            "2015_porsche_cayman_gt4",
            "2018_audi_r8_gt4",
            "2021_lexus_bev_sport_concept",
            "bugatti_veyron_16_4_super_sport_lowpoly",
        ]:
            ok, cid, spec = self.state.vehicle_validator.validate_vehicle_id(vid)
            self.assertTrue(ok, f"Expected {vid} in validator")
            self.assertEqual(cid, vid)
            self.assertIsNotNone(spec)

    def test_02_canonical_id_normalization_and_invalid_rejection(self) -> None:
        self.assertEqual(self.state.vehicle_validator.normalize_vehicle_id("nissan micra"), "nissan_micra")
        self.assertEqual(
            self.state.vehicle_validator.normalize_vehicle_id("  BMW M3 E46 GTR "),
            "2005_bmw_m3_e46_gtr_nfs_most_wanted",
        )
        p = self._register_player("norm_user")
        acc = p["account"]

        st, res = self.state.select_car(acc, "fake_hypercar")
        self.assertEqual(st, 400)
        self.assertFalse(res["ok"])

        st, res = self.state.validate_vehicle_config(acc, {"vehicle_id": "nonexistent_car"})
        self.assertEqual(st, 400)

    def test_03_ownership_and_locked_car_enforcement(self) -> None:
        p = self._register_player("owner_check")
        acc = p["account"]

        # New player owns tata_nano by default, NOT bugatti_veyron
        st, res = self.state.select_car(acc, "bugatti_veyron")
        self.assertEqual(st, 403)

        st, res = self.state.validate_vehicle_config(acc, {"vehicle_id": "bugatti_veyron"})
        self.assertEqual(st, 403)

        # Valid default car passes
        st, res = self.state.validate_vehicle_config(acc, {"vehicle_id": "tata_nano"})
        self.assertEqual(st, 200, res)
        self.assertEqual(res["vehicle_id"], "tata_nano")
        self.assertEqual(len(res["config_fingerprint"]), 64)

    def test_04_upgrade_compatibility_and_ownership_validation(self) -> None:
        p = self._register_player("upg_check")
        acc = p["account"]
        # Grant EV 2021_lexus_bev_sport_concept + cash so we can test EV turbo rejection
        acc["garage"]["owned_cars"].append("2021_lexus_bev_sport_concept")
        acc["wallet"]["cash"] = 500000
        self.state._save_account(acc)

        # EV cannot purchase turbo
        st, res = self.state.purchase_upgrade(acc, "2021_lexus_bev_sport_concept", "turbo")
        self.assertEqual(st, 400, res)
        self.assertIn("electric", res["error"].lower())

        # Cannot validate unowned upgrade on tata_nano
        st, res = self.state.validate_vehicle_config(
            acc, {"vehicle_id": "tata_nano", "upgrades": {"engine": 3}}
        )
        self.assertEqual(st, 400)
        self.assertIn("unowned", " ".join(res.get("errors", [])).lower())

        # Cannot validate level > 5 or unknown category
        st, res = self.state.validate_vehicle_config(
            acc, {"vehicle_id": "tata_nano", "upgrades": {"engine": 9, "flux_capacitor": 1}}
        )
        self.assertEqual(st, 400)
        self.assertGreaterEqual(len(res.get("errors", [])), 2)

        # Purchasing valid upgrade on tata_nano works and passes validation
        st, res = self.state.purchase_upgrade(acc, "tata_nano", "engine")
        self.assertEqual(st, 200, res)
        st, res = self.state.validate_vehicle_config(
            acc, {"vehicle_id": "tata_nano", "upgrades": {"engine": 1}}
        )
        self.assertEqual(st, 200, res)
        self.assertEqual(res["upgrades"]["engine"], 1)

    def test_05_tampering_detection_and_violation_flagging(self) -> None:
        p = self._register_player("tamper_check")
        acc = p["account"]

        # 1. Inflated HP
        st, res = self.state.validate_vehicle_config(
            acc,
            {
                "vehicle_id": "tata_nano",
                "claimed_stats": {"current_hp": 1200.0},
            },
        )
        self.assertEqual(st, 422, res)
        self.assertTrue(res["tampered"])
        self.assertEqual(res["violation_count"], 1)
        self.assertFalse(res["flagged"])

        # 2. Reduced mass + inflated grip
        st, res = self.state.validate_vehicle_config(
            acc,
            {
                "vehicle_id": "tata_nano",
                "claimed_stats": {"current_weight": 250.0, "grip_multiplier": 2.5},
            },
        )
        self.assertEqual(st, 422, res)
        self.assertEqual(res["violation_count"], 2)
        self.assertFalse(res["flagged"])

        # 3. Inflated top speed + bogus gear ratios -> triggers flagged=True
        st, res = self.state.validate_vehicle_config(
            acc,
            {
                "vehicle_id": "tata_nano",
                "claimed_stats": {"estimated_top_speed": 420.0, "gear_ratios": [9.9, 1.0]},
            },
        )
        self.assertEqual(st, 422)
        self.assertEqual(res["violation_count"], 3)
        self.assertTrue(res["flagged"])

    def test_06_version_mismatch_rejection(self) -> None:
        p = self._register_player("ver_check")
        acc = p["account"]

        st, res = self.state.validate_vehicle_config(
            acc, {"vehicle_id": "tata_nano", "spec_version": "0.1.0"}
        )
        self.assertEqual(st, 409)
        st, res = self.state.validate_vehicle_config(
            acc, {"vehicle_id": "tata_nano", "calc_version": "9.9.9"}
        )
        self.assertEqual(st, 409)

    def test_07_lobby_sanitization_and_fingerprint(self) -> None:
        p = self._register_player("lobby_user")
        acc = p["account"]
        st, res = self.state.lobby_join(acc, ready=True)
        self.assertEqual(st, 200)
        players = res["players"]
        self.assertEqual(len(players), 1)
        entry = players[0]
        self.assertEqual(entry["selected_car_id"], "tata_nano")
        self.assertEqual(entry["spec_version"], SPEC_VERSION)
        self.assertEqual(entry["calc_version"], CALC_VERSION)
        self.assertEqual(len(entry["config_fingerprint"]), 64)
        self.assertIn("vehicle_class", entry)
        # Ensure private fields are NEVER exposed
        for forbidden in ("wallet", "cash", "password_hash", "transactions", "auth_token"):
            self.assertNotIn(forbidden, entry)

    def test_08_mid_race_config_lock_and_unlock(self) -> None:
        p = self._register_player("lock_user")
        acc = p["account"]
        acc["garage"]["owned_cars"].append("nissan_micra")
        acc["wallet"]["cash"] = 50000
        self.state._save_account(acc)

        st, res = self.state.register_race_config(
            acc, {"race_run_id": "run_001", "vehicle_id": "tata_nano"}
        )
        self.assertEqual(st, 200, res)
        self.assertTrue(res["locked"])

        # Locked during active race
        st, _ = self.state.select_car(acc, "nissan_micra")
        self.assertEqual(st, 409)
        st, _ = self.state.purchase_upgrade(acc, "tata_nano", "engine")
        self.assertEqual(st, 409)
        st, _ = self.state.customize_car(acc, {"rim_finish": "Gold"})
        self.assertEqual(st, 409)

        # Mismatched run_id cannot unlock
        st, _ = self.state.finish_race_config(acc, {"race_run_id": "wrong_run"})
        self.assertEqual(st, 409)

        # Matching run_id unlocks
        st, res = self.state.finish_race_config(acc, {"race_run_id": "run_001"})
        self.assertEqual(st, 200)
        self.assertTrue(res["unlocked"])

        # Now car selection works again (even with unnormalized name)
        st, res = self.state.select_car(acc, "nissan micra")
        self.assertEqual(st, 200, res)
        self.assertEqual(res["selected_car_id"], "nissan_micra")

    def test_09_http_end_to_end_routes(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            def call(method: str, path: str, body: dict = None, token: str = "") -> tuple:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code, json.loads(e.read().decode("utf-8"))

            st, reg = call("POST", "/auth/register", {"username": "http_racer", "password": "secret123"})
            self.assertEqual(st, 200, reg)
            tok = reg["auth_token"]

            st, val = call("POST", "/vehicle/validate", {"vehicle_id": "tata_nano"}, tok)
            self.assertEqual(st, 200)
            self.assertEqual(val["vehicle_id"], "tata_nano")

            st, rreg = call("POST", "/race/register", {"race_run_id": "http_run_1", "vehicle_id": "tata_nano"}, tok)
            self.assertEqual(st, 200)
            self.assertTrue(rreg["locked"])

            st, sel = call("POST", "/garage/select", {"car_id": "tata_nano"}, tok)
            self.assertEqual(st, 409)

            st, rfin = call("POST", "/race/finish", {"race_run_id": "http_run_1"}, tok)
            self.assertEqual(st, 200)
            self.assertTrue(rfin["unlocked"])
        finally:
            server.shutdown()
            server.server_close()

    def test_10_economy_allocation_passes_and_social_gifts(self) -> None:
        p = self._register_player("eco_racer")
        acc = p["account"]
        # Starting allocation: 15,000 liquid + 5,000 customization credits + tata_nano
        self.assertEqual(acc["wallet"]["cash"], 15000)
        self.assertEqual(acc["wallet"]["customization_credits"], 5000)
        self.assertEqual(acc["garage"]["owned_cars"], ["tata_nano"])

        # Locked premium car cannot be purchased
        st, _ = self.state.purchase_car(acc, "bugatti_veyron_16_4_super_sport_lowpoly")
        self.assertEqual(st, 403)

        # Repeat reward applies 0.75x
        st, r1 = self.state.race_reward(acc, {"race_run_id": "r_1", "event_id": "glen_low_lap_circuit", "tier_id": "street", "position": 1})
        self.assertEqual(st, 200)
        self.assertEqual(r1["earned_cash"], 11500)
        st, r2 = self.state.race_reward(acc, {"race_run_id": "r_2", "event_id": "glen_low_lap_circuit", "tier_id": "street", "position": 1})
        self.assertEqual(st, 200)
        self.assertEqual(r2["earned_cash"], 8625)

        # Pass overflow + duplicate claim protection
        st, pc = self.state.claim_pass_reward(acc, {"source_id": "first_race_victory"})
        self.assertEqual(st, 200)
        self.assertEqual(pc["balance"], 1)
        st, pc_dup = self.state.claim_pass_reward(acc, {"source_id": "first_race_victory"})
        self.assertEqual(st, 409)

        # Friend-only gift & prize share + pet equip
        st, g_bad = self.state.social_gift(acc, {"gift_id": "g_1", "recipient_id": "ai_viper", "gift_type": "fuel_can_drop", "is_friend": False})
        self.assertEqual(st, 403)
        st, g_ok = self.state.social_gift(acc, {"gift_id": "g_2", "recipient_id": "ai_blaze", "gift_type": "prize_share", "is_friend": True, "share_pct": 20, "prize_pool": 10000})
        self.assertEqual(st, 200)
        self.assertEqual(g_ok["shared_cash"], 2000)
        st, g_dup = self.state.social_gift(acc, {"gift_id": "g_2", "recipient_id": "ai_blaze", "gift_type": "prize_share", "is_friend": True, "share_pct": 20, "prize_pool": 10000})
        self.assertEqual(st, 409)
        st, pe = self.state.pets_equip(acc, {"pet_id": "pet_shadowcat"})
        self.assertEqual(st, 200)
        self.assertEqual(pe["equipped_pet_id"], "pet_shadowcat")


if __name__ == "__main__":
    unittest.main(verbosity=2)
