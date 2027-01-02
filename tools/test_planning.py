"""Offline Ada planning regression. No installed engine, hardware, service or deployment required."""
import copy
from email.message import Message
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import ada_recommend, engine, engines, gpu_plan as gp, packinfo
from launcher import planning, profiles, pyenv, quick_plan as qp, settings as cfg, telemetry

MIB, GIB = gp.MIB, qp.GIB
REAL_SAVE = cfg.save
GPU = dict(index=1, name="NVIDIA GeForce RTX 4080 SUPER", compute="8.9",
           vram_total_mib=16376, vram_used_mib=2048)
RAM = dict(total=48 * GIB, available=27 * GIB)
ENGINE = dict(version="0.12.0-ada.3", valid=True, reported="v0.12.0", source="ada")
MUSE = dict(ok=True, arch=dict(arch="museglimmer", experts=0), name="renamed",
            size_gib=13.86, file_gib=13.85, meta=dict(name="MuseGlimmer-1.5-30B"))
QWEN = dict(ok=True, arch=dict(arch="qwen4exp", layers=40, experts=256), name="qwen4-35b",
            size_gib=32.02, file_gib=10.7, experts_gib=17, fixed_gib=3,
            sections=[dict(name="dflash2", gib=0.35)], meta=dict(expert_format="nvfp4"))


def config(model="pack.basalt", **fields):
    entry = {"model": model, "gpu": "1", "kv": "nvfp4", "max-context": 131072,
             "max-running": 1, "vision": "dynamic", "alias": "local", "fit-max-tokens": False}
    return dict(version=2, models=[entry], engine=fields, server=dict(port=9999))


def response(verdict="fits", **changes):
    card = dict(device=0, visible=1, total=16376 * MIB, free=14000 * MIB, used=13600 * MIB, reserve=256 * MIB)
    memory = dict(verdict=verdict, cards=[card], kv="nvfp4", context=131072,
                  host=dict(total=22 * GIB, available=27 * GIB, ple=0))
    memory.update(changes)
    return dict(cards=[dict(smi=1)], memory=memory)


class PlanArguments(unittest.TestCase):
    def command(self, payload):
        return gp.command(Path("demo"), Path("demo python.exe"), "pack.basalt", payload)

    def test_muse_host_auto_and_zero(self):
        for value in ("host", "auto", 0):
            with self.subTest(value=value):
                payload = config(kv_resident=value, spec=16, ram_reserve_mib=0,
                                 checkpoint_pool_mib=0, vram_reserve_mib=64, resident_experts=False)
                args = self.command(payload)
                self.assertEqual(args[1:3], ["serve", "--model"])
                self.assertEqual(args.count("--model"), 1)
                self.assertEqual(args.count("--gpu-plan"), 1)
                for k, v in {"kv-resident": value, "spec": 16, "ram-reserve-mib": 0,
                             "checkpoint-pool-mib": 0, "vram-reserve-mib": 64, "vision": "dynamic",
                             "kv": "nvfp4", "max-context": 131072, "gpu": 1, "max-running": 1}.items():
                    self.assertEqual(args[args.index("--" + k) + 1], str(v))
                self.assertFalse({"--config", "--port", "--alias", "--resident-experts", "pool"} & set(args))

    def test_qwen_overrides_and_numeric_vision(self):
        payload = config(kv_resident=32768, spec=16, ple_io="ram", resident_experts=True,
                         expert_cache=0, resident_budget_gib=4)
        payload["models"][0].update({"gpu": [1], "max-running": 2, "kv_pool": "full",
                                     "vision": 0, "spec": 8, "ple-io": "direct"})
        args = self.command(payload)
        for k, v in {"spec": 8, "ple-io": "direct", "vision": 0, "kv-resident": 32768,
                     "expert-cache": 0, "resident-budget-gib": 4, "max-running": 2, "kv-pool": "full"}.items():
            self.assertEqual(args.count("--" + k), 1)
            self.assertEqual(args[args.index("--" + k) + 1], str(v))
        self.assertIn("--resident-experts", args)
        self.assertNotIn("--config", args)

    def test_refuse_pool_multimodel_and_unsupported_flags(self):
        for fields in [{"gpu": "0,1"}, {"gpu-mode": "pool"}, {"gpu-mode": "tensor"},
                       {"gpu": "all"}, {"gpu-share": [2, 1]}, {"max-running": "1,2"},
                       {"model": "other.basalt"}, {"max-running": 0}, {"kv": "--config"},
                       {"kv_pool": False}, {"kv-resident": -1}, {"config": "demo"},
                       {"gpu-plan": True}, {"kv_pool": "full", "kv-pool": 1}, {"spec": True}]:
            with self.subTest(fields=fields), self.assertRaises(gp.Unavailable):
                payload = config()
                payload["models"][0].update(fields)
                self.command(payload)
        multiple = config()
        multiple["models"] *= 2
        with self.assertRaises(gp.Unavailable):
            self.command(multiple)

    def test_pool_counts_and_switch(self):
        for raw, expected in [(True, "on"), ("on", "on"), (12345, "12345"), ("1M", "1M")]:
            args = self.command(config(kv_pool=raw))
            self.assertEqual(args[args.index("--kv-pool") + 1], expected)


