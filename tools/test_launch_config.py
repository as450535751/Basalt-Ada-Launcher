"""Offline: synthetic deployments, real settings files in a sandbox, no engine or GPU."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, packinfo, planner, profiles, settings as cfg


class Sandbox(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = root = Path(directory.name)
        for name, value in {
            "APP_DIR": root, "DATA_DIR": root, "RUN_DIR": root / "runs", "LOG_DIR": root / "logs",
            "MODELS_FILE": root / "models.json", "SETTINGS_FILE": root / "settings.json",
        }.items():
            swap = patch.object(cfg, name, value)
            swap.start()
            self.addCleanup(swap.stop)
        self.muse = str(root / "Muse-Glimmer-1.5.basalt")
        self.qwen = str(root / "qwen4-35b.basalt")
        for p in (self.muse, self.qwen):
            Path(p).touch()
        cfg.save_models([{"path": self.muse}, {"path": self.qwen}])
        self.config = root / "configs/basalt.json"
        self.data = dict(
            server={"port": 8091}, engine={"max-context": 65536, "kv": "nvfp4"},
            models=[{"model": "../Muse-Glimmer-1.5.basalt", "alias": 'A //"B"',
                     "max_context": 32768, "kv-resident": "host", "spec": 16,
                     "fit-max-tokens": False, "kv-pool": "full", "vram_reserve_mib": 0},
                    {"model": "../qwen4-35b.basalt", "vision": 1, "spec": 8, "kv-resident": 20480,
                     "resident-experts": True, "ple-io": "direct", "expert-cache": 0}],
        )
        self.write()
        cfg._write_json(cfg.SETTINGS_FILE, {"engine_dir": str(root), "last_model": self.muse})
        self.manager = engine.EngineManager()

    def write(self):
        cfg._write_json(self.config, self.data)

    def view(self, model=None):
        settings = cfg.load()
        if model:
            profiles.update(settings, {"last_model": model}, 8799)
        return api.public_settings(settings)


class Deployment(Sandbox):
    def test_metadata_wins_over_name_and_alias(self):
        def write_meta(path, kv):
            data = json.dumps({"gguf_kv": kv}).encode()
            size = packinfo.LEGACY_HEADER.size + packinfo.LEGACY_ENTRY.size
            Path(path).write_bytes(packinfo.LEGACY_HEADER.pack(packinfo.MAGIC, 2, 1, size+len(data), b"")
                                   + packinfo.LEGACY_ENTRY.pack(b"meta", size, len(data), b"", b"") + data)
        write_meta(self.qwen, {"general.architecture": "museglimmer"})
        self.assertEqual(self.view(self.qwen)["model_family"], "muse")
        self.assertBlocked(self.view(self.qwen))
        write_meta(self.muse, {"general.architecture": "qwen4exp", "tokenizer.chat_protocol": "qwen4"})
        self.assertEqual(self.view()["model_family"], "qwen4")
        self.assertBlocked(self.view())
        write_meta(self.muse, {"general.architecture": "qwen4exp", "tokenizer.chat_protocol": "qwen35"})
        self.assertNotEqual(self.view()["model_family"], "qwen4")

    def test_truncated_part_table_blocks_preview(self):
        # A v3 header promises another part, but the table has been truncated.
        Path(self.muse).write_bytes(packinfo.HEADER.pack(
            packinfo.MAGIC, 3, 0, packinfo.HEADER.size, 0, 1, b"", b""))
        view = self.view()
        self.assertBlocked(view)
        self.assertTrue(any("分卷" in e for e in view["profile_review"]["errors"]))

    def test_bad_auto_port_never_probes_default(self):
        for text in ("!!", json.dumps(dict(self.data, server={"port": 99999}))):
            self.config.write_text(text, encoding="utf-8")
            s = cfg.load()
            with patch.object(engine.listeners, "lookup") as lookup, patch.object(engine, "http_json") as http:
                state = self.manager.status(s)
                lookup.assert_not_called()
                http.assert_not_called()
                self.assertTrue(state["error"])
            self.assertBlocked(api.public_settings(s))
            with self.assertRaises(ValueError):
                self.manager.config_payload(api.public_settings(s), self.muse)

    def test_port_selected_per_deployment_unless_manual(self):
        other = self.root / "other" / "qwen4-35b.basalt"
        other.parent.mkdir()
        other.touch()
        cfg._write_json(other.parent / "configs/basalt.json", dict(self.data, server={"port": 8112}))
        # Simulates a scanned model absent from the registry.
        s = cfg.load()
        profiles.update(s, {"last_model": str(other)}, 8799)
        cfg.save(s)
        self.assertEqual(self.view()["port"], 8112)
        s = cfg.load()
        profiles.update(s, {"last_model": self.muse}, 8799)
        self.assertEqual(s["port"], 8091)
        profiles.update(s, {"port": 8080}, 8799)
        profiles.update(s, {"last_model": str(other)}, 8799)
        cfg.save(s)
        view = self.view()
        self.assertEqual(view["port"], 8080)
        self.assertEqual(view["suggested_port"], 8112)
        self.assertTrue(view["profile_review"]["needs_confirmation"])

    def test_missing_previous_deployment_does_not_fall_back(self):
        s = cfg.load()
        profiles.update(s, {"spec": 0}, 8799)
        cfg.save(s)
        self.config.unlink()
        self.assertBlocked(self.view())
        s = cfg.load()
        self.assertTrue(profiles.unresolved_port(s))
        profiles.update(s, {"last_model": self.qwen}, 8799)
        profiles.update(s, {"last_model": self.muse}, 8799)
        self.assertBlocked(api.public_settings(s))
        self.write()
        self.assertEqual(self.view()["port"], 8091)

    def test_unsaved_preview_remembers_only_selected_deployment(self):
        for previous in (self.muse, ""):
            with self.subTest(explicit=bool(previous)):
                self.write()
                cfg._write_json(cfg.SETTINGS_FILE, dict(last_model=previous, engine_dir=str(self.root)))
                before = cfg.SETTINGS_FILE.read_bytes()
                self.assertEqual(self.view()["port"], 8091)
                self.config.unlink()
                s = cfg.load()
                self.assertEqual(s["last_model"], self.muse)
                self.assertTrue(profiles.unresolved_port(s))
                self.assertBlocked(api.public_settings(s))
                self.assertEqual(s["deployed_models"], [profiles.identity(self.muse)])
                profiles.update(s, {"last_model": self.qwen}, 8799)
                self.assertFalse(profiles.unresolved_port(s))
                self.assertEqual(cfg.SETTINGS_FILE.read_bytes(), before)

    def test_other_model_does_not_borrow_selected_deployment_port(self):
        auto = self.root / "other" / "qwen4.basalt"
        auto.parent.mkdir()
        auto.touch()
        cfg._write_json(cfg.SETTINGS_FILE, dict(last_model=self.muse, engine_dir=str(self.root),
                                                auto_model=str(auto)))
        s = cfg.load()
        self.assertEqual(s["port"], 8091)
        self.assertEqual(profiles.select(s, str(auto))["port"], cfg.DEFAULTS["port"])
        profiles.update(s, {"port": 8112}, 8799)
        self.assertEqual(profiles.select(s, str(auto))["port"], 8112)

    def test_file_without_matching_entry_is_not_inherited(self):
        self.data["models"] = [self.data["models"][1]]
        self.write()
        s = cfg.load()
        self.assertNotIn(profiles.identity(self.muse), s["_local"])
        self.assertBlocked(api.public_settings(s))
        self.assertTrue(profiles.unresolved_port(s))

    def test_invalid_gpu_card_does_not_fall_back_in_planner(self):
        self.assertEqual(planner._select_gpus([{"index": 0}], "1"), [])

    def test_legacy_settings_and_automatic_defaults(self):
        self.config.unlink()
        cfg._write_json(cfg.SETTINGS_FILE, dict(last_model=self.muse, engine_dir=str(self.root),
                                               kv_resident=0, resident_budget_gib=0, peer_reserve_mib=0,
                                               vram_reserve_mib=0, spec=0, max_context=16384))
        s = cfg.load()
        cfg.save(s)
        view = self.view()
        self.assertEqual(view["preview"]["models"][0]["max-context"], 16384)
        self.assertEqual(view["preview"]["engine"]["spec"], 0)
        for field in ("kv-resident", "resident-experts", "ple-io", "peer-reserve-mib"):
            self.assertNotIn(field, view["preview"]["engine"])
        self.assertEqual(view["preview"]["engine"]["vram-reserve-mib"], 0)
        self.assertEqual(self.view(self.qwen)["spec"], 8)

    def test_legacy_profile_zeros_still_omit_only_old_optional_flags(self):
        old = dict(kv_resident=0, resident_budget_gib=0, peer_reserve_mib=0,
                   vram_reserve_mib=0, spec=0)
        cfg._write_json(cfg.SETTINGS_FILE, dict(engine_dir=str(self.root), last_model=self.muse,
                        model_profiles={profiles.identity(p): old for p in (self.muse, self.qwen)}))
        cfg.save(cfg.load())
        for path in (self.muse, self.qwen):
            with self.subTest(muse=path == self.muse):
                view = self.view(path)
                self.assertFalse(view["profile_review"]["errors"])
                flags = view["preview"]["engine"]
                for key in ("kv-resident", "resident-budget-gib", "peer-reserve-mib"):
                    self.assertNotIn(key, flags)
                self.assertEqual((flags["spec"], flags["vram-reserve-mib"]), (0, 0))
        s = cfg.load()
        profiles.update(s, {"kv_resident": 0}, 8799)
        cfg.save(s)
        self.assertEqual(self.view()["preview"]["engine"]["kv-resident"], 0)

    def test_invalid_import_cannot_be_hidden_by_settings(self):
        s = cfg.load()
        profiles.update(s, {"max_context": 64000}, 8799)
        cfg.save(s)
        self.data["models"][0]["max_context"] = -10
        self.write()
        self.assertBlocked(self.view())
        self.data["models"][0]["max_context"] = 12345
        self.write()
        view = self.view()
        row = next(r for r in view["profile_review"]["rows"] if r["field"] == "max_context")
        self.assertEqual((row["original"], row["value"]), (12345, 64000))

    def test_size_limit_diagnostics_and_no_raw_text(self):
        self.config.write_text(" " * (2**20 + 1), encoding="utf-8")
        self.assertBlocked(self.view())
        self.data["models"][0].update({"kv": "untrusted-value", "gpu": "other-untrusted"})
        self.write()
        view = self.view()
        self.assertBlocked(view)
        self.assertNotIn("untrusted", json.dumps(view))

    def test_scripted_migration_and_type_changes(self):
        self.data["models"][0]["kv-pool"] = True
        self.write()
        s = cfg.load()
        profiles.update(s, {"kv_pool": 1}, 8799)
        cfg.save(s)
        self.assertIs(type(self.view()["preview"]["models"][0]["kv-pool"]), int)
        for field in ("resident_experts", "fit_max_tokens"):
            with self.assertRaises(ValueError):
                profiles.update(s, {field: 0}, 8799)

    def test_comments_bom_version_and_alias(self):
        text = json.dumps(self.data).replace('"server":', '// section\n"server":')
        self.config.write_text(text + " // end", encoding="utf-8-sig")
        view = self.view()
        self.assertEqual(view["port"], 8091)
        self.assertEqual(view["alias"], 'A //"B"')
        self.assertEqual(view["max_context"], 32768)
        self.assertEqual(view["kv_resident"], "host")

    def test_value_fidelity(self):
        self.data["version"] = 2
        self.write()
        payload = self.view()["preview"]
        row = payload["models"][0]
        self.assertEqual(row["max-context"], 32768)
        self.assertIs(row["fit-max-tokens"], False)
        self.assertEqual(row["kv-pool"], "full")
        self.assertEqual(payload["engine"]["kv-resident"], "host")
        self.assertEqual(payload["engine"]["vram-reserve-mib"], 0)
        self.assertNotIn("ple-io", payload["engine"])
        self.assertNotIn("resident-experts", payload["engine"])
        qwen = self.view(self.qwen)["preview"]
        self.assertEqual(qwen["models"][0]["vision"], 1)
        self.assertEqual(qwen["models"][0]["max-context"], 65536)
        self.assertTrue(qwen["engine"]["resident-experts"])
        self.assertEqual(qwen["engine"]["expert-cache"], 0)

    def test_edit_switch_reload_reset_and_delta(self):
        original = self.config.read_bytes()
        s = cfg.load()
        profiles.update(s, {"kv_resident": "auto", "spec": 0, "fit_max_tokens": True}, 8799)
        profiles.update(s, {"last_model": self.qwen}, 8799)
        profiles.update(s, {"resident_experts": False, "vision": 0, "kv_resident": 0}, 8799)
        cfg.save(s)
        view = self.view()
        self.assertIs(view["preview"]["engine"]["resident-experts"], False)
        self.assertEqual(view["preview"]["engine"]["kv-resident"], 0)
        self.assertEqual(view["preview"]["models"][0]["vision"], 0)
        s = cfg.load()
        profiles.update(s, {"last_model": self.muse}, 8799)
        view = api.public_settings(s)
        report = view["profile_review"]
        rows = {r["field"]: r for r in report["rows"]}
        self.assertEqual(rows["kv_resident"]["original"], "host")
        self.assertEqual(rows["kv_resident"]["value"], "auto")
        self.assertEqual(rows["spec"]["value"], 0)
        self.assertEqual(rows["fit_max_tokens"]["original"], False)
        self.assertEqual(rows["kv_resident"]["source"], "override")
        self.assertEqual(rows["max_context"]["source"], "inherited")
        self.assertEqual(rows["gpu"]["source"], "default")
        self.assertTrue(report["needs_confirmation"])
        self.assertEqual(self.manager.config_payload(view, self.muse), view["preview"])
        profiles.update(s, {}, 8799, reset=True)
        cfg.save(s)
        self.assertEqual(self.view()["kv_resident"], "host")
        self.assertEqual(self.config.read_bytes(), original)

    def test_unset_zero_and_off(self):
        self.data["models"][0].pop("kv-resident")
        self.write()
        s = cfg.load()
        for value in (None, 0, "auto", "host", None):
            profiles.update(s, {"kv_resident": value}, 8799)
            cfg.save(s)
            payload = self.view()["preview"]
            if value is None:
                self.assertNotIn("kv-resident", payload["engine"])
            else:
                self.assertEqual(payload["engine"]["kv-resident"], value)
        self.assertEqual(payload["models"][0]["vision"], "off")

    def test_pool_variants_and_key_spelling(self):
        row = self.data["models"][0]
        row[" --MAX_context "] = row.pop("max_context")
        for value in (True, "on", "1M", 300000, "300k"):
            with self.subTest(value=value):
                row["kv-pool"] = value
                self.write()
                actual = self.view()["preview"]["models"][0]
                self.assertEqual(actual["max-context"], 32768)
                self.assertEqual(actual["kv-pool"], value)

    def test_multicard_in_order(self):
        for mode, extra in (("split", {"gpu-share": [3, 1]}), ("tensor", {}),
                            ("pool", {"max-running": "4,2"})):
            with self.subTest(mode=mode):
                self.data["models"][1] = {"model": "../qwen4-35b.basalt", "gpu": [1, 0],
                                          "gpu-mode": mode, **extra}
                self.write()
                s = cfg.load()
                profiles.update(s, {"last_model": self.qwen, "spec": 0}, 8799)
                cfg.save(s)
                view = self.view()
                row = view["preview"]["models"][0]
                self.assertEqual(row["gpu"], "1,0")
                self.assertEqual(row["gpu-mode"], mode)
                if mode == "split":
                    self.assertEqual(row["gpu-share"], "3,1")
                    fields = {r["field"]: r for r in view["profile_review"]["rows"]}
                    self.assertEqual(fields["gpu"]["original"], [1, 0])
                if mode == "pool":
                    self.assertEqual(row["max-running"], "4,2")

    def assertBlocked(self, view):
        self.assertIsNone(view["preview"])
        self.assertTrue(view["profile_review"]["errors"])
        self.assertTrue(any(r["source"] == "unsupported" for r in view["profile_review"]["rows"]))

    def test_ambiguous_or_broken_deployment(self):
        cases = ["{", '{"models": []}', json.dumps(dict(self.data, version=1)),
                 json.dumps(dict(self.data, models=self.data["models"] * 2)),
                 json.dumps(self.data).replace('"port": 8091', '"port": 8091, "port": 8100'),
                 json.dumps(self.data).replace('"port": 8091', '"port": false'),
                 json.dumps(self.data).replace('"max_context":', '"max-context": 1, "max_context":')]
        for i, text in enumerate(cases):
            with self.subTest(case=i):
                self.config.write_text(text, encoding="utf-8")
                self.assertBlocked(self.view())

    def test_invalid_values_are_not_replaced(self):
        item = self.data["models"][0]
        for extra in ({"max_context": 0}, {"kv-pool": False}, {"fit-max-tokens": "false"},
                      {"spec": True}, {"max-running": 0}, {"kv-resident": 1}, {"kv": "k8v5"},
                      {"resident-experts": True}, {"expert-cache": "auto"}, {"ple-io": "ram"},
                      {"vision": 1}, {"gpu": "1,0"}, {"gpu": [1, 1], "gpu-mode": "split"},
                      {"gpu": [1, 0], "gpu-mode": "tensor"}, {"gpu-mode": "peer"},
                      {"gpu": [1, 0], "gpu-mode": "split", "gpu-share": [1]},
                      {"gpu": [1, 0], "gpu-mode": "pool", "gpu-share": [3, 1]},
                      {"gpu": [1, 0], "gpu-mode": "pool", "max-running": "2,1,2"},
                      {"gpu": "1,0", "gpu-mode": "other"}, {"max-running": "4,2"}):
            with self.subTest(extra=extra):
                self.data["models"][0] = {**item, **extra}
                self.write()
                self.assertBlocked(self.view())

    def test_qwen_kv_windows(self):
        for value, spec, valid in [(0, 16, True), ("auto", 8, False), ("host", 8, False),
                                   (20479, 8, False), (20480, 9, True), (20480, 10, False),
                                   (20560, 10, True), (32895, 16, False), (32896, 16, True)]:
            with self.subTest(value=value, spec=spec):
                self.data["models"][1].update({"kv-resident": value, "spec": spec})
                self.write()
                view = self.view(self.qwen)
                if valid:
                    self.assertEqual(view["preview"]["engine"]["kv-resident"], value)
                else:
                    self.assertBlocked(view)
        for kv in ("fp8", "k8v5", "q4_0", "zha"):
            self.data["models"][1]["kv"] = kv
            self.write()
            self.assertBlocked(self.view(self.qwen))

    def test_whitelist_and_untrusted_text(self):
        marker = "fictional-untrusted"
        self.data["server"].update({"host": marker, "api-key": marker, "allowed-host": [marker]})
        self.data["models"][0].update({"extra_args": marker, "python": marker, "lan": True})
        self.write()
        s = cfg.load()
        view = api.public_settings(s)
        self.assertNotIn(marker, json.dumps([s, view]))
        self.assertFalse(view["lan"])
        self.assertFalse(view["extra_args"])
        self.assertTrue(view["profile_review"]["warnings"])
        self.data["engine"]["kv-disk"] = marker
        self.write()
        view = self.view()
        self.assertBlocked(view)
        self.assertNotIn(marker, json.dumps(view))

    def test_extra_cli_cannot_override_preview(self):
        for arg in ("--kv_resident=host", "--gpu-share 1,2", "--no-fit-max-tokens",
                    "--resident-experts", "--api-key-file file", "--kv-pool=full", "--gpu-mode peer"):
            with self.subTest(arg=arg), self.assertRaises(ValueError):
                profiles.extra_tokens(arg)

    def test_planner_does_not_guess(self):
        info = dict(ok=True, arch={"experts": 1}, experts_gib=1, fixed_gib=1)
        with patch.object(planner.packinfo, "load", return_value=info), \
             patch.object(planner.telemetry, "snapshot", side_effect=AssertionError("no probe")):
            for extra in ({"kv_resident": "host"}, {"kv_resident": "auto"}, {"max_running": "4,2"},
                          {"gpu_mode": "tensor"}, {"gpu_mode": "pool"}, {"gpu_share": "3,1"}):
                self.assertFalse(planner.plan(dict(cfg.DEFAULTS, **extra), self.muse)["ok"])


class Restart(Sandbox):
    def setUp(self):
        super().setUp()
        self.events = []
        self.old = Mock(pid=20)
        self.old.poll.return_value = None
        self.manager.proc = self.old
        self.manager._instance = "old"
        self.manager.phase = "loaded"
        self.manager.active_config = {"old": True}
        self.response = subprocess.CompletedProcess([], 0, '{"ok":true,"errors":[]}', "")
        for target, key, options in [
            (cfg, "engine_ready", {"return_value": (True, "")}),
            (api.probe, "gpu_list", {"return_value": [{"index": 0}, {"index": 1}]}),
            (engine, "port_free", {"return_value": True}),
            (engine.pyenv, "effective", {"return_value": "sandbox-python"}),
            (engine.subprocess, "run", {"side_effect": self.check}),
            (self.manager, "stop", {"side_effect": self.stop_old}),
            (engine.subprocess, "Popen", {"side_effect": self.spawn}),
            (engine.threading, "Thread", {}),
        ]:
            stub = patch.object(target, key, **options)
            stub.start()
            self.addCleanup(stub.stop)

    def check(self, command, **kwargs):
        self.events.append("check")
        self.assertEqual(command[1:3], ["config", "check"])
        self.assertIn("--json", command)
        self.assertNotIn("--api-key", command)
        self.assertGreater(kwargs["timeout"], 0)
        self.checked_path = Path(command[3])
        self.checked = self.checked_path.read_bytes()
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    def stop_old(self, *args):
        self.events.append("stop")
        self.manager.proc = None
        return True, ""

    def spawn(self, command, **kwargs):
        self.events.append("spawn")
        self.served = Path(command[command.index("--config") + 1]).read_bytes()
        return Mock(pid=21)

    def restart(self, s=None, revision=None):
        s = s or cfg.load()
        revision = revision if revision is not None else api.public_settings(s)["profile_review"]["revision"]
        return self.manager.start(s, s["last_model"], restart=True, confirmed_revision=revision, instance="old")

    def assertStillRunning(self):
        self.assertIs(self.manager.proc, self.old)
        self.assertEqual(self.manager.active_config, {"old": True})
        self.assertEqual(self.manager.phase, "loaded")
        self.assertNotIn("stop", self.events)
        self.assertNotIn("spawn", self.events)
        self.assertFalse(list(cfg.RUN_DIR.glob("*.json")))

    def test_bad_check_keeps_old(self):
        for response in [subprocess.CompletedProcess([], 1, '{"ok":false,"errors":[]}', "private"),
                         subprocess.CompletedProcess([], 0, '{"ok":false,"errors":[]}', ""),
                         subprocess.CompletedProcess([], 0, '{"ok":true,"errors":[{}]}', ""),
                         subprocess.CompletedProcess([], 0, '{"file":"other","ok":true,"errors":[]}', ""),
                         subprocess.CompletedProcess([], 0, "private", ""),
                         subprocess.CompletedProcess([], 2, "", "unknown command"),
                         subprocess.TimeoutExpired([], 1), OSError("private")]:
            with self.subTest(case=type(response).__name__):
                self.events.clear()
                self.response = response
                ok, note = self.restart()
                self.assertFalse(ok)
                self.assertNotIn("private", note)
                self.assertIn("config check", note)
                self.assertEqual(self.events, ["check"])
                self.assertStillRunning()

    def test_check_only_exposes_allowed_field(self):
        errors = [{"path": "models[0].kv-pool", "message": "private"},
                  {"path": "engine.private", "message": "private"}]
        self.response = subprocess.CompletedProcess([], 1, json.dumps(dict(ok=False, errors=errors)), "private")
        ok, note = self.restart()
        self.assertFalse(ok)
        self.assertIn("kv-pool", note)
        self.assertNotIn("private", note)
        self.assertStillRunning()

    def test_config_or_deployment_changed_during_check(self):
        original = self.check
        for which in ("temp", "deployment"):
            def changed(command, **kwargs):
                result = original(command, **kwargs)
                (self.checked_path if which == "temp" else self.config).write_text("{}", encoding="utf-8")
                return result
            with self.subTest(which=which), patch.object(engine.subprocess, "run", side_effect=changed):
                self.events.clear()
                self.assertFalse(self.restart()[0])
                self.assertEqual(self.events, ["check"])
                self.assertStillRunning()

    def test_settings_changed_during_check(self):
        def changed(command, **kwargs):
            result = self.check(command, **kwargs)
            s = cfg.load()
            profiles.update(s, {"spec": 0}, 8799)
            cfg.save(s)
            return result
        with patch.object(engine.subprocess, "run", side_effect=changed):
            self.assertFalse(self.restart()[0])
        self.assertEqual(self.events, ["check"])
        self.assertStillRunning()

    def test_changed_pool_type_and_model_during_check_keep_old(self):
        self.data["models"][0]["kv-pool"] = True
        for target in ("pool", "model"):
            self.write()
            self.events.clear()
            def changed(command, **kwargs):
                result = self.check(command, **kwargs)
                if target == "pool":
                    # True == 1 in Python, but the engine reads 'on' vs a count.
                    self.data["models"][0]["kv-pool"] = 1
                    self.write()
                else:
                    Path(self.muse).write_bytes(b"replaced")
                return result
            with self.subTest(target=target), patch.object(engine.subprocess, "run", side_effect=changed):
                self.assertFalse(self.restart()[0])
                self.assertEqual(self.events, ["check"])
                self.assertStillRunning()

    def test_save_rejects_stale_form(self):
        handler = Mock()
        old = self.view()["profile_review"]["revision"]
        self.data["models"][0]["max_context"] = 8192
        self.write()
        api.Handler._post(handler, "/api/settings", {"settings": {"spec": 8},
                          "profile_for": self.muse, "profile_revision": old})
        self.assertEqual(handler._err.call_args.args[1], 409)
        self.assertEqual(self.view()["spec"], 16)

    def test_port_collision_does_not_stop(self):
        with patch.object(engine, "port_free", return_value=False), \
             patch.object(engine.listeners, "lookup", return_value=None):
            self.assertFalse(self.restart()[0])
        self.assertEqual(self.events, [])
        self.assertStillRunning()

    def test_old_run_file_never_overwritten(self):
        old_path = self.root / "old.config.json"
        old_path.write_bytes(b"unchanged")
        self.manager._run_file = old_path
        self.response = subprocess.CompletedProcess([], 2, "", "")
        ok, message = self.restart()
        self.assertFalse(ok)
        self.assertIn("旧版", message)
        self.assertEqual(old_path.read_bytes(), b"unchanged")
        self.assertStillRunning()

    def test_non_restart_and_cleanup(self):
        self.manager.proc = None
        s = cfg.load()
        view = self.view()
        self.assertTrue(self.manager.start(s, self.muse,
                                          confirmed_revision=view["profile_review"]["revision"])[0])
        self.assertEqual(self.events, ["check", "spawn"])
        self.assertEqual(self.checked, self.served)
        self.assertEqual(json.loads(self.served), view["preview"])
        self.assertTrue(self.checked_path.exists())
        self.manager._clear_active()
        self.assertFalse(self.checked_path.exists())

    def test_missing_confirmation_and_changed_selection_rejected_by_api(self):
        handler = Mock()
        handler.server.server_address = ("127.0.0.1", 8799)
        with patch.object(api.eng, "manager", self.manager):
            api.Handler._post(handler, "/api/engine/restart", {"path": self.qwen})
            handler._err.assert_called_once()
            api.Handler._post(handler, "/api/engine/restart", {"path": self.muse, "instance": "old"})
            self.assertFalse(handler._json.call_args.args[0]["ok"])
            self.assertStillRunning()
            view = self.view()
            api.Handler._post(handler, "/api/engine/restart", {
                "path": self.muse, "instance": "old",
                "confirmed_revision": view["profile_review"]["revision"]})
            self.assertTrue(handler._json.call_args.args[0]["ok"])
            self.assertEqual(self.events, ["check", "stop", "spawn"])

    def test_unverified_tensor_keeps_old_process(self):
        self.data["models"][1].update({"gpu": "1,0", "gpu-mode": "tensor"})
        self.write()
        s = cfg.load()
        profiles.update(s, {"last_model": self.qwen}, 8799)
        view = api.public_settings(s)
        self.assertEqual(view["preview"]["models"][0]["gpu-mode"], "tensor")
        self.assertTrue(view["profile_review"]["launch_blockers"])
        self.assertFalse(self.restart(s)[0])
        self.assertStillRunning()

    def test_multicard_exact_switch(self):
        for mode, extra in [("split", {"gpu-share": [3, 1]}), ("pool", {"max-running": "4,2"})]:
            self.data["models"][1] = dict({"model": "../qwen4-35b.basalt", "gpu": [1, 0],
                                           "gpu-mode": mode}, **extra)
            self.write()
            s = cfg.load()
            profiles.update(s, {"last_model": self.qwen}, 8799)
            view = api.public_settings(s)
            self.manager._instance = "old"
            self.events.clear()
            self.assertTrue(self.restart(s)[0])
            self.assertEqual(self.events, ["check", "stop", "spawn"])
            self.assertEqual(self.checked, self.served)
            self.assertEqual(json.loads(self.served), view["preview"])
            self.manager._clear_active()
            self.manager.proc = self.old

    def test_unconfirmed_stale_and_wrong_instance(self):
        s = cfg.load()
        previous = api.public_settings(s)["profile_review"]["revision"]
        profiles.update(s, {"max_context": 49152}, 8799)
        self.assertFalse(self.restart(s, previous)[0])
        self.assertFalse(self.manager.start(s, self.muse, restart=True)[0])
        rev = api.public_settings(s)["profile_review"]["revision"]
        self.assertFalse(self.manager.start(s, self.muse, restart=True,
                                            confirmed_revision=rev, instance="other")[0])
        self.assertEqual(self.events, [])
        self.assertStillRunning()

    def test_blocked_before_check(self):
        self.data["models"][0]["kv-resident"] = 20000
        self.write()
        self.assertFalse(self.restart()[0])
        self.assertEqual(self.events, [])
        self.assertStillRunning()

    def test_restart_switch_exact_checked_bytes(self):
        s = cfg.load()
        profiles.update(s, {"last_model": self.qwen, "kv_resident": 32896, "spec": 16}, 8799)
        cfg.save(s)
        view = self.view()
        self.assertTrue(self.restart()[0])
        self.assertEqual(self.events, ["check", "stop", "spawn"])
        self.assertEqual(self.checked, self.served)
        self.assertEqual(json.loads(self.served), view["preview"])
        self.assertEqual(self.manager.active_config, view["preview"])


if __name__ == "__main__":
    unittest.main()
