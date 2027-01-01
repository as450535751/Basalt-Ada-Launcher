"""Offline multi-GPU integration tests; all hardware, model and process inputs are fixtures."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from itertools import permutations
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, autostart, engine, gpu_policy as gpu, planner, probe, profiles, settings as cfg


def cards(count=2, compute="8.9"):
    return [dict(index=i, name=f"Demo {i}", vram_total_mib=(8 + 8 * i) * 1024, vram_used_mib=384,
                 compute=compute, driver="600.0", temp_c=30) for i in range(count)]


def proof(path):
    return gpu.TensorSupport(path, "fixture-build", "qwen4-35b-a3b", True, True)


class Offline(unittest.TestCase):
    def mock(self, obj, attr, *args, **kwargs):
        p = patch.object(obj, attr, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        env = patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        self.mock(api, "_MACHINE_CACHE", {"data": None, "t": 0})
        self.rows = cards()
        self.model = "fictional.basalt"


class Selection(Offline):
    def test_config_forms(self):
        for value in ("1,0", "01, 00", [1, 0]):
            p = gpu.resolve(dict(gpu=value, gpu_mode="split", gpu_share=[3, 1]), self.rows)
            self.assertEqual(p.entry(), {"gpu": "1,0", "gpu-mode": "split", "gpu-share": "3,1", "max-running": 1})
            self.assertEqual([g["index"] for g in p.cards], [1, 0])
            self.assertEqual(p.describe()[0]["role_label"], "主卡 · 份额 3")

    def test_single_card_and_default(self):
        for value in (1, "1", [1]):
            p = gpu.resolve({"gpu": value}, self.rows)
            self.assertEqual(p.entry(), {"gpu": "1", "max-running": 1})
        self.assertEqual(gpu.resolve({}, self.rows).entry(), {"gpu": "0", "max-running": 1})
        for mode in gpu.MODES:
            with self.assertRaisesRegex(gpu.GpuError, "单卡"):
                gpu.resolve(dict(gpu="0", gpu_mode=mode), self.rows)
        with self.assertRaisesRegex(gpu.GpuError, "单卡"):
            gpu.resolve(dict(gpu=0, gpu_share="1"), self.rows)

    def test_all_is_dynamic(self):
        p = gpu.resolve(dict(gpu="all", gpu_mode="split"), self.rows[::-1])
        self.assertEqual(p.entry()["gpu"], "all")
        self.assertEqual([g["index"] for g in p.cards], [0, 1])
        self.assertEqual(gpu.resolve(dict(gpu="all"), cards(1)).entry(), {"gpu": "all", "max-running": 1})
        for fields in (dict(gpu_mode="split", gpu_share="1,2,3"), dict(gpu_mode="pool", max_running="4,2,3"), {}):
            with self.assertRaises(gpu.GpuError):
                gpu.resolve(dict(gpu="all", **fields), self.rows)

    def test_all_permutations_of_three_devices(self):
        rows = cards(3)
        for mask in permutations(range(3)):
            os.environ["CUDA_VISIBLE_DEVICES"] = ",".join(map(str, mask))
            for size in (1, 2, 3):
                for ids in permutations(range(3), size):
                    p = gpu.resolve(dict(gpu=list(ids), gpu_mode="peer" if size > 1 else ""), rows)
                    self.assertEqual([c["physical"] for c in p.describe()], [mask[i] for i in ids])
                    self.assertEqual([c["index"] for c in p.describe()], list(ids))
                    self.assertEqual(p.entry()["gpu"], ",".join(map(str, ids)))
                    self.assertEqual([x["primary"] for x in p.describe()], [True] + [False] * (size - 1))
        self.assertEqual(rows, cards(3))

    def test_mask_applied_once(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "2,0"
        rows = cards(3)
        self.assertEqual(gpu.device_view(rows)["devices"], [{"id": 0, "physical": 2}, {"id": 1, "physical": 0}])
        self.assertEqual([g["index"] for g in gpu.select(rows, "all")], [2, 0])
        self.assertEqual([g["index"] for g in planner._select_gpus(rows, [1, 0])], [0, 2])
        selected = probe.selected_gpus({"gpu": "1,0"}, rows)
        self.assertEqual(selected[0]["index"], 0)
        self.assertIn("主卡 GPU 1（物理 GPU 0）", probe.gpu_check(selected, True)["detail"])
        with self.assertRaisesRegex(gpu.GpuError, "不可用"):
            gpu.select(rows, "2")

    def test_unknown_mask_and_devices(self):
        for value in ("-1", "0,0", "0,8", "GPU-fiction", "1,"):
            os.environ["CUDA_VISIBLE_DEVICES"] = value
            with self.assertRaisesRegex(gpu.GpuError, "CUDA_VISIBLE_DEVICES"):
                gpu.select(self.rows, "0")
            self.assertFalse(gpu.device_view(self.rows)["devices"])
        for rows in ([], [{"index": True}], [{"index": -1}], [{"index": 0}, {"index": 0}]):
            with self.assertRaises(gpu.GpuError):
                gpu.select(rows, "all")

    def test_malformed_or_missing_card_never_falls_back(self):
        for spec in ("1,1", [1, 1], "01,1", "0,2", 3, "0,1,", "auto", "", -1, None,
                     "0,,1", [], ["0", "1"], [0, False], [0, 1.5], True, "２", "x"):
            with self.subTest(spec=spec), self.assertRaises(gpu.GpuError):
                gpu.select(self.rows, spec)
        for mode in ("", "other", "auto", None, []):
            with self.assertRaisesRegex(gpu.GpuError, "gpu-mode"):
                gpu.resolve(dict(gpu="0,1", gpu_mode=mode), self.rows)

    def test_share_values_and_count(self):
        for mode in ("peer", "split"):
            cfg = dict(gpu=[1, 0], gpu_mode=mode)
            for shares, text in (([9.1, 3.7], "9.1,3.7"), ("3.00, 1.5", "3.00,1.5"), ([0.00001, 1], "0.00001,1")):
                self.assertEqual(gpu.resolve(dict(cfg, gpu_share=shares), self.rows).share, text)
            for bad in (True, [], [True, 1], [1, None], [1, float("nan")], "0,2", "1",
                        "NaN,2", "inf,1", "-3,1", "1,,2", "1,2,3", "1,2e9999"):
                with self.subTest(bad=bad), self.assertRaisesRegex(gpu.GpuError, "gpu-share"):
                    gpu.resolve(dict(cfg, gpu_share=bad), self.rows)

    def test_pool_slots(self):
        cfg = dict(gpu=[1, 0], gpu_mode="pool")
        for value, slots in ((64, [64, 64]), ("4, 2", [4, 2]), ("1,64", [1, 64])):
            p = gpu.resolve(dict(cfg, max_running=value), self.rows)
            self.assertEqual(p.slots(), slots)
            self.assertEqual([c["max_running"] for c in p.describe()], slots)
        for bad in ("1,0", "1,65", 0, True, "1,,2", "1,2,3", [1, 2], "1.5,2", -1, "1,", 65):
            with self.subTest(bad=bad), self.assertRaisesRegex(gpu.GpuError, "max-running"):
                gpu.resolve(dict(cfg, max_running=bad), self.rows)
        with self.assertRaisesRegex(gpu.GpuError, "gpu-share"):
            gpu.resolve(dict(cfg, gpu_share="1,1"), self.rows)
        with self.assertRaisesRegex(gpu.GpuError, "pool"):
            gpu.resolve(dict(gpu=[1, 0], gpu_mode="peer", max_running="4,2"), self.rows)

    def test_pool_single_replica_inputs(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "1,0"
        p = gpu.resolve(dict(gpu=[1, 0], gpu_mode="pool", max_running="4,2"), self.rows)
        entry = {**p.entry(), "model": self.model, "kv": "int8", "max-context": 4096}
        before = deepcopy(entry)
        expected = [{"model": self.model, "gpu": str(i), "max-running": slots, "kv": "int8",
                     "max-context": 4096} for i, slots in ((1, 4), (0, 2))]
        self.assertEqual(p.replicas(entry), expected)
        self.assertEqual(entry, before)

    def test_non_ada_secondary_is_not_assumed_ampere(self):
        rows = [self.rows[0], dict(self.rows[1], compute="12.0")]
        result = probe.gpu_check(rows, True)
        self.assertEqual(result["status"], "warn")
        self.assertNotIn("Ampere", result["hint"])


class Tensor(Offline):
    def setUp(self):
        super().setUp()
        self.rows = cards(compute="12.0")
        self.settings = dict(cfg.DEFAULTS, gpu=[1, 0], gpu_mode="tensor", vision="off", engine_dir="fixture-build",
                             last_model=self.model, _tensor_support=proof(self.model))

    def test_supported_pair(self):
        public = api.public_settings(self.settings, gpus=self.rows)
        self.assertNotIn("_tensor_support", public)
        self.assertTrue(public["tensor_status"]["ok"])
        self.assertEqual(public["preview"]["models"][0]["gpu-mode"], "tensor")
        self.assertEqual(public["preview"]["models"][0]["gpu"], "1,0")

    def test_stale_incomplete_and_untrusted_evidence(self):
        original = proof(self.model)
        for support in (None, True, vars(original), replace(original, family="muse"),
                        replace(original, build_verified=False), replace(original, pack_verified=False),
                        replace(original, model_path="other.basalt"), replace(original, engine_dir="other")):
            settings = dict(self.settings, _tensor_support=support)
            with self.assertRaisesRegex(gpu.GpuError, "tensor"):
                engine.manager.config_payload(settings, self.model, gpus=self.rows)
            public = api.public_settings(settings, gpus=self.rows)
            self.assertEqual(public["gpu_mode"], "tensor")
            self.assertIsNone(public["preview"])
            self.assertIn("tensor", public["gpu_error"])

    def test_wrong_count_arch_or_weights(self):
        for settings, rows in ((self.settings, cards()), (dict(self.settings, gpu="all"), cards(3)),
                               (dict(self.settings, gpu_share="3,1"), self.rows), (self.settings, None)):
            with self.assertRaises(gpu.GpuError):
                gpu.resolve(settings, rows, self.model)

    def test_mistral_constraints(self):
        settings = dict(self.settings, _tensor_support=replace(proof(self.model), family="mistral5-nano"))
        self.assertEqual(gpu.resolve(settings, self.rows, self.model).mode, "tensor")
        for override in (dict(max_running=2), dict(vision="dynamic"), dict(kv_pool="full")):
            with self.assertRaisesRegex(gpu.GpuError, "Mistral"):
                gpu.resolve({**settings, **override}, self.rows, self.model)


class Profiles(Offline):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name, path in {"APP_DIR": root, "DATA_DIR": root, "LOG_DIR": root, "RUN_DIR": root,
                           "MODELS_FILE": root / "models.json", "SETTINGS_FILE": root / "settings.json"}.items():
            self.mock(cfg, name, path)
        self.paths = [str(root / f"demo-{i}.basalt") for i in range(3)]
        for path in self.paths:
            Path(path).touch()
        cfg.save_models([{"path": path} for path in self.paths])
        self.config = root / "configs" / "basalt.json"
        cfg._write_json(cfg.SETTINGS_FILE, {"engine_dir": str(root), "last_model": self.paths[0]})
        self.deploy([{"gpu": [1, 0], "gpu-mode": "split", "gpu-share": [3, 1]},
                     {"gpu": "1,0", "gpu-mode": "pool", "max-running": "4,2"},
                     {"gpu": 1}])

    def deploy(self, entries, common=None):
        data = {"version": 2, "engine": common or {},
                "models": [dict(row, model=f"../demo-{i}.basalt") for i, row in enumerate(entries)]}
        cfg._write_json(self.config, data)

    def entry(self, settings):
        public = api.public_settings(settings, gpus=self.rows)
        path = public["last_model"]
        saved = engine.manager.build_config(profiles.select(settings), path, gpus=self.rows)
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), public["preview"])
        return public["preview"]["models"][0]

    def test_switch_save_reload_reset(self):
        original = self.config.read_bytes()
        settings = cfg.load()
        first = self.entry(settings)
        self.assertEqual((first["gpu"], first["gpu-mode"], first["gpu-share"]), ("1,0", "split", "3,1"))
        profiles.update(settings, dict(gpu="0,1", gpu_share="1,3"), 8799, gpus=self.rows)
        profiles.update(settings, {"last_model": self.paths[1]}, 8799)
        second = self.entry(settings)
        self.assertEqual((second["gpu"], second["gpu-mode"], second["max-running"]), ("1,0", "pool", "4,2"))
        self.assertNotIn("gpu-share", second)
        profiles.update(settings, dict(max_running="6,3"), 8799, gpus=self.rows)
        profiles.update(settings, {"last_model": self.paths[2]}, 8799)
        single = self.entry(settings)
        self.assertEqual(single["gpu"], "1")
        self.assertEqual(single["max-running"], 1)
        self.assertNotIn("gpu-mode", single)
        self.assertNotIn("gpu-share", single)
        cfg.save(settings)
        settings = cfg.load()
        profiles.update(settings, {"last_model": self.paths[1]}, 8799)
        self.assertEqual(self.entry(settings)["max-running"], "6,3")
        profiles.update(settings, {"last_model": self.paths[0]}, 8799)
        self.assertEqual(self.entry(settings)["gpu-share"], "1,3")
        self.assertEqual(self.entry(settings)["gpu"], "0,1")
        profiles.update(settings, {}, 8799, reset=True)
        self.assertEqual(self.entry(settings), first)
        self.assertEqual(self.config.read_bytes(), original)

    def test_common_and_item_precedence(self):
        self.deploy([{"gpu_mode": "peer", "gpu_share": [0.5, 1], "max_running": 3}],
                    {"gpu": [1, 0], "gpu-mode": "split", "gpu-share": [1, 2], "max-running": 6})
        entry = self.entry(cfg.load())
        self.assertEqual((entry["gpu-mode"], entry["gpu-share"], entry["max-running"]), ("peer", "0.5,1", 3))

    def test_tensor_preserved_but_not_startable(self):
        self.deploy([{"gpu": [1, 0], "gpu-mode": "tensor"}])
        settings = cfg.load()
        cfg.save(settings)
        public = api.public_settings(cfg.load(), gpus=self.rows)
        self.assertIsNone(public["preview"])
        self.assertIn("tensor", public["gpu_error"])
        self.assertEqual((public["gpu"], public["gpu_mode"]), ("1,0", "tensor"))
        state = dict(model_path="", running=False, external=False, model="")
        self.assertTrue(api.display_meta(settings, state)["alias"])
        profiles.update(settings, {"gpu_mode": "split"}, 8799, gpus=self.rows)
        self.assertEqual(self.entry(settings)["gpu-mode"], "split")

    def test_invalid_import_is_blocked_and_repairable(self):
        for field, value, repaired in (("gpu", [1, 1], "1,0"), ("gpu-mode", "future", "split"),
                                       ("gpu-share", [0, 1], "3,1"), ("max-running", 0, 2)):
            self.deploy([{"gpu": [1, 0], "gpu-mode": "split", field: value}])
            settings = cfg.load()
            public = api.public_settings(settings, gpus=self.rows)
            self.assertTrue(public["gpu_error"])
            self.assertIn(field.replace("-", "_"), public["gpu_errors"])
            self.assertIsNone(public["preview"])
            profiles.update(settings, {field.replace("-", "_"): repaired}, 8799, gpus=self.rows)
            self.assertEqual(self.entry(settings)[field], repaired)
            profiles.update(settings, {}, 8799, reset=True)
            self.assertIsNone(api.public_settings(settings, gpus=self.rows)["preview"])

    def test_conflicting_names_and_extra_arguments(self):
        self.deploy([{"gpu": [1, 0], "gpu-mode": "split", "gpu_mode": "peer"}])
        self.assertIn("重复", api.public_settings(cfg.load(), gpus=self.rows)["gpu_error"])
        for text in ("--gpu-share 1,3", "--gpu_share=1,3", "--gpu-mode pool", "--gpu 0", "--max-running 1"):
            with self.assertRaises(ValueError):
                profiles.extra_tokens(text)

    def test_reject_update_atomically(self):
        settings = cfg.load()
        for changes in (dict(gpu_mode="pool"), dict(gpu="0,2"), dict(gpu="1"), dict(max_running="4,2")):
            before = deepcopy(settings)
            with self.assertRaises(gpu.GpuError):
                profiles.update(settings, dict(changes, port=8888), 8799, gpus=self.rows)
            self.assertEqual(settings, before)

    def test_invalid_restart_keeps_running_process(self):
        mgr = engine.EngineManager()
        self.mock(mgr, "running", return_value=True)
        stop = self.mock(mgr, "stop")
        self.mock(cfg, "engine_ready", return_value=(True, ""))
        self.mock(probe, "gpu_list", return_value=cards(1))
        for entry in ({"gpu": "1,0", "gpu-mode": "split"}, {"gpu": "0,0", "gpu-mode": "peer"},
                      {"gpu": "all", "gpu-mode": "pool"}, {"gpu": "0,1", "gpu-mode": "tensor"}):
            self.deploy([entry])
            settings = cfg.load()
            revision = api.public_settings(settings)["profile_review"]["revision"]
            ok, error = mgr.start(settings, self.paths[0], restart=True, instance=mgr._instance,
                                  confirmed_revision=revision)
            self.assertFalse(ok)
            self.assertIn("启动参数错误", error)
            stop.assert_not_called()

    def test_start_uses_preview_payload(self):
        mgr = engine.EngineManager()
        self.mock(cfg, "engine_ready", return_value=(True, ""))
        self.mock(probe, "gpu_list", return_value=self.rows)
        self.mock(engine, "port_free", return_value=True)
        self.mock(engine.pyenv, "effective", return_value="fixture-python")
        check = self.mock(mgr, "_check_config", return_value="")
        popen = self.mock(engine.subprocess, "Popen")
        self.mock(engine.threading, "Thread")
        settings = cfg.load()
        profiles.update(settings, {"last_model": self.paths[1]}, 8799)
        view = api.public_settings(settings, gpus=self.rows)
        preview = view["preview"]
        self.assertTrue(mgr.start(settings, self.paths[1], confirmed_revision=view["profile_review"]["revision"])[0])
        check.assert_called_once()
        cmd = popen.call_args.args[0]
        config_path = Path(cmd[cmd.index("--config") + 1])
        self.assertEqual(json.loads(config_path.read_text(encoding="utf-8")), preview)
        self.assertEqual(mgr.active_config, preview)


class Planning(Offline):
    def setUp(self):
        super().setUp()
        self.snapshot = dict(gpus=self.rows, memory={"total": 32 * 2**30, "available": 20 * 2**30})
        self.mock(planner.telemetry, "snapshot", return_value=self.snapshot)
        self.load = self.mock(planner.packinfo, "load", return_value=dict(
            path=self.model, ok=True, name="Demo", size_gib=24, fixed_gib=6, experts_gib=16, file_gib=2,
            meta={}, arch={"experts": 64, "layers": 4, "kv_heads": 2, "value_len": 64}))
        self.mock(planner, "_engine_state", return_value=(False, ""))
        self.mock(planner, "_engine_ram_gib", return_value=0)
        self.mock(planner, "_engine_vram_mib", return_value=0)
        self.mock(planner, "_leftover_engines", return_value=0)
        self.mock(engine.manager, "status", return_value={"running": False})

    def test_pool_never_adds_vram_or_uses_peer(self):
        plan = planner.plan(dict(gpu=[1, 0], gpu_mode="pool", max_running="4,2"), self.model)
        self.assertEqual(plan["kind"], "unknown")
        self.assertNotIn("tiers", plan)
        self.assertNotIn("vram_total_mib", plan["hw"])
        self.assertEqual([(c["index"], c["role"], c["max_running"], c["total_gib"], c["used_gib"])
                          for c in plan["cards"]], [(1, "replica", 4, 16, None), (0, "replica", 2, 8, None)])
        self.load.assert_not_called()

    def test_remapped_single_and_multi(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "1,0"
        for values, expected in ((dict(gpu="0"), [1]), (dict(gpu=[1, 0], gpu_mode="peer"), [0, 1]),
                                 (dict(gpu="all", gpu_mode="split"), [1, 0])):
            plan = planner.plan(values, self.model)
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["cards"][0]["primary"])
            self.assertIn("主卡", plan["cards"][0]["role_label"])
            self.assertEqual([c["physical"] for c in plan["cards"]], expected)
            if values.get("gpu_mode") == "peer":
                self.assertEqual(plan["verdict"]["level"], "fail")
                self.assertIn("主卡", plan["verdict"]["title"])

    def test_overrides_keep_order_and_share(self):
        plan = planner.plan({"gpu": "0"}, self.model, dict(gpu="1,0", gpu_mode="split", gpu_share="3,1"))
        self.assertEqual(plan["kind"], "unknown")
        self.assertEqual([(c["index"], c["share"]) for c in plan["cards"]], [(1, "3"), (0, "1")])
        self.assertEqual(plan["knobs"]["gpu_share"], "3,1")

    def test_unknown_and_invalid(self):
        for gpu_id in ("2", "0,2", [1, 1]):
            plan = planner.plan(dict(gpu=gpu_id), self.model)
            self.assertEqual(plan["kind"], "invalid")
            self.assertTrue(plan["error"])
        self.snapshot["gpus"] = []
        self.assertEqual(planner.plan(dict(gpu="0"), self.model)["kind"], "invalid")
        self.load.assert_not_called()

    def test_diagnostics_use_replica_rule(self):
        self.mock(probe, "gpu_list", return_value=self.rows)
        self.mock(probe, "memory_info", return_value=self.snapshot["memory"])
        self.mock(probe.engines, "active_engine", return_value={"source": "ada"})
        self.mock(probe.pyenv, "resolve", return_value={"path": "", "deps_ok": False, "missing": "fixture"})
        self.mock(probe.pyenv, "requirements", return_value=("", {}))
        self.mock(probe, "cuda_info", return_value={})
        self.mock(probe, "cuda_check", return_value={"status": "info", "key": "cuda"})
        self.mock(autostart, "enabled", return_value=False)
        self.mock(cfg, "resolve_engine_dir", return_value=Path("fixture-engine"))
        engine.manager.status.return_value = dict(port=8090, running=False, host="", phase="idle", online=False,
                                                  panel=dict(available=False, note=""), error="")
        verdict = self.mock(probe, "memory_verdict")
        result = probe.detect(dict(gpu="1,0", gpu_mode="pool", max_running="4,2"))
        memory = next(row for row in result["items"] if row["key"] == "memory")
        self.assertIn("完整副本", memory["detail"])
        self.assertEqual(memory["status"], "info")
        verdict.assert_not_called()

    def test_hw_api_and_plan_endpoint(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "1,0"
        self.mock(cfg, "load", return_value={"gpu": "0"})
        handler = object.__new__(api.Handler)
        handler._json = Mock()
        handler._require_auth = lambda: True
        handler._resolve_path = lambda path: (path, "")
        handler.path = "/api/hw"
        handler.do_GET()
        view = handler._json.call_args.args[0]["gpu_view"]
        self.assertEqual(view["devices"][0], {"id": 0, "physical": 1})
        handler.path = "/api/plan?model=demo.basalt&gpu=1,0&gpu_mode=split&gpu_share=3,1"
        handler.do_GET()
        plan = handler._json.call_args.args[0]["plan"]
        self.assertEqual(plan["knobs"]["gpu_share"], "3,1")
        self.assertEqual(plan["cards"][0]["physical"], 0)
        handler.path = "/api/recommend?model=demo.basalt&gpu=1,0"
        handler.do_GET()
        self.assertIsNone(handler._json.call_args.args[0]["preset"])


if __name__ == "__main__":
    unittest.main()