class NativeResult(unittest.TestCase):
    def parse(self, data):
        return gp.parse(data, gp.options(config(), "pack.basalt"), 1)

    def test_bytes_and_card_identity(self):
        p = self.parse(response("ram"))
        self.assertEqual(p["status"], "ram")
        self.assertEqual(p["cards"][0]["index"], 1)
        self.assertEqual(p["cards"][0]["headroom"], 144 * MIB)
        self.assertEqual(p["host"], dict(required=22 * GIB, available=27 * GIB, ple=0))

    def test_negative_eight_and_reason(self):
        data = response("no", why="VRAM: need 1970 MiB, available 1962 MiB")
        data["memory"]["cards"][0].update(free=1962*MIB, used=1970*MIB, reserve=0)
        p = self.parse(data)
        self.assertEqual(p["cards"][0]["headroom"], -8 * MIB)
        self.assertEqual(p["status"], "no")
        self.assertIn("1970", p["reason"])

    def test_zero_and_incomplete(self):
        data = response(host=dict(total=0, available=0))
        data["memory"]["cards"][0].update(free=0, used=0, reserve=0)
        self.assertEqual(self.parse(data)["cards"][0]["headroom"], 0)
        for bad in (None, -1, True, "0", 1.5, 2**65):
            data["memory"]["cards"][0]["free"] = bad
            self.assertEqual(self.parse(data)["status"], "unknown")
            self.assertIsNone(self.parse(data)["cards"][0]["headroom"])
        for bad in (None, [], {}, {"total": 0}, {"available": 12}):
            self.assertEqual(self.parse(response(host=bad))["status"], "unknown")

    def test_unknown_and_sanitized(self):
        for data in (None, [], {}, {"memory": None}, {"memory": False}, response("maybe"), response(cards=[])):
            self.assertEqual(self.parse(data)["status"], "unknown")
        p = self.parse(dict(memory=None, memory_reason="unsupported model"))
        self.assertEqual(p["reason"], "unsupported model")
        self.assertFalse(p["cards"])
        for why in ("invalid path demo/missing.basalt", "demo\nline", "credential omitted"):
            self.assertNotIn("demo", str(self.parse(response("no", why=why))))
            self.assertNotIn("omitted", str(self.parse(response("no", why=why))))

    def test_wrong_model_parameters_or_gpu(self):
        wrong_visible = response()
        wrong_visible["memory"]["cards"][0]["visible"] = 2
        for data in (response(context=1), response(kv="fp16"), dict(response(), cards=[dict(smi=0)]), wrong_visible):
            self.assertEqual(self.parse(data)["status"], "expired")


