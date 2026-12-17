"""Exercise cgroup accounting, failure signaling, and declarative API planning."""

import importlib.util
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "ansible/roles/monitoring"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collector = load("collector", ROOT / "files/frigate-metrics.py")
api = load("zabbix_frigate", ROOT / "library/zabbix_frigate.py")


class CollectorTests(unittest.TestCase):
    def test_memory_and_oom_values_come_from_the_container_cgroup(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc/123"
            group = root / "cgroups/docker-frigate.scope"
            proc.mkdir(parents=True)
            group.mkdir(parents=True)
            (proc / "cgroup").write_text("0::/docker-frigate.scope\n")
            (group / "memory.current").write_text("1000\n")
            (group / "memory.stat").write_text("anon 300\nfile 600\ninactive_file 500\n")
            (group / "memory.events").write_text("oom 3\noom_kill 2\n")
            result = SimpleNamespace(returncode=0, stdout=json.dumps([{
                "State": {"Running": True, "Pid": 123, "Health": {"Status": "healthy"}},
                "RestartCount": 4,
            }]))
            with patch.object(collector.subprocess, "run", return_value=result):
                data = collector.sample("frigate", root / "proc", root / "cgroups")
            self.assertEqual(data["memory_working_set"], 500)
            self.assertEqual(data["memory_anon"], 300)
            self.assertEqual(data["memory_file"], 600)
            self.assertEqual(data["oom_kills"], 2)
            self.assertEqual(data["restarts"], 4)
            self.assertEqual(data["healthy"], 1)

    def test_missing_container_is_down_but_daemon_failure_leaves_sample_stale(self):
        missing = SimpleNamespace(returncode=1, stderr="Error: No such object: frigate")
        with patch.object(collector.subprocess, "run", return_value=missing):
            self.assertEqual(collector.sample("frigate")["running"], 0)
        unavailable = SimpleNamespace(returncode=1, stderr="Cannot connect to Docker daemon")
        with patch.object(collector.subprocess, "run", return_value=unavailable):
            with self.assertRaises(RuntimeError):
                collector.sample("frigate")


class ReconcileTests(unittest.TestCase):
    def test_dashboard_comparison_ignores_ids_and_api_field_order(self):
        page = dict(name="Resources", widgets=[dict(type="item", name="Memory", x=0, y=0,
                    width=18, height=3, fields=[dict(type=4, name="itemid.0", value="12"),
                                              dict(type=0, name="decimal_places", value=2)])])
        saved = json.loads(json.dumps(page))
        saved["dashboard_pageid"] = "8"
        saved["widgets"][0]["widgetid"] = "9"
        saved["widgets"][0]["fields"].reverse()
        self.assertEqual(api.Reconciler.dashboard_layout([page]),
                         api.Reconciler.dashboard_layout([saved]))
        saved["widgets"][0]["width"] = "36"
        self.assertNotEqual(api.Reconciler.dashboard_layout([page]),
                            api.Reconciler.dashboard_layout([saved]))

    def test_write_only_psk_fields_do_not_cause_repeated_host_updates(self):
        params = dict(hostname="frigate-nvr", psk_identity="frigate-nvr", psk="a" * 64,
                      metrics_file="/metrics.json", history="30d", trends="365d", warning_bytes=1000)
        module = SimpleNamespace(check_mode=False, params=params)
        reconcile = api.Reconciler(module)
        fingerprint = hashlib.sha256((params["psk_identity"] + "\0" + params["psk"]).encode()).hexdigest()
        host = dict(hostid="20", host="frigate-nvr", status="0", tls_connect="2", tls_accept="2",
                    hostgroups=[{"groupid": "2"}, {"groupid": "99"}],
                    parentTemplates=[{"templateid": "1"}, {"templateid": "10"}, {"templateid": "99"}],
                    macros=[dict(macro="{$FRIGATE.IAC.PSK.SHA256}", value=fingerprint)])

        def find(kind, filters, **extra):
            if kind == "host":
                return [host]
            if kind == "template":
                return [{"templateid": "10" if filters["host"].startswith("Linux") else "1"}]
            raise AssertionError(kind)

        with patch.object(reconcile, "ensure", return_value="100"), patch.object(
            reconcile, "group", return_value="2"
        ), patch.object(reconcile, "find", side_effect=find), patch.object(reconcile, "call") as call:
            self.assertEqual(reconcile.converge(), [])
            call.assert_not_called()
            params["psk_identity"] = "rotated-identity"
            call.return_value = {"hostids": ["20"]}
            self.assertEqual(reconcile.converge(), ["host.update"])
            payload = call.call_args.args[1]
            self.assertEqual(payload["tls_psk_identity"], "rotated-identity")
            self.assertNotIn("groups", payload)
            self.assertNotIn("templates", payload)

    def test_api_string_scalars_and_extra_fields_do_not_cause_false_changes(self):
        self.assertTrue(api.Reconciler.same(
            {"type": "18", "preprocessing": [{"type": "12", "params": "$.memory_anon", "step": "0"}]},
            {"type": 18, "preprocessing": [{"type": 12, "params": "$.memory_anon"}]},
        ))
        self.assertFalse(api.Reconciler.same({"history": "7d"}, {"history": "30d"}))

    def test_check_mode_plans_new_template_without_mutating_api(self):
        module = SimpleNamespace(check_mode=True, params={
            "hostname": "frigate-nvr", "psk_identity": "frigate-nvr", "psk": "a" * 64,
            "metrics_file": "/var/lib/frigate-monitoring/metrics.json",
            "history": "30d", "trends": "365d", "warning_bytes": 4294967296,
        })
        reconcile = api.Reconciler(module)

        def read_only(method, params):
            self.assertTrue(method.endswith(".get"), method)
            if method == "template.get" and params["filter"]["host"] == "Linux by Zabbix agent active":
                return [{"templateid": "10"}]
            return []

        with patch.object(reconcile, "call", side_effect=read_only):
            changes = reconcile.converge()
        self.assertIn("host.create", changes)
        self.assertEqual(changes.count("item.create"), 11)
        self.assertEqual(changes.count("trigger.create"), 5)

    def test_existing_item_is_idempotent_and_retention_drift_is_repaired(self):
        module = SimpleNamespace(check_mode=False, params={})
        reconcile = api.Reconciler(module)
        desired = dict(hostid="1", key_="frigate.memory_anon", history="30d", type=18)
        record = dict(desired, itemid="50", type="18")
        with patch.object(reconcile, "find", return_value=[record]), patch.object(reconcile, "call") as call:
            self.assertEqual(reconcile.ensure("item", desired, {}, "itemid"), "50")
            call.assert_not_called()
        record["history"] = "7d"
        with patch.object(reconcile, "find", return_value=[record]), patch.object(
            reconcile, "call", return_value={"itemids": ["50"]}
        ) as call:
            reconcile.ensure("item", desired, {}, "itemid")
            self.assertEqual(call.call_args.args[0], "item.update")

    def test_dashboard_tracks_dedicated_recording_filesystem_alongside_root(self):
        module = SimpleNamespace(check_mode=False, params={
            "hostname": "frigate-nvr", "recording_fs": "/srv/frigate/media",
        })
        reconcile = api.Reconciler(module)
        items = [
            dict(itemid=str(i), key_=key) for i, key in enumerate([
                "frigate.healthy", "frigate.memory_working_set", "vm.memory.size[available]",
                "frigate.oom_kills", "vfs.fs.size[/srv/frigate/media,pused]", "vfs.fs.size[/,pused]",
            ], start=1)
        ]

        def find(kind, filters, **extra):
            if kind == "host":
                return [{"hostid": "20"}]
            if kind == "item":
                return items
            if kind == "graph":
                return [{"graphid": "55"}]
            if kind == "dashboard":
                return []
            return []

        created_graphs = []
        mutations = []

        def ensure(kind, desired, filters, identifier, **selection):
            if kind == "graph":
                created_graphs.append(desired)
            return "99"

        def mutate(method, params, result_key):
            mutations.append((method, params))
            return "1"

        with patch.object(reconcile, "find", side_effect=find), patch.object(
            reconcile, "ensure", side_effect=ensure
        ), patch.object(reconcile, "mutate", side_effect=mutate):
            reconcile.dashboard()

        self.assertEqual(len(created_graphs), 1)
        self.assertEqual(created_graphs[0]["name"], "frigate-nvr: 05 · Storage used — /srv/frigate/media & root (%)")
        self.assertEqual([g["itemid"] for g in created_graphs[0]["gitems"]], ["5", "6"])
        self.assertIn(("graph.delete", ["55"]), mutations)

    def test_dashboard_falls_back_to_root_until_media_fs_is_discovered(self):
        module = SimpleNamespace(check_mode=False, params={
            "hostname": "frigate-nvr", "recording_fs": "/srv/frigate/media",
        })
        reconcile = api.Reconciler(module)
        items = [
            dict(itemid=str(i), key_=key) for i, key in enumerate([
                "frigate.healthy", "frigate.memory_working_set", "vm.memory.size[available]",
                "frigate.oom_kills", "vfs.fs.size[/,pused]",
            ], start=1)
        ]

        def find(kind, filters, **extra):
            if kind == "host":
                return [{"hostid": "20"}]
            if kind == "item":
                return items
            return []

        created_graphs = []
        with patch.object(reconcile, "find", side_effect=find), patch.object(
            reconcile, "ensure", side_effect=lambda k, d, *a, **kw: (created_graphs.append(d), "99")[1]
        ), patch.object(reconcile, "mutate", return_value="1"):
            reconcile.dashboard()

        self.assertEqual(len(created_graphs), 1)
        self.assertEqual(created_graphs[0]["name"], "frigate-nvr: 05 · Recording storage — root filesystem used (%)")
        self.assertEqual([g["itemid"] for g in created_graphs[0]["gitems"]], ["5"])

    def test_dashboard_does_not_delete_legacy_graph_when_root_metric_missing(self):
        module = SimpleNamespace(check_mode=False, params={
            "hostname": "frigate-nvr", "recording_fs": "/srv/frigate/media",
        })
        reconcile = api.Reconciler(module)
        items = [
            dict(itemid=str(i), key_=key) for i, key in enumerate([
                "frigate.healthy", "frigate.memory_working_set", "vm.memory.size[available]",
                "frigate.oom_kills", "vfs.fs.size[/srv/frigate/media,pused]",
            ], start=1)
        ]

        def find(kind, filters, **extra):
            if kind == "host":
                return [{"hostid": "20"}]
            if kind == "item":
                return items
            if kind == "graph":
                return [{"graphid": "55"}]
            return []

        mutations = []
        with patch.object(reconcile, "find", side_effect=find), patch.object(
            reconcile, "ensure", return_value="99"
        ), patch.object(reconcile, "mutate", side_effect=lambda m, p, k: (mutations.append((m, p)), "1")[1]):
            reconcile.dashboard()

        self.assertNotIn(("graph.delete", ["55"]), mutations)

    def test_dashboard_check_mode_handles_existing_host_without_frigate_template(self):
        module = SimpleNamespace(check_mode=True, params={
            "hostname": "frigate-nvr", "recording_fs": "/",
        })
        reconcile = api.Reconciler(module)

        def find(kind, filters, **extra):
            if kind == "host":
                return [{"hostid": "20"}]
            if kind == "item":
                return []
            return []

        with patch.object(reconcile, "find", side_effect=find):
            reconcile.dashboard()

        self.assertEqual(reconcile.changes, ["dashboard.create"])


if __name__ == "__main__":
    unittest.main()
