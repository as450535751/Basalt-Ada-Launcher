"""Synthetic nvidia-smi rows through the hardware, planning and recommendation APIs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import ada_recommend, api, autostart, engine, gpu_plan
from launcher import planner, planning, probe, quick_plan, settings as cfg, telemetry
from tools import test_planning as sample


def row(used, index=1, total="16384", *, diagnostic=False):
    tail = "8.9, 600.00, 50, 0" if diagnostic else "0, 50, 41.2, 320, 900, 30, 8.9"
    return f"{index}, NVIDIA GeForce RTX 4080 SUPER, {total}, {used}, {tail}"


def cards(*rows):
    with patch.object(telemetry, "_run", return_value=(0, "\n".join(rows))):
        return telemetry._gpu()


def estimate(gpu, info=sample.MUSE):
    return quick_plan.estimate(info, {"max-context": 131072, "kv": "nvfp4"}, gpu, sample.RAM)


class Samples(unittest.TestCase):
    def assert_unknown(self, gpu):
        for info in (sample.MUSE, sample.QWEN):
            plan = estimate(gpu, info)
            self.assertEqual(plan["status"], "unknown")
            self.assertFalse(plan["cards"])
            self.assertIsNone(plan["host"])
            self.assertIn("显存", plan["reason"])
            self.assertIsNone(ada_recommend.suggest(info, gpu, sample.ENGINE, {}))

    def test_na_is_not_16384_mib_free(self):
        gpu, = cards(row("N/A"))
        plan = estimate(gpu)
        self.assertNotEqual([c["free"] // sample.MIB for c in plan["cards"]], [16384])
        self.assert_unknown(gpu)

    def test_unreadable_used_does_not_drop_other_metrics_or_cards(self):
        for bad in ("", "  ", "N/A", "[Not Supported]", "bad", "NaN", "inf", "-Inf",
                    "1e999", "1e-999", "-1", "0.5", "-0.1", "3.1", "16385", "1_000"):
            with self.subTest(bad=bad):
                a, b = cards(row(bad), row(1024, index=4))
                json.dumps([a, b], allow_nan=False)
                self.assertEqual((a["index"], a["vram_total_mib"], a["temp_c"], a["compute"]),
                                 (1, 16384, 50, "8.9"))
                self.assertIsNone(a["vram_used_mib"])
                self.assert_unknown(a)
                self.assertEqual(estimate(b)["cards"][0]["free"], 15360 * sample.MIB)

    def test_unknown_capacity_never_yields_a_budget(self):
        for bad in ("", "N/A", "0", "NaN", "inf", "-1", "16384.9", "9" * 90):
            with self.subTest(total=bad):
                gpu, = cards(row(0, total=bad))
                self.assertIsNone(gpu["vram_total_mib"])
                self.assert_unknown(gpu)

    def test_lost_column_cannot_shift_idle_utilization_into_usage(self):
        missing = row("N/A").replace(", N/A", "")
        truncated = "3, Demo, 16384"
        rows = cards("driver warning", missing, truncated, row(2048, index=4))
        self.assertEqual([(g["index"], g["vram_used_mib"]) for g in rows],
                         [(1, None), (3, None), (4, 2048)])
        for gpu in rows[:2]:
            self.assert_unknown(gpu)
        with patch.object(telemetry, "_run", return_value=(1, row(0))):
            self.assertEqual(telemetry._gpu(), [])

    def test_legacy_row_without_compute_capability(self):
        for text, used in (("0", 0), ("2048", 2048), ("N/A", None)):
            gpu, = cards(row(text).rsplit(",", 1)[0])
            self.assertEqual((gpu["compute"], gpu["vram_used_mib"], gpu["fan_pct"]), ("", used, 30))

    def test_bad_auxiliary_metrics_do_not_invalidate_real_usage(self):
        gpu, = cards(row(512).replace("41.2, 320, 900", "NaN, inf, -inf"))
        json.dumps(gpu, allow_nan=False)
        self.assertEqual(estimate(gpu)["cards"][0]["free"], 15872 * sample.MIB)

    def test_zero_normal_and_full(self):
        for text, used in (("0", 0), (" 0.00 ", 0), ("2048.0", 2048), ("16384", 16384)):
            with self.subTest(text=text):
                gpu, = cards(row(text))
                self.assertEqual(gpu["vram_used_mib"], used)
                for info in (sample.MUSE, sample.QWEN):
                    plan = estimate(gpu, info)
                    self.assertEqual(plan["status"], "estimate")
                    card, = plan["cards"]
                    self.assertEqual(card["free"], (16384 - used) * sample.MIB)
                    self.assertEqual(card["headroom"], card["free"] - card["used"] - card["reserve"])
                if not used:
                    self.assertTrue(ada_recommend.suggest(sample.QWEN, gpu, sample.ENGINE, {}))

    def test_missing_or_malformed_snapshot_not_coerced(self):
        for key in ("vram_used_mib", "vram_total_mib"):
            gpu = dict(sample.GPU)
            del gpu[key]
            self.assert_unknown(gpu)
            for bad in (None, "", "0", False, 0.0, -1, 2**64, float("nan"), float("inf")):
                with self.subTest(key=key, bad=bad):
                    self.assert_unknown(dict(gpu, **{key: bad}))

    def test_probe_keeps_physical_indices_and_real_zero(self):
        for bad in ("", "N/A", "-1", "Inf", "0.5", "16385", None):
            with self.subTest(bad=bad):
                lines = [row(bad, diagnostic=True), row(0, index=4, diagnostic=True)]
                if bad is None:
                    lines[0] = lines[0].replace(", None", "")
                with patch.object(probe, "_run", return_value=(0, "\n".join(lines))):
                    result = probe.gpu_list()
                self.assertEqual([(g["index"], g["vram_used_mib"]) for g in result], [(1, None), (4, 0)])


class Consumers(unittest.TestCase):
    def mock(self, obj, name, **kwargs):
        return self.enterContext(patch.object(obj, name, **kwargs))

    def setUp(self):
        self.enterContext(patch.dict(os.environ, CUDA_VISIBLE_DEVICES=""))
        self.mock(subprocess, "Popen", side_effect=AssertionError("unexpected process"))
        self.model = "pack.basalt"
        self.settings = dict(cfg.DEFAULTS, last_model=self.model, model_profiles={}, gpu="1",
                             engine_dir="fixture", spec=0, kv="nvfp4", ple_io="direct")
        self.mock(cfg, "load", return_value=self.settings)
        self.save = self.mock(cfg, "save")
        self.mock(cfg, "resolve_engine_dir", return_value=Path("fixture"))
        self.mock(planning, "_stamp", return_value=None)
        self.hw = dict(gpus=cards(row("N/A"), row(0, 4)), memory=sample.RAM)
        self.mock(telemetry, "snapshot", return_value=self.hw)
        self.mock(planning.engines, "active_engine", return_value=sample.ENGINE)
        self.mock(planning.packinfo, "load", return_value=dict(sample.QWEN, path=self.model))
        self.mock(gpu_plan, "supported", return_value=True)
        self.mock(planning.pyenv, "effective", return_value="fixture")
        self.native = self.mock(gpu_plan, "run", return_value=dict(status="fits", cards=[{}]))
        self.service = planning.Planning()

    def post(self, action, **kwargs):
        return self.service.post(action, dict(model=self.model, **kwargs), local=True)

    def get(self, path):
        handler = object.__new__(api.Handler)
        handler._json = Mock()
        handler._require_auth = lambda: True
        handler._resolve_path = lambda p: (p, "")
        handler.path = path
        handler.do_GET()
        return handler._json.call_args.args[0]

    def test_unknown_selected_no_estimate_preflight_or_preview(self):
        for action in ("quick", "native"):
            plan = self.post(action, manual=True)["plan"]
            self.assertEqual(plan["status"], "unknown")
            self.assertFalse(plan["cards"])
            self.assertIn("显存", plan["reason"])
        preview = self.post("preview")
        self.assertFalse(preview.get("proposal"))
        self.assertIn("显存", preview.get("error") or preview.get("message", ""))
        self.native.assert_not_called()
        self.save.assert_not_called()

    def test_zero_then_unknown_rejects_confirmation_and_expires_native(self):
        g = self.hw["gpus"][0]
        g["vram_used_mib"] = 0
        rev = self.post("preview")["revision"]
        g["vram_used_mib"] = None
        self.assertFalse(self.post("apply", confirmed=True, revision=rev)["ok"])
        self.save.assert_not_called()
        self.assertIsNone(self.service.changes.pending)
        g["vram_used_mib"] = 0
        self.assertFalse(self.post("apply", confirmed=True, revision=rev)["ok"])
        self.save.assert_not_called()
        for bad in (None, False, 0.0):
            with self.subTest(bad=bad):
                g["vram_used_mib"] = 0
                def lose_reading(*args, **kwargs):
                    g["vram_used_mib"] = bad
                    return dict(status="fits")
                self.native.side_effect = lose_reading
                result = self.post("native", manual=True)["plan"]
                self.assertEqual(result["status"], "expired")
                self.assertFalse(result["cards"])

    def test_recovery_allows_new_preview_and_undo_does_not_need_a_budget(self):
        g = self.hw["gpus"][0]
        self.assertIsNone(self.post("preview")["proposal"])
        g["vram_used_mib"] = 0
        rev = self.post("preview")["revision"]
        self.save.side_effect = self.settings.update
        self.assertTrue(self.post("apply", confirmed=True, revision=rev)["ok"])
        g["vram_used_mib"] = None
        self.assertTrue(self.post("undo", confirmed=True, revision=rev)["ok"])
        self.assertEqual(self.save.call_count, 2)
        self.assertFalse(self.settings["model_profiles"])

    def test_multi_device_descriptions_have_no_free_budget_or_success(self):
        for mode in ("peer", "split", "pool"):
            with self.subTest(mode=mode):
                self.settings.update(gpu="4,1", gpu_mode=mode)
                plan = self.post("quick")["plan"]
                self.assertEqual(plan["status"], "unknown")
                self.assertEqual([card["physical"] for card in plan["cards"]], [4, 1])
                for card in plan["cards"]:
                    self.assertNotIn("free", card)
                    self.assertIsNone(card["used_gib"])
                self.assertFalse(self.post("preview")["ok"])
        self.native.assert_not_called()
        self.save.assert_not_called()

    def test_unknown_peer_does_not_poison_healthy_remapped_selection(self):
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES="1,4"):
            plan = self.post("quick")["plan"]
            self.assertEqual(plan["status"], "estimate")
            self.assertEqual(plan["cards"][0]["index"], 4)
            self.assertTrue(self.post("preview")["proposal"])
            view = self.get("/api/hw")
            self.assertEqual([d["physical"] for d in view["gpu_view"]["devices"]], [1, 4])
            self.assertIsNone(view["gpus"][0]["vram_used_mib"])
            self.assertEqual(view["gpus"][1]["vram_used_mib"], 0)

    def test_legacy_plan_requires_every_selected_measurement(self):
        self.mock(planner, "_engine_state", return_value=(False, ""))
        self.mock(planner, "_engine_ram_gib", return_value=0)
        self.mock(planner, "_engine_vram_mib", return_value=0)
        self.mock(planner, "_leftover_engines", return_value=0)
        self.mock(engine.manager, "status", return_value={"running": False})
        for settings in (dict(gpu="1"), dict(gpu="4,1", gpu_mode="peer"), dict(gpu="all", gpu_mode="split")):
            with self.subTest(settings=settings):
                plan = planner.plan(settings, self.model)
                self.assertFalse(plan["ok"])
                self.assertEqual(plan["kind"], "unknown")
                self.assertNotIn("tiers", plan)
                self.assertNotIn("verdict", plan)
        self.assertTrue(planner.plan(dict(gpu="4"), self.model)["ok"])

    def test_legacy_recommend_skips_unknown_only(self):
        recommend = self.mock(api.recommend, "suggest", return_value={"fixture": True})
        self.assertIsNone(self.get("/api/recommend?gpu=1")["preset"])
        recommend.assert_not_called()
        self.assertTrue(self.get("/api/recommend?gpu=4")["preset"])
        recommend.assert_called_once()

    def test_diagnostics_dont_sum_partial_readings(self):
        self.mock(probe, "gpu_list", return_value=[dict(g, driver="600") for g in self.hw["gpus"]])
        self.mock(probe, "memory_info", return_value=sample.RAM)
        self.mock(probe, "cpu_name", return_value="fixture")
        self.mock(probe.pyenv, "resolve", return_value=dict(path="", deps_ok=False, missing="fixture"))
        self.mock(probe.pyenv, "requirements", return_value=("", {}))
        self.mock(probe, "cuda_info", return_value={})
        self.mock(probe, "cuda_check", return_value=dict(status="info", key="cuda"))
        self.mock(autostart, "enabled", return_value=False)
        self.mock(engine.manager, "status", return_value=dict(
            port=8090, running=False, loaded=False, host="", phase="idle", online=False,
            panel=dict(available=False, note=""), error=""))
        for settings in (dict(gpu="1"), dict(gpu="4,1", gpu_mode="peer"), dict(gpu="4")):
            items = probe.detect(settings)["items"]
            detail = next(item["detail"] for item in items if item["key"] == "memory")
            self.assertIn("16.0 GiB" if settings["gpu"] == "4" else "未知", detail)


if __name__ == "__main__":
    unittest.main()