class Quick(unittest.TestCase):
    def plan(self, info=MUSE, gpu=GPU, memory=RAM, **opts):
        options = gp.options(config(), "pack.basalt")
        options.update({k.replace("_", "-"): v for k, v in opts.items()})
        return qp.estimate(info, options, gpu, memory)

    def test_muse_rings_and_auto(self):
        normal, host, auto = [self.plan(kv_resident=v)["parts"] for v in (0, "host", "auto")]
        self.assertEqual(host["kv"], 234 * MIB)
        self.assertEqual(normal["kv"] - host["kv"], 131072 * 13 * 2 * 144)
        self.assertEqual(auto["elastic"], host["host_kv"])
        self.assertEqual(host["disk"], 0)
        self.assertEqual(self.plan(kv_resident=1)["status"], "unknown")

    def test_context_kv_concurrency_and_pool(self):
        for info in (MUSE, QWEN):
            base = self.plan(info)["parts"]
            self.assertGreater(self.plan(info, max_context=196608)["parts"]["kv"], base["kv"])
            self.assertGreater(self.plan(info, kv="int8")["parts"]["kv"], base["kv"])
            full = self.plan(info, max_running=2, kv_pool="full")["parts"]
            self.assertEqual(full["kv"], 2 * base["kv"])
            self.assertEqual(full["floor_tokens"], 262144)
            self.assertEqual(self.plan(info, kv_pool="100k")["parts"]["floor_tokens"], 100000)
            self.assertEqual(self.plan(info, kv_pool="1M")["status"], "unknown")

    def test_ple_table_moves_and_host_stream(self):
        direct = self.plan(QWEN, ple_io="direct")
        ram = self.plan(QWEN, ple_io="ram")
        self.assertEqual(ram["host"]["required"] - direct["host"]["required"], direct["parts"]["disk"])
        self.assertEqual(ram["parts"]["disk"], 0)
        streamed = self.plan(QWEN, kv_resident=32768)
        self.assertEqual(streamed["parts"]["host_kv"], direct["parts"]["kv"])
        self.assertLess(streamed["parts"]["kv"], direct["parts"]["kv"])
        for bad in ("auto", "host", 1, 20480):
            self.assertEqual(self.plan(QWEN, kv_resident=bad, spec=10)["status"], "unknown")

    def test_drafter_vision_checkpoint_and_reserve(self):
        for info in (MUSE, QWEN):
            off = self.plan(info, spec=0, vision="off", checkpoint_pool_mib=0, vram_reserve_mib=0,
                            ram_reserve_mib=0, expert_cache=0)
            on = self.plan(info, spec=8, checkpoint_pool_mib=512)
            self.assertLess(off["parts"]["weights"], on["parts"]["weights"])
            self.assertGreaterEqual(on["host"]["required"] - off["host"]["required"], 512 * MIB)
            self.assertEqual(off["cards"][0]["reserve"], 0)
            self.assertEqual(off["host"]["reserve"], 0)
        self.assertGreater(self.plan()["parts"]["vision"], self.plan(vision="off")["parts"]["vision"])

    def test_missing_hardware_or_model_and_usage_change(self):
        self.assertEqual(self.plan(info={})["status"], "unknown")
        self.assertEqual(self.plan(memory={})["status"], "unknown")
        self.assertEqual(self.plan(gpu={})["status"], "unknown")
        self.assertEqual(self.plan(gpu=dict(GPU, vram_used_mib=-1))["status"], "unknown")
        self.assertEqual(self.plan()["cards"][0]["headroom"] -
                         self.plan(gpu=dict(GPU, vram_used_mib=2056))["cards"][0]["headroom"], 8 * MIB)


