#!/usr/bin/python3
"""Converge this role's Zabbix objects without shelling out or DB writes."""

import hashlib
import json
from urllib.request import Request, urlopen

from ansible.module_utils.basic import AnsibleModule

DOCUMENTATION = r'''
---
module: zabbix_frigate
short_description: Manage the Frigate active-agent template and host
description: Converges only owned items, triggers and graphs; retains other host links.
options:
  api_url: {type: str, required: true, description: Zabbix JSON-RPC endpoint}
  api_token: {type: str, required: true, description: API bearer token}
  hostname: {type: str, required: true, description: Agent hostname}
  psk_identity: {type: str, required: true, description: Agent PSK identity}
  psk: {type: str, required: true, description: Agent PSK}
  metrics_file: {type: str, required: true, description: Cached collector output path}
  warning_bytes: {type: int, required: true, description: Memory warning threshold}
  history: {type: str, required: true, description: Raw history retention}
  trends: {type: str, required: true, description: Numeric trends retention}
  recording_fs: {type: str, required: false, default: "/", description: Filesystem mountpoint used for recordings}
author: Vladkarok
'''


class Reconciler:
    def __init__(self, module):
        self.module = module
        self.params = module.params
        self.changes = []
        self.placeholder = 0

    def call(self, method, params):
        payload = dict(jsonrpc="2.0", method=method, params=params, id=1)
        request = Request(self.params["api_url"], data=json.dumps(payload).encode(), headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.params["api_token"],
        })
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
        if "error" in result:
            raise RuntimeError(f"{method}: {result['error'].get('data', 'API rejected request')}")
        return result["result"]

    def mutate(self, method, params, id_key):
        self.changes.append(method)
        if self.module.check_mode:
            self.placeholder -= 1
            return str(self.placeholder)
        return self.call(method, params)[id_key][0]

    def find(self, kind, filters, **extra):
        # Negative IDs are virtual objects during a check-mode plan.
        if any(str(value).startswith("-") for value in extra.get("hostids", [])):
            return []
        return self.call(kind + ".get", dict(output="extend", filter=filters, **extra))

    def group(self, kind, name):
        matches = self.find(kind, {"name": name})
        if matches:
            return matches[0]["groupid"]
        return self.mutate(kind + ".create", {"name": name}, "groupids")

    @staticmethod
    def same(actual, desired):
        if isinstance(desired, dict):
            return all(Reconciler.same(actual.get(k), v) for k, v in desired.items())
        if isinstance(desired, list):
            return len(actual or []) == len(desired) and all(
                Reconciler.same(a, d) for a, d in zip(actual, desired))
        return str(actual) == str(desired)

    def ensure(self, kind, desired, filters, identifier, **selection):
        existing = self.find(kind, filters, **selection)
        if not existing:
            return self.mutate(kind + ".create", desired, identifier + "s")
        record = existing[0]
        if not self.same(record, desired):
            self.mutate(kind + ".update", dict(desired, **{identifier: record[identifier]}), identifier + "s")
        return record[identifier]

    def converge(self):
        p = self.params
        template_name = "Frigate memory by active agent"
        templates = self.find("template", {"host": template_name})
        if templates:
            template_id = templates[0]["templateid"]
        else:
            template_id = self.mutate("template.create", {
                "host": template_name,
                "groups": [{"groupid": self.group("templategroup", "Templates/Applications")}],
            }, "templateids")

        base = dict(hostid=template_id, history=p["history"], trends=p["trends"], status=0)
        master_key = f"vfs.file.contents[{p['metrics_file']}]"
        master = dict(base, name="Frigate: Collector JSON", key_=master_key, type=7,
                      value_type=4, delay="60s", history="1d", trends="0")
        master_id = self.ensure("item", master, {"key_": master_key}, "itemid", hostids=[template_id])
        items = {}
        fields = {
            "memory_current": ("Memory charged (includes cache)", "B"),
            "memory_working_set": ("Memory working set (charged minus inactive file)", "B"),
            "memory_anon": ("Anonymous memory", "B"),
            "memory_file": ("File cache (includes tmpfs)", "B"),
            "memory_inactive_file": ("Inactive file cache", "B"),
            "oom_kills": ("OOM kills (current cgroup)", ""),
            "restarts": ("Docker restart count", ""),
            "running": ("Container running", ""),
            "healthy": ("Container healthy", ""),
        }
        for field, (name, units) in fields.items():
            key = "frigate." + field
            desired = dict(base, name="Frigate: " + name, key_=key, type=18, value_type=3,
                           delay="0", units=units, master_itemid=master_id,
                           preprocessing=[dict(type=12, params="$." + field,
                                               error_handler=0, error_handler_params="")])
            items[field] = self.ensure("item", desired, {"key_": key}, "itemid",
                                       hostids=[template_id], selectPreprocessing="extend")
        mtime_key = f"vfs.file.time[{p['metrics_file']},modify]"
        self.ensure("item", dict(base, name="Frigate: Collector sample timestamp", key_=mtime_key,
                                 type=7, value_type=3, delay="60s", units="unixtime"),
                    {"key_": mtime_key}, "itemid", hostids=[template_id])

        graph_items = [dict(itemid=items[field], color=color, sortorder=index, drawtype=0,
                            yaxisside=0, calc_fnc=2, type=0)
                       for index, (field, color) in enumerate([
                           ("memory_current", "999999"), ("memory_working_set", "FF6600"),
                           ("memory_anon", "008800"), ("memory_file", "3366FF")])]
        self.ensure("graph", dict(name="Frigate: Container memory breakdown", width=1000,
                                  height=300, gitems=graph_items),
                    {"name": "Frigate: Container memory breakdown"}, "graphid",
                    hostids=[template_id], selectGraphItems="extend")
        expressions = [
            ("Frigate: Collector is stale or agent stopped", 3,
             f"fuzzytime(/{template_name}/{mtime_key},180s)=0 or nodata(/{template_name}/{master_key},5m)=1"),
            ("Frigate: Container is not running", 4,
             f"max(/{template_name}/frigate.running,3m)=0"),
            ("Frigate: Container is unhealthy", 3,
             f"max(/{template_name}/frigate.healthy,5m)=0 and last(/{template_name}/frigate.running)=1"),
            ("Frigate: Sustained high container memory", 3,
             f"min(/{template_name}/frigate.memory_working_set,15m)>{p['warning_bytes']}"),
            ("Frigate: Container OOM kill detected", 4,
             f"change(/{template_name}/frigate.oom_kills)>0"),
        ]
        for description, priority, expression in expressions:
            self.ensure("trigger", dict(description=description, expression=expression,
                                        priority=priority, status=0),
                        {"description": description}, "triggerid",
                        hostids=[template_id], expandExpression=True)

        linux = self.find("template", {"host": "Linux by Zabbix agent active"})
        if not linux:
            raise RuntimeError("Required Linux by Zabbix agent active template is missing")
        group_id = self.group("hostgroup", "Linux servers")
        hosts = self.find("host", {"host": p["hostname"]}, selectParentTemplates=["templateid"],
                          selectHostGroups=["groupid"], selectMacros="extend")
        desired = dict(host=p["hostname"], status=0, tls_connect=2, tls_accept=2)
        fingerprint_key = "{$FRIGATE.IAC.PSK.SHA256}"
        # host.get deliberately omits write-only PSK fields. Track the intended
        # identity/key pair via a digest instead of rewriting TLS on every run.
        fingerprint = hashlib.sha256((p["psk_identity"] + "\0" + p["psk"]).encode()).hexdigest()
        if not hosts:
            desired.update(name=p["hostname"] + " / Frigate", groups=[{"groupid": group_id}],
                           templates=[{"templateid": linux[0]["templateid"]}, {"templateid": template_id}],
                           tls_psk=p["psk"], tls_psk_identity=p["psk_identity"],
                           macros=[{"macro": fingerprint_key, "value": fingerprint}])
            self.mutate("host.create", desired, "hostids")
        else:
            host = hosts[0]
            groups = {g["groupid"] for g in host["hostgroups"]} | {group_id}
            linked = {t["templateid"] for t in host["parentTemplates"]} | {linux[0]["templateid"], template_id}
            patch = {} if self.same(host, desired) else dict(desired)
            if groups != {g["groupid"] for g in host["hostgroups"]}:
                patch["groups"] = [{"groupid": g} for g in sorted(groups)]
            if linked != {t["templateid"] for t in host["parentTemplates"]}:
                patch["templates"] = [{"templateid": t} for t in sorted(linked)]
            macros = {m["macro"]: m for m in host["macros"]}
            if macros.get(fingerprint_key, {}).get("value") != fingerprint:
                macros[fingerprint_key] = dict(macro=fingerprint_key, value=fingerprint)
                patch.update(tls_psk=p["psk"], tls_psk_identity=p["psk_identity"],
                             macros=[{k: m[k] for k in ("macro", "value", "type") if k in m}
                                     for m in macros.values()])
            if patch:
                self.mutate("host.update", dict(patch, hostid=host["hostid"]), "hostids")
        return self.changes

    @staticmethod
    def dashboard_layout(pages):
        """Ignore server-generated IDs and field ordering when comparing layout."""
        return [dict(name=page.get("name", ""), widgets=sorted([
            dict(type=w["type"], name=w.get("name", ""),
                 **{key: str(w[key]) for key in ("x", "y", "width", "height")},
                 fields=sorted([dict(type=str(f["type"]), name=f["name"], value=str(f["value"]))
                                for f in w.get("fields", [])], key=lambda f: f["name"]))
            for w in page.get("widgets", [])], key=lambda w: (int(w["y"]), int(w["x"]))))
            for page in pages]

    def dashboard(self):
        hostname = self.params["hostname"]
        hosts = self.find("host", {"host": hostname})
        if not hosts:
            if self.module.check_mode:
                self.changes.append("dashboard.create")
                return
            raise RuntimeError("Dashboard host is missing")
        host_id = hosts[0]["hostid"]
        metrics = {item["key_"]: item["itemid"] for item in self.find("item", {}, hostids=[host_id])}
        widgets = []

        def field(name, value, kind=1):
            return dict(type=kind, name=name, value=value)

        # These are current readings; the charts below use the dashboard time picker.
        cards = [
            ("Container healthy · 1 = OK", "frigate.healthy", "2E7D32", 0),
            ("Frigate working set", "frigate.memory_working_set", "EF6C00", 2),
            ("VM available RAM", "vm.memory.size[available]", "1565C0", 2),
            ("OOM kills · current container", "frigate.oom_kills", "C62828", 0),
        ]
        for index, (label, key, color, decimals) in enumerate(cards):
            if key not in metrics:
                if self.module.check_mode:
                    self.changes.append("dashboard.create")
                    return
                raise RuntimeError(f"Dashboard metric missing: {key}")
            widgets.append(dict(type="item", name=label, x=index * 18, y=0, width=18, height=3,
                                fields=[field("itemid.0", metrics[key], 4), field("description", label),
                                        field("value_color", color), field("decimal_places", decimals, 0)]))

        recording_fs = self.params.get("recording_fs", "/")
        legacy_storage_label = "05 · Recording storage — root filesystem used (%)"
        recording_key = f"vfs.fs.size[{recording_fs},pused]"
        root_key = "vfs.fs.size[/,pused]"
        if recording_fs != "/" and recording_key in metrics and root_key in metrics:
            storage_series = [(recording_key, "00838F"), (root_key, "90A4AE")]
            storage_label = f"05 · Storage used — {recording_fs} & root (%)"
            remove_legacy_storage_graph = True
        else:
            storage_series = [(root_key, "00838F")]
            storage_label = legacy_storage_label
            remove_legacy_storage_graph = False
        charts = [
            ("01 · Frigate process growth — working set & anonymous", [
                ("frigate.memory_working_set", "EF6C00"), ("frigate.memory_anon", "2E7D32")], None),
            ("02 · VM headroom — total & available RAM", [
                ("vm.memory.size[total]", "90A4AE"), ("vm.memory.size[available]", "1565C0")], None),
            ("03 · Container cache — charged, file & inactive file", [
                ("frigate.memory_current", "90A4AE"), ("frigate.memory_file", "1976D2"),
                ("frigate.memory_inactive_file", "80CBC4")], None),
            ("04 · CPU load & disk wait (%)", [
                ("system.cpu.util", "7B1FA2"), ("system.cpu.util[,iowait]", "EF6C00")], 100),
            (storage_label, storage_series, 100),
            ("06 · Swap reserve — total & free", [
                ("system.swap.size[,total]", "90A4AE"), ("system.swap.size[,free]", "2E7D32")], None),
        ]
        for index, (label, series, maximum) in enumerate(charts):
            # Filesystem discovery may not have run on a brand-new installation.
            if any(key not in metrics for key, _ in series):
                continue
            desired = dict(name=f"{hostname}: {label}", width=1000, height=300,
                           ymin_type=1, yaxismin=0, show_legend=1,
                           gitems=[dict(itemid=metrics[key], color=color, sortorder=n, drawtype=2,
                                        yaxisside=0, calc_fnc=2, type=0)
                                   for n, (key, color) in enumerate(series)])
            if maximum is not None:
                desired.update(ymax_type=1, yaxismax=maximum)
            graph_id = self.ensure("graph", desired, {"name": desired["name"]}, "graphid",
                                   hostids=[host_id], selectGraphItems="extend")
            widgets.append(dict(type="graph", name=label, x=(index % 2) * 36,
                                y=3 + (index // 2) * 6, width=36, height=6,
                                fields=[field("graphid.0", graph_id, 6),
                                        field("time_period._reference", "DASHBOARD._timeperiod")]))
        widgets.append(dict(type="problems", name=f"Active problems · {hostname} only", x=0, y=21,
                            width=72, height=4, fields=[field("hostids.0", host_id, 3)]))
        name = f"{hostname} / Frigate — Resources & health"
        pages = [dict(name="Resources & health", widgets=widgets)]
        existing = self.find("dashboard", {"name": name}, selectPages="extend")
        if not existing:
            self.mutate("dashboard.create", dict(name=name, private=0, pages=pages), "dashboardids")
        elif self.dashboard_layout(existing[0]["pages"]) != self.dashboard_layout(pages):
            # Preserve existing sharing and owner; only this named dashboard is managed.
            self.mutate("dashboard.update", dict(dashboardid=existing[0]["dashboardid"], pages=pages),
                        "dashboardids")
        if remove_legacy_storage_graph:
            legacy_graphs = self.find("graph", {"name": f"{hostname}: {legacy_storage_label}"},
                                      hostids=[host_id])
            if legacy_graphs:
                self.mutate("graph.delete", [g["graphid"] for g in legacy_graphs], "graphids")


def main():
    module = AnsibleModule(argument_spec={
        "api_url": dict(type="str", required=True),
        "api_token": dict(type="str", required=True, no_log=True),
        "hostname": dict(type="str", required=True),
        "psk_identity": dict(type="str", required=True),
        "psk": dict(type="str", required=True, no_log=True),
        "metrics_file": dict(type="str", required=True),
        "warning_bytes": dict(type="int", required=True),
        "history": dict(type="str", required=True),
        "trends": dict(type="str", required=True),
        "recording_fs": dict(type="str", required=False, default="/"),
    }, supports_check_mode=True)
    try:
        reconciler = Reconciler(module)
        reconciler.converge()
        reconciler.dashboard()
        changes = reconciler.changes
    except Exception as error:
        module.fail_json(msg=str(error))
    module.exit_json(changed=bool(changes), operations=changes)


if __name__ == "__main__":
    main()
