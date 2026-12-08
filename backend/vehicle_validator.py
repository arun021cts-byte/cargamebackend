"""Authoritative server-side vehicle specification loader, validator,
runtime performance calculator, tamper detector, and SHA-256 fingerprint generator.

Reads the canonical 22-car factory database directly from
scripts/vehicle/specs/vehicle_database.gd so client and server share one source of truth.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SPEC_VERSION = "1.0.0"
CALC_VERSION = "1.0.0"

HP_TO_KW = 0.745699872
HP_TO_WATTS = 745.699872
AIR_DENSITY = 1.225
GRAVITY = 9.81
ROLLING_RESISTANCE_COEFF = 0.015
UNKNOWN_FLOAT = -1.0

UPGRADE_CATEGORIES = [
    "engine",
    "forced_induction",
    "transmission",
    "suspension",
    "tyres",
    "brakes",
    "cooling",
    "weight",
    "nitro",
]

CATEGORY_ALIASES = {
    "turbo": "forced_induction",
    "ecu": "engine",
    "gearbox": "transmission",
}

ID_ALIASES = {
    "nissan micra": "nissan_micra",
    "nissan_micra": "nissan_micra",
    "tata_nano_street": "tata_nano",
    "maruti_800_ac": "maruti_800",
    "suzuki_s_presso": "suzuki_spresso",
    "toyota_yaris_sedan": "toyota_yaris",
    "bmw_m3_e46_gtr": "2005_bmw_m3_e46_gtr_nfs_most_wanted",
    "bugatti_veyron": "bugatti_veyron_16_4_super_sport_lowpoly",
    "jaguar_cx75": "jaguar_c_x75_concept_2013_www_vecarz_com",
    "ford_bronco": "2021_ford_bronco_2_door",
    "vw_golf_r": "2019_volkswagen_golf_r",
    "vw_tharu": "2021_volkswagen_tharu_280_tsi",
    "lexus_bev_sport": "2021_lexus_bev_sport_concept",
    "ener_g_force": "2012_mercedes_benz_ener_g_force_concept",
}


def _parse_gd_value(raw: str) -> Any:
    s = raw.strip()
    if s == "true":
        return True
    if s == "false":
        return False
    if s == "VehicleSpec.UNKNOWN_FLOAT":
        return UNKNOWN_FLOAT
    if s.startswith("Vector3(") and s.endswith(")"):
        parts = [float(x.strip()) for x in s[8:-1].split(",")]
        return parts
    if s.startswith('"') and s.endswith('"'):
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_gd_value(x) for x in inner.split(",") if x.strip()]
    if s.startswith("{") and s.endswith("}"):
        out: Dict[str, Any] = {}
        inner = s[1:-1].strip()
        if not inner:
            return out
        # Split top-level key: value pairs
        for pair in re.findall(r'"([^"]+)"\s*:\s*([^,}]+)', inner):
            out[pair[0]] = _parse_gd_value(pair[1])
        return out
    try:
        if "." in s:
            return float(s)
        return int(s)
    except ValueError:
        return s


def load_specs_from_gd(gd_path: Path) -> Dict[str, Dict[str, Any]]:
    text = gd_path.read_text(encoding="utf-8")
    m = re.search(r"static func _build_entries\(\).*?return \[(.*)\n\t\]", text, re.S)
    if not m:
        raise RuntimeError(f"Could not parse _build_entries in {gd_path}")

    body = m.group(1)
    specs: Dict[str, Dict[str, Any]] = {}
    # Each top-level vehicle dict starts with "\t\t{" and ends with "\t\t},"
    for blk in re.finditer(r"\n\t\t\{(.*?)\n\t\t\},", body, re.S):
        entry: Dict[str, Any] = {}
        for line in blk.group(1).splitlines():
            clean = line.split("#", 1)[0].strip().rstrip(",")
            if not clean:
                continue
            km = re.match(r'^"([^"]+)"\s*:\s*(.+)$', clean)
            if km:
                entry[km.group(1)] = _parse_gd_value(km.group(2))
        vid = str(entry.get("vehicle_id", "")).strip().lower()
        if vid:
            entry.setdefault("enabled_mp", True)
            specs[vid] = entry
    return specs


class AuthoritativeVehicleValidator:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        self.gd_path = project_root / "scripts" / "vehicle" / "specs" / "vehicle_database.gd"
        self.specs: Dict[str, Dict[str, Any]] = load_specs_from_gd(self.gd_path)
        self.disabled_vehicles: set[str] = set()

    def normalize_vehicle_id(self, vehicle_id: str) -> str:
        raw = str(vehicle_id).strip().lower()
        if raw in ID_ALIASES:
            return ID_ALIASES[raw]
        underscored = raw.replace(" ", "_").replace("-", "_")
        if underscored in ID_ALIASES:
            return ID_ALIASES[underscored]
        if underscored in self.specs:
            return underscored
        if raw in self.specs:
            return raw
        return underscored

    def normalize_category(self, category: str) -> str:
        c = str(category).strip().lower()
        return CATEGORY_ALIASES.get(c, c)

    def get_spec(self, vehicle_id: str) -> Optional[Dict[str, Any]]:
        cid = self.normalize_vehicle_id(vehicle_id)
        spec = self.specs.get(cid)
        return dict(spec) if spec else None

    def validate_vehicle_id(self, vehicle_id: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        cid = self.normalize_vehicle_id(vehicle_id)
        if not cid or cid not in self.specs:
            return False, f"Unknown or invalid vehicle_id '{vehicle_id}'", None
        if cid in self.disabled_vehicles:
            return False, f"Vehicle '{cid}' is disabled for multiplayer", None
        spec = self.specs[cid]
        if not bool(spec.get("enabled_mp", True)):
            return False, f"Vehicle '{cid}' is disabled for multiplayer", None
        return True, cid, dict(spec)

    def can_install_upgrade(self, vehicle_id: str, category: str, target_level: int) -> Tuple[bool, str]:
        ok, cid, spec = self.validate_vehicle_id(vehicle_id)
        if not ok or spec is None:
            return False, cid
        cat = self.normalize_category(category)
        if cat not in UPGRADE_CATEGORIES:
            return False, f"Unsupported upgrade category '{category}'"
        if target_level < 0 or target_level > 3:
            return False, f"Invalid upgrade level {target_level} (must be 0..3)"
        if target_level == 0:
            return True, ""

        is_ev = str(spec.get("fuel_type", "PETROL")).upper() == "ELECTRIC"
        if is_ev and cat in ("forced_induction", "nitro"):
            return False, f"Upgrade '{cat}' is incompatible with electric vehicles"

        compat = spec.get("upgrade_compatibility", {}) or {}
        if cat == "forced_induction":
            if not bool(compat.get("allow_turbo", True)) and not bool(compat.get("allow_supercharger", False)):
                return False, f"No compatible forced induction kit for {cid}"
        return True, ""

    def validate_upgrades(
        self,
        vehicle_id: str,
        requested_upgrades: Dict[str, Any],
        owned_upgrades: Dict[str, Any],
        require_ownership: bool = True,
    ) -> Tuple[bool, Dict[str, int], List[str]]:
        ok, cid, _ = self.validate_vehicle_id(vehicle_id)
        if not ok:
            return False, {}, [cid]

        clean: Dict[str, int] = {c: 0 for c in UPGRADE_CATEGORIES}
        errors: List[str] = []

        # Normalize owned levels
        owned_norm: Dict[str, int] = {c: 0 for c in UPGRADE_CATEGORIES}
        for k, v in (owned_upgrades or {}).items():
            nc = self.normalize_category(str(k))
            if nc in owned_norm:
                owned_norm[nc] = max(owned_norm[nc], int(v))

        seen_norm: set[str] = set()
        for k, v in (requested_upgrades or {}).items():
            nc = self.normalize_category(str(k))
            if nc in seen_norm:
                errors.append(f"Duplicate upgrade category '{k}' -> '{nc}'")
                continue
            seen_norm.add(nc)
            try:
                lvl = int(v)
            except (TypeError, ValueError):
                errors.append(f"Invalid upgrade level for '{k}'")
                continue
            compat_ok, reason = self.can_install_upgrade(cid, nc, lvl)
            if not compat_ok:
                errors.append(reason)
                continue
            if require_ownership and lvl > owned_norm.get(nc, 0):
                errors.append(f"Unowned upgrade level for '{nc}' (requested Lv.{lvl}, owned Lv.{owned_norm.get(nc, 0)})")
                continue
            clean[nc] = lvl

        return len(errors) == 0, clean, errors

    def calculate_authoritative_stats(
        self,
        vehicle_id: str,
        clean_upgrades: Dict[str, int],
        damage_state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ok, cid, spec = self.validate_vehicle_id(vehicle_id)
        if not ok or spec is None:
            return {"is_valid": False, "error": cid}

        ft = str(spec.get("fuel_type", "PETROL")).upper()
        is_ev = (ft == "ELECTRIC")
        is_concept = bool(spec.get("is_concept", False))

        # Damage health extraction (0..100 -> 0.20..1.0)
        comps = (damage_state or {}).get("components", {}) or {}
        def _hp_ratio(key: str, min_floor: float) -> float:
            if key not in comps:
                return 1.0
            h = float((comps[key] or {}).get("current_health", 100.0))
            return max(min_floor, min(1.0, h / 100.0))

        eng_dmg = min(_hp_ratio("battery", 0.2), _hp_ratio("electric_motor", 0.2)) if is_ev else _hp_ratio("engine", 0.2)
        trans_dmg = min(_hp_ratio("transmission", 0.35), _hp_ratio("drivetrain", 0.35))
        brk_dmg = _hp_ratio("brakes", 0.25)
        tyre_dmg = _hp_ratio("tyres", 0.25)
        susp_dmg = _hp_ratio("suspension", 0.30)

        # Weight
        base_w = float(spec.get("factory_weight_kg", UNKNOWN_FLOAT))
        if base_w <= 0.0:
            base_w = 1550.0
        w_lvl = int(clean_upgrades.get("weight", 0))
        red_pct = [0.0, 0.04, 0.08, 0.13][max(0, min(3, w_lvl))]
        cur_w = max(350.0, base_w * (1.0 - red_pct))

        # Engine
        base_hp = float(spec.get("horsepower", UNKNOWN_FLOAT))
        base_tq = float(spec.get("torque", UNKNOWN_FLOAT))
        power_est = False
        if base_hp <= 0.0:
            base_hp = 500.0 if is_concept else 100.0
            power_est = True
        if base_tq <= 0.0:
            base_tq = base_hp * 1.15
            power_est = True

        eng_lvl = int(clean_upgrades.get("engine", 0))
        fi_lvl = 0 if is_ev else int(clean_upgrades.get("forced_induction", 0))
        eng_gain = [0.0, 0.06, 0.13, 0.22][max(0, min(3, eng_lvl))]
        fi_gain = 0.0
        if not is_ev:
            if str(spec.get("factory_induction_type", "NA")).upper() == "NA":
                fi_gain = [0.0, 0.14, 0.28, 0.42][max(0, min(3, fi_lvl))]
            else:
                fi_gain = [0.0, 0.09, 0.19, 0.30][max(0, min(3, fi_lvl))]

        cur_hp = base_hp * (1.0 + eng_gain + fi_gain) * eng_dmg
        cur_tq = base_tq * (1.0 + eng_gain * 0.85 + fi_gain * 1.10) * eng_dmg
        cur_kw = cur_hp * HP_TO_KW
        pw_kw_t = cur_kw / (cur_w / 1000.0)
        max_rpm = int(spec.get("maximum_rpm", 6500)) + (eng_lvl * 250 if not is_ev else 0)

        # Transmission & efficiency
        dt = str(spec.get("drivetrain_type", "RWD")).upper()
        default_eff = 0.92 if is_ev else (0.88 if dt == "FWD" else (0.86 if dt == "RWD" else 0.83))
        eff = float(spec.get("drivetrain_efficiency", default_eff))
        trans_lvl = int(clean_upgrades.get("transmission", 0))
        eff = max(0.40, min(0.96, eff * trans_dmg + trans_lvl * 0.015))

        ratios = list(spec.get("gear_ratios", []))
        ratios_est = len(ratios) == 0
        final_d = float(spec.get("final_drive_ratio", UNKNOWN_FLOAT))
        if ratios_est:
            ratios = [9.0] if is_ev else [3.40, 2.15, 1.50, 1.15, 0.92, 0.76]
        if final_d <= 0.0:
            final_d = 1.0 if is_ev else 3.70
        eff_final = final_d * (1.0 + trans_lvl * 0.025)

        # Top speed (exact 24-step bisection matching GDScript VehicleStatCalculator)
        p_watts = cur_hp * HP_TO_WATTS * eff
        cd_a = float(spec.get("drag_coefficient", 0.34)) * float(spec.get("frontal_area_m2", 2.2))
        f_roll = ROLLING_RESISTANCE_COEFF * cur_w * GRAVITY
        lo, hi = 5.0, 160.0
        for _ in range(24):
            mid = 0.5 * (lo + hi)
            p_req = (0.5 * AIR_DENSITY * cd_a * mid * mid + f_roll) * mid
            if p_req < p_watts:
                lo = mid
            else:
                hi = mid
        aero_kmh = 0.5 * (lo + hi) * 3.6
        gear_kmh = aero_kmh * 1.15
        if not ratios_est:
            top_overall = float(ratios[-1]) * eff_final
            r_m = float(spec.get("tyre_rolling_radius_m", 0.31))
            if top_overall > 0.0 and max_rpm > 0:
                gear_kmh = ((max_rpm / 60.0) / top_overall) * (2.0 * math.pi * r_m) * 3.6
        phys_kmh = min(aero_kmh, gear_kmh)
        fac_top = float(spec.get("factory_top_speed_kmh", UNKNOWN_FLOAT))
        est_top_kmh = phys_kmh
        if fac_top > 0.0 and not power_est:
            est_top_kmh = min(phys_kmh, fac_top * (1.0 + eng_lvl * 0.06 + trans_lvl * 0.04))

        # Handling & Braking
        susp_lvl = int(clean_upgrades.get("suspension", 0))
        tyre_lvl = int(clean_upgrades.get("tyres", 0))
        brk_lvl = int(clean_upgrades.get("brakes", 0))
        grip_mult = (float(spec.get("tyre_grip_baseline", 2.35)) / 2.35) * (1.0 + tyre_lvl * 0.08) * tyre_dmg
        steer_mult = float(spec.get("steering_response", 1.0)) * (1.0 + susp_lvl * 0.04) * susp_dmg
        susp_mult = (1.0 + susp_lvl * 0.09) * susp_dmg
        handling_rating = max(10.0, min(100.0, (grip_mult * 0.45 + steer_mult * 0.30 + susp_mult * 0.25 + w_lvl * 0.02) * 65.0))
        weight_benefit = max(0.9, min(1.2, base_w / max(cur_w, 350.0)))
        brk_mult = (1.0 + brk_lvl * 0.12 + tyre_lvl * 0.03) * weight_benefit * brk_dmg
        braking_rating = max(10.0, min(100.0, float(spec.get("brake_performance", 0.70)) * brk_mult * 100.0))

        return {
            "is_valid": True,
            "vehicle_id": cid,
            "vehicle_name": spec.get("vehicle_name", cid),
            "vehicle_class": spec.get("vehicle_class", "D"),
            "spec_version": SPEC_VERSION,
            "calc_version": CALC_VERSION,
            "drivetrain_type": dt,
            "fuel_type": ft,
            "current_hp": round(cur_hp, 3),
            "current_torque": round(cur_tq, 3),
            "current_weight": round(cur_w, 3),
            "current_power_to_weight": round(pw_kw_t, 3),
            "estimated_top_speed": round(est_top_kmh, 3),
            "handling_rating": round(handling_rating, 3),
            "braking_rating": round(braking_rating, 3),
            "grip_multiplier": round(grip_mult, 4),
            "gear_ratios": ratios,
            "final_drive_ratio": round(eff_final, 4),
            "upgrades": dict(clean_upgrades),
        }

    def compute_config_fingerprint(
        self,
        canonical_id: str,
        clean_upgrades: Dict[str, int],
        damage_state: Dict[str, Any],
        auth_stats: Dict[str, Any],
    ) -> str:
        payload = {
            "vehicle_id": canonical_id,
            "spec_version": SPEC_VERSION,
            "calc_version": CALC_VERSION,
            "upgrades": {k: int(clean_upgrades.get(k, 0)) for k in sorted(UPGRADE_CATEGORIES)},
            "damage_components": {
                str(k): round(float((v or {}).get("current_health", 100.0)), 2)
                for k, v in sorted(((damage_state or {}).get("components", {}) or {}).items())
            },
            "current_hp": auth_stats.get("current_hp"),
            "current_torque": auth_stats.get("current_torque"),
            "current_weight": auth_stats.get("current_weight"),
            "estimated_top_speed": auth_stats.get("estimated_top_speed"),
        }
        canon = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canon).hexdigest()

    def detect_tampering(self, claimed: Dict[str, Any], auth_stats: Dict[str, Any]) -> List[str]:
        if not claimed:
            return []
        flags: List[str] = []
        if "spec_version" in claimed and str(claimed["spec_version"]) != SPEC_VERSION:
            flags.append(f"Specification version mismatch (client={claimed['spec_version']}, server={SPEC_VERSION})")
        if "calc_version" in claimed and str(claimed["calc_version"]) != CALC_VERSION:
            flags.append(f"Calculation version mismatch (client={claimed['calc_version']}, server={CALC_VERSION})")
        if "current_hp" in claimed and float(claimed["current_hp"]) > float(auth_stats["current_hp"]) + 1.0:
            flags.append(f"Claimed HP ({claimed['current_hp']}) exceeds authoritative ({auth_stats['current_hp']})")
        if "current_torque" in claimed and float(claimed["current_torque"]) > float(auth_stats["current_torque"]) + 1.0:
            flags.append(f"Claimed Torque ({claimed['current_torque']}) exceeds authoritative ({auth_stats['current_torque']})")
        if "estimated_top_speed" in claimed and float(claimed["estimated_top_speed"]) > float(auth_stats["estimated_top_speed"]) + 1.5:
            flags.append(f"Claimed Top Speed ({claimed['estimated_top_speed']}) exceeds authoritative ({auth_stats['estimated_top_speed']})")
        if "current_weight" in claimed and float(claimed["current_weight"]) < float(auth_stats["current_weight"]) - 1.0:
            flags.append(f"Claimed Weight ({claimed['current_weight']}) below authoritative ({auth_stats['current_weight']})")
        if "grip_multiplier" in claimed and float(claimed["grip_multiplier"]) > float(auth_stats["grip_multiplier"]) + 0.05:
            flags.append(f"Claimed Grip ({claimed['grip_multiplier']}) exceeds authoritative ({auth_stats['grip_multiplier']})")
        if "drivetrain_type" in claimed and str(claimed["drivetrain_type"]).upper() != str(auth_stats["drivetrain_type"]).upper():
            flags.append(f"Claimed Drivetrain ({claimed['drivetrain_type']}) != authoritative ({auth_stats['drivetrain_type']})")
        if "gear_ratios" in claimed and isinstance(claimed["gear_ratios"], list):
            if [round(float(x), 3) for x in claimed["gear_ratios"]] != [round(float(x), 3) for x in auth_stats["gear_ratios"]]:
                flags.append("Claimed gear_ratios do not match authoritative specification")
        return flags