class Adapter(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for subdir in ("bin", "serve", "data"):
            (self.root / subdir).mkdir()
        self.binary = self.root / "bin/basalt.exe"
        self.binary.touch()
        (self.root / "serve/server.py").write_text(
            'def print_gpu_plan(settings): pass\nif "--gpu-plan" in settings[0][3]:\n    return print_gpu_plan(settings)')
        (self.root / "data/flags.toml").write_text("gpu-plan.flag = {by_hand = true}")
        self.model = str(self.root / "模型 demo.basalt")
        Path(self.model).touch()
        self.settings = dict(cfg.DEFAULTS, model_profiles={}, last_model=self.model, gpu="1",
                             engine_dir=str(self.root), kv="nvfp4", vram_reserve_mib=None,
                             ram_reserve_mib=0, ple_io="direct", spec=0, extra_args="--web-port 8095")
        self.hw = dict(gpus=[dict(GPU, index=0, name="different"), dict(GPU)], memory=dict(RAM))
        self.svc = planning.Planning()
        self.enterContext(patch.dict(os.environ, CUDA_VISIBLE_DEVICES=""))
        self.enterContext(patch.object(cfg, "load", side_effect=lambda: copy.deepcopy(self.settings)))
        self.save = self.enterContext(patch.object(cfg, "save", side_effect=self.settings.update))
        self.enterContext(patch.object(telemetry, "snapshot", side_effect=lambda: copy.deepcopy(self.hw)))
        self.info = self.enterContext(patch.object(packinfo, "load", return_value=QWEN))
        self.active = self.enterContext(patch.object(engines, "active_engine", return_value=ENGINE))
        self.python = self.enterContext(patch.object(pyenv, "effective", return_value=sys.executable))
        self.process = self.enterContext(patch.object(gp, "_execute", return_value=(0, json.dumps(response()).encode(), b"")))
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process")))

    def post(self, action, **body):
        return self.svc.post(action, {"model": self.model, **body}, local=True, ui_port=8799)

    def native(self):
        return self.post("native", manual=True)["plan"]

    def test_never_automatic(self):
        self.assertFalse(self.svc.post("native", {"model": self.model, "manual": True})["ok"])
        self.assertFalse(self.post("native")["ok"])
        self.assertFalse(self.post("native", manual="true")["ok"])
        self.assertFalse(self.post("invalid")["ok"])
        for _ in range(3):
            self.assertEqual(self.post("quick")["plan"]["status"], "estimate")
            self.post("preview")
        self.process.assert_not_called()
        self.python.assert_not_called()
        self.save.assert_not_called()

    def test_post_boundary(self):
        handler = Mock()
        handler.headers = Message()
        handler.server.server_address = ("127.0.0.1", 8799)
        path, body = "/api/planning/native", dict(model=self.model, manual=True)
        handler._require_auth.return_value = False
        with patch.object(planning, "service", self.svc):
            planning.handle_post(handler, path, body)
            handler._require_auth.return_value = True
            handler._remote.return_value = False
            planning.handle_post(handler, path, body)
            handler.headers["Content-Type"] = "application/json"
            handler.headers["Sec-Fetch-Site"] = "cross-site"
            planning.handle_post(handler, path, body)
            handler.headers.replace_header("Sec-Fetch-Site", "same-origin")
            handler._remote.return_value = True
            planning.handle_post(handler, path, body)
            self.process.assert_not_called()
            handler._remote.return_value = False
            planning.handle_post(handler, path, body)
        self.process.assert_called_once()
        self.assertEqual(handler._err.call_count, 3)
        self.assertEqual(handler._json.call_args.args[0]["plan"]["status"], "fits")

    def test_missing_python_and_engine_files(self):
        self.python.return_value = ""
        self.assertEqual(self.native()["status"], "unknown")
        self.python.return_value = sys.executable
        self.binary.unlink()
        self.assertEqual(self.native()["status"], "unknown")
        self.process.assert_not_called()

    def test_change_during_python_selection(self):
        def replace_engine(_):
            self.binary.write_bytes(b"replacement")
            return sys.executable
        self.python.side_effect = replace_engine
        self.assertEqual(self.native()["status"], "expired")
        self.process.assert_not_called()

    def test_integration_uses_selected_profile(self):
        profiles.update(self.settings, {"max_running": 3, "spec": 8, "kv_resident": 32768}, 8799)
        result = self.post("native", manual=True, spec=0, flags=["--config"])["plan"]
        self.assertEqual(result["status"], "fits")
        args, folder, timeout = self.process.call_args.args
        self.assertEqual(folder, self.root.resolve())
        self.assertEqual(timeout, gp.TIMEOUT)
        # Windows may use an 8.3 temp path; the planner emits the resolved model path.
        self.assertEqual(args[args.index("--model") + 1], str(Path(self.model).resolve()))
        for k, v in {"--spec": "8", "--max-running": "3", "--kv-resident": "32768",
                     "--ple-io": "direct", "--ram-reserve-mib": "0"}.items():
            self.assertEqual(args[args.index(k)+1], v)
        self.assertFalse({"--config", "--vram-reserve-mib", "--web-port"} & set(args))
        self.assertIn("--resident-experts", args)
        self.save.assert_not_called()

    def test_muse_uses_generator_with_text_residency(self):
        # Future generator contract: the old numeric form cannot encode these values.
        self.info.return_value = MUSE
        for value in ("host", "auto"):
            with patch.object(engine.manager, "config_payload",
                              return_value=config(self.model, kv_resident=value, spec=16, vram_reserve_mib=0)):
                self.assertEqual(self.native()["status"], "fits")
                args = self.process.call_args.args[0]
                self.assertEqual(args[args.index("--kv-resident") + 1], value)
                self.assertEqual(self.post("quick")["plan"]["options"]["kv-resident"], value)

    def test_missing_capability_and_unsafe_options(self):
        self.settings["extra_args"] = "--unmodeled"
        self.assertEqual(self.native()["status"], "unknown")
        self.settings["extra_args"] = "--no-ui"
        self.settings["gpu"] = "0,1"
        self.settings["gpu_mode"] = "pool"
        self.assertIn("pool", self.native()["reason"])
        self.settings["gpu"] = "9"
        self.assertEqual(self.native()["status"], "unknown")
        self.settings["gpu"] = "1"
        (self.root / "serve/server.py").write_text("old server")
        self.assertEqual(self.native()["status"], "unknown")
        self.process.assert_not_called()
        self.python.assert_not_called()

    def test_timeout_busy_error_and_invalid_json(self):
        with gp._busy:
            self.assertEqual(self.native()["status"], "busy")
        self.process.side_effect = subprocess.TimeoutExpired("demo", 1)
        self.assertEqual(self.native()["status"], "timeout")
        self.process.side_effect = OSError("do not expose")
        self.assertNotIn("expose", str(self.native()))
        self.process.side_effect = None
        self.process.return_value = (2, b"", b"error: invalid KV size")
        self.assertEqual(self.native()["reason"], "invalid KV size")
        self.process.return_value = (0, b"not json", b"")
        self.assertEqual(self.native()["status"], "unknown")
        self.process.return_value = (0, b'info\n{"memory":null,"memory_reason":"unsupported"}\n', b"")
        self.assertEqual(self.native()["reason"], "unsupported")

    def test_expiry(self):
        for target, field, other in [(self.settings, "last_model", "other.basalt"), (self.settings, "spec", 8),
                                    (self.hw["gpus"][1], "vram_used_mib", 2056),
                                    (self.hw["gpus"][1], "name", "another GPU")]:
            with self.subTest(field=field):
                before = target[field]
                def during(*_):
                    target[field] = other
                    return 0, json.dumps(response()).encode(), b""
                self.process.side_effect = during
                out = self.native()
                self.assertEqual(out["status"], "expired")
                self.assertFalse(out["cards"])
                target[field] = before

    def test_visible_mapping(self):
        self.settings["gpu"] = "0"
        mapped = response()
        mapped["memory"]["cards"][0]["visible"] = 0
        self.process.return_value = (0, json.dumps(mapped).encode(), b"")
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES="1,0"):
            self.assertEqual(self.native()["cards"][0]["index"], 1)
            self.assertIsNotNone(self.post("preview")["proposal"])
        self.assertIsNone(self.post("preview")["proposal"])

    def test_provenance_and_unmatched(self):
        for info in (QWEN, MUSE):
            self.info.return_value = info
            self.settings.update(ple_io="" if info is MUSE else "direct", resident_experts=info is QWEN)
            p = self.post("preview")["proposal"]
            self.assertIn("历史", p["source"])
            self.assertIn(str(info["size_gib"]), p["package"])
            self.assertIn("4080 SUPER", p["hardware"])
            self.assertEqual(p["engine"], ENGINE["version"])
            self.assertNotIn("measured", p)
            self.assertNotIn("tok/s", str(p))
        for hw in (dict(GPU, name="RTX 5060 Ti"), dict(GPU, name="RTX 5070 Ti"),
                   dict(GPU, vram_total_mib=8192), dict(GPU, compute="12.0")):
            self.assertIsNone(ada_recommend.suggest(QWEN, hw, ENGINE, {}))
        for info in (dict(QWEN, size_gib=31), dict(MUSE, size_gib=17.98), dict(QWEN, arch={}),
                     dict(QWEN, name="Qwen4-35B-A3B-NVFP4", meta=dict(expert_format="stq"))):
            self.assertIsNone(ada_recommend.suggest(info, GPU, ENGINE, {}))
        for change in (dict(version="0.7.3"), dict(reported=""), dict(source="unknown"), dict(source="official")):
            self.assertIsNone(ada_recommend.suggest(QWEN, GPU, dict(ENGINE, **change), {}))
        self.assertIsNone(ada_recommend.suggest(QWEN, GPU, ENGINE, {"kv-resident": "auto"}))
        self.assertIsNone(ada_recommend.suggest(MUSE, GPU, ENGINE, {"ple-io": "ram"}))

    def test_selected_device_disappears(self):
        def unplug(*_):
            self.hw["gpus"].pop()
            return 0, json.dumps(response()).encode(), b""
        self.process.side_effect = unplug
        p = self.native()
        self.assertEqual(p["status"], "expired")
        self.assertFalse(p["cards"])
        self.assertIsNone(p["host"])
        self.assertNotIn("options", p)

    def test_profile_change_before_confirm(self):
        rev = self.post("preview")["revision"]
        profiles.update(self.settings, {"spec": 4}, 8799)
        self.assertFalse(self.post("apply", revision=rev, confirmed=True)["ok"])
        self.assertEqual(profiles.select(self.settings)["spec"], 4)
        self.save.assert_not_called()

    def test_new_preview_replaces_old(self):
        previous = self.post("preview")["revision"]
        latest = self.post("preview")["revision"]
        self.assertFalse(self.post("apply", revision=previous, confirmed=True)["ok"])
        self.post("cancel", revision=previous)
        self.assertTrue(self.post("apply", revision=latest, confirmed=True)["ok"])
        self.save.assert_called_once()

    def test_cancel_confirm_undo_and_preserve_blank(self):
        original = copy.deepcopy(self.settings)
        preview = self.post("preview")
        diff = {r["field"]: r["before"] for r in preview["proposal"]["changes"]}
        self.assertEqual(diff, dict(max_context=131072, spec=0))
        rev = preview["revision"]
        self.assertFalse(self.post("apply", revision=rev)["ok"])
        self.assertTrue(self.post("cancel", revision=rev)["ok"])
        self.assertFalse(self.post("apply", revision=rev, confirmed=True)["ok"])
        self.assertEqual(self.settings, original)
        self.save.assert_not_called()
        rev = self.post("preview")["revision"]
        self.assertTrue(self.post("apply", revision=rev, confirmed=True, settings={"port": 12})["ok"])
        self.assertFalse(self.post("apply", revision=rev, confirmed=True)["ok"])
        actual = profiles.select(self.settings)
        self.assertEqual((actual["max_context"], actual["spec"]), (262144, 8))
        self.assertEqual((actual["port"], actual["vram_reserve_mib"], actual["ram_reserve_mib"]), (8080, None, 0))
        self.assertFalse(self.post("undo", revision=rev)["ok"])
        self.assertTrue(self.post("undo", revision=rev, confirmed=True)["ok"])
        self.assertEqual(self.settings, original)
        self.assertEqual(self.save.call_count, 2)

    def test_conflict_on_preview_and_reversal(self):
        rev = self.post("preview")["revision"]
        self.hw["gpus"][1]["vram_used_mib"] += 1
        self.assertFalse(self.post("apply", confirmed=True, revision=rev)["ok"])
        self.save.assert_not_called()
        profiles.update(self.settings, {"spec": 3}, 8799)
        rev = self.post("preview")["revision"]
        self.assertTrue(self.post("apply", confirmed=True, revision=rev)["ok"])
        profiles.update(self.settings, {"spec": 1}, 8799)
        self.assertFalse(self.post("undo", confirmed=True, revision=rev)["ok"])
        profiles.update(self.settings, {"spec": 8, "max_running": 4}, 8799)
        self.assertTrue(self.post("undo", confirmed=True, revision=rev)["ok"])
        selected = profiles.select(self.settings)
        self.assertEqual((selected["spec"], selected["max_running"]), (3, 4))

    def test_preview_expiration_switch_save_failure(self):
        with patch.object(ada_recommend.time, "monotonic", return_value=100):
            rev = self.post("preview")["revision"]
        with patch.object(ada_recommend.time, "monotonic", return_value=221):
            self.assertFalse(self.post("apply", revision=rev, confirmed=True)["ok"])
        rev = self.post("preview")["revision"]
        with patch.dict(self.settings, last_model="other.basalt"):
            self.assertFalse(self.post("apply", revision=rev, confirmed=True)["ok"])
        self.save.assert_not_called()
        self.save.side_effect = OSError("disk")
        self.assertFalse(self.post("apply", revision=rev, confirmed=True)["ok"])
        self.assertFalse(self.settings["model_profiles"])
        self.assertFalse(self.post("undo", revision=rev, confirmed=True)["ok"])

    def test_muse_profile_round_trip(self):
        self.info.return_value = MUSE
        self.settings.update(kv="int8", max_context=196608, ple_io="", resident_experts=False,
                             spec=0, vram_reserve_mib=64)
        self.assertEqual(self.post("quick")["plan"]["status"], "estimate")
        rev = self.post("preview")["revision"]
        self.assertTrue(self.post("apply", confirmed=True, revision=rev)["ok"])
        self.assertTrue(self.post("preview")["proposal"]["changes"] == [])
        selected = profiles.select(self.settings)
        self.assertEqual((selected["max_context"], selected["kv"], selected["spec"],
                          selected["vram_reserve_mib"]), (131072, "nvfp4", 16, 64))
        self.assertTrue(self.post("undo", confirmed=True, revision=rev)["ok"])
        self.assertEqual(profiles.select(self.settings)["max_context"], 196608)
        self.assertFalse(self.settings["model_profiles"])

    def test_disk_round_trip_with_temporary_deployment(self):
        # Use the real save/load path in a sandbox. An inherited setting and an
        # explicit zero must return to their original provenance after undo.
        for name, path in {"APP_DIR": self.root, "DATA_DIR": self.root, "RUN_DIR": self.root,
                           "LOG_DIR": self.root, "SETTINGS_FILE": self.root / "launcher.json",
                           "MODELS_FILE": self.root / "models.json"}.items():
            self.enterContext(patch.object(cfg, name, path))
        folder = self.root / "configs"
        folder.mkdir()
        deployment = folder / "basalt.json"
        original = json.dumps({"version": 2, "models": [{"model": self.model, "max-context": 131072,
            "kv": "nvfp4", "gpu": "1", "ple-io": "direct", "spec": 4, "ram-reserve-mib": 0}]})
        deployment.write_text(original, encoding="utf-8")
        cfg._write_json(cfg.MODELS_FILE, [dict(path=self.model)])
        cfg._write_json(cfg.SETTINGS_FILE, dict(last_model=self.model, engine_dir=str(self.root),
            model_profiles={profiles.identity(self.model): {"spec": 0}}))
        self.save.side_effect = REAL_SAVE
        cfg.load.side_effect = cfg._load
        before = cfg.SETTINGS_FILE.read_bytes()
        rev = self.post("preview")["revision"]
        self.post("cancel", revision=rev)
        self.assertEqual(cfg.SETTINGS_FILE.read_bytes(), before)
        rev = self.post("preview")["revision"]
        self.assertTrue(self.post("apply", revision=rev, confirmed=True)["ok"])
        self.assertEqual(profiles.select(cfg.load())["spec"], 8)
        self.assertTrue(self.post("undo", revision=rev, confirmed=True)["ok"])
        after = cfg.load()
        self.assertEqual(after["model_profiles"][profiles.identity(self.model)], {"spec": 0})
        self.assertEqual(profiles.select(after)["max_context"], 131072)
        self.assertEqual(profiles.select(after)["ram_reserve_mib"], 0)
        self.assertIsNone(profiles.select(after)["vram_reserve_mib"])
        self.assertEqual(deployment.read_text("utf-8"), original)


class ProcessBoundary(unittest.TestCase):
    """The only real subprocess here is an isolated, synthetic Python print/sleep stub."""
    def test_capture(self):
        code, data, _ = gp._execute([sys.executable, "-I", "-B", "-c", "print('demo')"], Path.cwd(), 5)
        self.assertEqual((code, data.strip()), (0, b"demo"))

    def test_timeout(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            gp._execute([sys.executable, "-I", "-B", "-c", "import time; time.sleep(15)"], Path.cwd(), 0.3)

    def test_oversize(self):
        with self.assertRaises(gp.Unavailable):
            gp._execute([sys.executable, "-I", "-B", "-c", "print('x' * 1100000)"], Path.cwd(), 5)


if __name__ == "__main__":
    unittest.main()
