#!/usr/bin/python3
#
# Copyright (C) 2025 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#

# Documentary hardware/software inventory exporter for Checkmk.
#
# Reads the HW/SW inventory trees that Checkmk already stores on the
# monitoring server (local JSON files, Checkmk 2.5 inventory tree format:
# Nodes/Attributes/Table), cross-checks the host population and writes a
# normalized documentary snapshot: inventory.json, manifest.json, index.html
# and CSV tables. Read-only with respect to Checkmk: it never polls agents,
# never triggers discovery and never modifies site data.
#
# Run in the site user context:
#   su - <site> -c 'python3 check_documentary_inventory.py \
#       --site <site> \
#       --inventory-dir $OMD_ROOT/var/check_mk/inventory \
#       --output-dir $OMD_ROOT/var/documentary_inventory \
#       --livestatus'
#
# Version: 0.3.1

import argparse
import contextlib
import csv
import datetime
import gzip
import html
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

VERSION = "0.3.1"
EXPORTER = "check_documentary_inventory"
SCHEMA_VERSION = "1.0"
SOURCE_TREE_FORMAT = "checkmk-inventory-tree-json"
INVENTORY_ADAPTER = "checkmk_inventory_json_local"
DIRECT_COLLECTION_SCHEMA = "documentary-direct-collection-1"
DIRECT_COLLECTION_SOURCE = "direct_collection"
INVENTORY_SERVICE_DESCRIPTION = "Check_MK HW/SW Inventory"
HOST_STATE_LABELS = {0: "UP", 1: "DOWN", 2: "UNREACHABLE"}
SERVICE_STATE_LABELS = {0: "OK", 1: "WARNING", 2: "CRITICAL", 3: "UNKNOWN"}
DOMAINS = ("system", "os", "cpu", "memory", "storage", "interfaces", "addresses", "software", "packages", "services")
VALID_FORMATS = ("json", "html", "csv", "pdf")
CSV_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

HOSTS_QUERY = "GET hosts\nColumns: name address state labels\nOutputFormat: json\n\n"
SERVICES_QUERY = (
    "GET services\nColumns: host_name description state last_check\n"
    "Filter: description = " + INVENTORY_SERVICE_DESCRIPTION + "\nOutputFormat: json\n\n"
)


## Time and safety helpers

def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso_utc(dt):
    dt = dt.astimezone(datetime.timezone.utc).replace(microsecond=0)
    return dt.isoformat().replace("+00:00", "Z")


def epoch_to_iso(ts):
    try:
        return iso_utc(datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc))
    except Exception:
        return None


def mtime_iso(path):
    try:
        ts = path.stat().st_mtime
        return datetime.datetime.fromtimestamp(ts).astimezone().isoformat()
    except Exception:
        return None


def compute_freshness(observed_at, now, max_age_hours):
    """Return (freshness, age_hours). Freshness is fresh/stale/unknown."""
    if not observed_at:
        return "unknown", None
    try:
        dt = datetime.datetime.fromisoformat(str(observed_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return "unknown", None
    age = (now - dt).total_seconds() / 3600.0
    if age < 0:
        age = 0.0
    return ("stale" if age > max_age_hours else "fresh"), round(age, 2)


def hostname_is_safe(name):
    """Reject hostnames that cannot be used as a single file basename."""
    if not isinstance(name, str) or not name or len(name) > 255:
        return False
    if name in (".", "..") or name.startswith("."):
        return False
    if any(ch in name for ch in ("/", "\\", "\x00")):
        return False
    if any(ord(ch) < 32 for ch in name):
        return False
    return True


def csv_safe(value):
    if value is None:
        return ""
    text = str(value)
    if text.startswith(CSV_INJECTION_PREFIXES):
        return "'" + text
    return text


## Checkmk inventory tree helpers

def child_node(node, name):
    if not isinstance(node, dict):
        return None
    nodes = node.get("Nodes")
    if isinstance(nodes, dict):
        found = nodes.get(name)
        if isinstance(found, dict):
            return found
    return None


def node_pairs(node):
    if not isinstance(node, dict):
        return {}
    attrs = node.get("Attributes")
    if isinstance(attrs, dict):
        pairs = attrs.get("Pairs")
        if isinstance(pairs, dict):
            return pairs
    return {}


def node_rows(node):
    if not isinstance(node, dict):
        return []
    table = node.get("Table")
    if isinstance(table, dict):
        rows = table.get("Rows")
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    return []


def collect_node_paths(tree):
    paths = set()

    def walk(node, path):
        if not isinstance(node, dict):
            return
        paths.add(path)
        nodes = node.get("Nodes")
        if isinstance(nodes, dict):
            for name, sub in nodes.items():
                if not isinstance(sub, dict):
                    continue
                if path == "/":
                    walk(sub, "/" + str(name))
                else:
                    walk(sub, path + "/" + str(name))

    walk(tree, "/")
    return paths


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _str(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return None


def _iface_sort_key(item):
    idx = item.get("index")
    if isinstance(idx, (int, float)):
        return (0, idx, item.get("name") or "")
    return (1, 0, item.get("name") or "")


def _addr_sort_key(item):
    return (item.get("device") or "", item.get("address") or "")


def _software_sort_key(item):
    return (item.get("kind") or "", item.get("name") or "", item.get("version") or "")


def _route_sort_key(item):
    return (item.get("target") or "", item.get("gateway") or "", item.get("device") or "")


def _ts_iso(value):
    text = _str(value)
    if text and text.isdigit():
        return epoch_to_iso(text)
    return text


def normalize_inventory_tree(tree):
    """Map a verified Checkmk 2.5 inventory tree to documentary domains.

    Only paths verified on the reference release are mapped. Any other node
    path is reported in quality.unmapped_paths instead of being guessed.
    Returns (domains, data, consumed_paths, errors).
    """
    domains = {d: "not_collected" for d in DOMAINS}
    data = {
        "system": {"hostname": None, "os": None, "architecture": None},
        "os": None,
        "cpu": None,
        "memory": None,
        "storage": None,
        "interfaces": [],
        "addresses": [],
        "software": [],
        "packages": [],
        "services": [],
        "services_collected_at": None,
        "bios": None,
        "video": [],
        "network_adapters": [],
        "routes": [],
    }
    consumed = {"/"}
    errors = []
    if not isinstance(tree, dict) or not isinstance(tree.get("Nodes"), dict):
        return domains, data, consumed, ["inventory tree root is not a Checkmk tree object"]

    def get(path):
        node = tree
        if path == "/":
            return node
        for part in path.strip("/").split("/"):
            node = child_node(node, part)
            if node is None:
                return None
        return node

    net = get("/networking")
    if net is not None:
        consumed.add("/networking")
        net_pairs = node_pairs(net)
        reported_host = _str(net_pairs.get("hostname"))
        data["system"]["hostname"] = reported_host
        domains["system"] = "ok" if reported_host else "partial"
        ifaces_node = child_node(net, "interfaces")
        if ifaces_node is not None:
            consumed.add("/networking/interfaces")
            ifaces = []
            for row in node_rows(ifaces_node):
                available = row.get("available")
                ifaces.append({
                    "index": _num(row.get("index")),
                    "name": _str(row.get("description")),
                    "alias": _str(row.get("alias")),
                    "mac_address": _str(row.get("phys_address")),
                    "speed": _num(row.get("speed")),
                    "oper_status": _num(row.get("oper_status")),
                    "port_type": _num(row.get("port_type")),
                    "available": available if isinstance(available, (bool, type(None))) else None,
                })
            ifaces.sort(key=_iface_sort_key)
            data["interfaces"] = ifaces
            domains["interfaces"] = "ok"
        addr_node = child_node(net, "addresses")
        if addr_node is not None:
            consumed.add("/networking/addresses")
            addrs = []
            for row in node_rows(addr_node):
                addrs.append({
                    "address": _str(row.get("address")),
                    "device": _str(row.get("device")),
                    "type": _str(row.get("type")),
                    "network": _str(row.get("network")),
                    "netmask": _str(row.get("netmask")),
                    "prefix_length": _num(row.get("prefixlength")),
                    "broadcast": _str(row.get("broadcast")),
                })
            addrs.sort(key=_addr_sort_key)
            data["addresses"] = addrs
            domains["addresses"] = "ok"
        routes_node = child_node(net, "routes")
        if routes_node is not None:
            consumed.add("/networking/routes")
            routes = []
            for row in node_rows(routes_node):
                routes.append({
                    "device": _str(row.get("device")),
                    "target": _str(row.get("target")),
                    "gateway": _str(row.get("gateway")),
                    "type": _str(row.get("type")),
                })
            routes.sort(key=_route_sort_key)
            data["routes"] = routes

    hw = get("/hardware")
    if hw is not None:
        consumed.add("/hardware")
        mem = child_node(hw, "memory")
        if mem is not None:
            consumed.add("/hardware/memory")
            pairs = node_pairs(mem)
            if pairs:
                data["memory"] = {
                    "total_ram_usable_bytes": _num(pairs.get("total_ram_usable")),
                    "total_swap_bytes": _num(pairs.get("total_swap")),
                    "total_vmalloc_bytes": _num(pairs.get("total_vmalloc")),
                }
                domains["memory"] = "ok"
        cpu_node = child_node(hw, "cpu")
        if cpu_node is not None:
            consumed.add("/hardware/cpu")
            pairs = node_pairs(cpu_node)
            if pairs:
                data["cpu"] = {
                    "model": _str(pairs.get("model")),
                    "vendor": _str(pairs.get("vendor")),
                    "arch": _str(pairs.get("arch")),
                    "cpus": _num(pairs.get("cpus")),
                    "cores": _num(pairs.get("cores")),
                    "threads": _num(pairs.get("threads")),
                    "cores_per_cpu": _num(pairs.get("cores_per_cpu")),
                    "threads_per_cpu": _num(pairs.get("threads_per_cpu")),
                    "max_speed": _num(pairs.get("max_speed")),
                    "cache_size": _num(pairs.get("cache_size")),
                }
                domains["cpu"] = "ok"
        system_node = child_node(hw, "system")
        if system_node is not None:
            consumed.add("/hardware/system")
            pairs = node_pairs(system_node)
            if pairs:
                data["system"].update({
                    "manufacturer": _str(pairs.get("manufacturer")),
                    "model": _str(pairs.get("model")),
                    "product": _str(pairs.get("product")),
                    "serial": _str(pairs.get("serial")),
                    "uuid": _str(pairs.get("uuid")),
                    "family": _str(pairs.get("family")),
                })
                if domains["system"] != "ok":
                    domains["system"] = "ok"
        storage_node = child_node(hw, "storage")
        if storage_node is not None:
            consumed.add("/hardware/storage")
            disks_node = child_node(storage_node, "disks")
            if disks_node is not None:
                consumed.add("/hardware/storage/disks")
                disks = []
                for row in node_rows(disks_node):
                    disks.append({
                        "fsnode": _str(row.get("fsnode")),
                        "bus": _str(row.get("bus")),
                        "product": _str(row.get("product")),
                        "vendor": _str(row.get("vendor")),
                        "serial": _str(row.get("serial")),
                        "size_bytes": _num(row.get("size")),
                        "type": _str(row.get("type")),
                        "local": row.get("local") if isinstance(row.get("local"), bool) else None,
                    })
                disks.sort(key=lambda d: (d.get("fsnode") or "", d.get("product") or ""))
                data["storage"] = {"disks": disks}
                domains["storage"] = "ok"
            else:
                data["storage"] = {"disks": []}
                domains["storage"] = "partial"
        video_node = child_node(hw, "video")
        if video_node is not None:
            consumed.add("/hardware/video")
            videos = []
            for row in node_rows(video_node):
                videos.append({
                    "name": _str(row.get("name")),
                    "driver_version": _str(row.get("driver_version")),
                    "driver_date": _str(row.get("driver_date")),
                    "graphic_memory_bytes": _num(row.get("graphic_memory")),
                })
            videos.sort(key=lambda v: (v.get("name") or ""))
            data["video"] = videos
        nwad_node = child_node(hw, "nwadapter")
        if nwad_node is not None:
            consumed.add("/hardware/nwadapter")
            adapters = []
            for row in node_rows(nwad_node):
                adapters.append({
                    "name": _str(row.get("name")),
                    "mac_address": _str(row.get("macaddress")),
                    "speed": _num(row.get("speed")),
                    "type": _str(row.get("type")),
                    "gateway": _str(row.get("gateway")),
                })
            adapters.sort(key=lambda a: (a.get("name") or ""))
            data["network_adapters"] = adapters

    sw = get("/software")
    if sw is not None:
        consumed.add("/software")
        apps = child_node(sw, "applications")
        if apps is not None:
            consumed.add("/software/applications")
            entries = []
            app_nodes = apps.get("Nodes") if isinstance(apps.get("Nodes"), dict) else {}
            for app_name in sorted(app_nodes, key=str):
                app = app_nodes.get(app_name)
                if not isinstance(app, dict):
                    continue
                app_text = str(app_name)
                app_path = "/software/applications/" + app_text
                consumed.add(app_path)
                pairs = node_pairs(app)
                versions_node = child_node(app, "versions")
                sites_node = child_node(app, "sites")
                cluster_node = child_node(app, "cluster")
                checks_node = child_node(app, "local_checks")
                if versions_node is not None:
                    consumed.add(app_path + "/versions")
                    rows = node_rows(versions_node)
                    if rows:
                        for row in rows:
                            details = {}
                            for key in ("number", "edition", "num_sites"):
                                if row.get(key) is not None:
                                    details[key] = row.get(key)
                            entries.append({
                                "kind": "application",
                                "name": app_text,
                                "version": _str(row.get("version")),
                                "details": details,
                            })
                    else:
                        entries.append({
                            "kind": "application",
                            "name": app_text,
                            "version": _str(pairs.get("version")),
                            "details": {},
                        })
                elif pairs.get("version") is not None:
                    entries.append({
                        "kind": "application",
                        "name": app_text,
                        "version": _str(pairs.get("version")),
                        "details": {},
                    })
                else:
                    details = {}
                    for key in sorted(pairs, key=str):
                        val = _str(pairs[key])
                        if val is not None:
                            details[str(key)] = val
                    entries.append({
                        "kind": "application",
                        "name": app_text,
                        "version": None,
                        "details": details,
                    })
                if cluster_node is not None:
                    consumed.add(app_path + "/cluster")
                    cpairs = node_pairs(cluster_node)
                    if cpairs:
                        details = {}
                        for key in sorted(cpairs, key=str):
                            val = cpairs[key]
                            if isinstance(val, (bool, int, float, str)):
                                details[str(key)] = val
                        entries.append({
                            "kind": "application_setting",
                            "name": app_text,
                            "version": None,
                            "details": details,
                        })
                if sites_node is not None:
                    consumed.add(app_path + "/sites")
                    for row in node_rows(sites_node):
                        details = {}
                        if "autostart" in row:
                            details["autostart"] = row.get("autostart")
                        entries.append({
                            "kind": "checkmk_site",
                            "name": _str(row.get("site")) or app_text,
                            "version": _str(row.get("used_version")),
                            "details": details,
                        })
                if checks_node is not None:
                    consumed.add(app_path + "/local_checks")
                    for row in node_rows(checks_node):
                        details = {}
                        if "cache_interval" in row:
                            details["cache_interval"] = row.get("cache_interval")
                        entries.append({
                            "kind": "local_check",
                            "name": _str(row.get("name")),
                            "version": _str(row.get("version")),
                            "details": details,
                        })
            entries.sort(key=_software_sort_key)
            data["software"] = entries
            domains["software"] = "ok"
        os_node = child_node(sw, "os")
        if os_node is not None:
            consumed.add("/software/os")
            pairs = node_pairs(os_node)
            if pairs:
                data["os"] = {
                    "name": _str(pairs.get("name")),
                    "version": _str(pairs.get("version")),
                    "vendor": _str(pairs.get("vendor")),
                    "type": _str(pairs.get("type")),
                    "arch": _str(pairs.get("arch")),
                    "kernel_version": _str(pairs.get("kernel_version")),
                    "service_pack": _str(pairs.get("service_pack")),
                    "install_date": _num(pairs.get("install_date")),
                }
                domains["os"] = "ok"
            else:
                domains["os"] = "partial"
        bios_node = child_node(sw, "bios")
        if bios_node is not None:
            consumed.add("/software/bios")
            pairs = node_pairs(bios_node)
            if pairs:
                data["bios"] = {
                    "vendor": _str(pairs.get("vendor")),
                    "version": _str(pairs.get("version")),
                    "model": _str(pairs.get("model")),
                    "date": _num(pairs.get("date")),
                }
        pkgs_node = child_node(sw, "packages")
        if pkgs_node is not None:
            consumed.add("/software/packages")
            packages = []
            for row in node_rows(pkgs_node):
                packages.append({
                    "name": _str(row.get("name")),
                    "display_name": _str(row.get("summary")) or _str(row.get("name")),
                    "version": _str(row.get("version")),
                    "vendor": _str(row.get("vendor")),
                    "package_type": _str(row.get("package_type")),
                    "install_date": _num(row.get("install_date")),
                    "size": _num(row.get("size")),
                    "language": _str(row.get("language")),
                    "path": _str(row.get("path")),
                })
            packages.sort(key=lambda p: ((p.get("display_name") or "").lower(), (p.get("version") or ""), (p.get("name") or "")))
            data["packages"] = packages
            domains["packages"] = "ok"
        di_node = child_node(sw, "documentary_inventory")
        if di_node is not None:
            consumed.add("/software/documentary_inventory")
            di_pairs = node_pairs(di_node)
            services_node = child_node(di_node, "services")
            if services_node is not None:
                consumed.add("/software/documentary_inventory/services")
                svc_pairs = node_pairs(services_node) or di_pairs
                collected_at = _ts_iso(svc_pairs.get("collected_at")) or _ts_iso(di_pairs.get("collected_at"))
                collection_status = _str(svc_pairs.get("collection_status")) or _str(di_pairs.get("collection_status"))
                data["services_collected_at"] = collected_at
                if collection_status and collection_status not in ("ok", "success"):
                    domains["services"] = "partial"
                else:
                    services = []
                    for row in node_rows(services_node):
                        services.append({
                            "manager": _str(row.get("manager")),
                            "name": _str(row.get("name")),
                            "display_name": _str(row.get("display_name")),
                            "state": _str(row.get("state")),
                            "sub_state": _str(row.get("sub_state")),
                            "start_mode": _str(row.get("start_mode")),
                            "enabled_state": _str(row.get("enabled_state")),
                        })
                    services.sort(key=lambda s: ((s.get("manager") or ""), (s.get("name") or "")))
                    data["services"] = services
                    domains["services"] = "ok"

    return domains, data, consumed, errors


def build_missing_fields(domains, inventory_status):
    out = []
    for domain in DOMAINS:
        state = domains.get(domain)
        if state == "ok":
            continue
        if state == "partial":
            out.append({"field": domain, "reason": "partial"})
        elif state == "not_collected":
            out.append({"field": domain, "reason": "not_mapped_from_source_tree"})
        else:
            reason = "missing_inventory" if inventory_status == "missing" else (inventory_status or "unavailable")
            out.append({"field": domain, "reason": reason})
    return out


## Source reading

def read_source_file(path, max_bytes):
    """Return (bytes, error_tuple_or_None). error_tuple = (status, message)."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return None, ("unreadable", str(exc))
    if path.name.endswith(".gz"):
        if size > max_bytes:
            return None, ("too_large", f"compressed size {size} exceeds limit {max_bytes}")
        try:
            with gzip.open(path, "rb") as handle:
                data = handle.read(max_bytes + 1)
        except Exception as exc:
            return None, ("unreadable", str(exc))
        if len(data) > max_bytes:
            return None, ("too_large", f"decompressed size exceeds limit {max_bytes}")
        return data, None
    if size > max_bytes:
        return None, ("too_large", f"size {size} exceeds limit {max_bytes}")
    try:
        return path.read_bytes(), None
    except OSError as exc:
        return None, ("unreadable", str(exc))


## Direct collection fallback

def _merge_dict_override(base, incoming):
    out = dict(base or {})
    for key, value in (incoming or {}).items():
        if value not in (None, ""):
            out[key] = value
    return out


def _direct_collected_at(obj):
    raw = obj.get("collected_at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return epoch_to_iso(raw)
    return _ts_iso(raw)


def _direct_os(obj):
    os_obj = obj.get("os")
    if not isinstance(os_obj, dict):
        return None
    out = {
        "name": _str(os_obj.get("name")),
        "version": _str(os_obj.get("version")),
        "vendor": _str(os_obj.get("vendor")),
        "type": _str(os_obj.get("family")),
        "arch": _str(os_obj.get("arch")),
        "kernel_version": _str(os_obj.get("kernel_version")),
        "service_pack": None,
        "install_date": None,
    }
    if any(out.get(k) for k in ("name", "version", "vendor", "type", "arch", "kernel_version")):
        return out
    return None


def _direct_system(obj):
    sys_obj = obj.get("system")
    out = {}
    if isinstance(sys_obj, dict):
        for key in ("manufacturer", "model", "product", "serial", "uuid"):
            value = _str(sys_obj.get(key))
            if value:
                out[key] = value
    host = _str(obj.get("hostname"))
    if host:
        out["hostname"] = host
    return out or None


def _direct_cpu(obj):
    cpu_obj = obj.get("cpu")
    if not isinstance(cpu_obj, dict):
        return None
    out = {
        "model": _str(cpu_obj.get("model")),
        "vendor": _str(cpu_obj.get("vendor")),
        "arch": _str(cpu_obj.get("arch")),
        "cpus": _num(cpu_obj.get("cpus")),
        "cores": _num(cpu_obj.get("cores")),
        "threads": _num(cpu_obj.get("threads")),
        "cores_per_cpu": None,
        "threads_per_cpu": None,
        "max_speed": None,
        "cache_size": None,
    }
    if any(out.get(k) not in (None, "", 0) for k in ("model", "vendor", "arch", "cpus", "cores", "threads")):
        return out
    return None


def _direct_memory(obj):
    mem_obj = obj.get("memory")
    if not isinstance(mem_obj, dict):
        return None
    out = {
        "total_ram_usable_bytes": _num(mem_obj.get("total_ram_usable_bytes")),
        "total_swap_bytes": _num(mem_obj.get("total_swap_bytes")),
    }
    if any((out.get(k) or 0) > 0 for k in out):
        return out
    return None


def _direct_storage(obj):
    disks = []
    raw_disks = obj.get("disks")
    if isinstance(raw_disks, list):
        for row in raw_disks:
            if not isinstance(row, dict):
                continue
            device = _str(row.get("device"))
            size = _num(row.get("size_bytes"))
            if not device and size is None:
                continue
            disks.append({
                "fsnode": device,
                "bus": None,
                "product": _str(row.get("model")),
                "vendor": None,
                "serial": None,
                "size_bytes": size,
                "type": _str(row.get("type")),
                "local": None,
            })
    disks.sort(key=lambda d: (d.get("fsnode") or "", d.get("product") or ""))
    filesystems = []
    raw_fs = obj.get("filesystems")
    if isinstance(raw_fs, list):
        for row in raw_fs:
            if not isinstance(row, dict):
                continue
            mountpoint = _str(row.get("mountpoint"))
            if not mountpoint:
                continue
            pct = row.get("use_percent")
            if isinstance(pct, (int, float)) and not isinstance(pct, bool):
                pct_text = str(int(pct)) if float(pct).is_integer() else str(pct)
            else:
                pct_text = _str(pct)
            filesystems.append({
                "device": _str(row.get("device")),
                "fstype": _str(row.get("fstype")),
                "mountpoint": mountpoint,
                "size_bytes": _num(row.get("total_bytes")),
                "used_bytes": _num(row.get("used_bytes")),
                "available_bytes": _num(row.get("available_bytes")),
                "used_percent": pct_text,
            })
    filesystems.sort(key=lambda f: (f.get("mountpoint") or "", f.get("device") or ""))
    if not disks and not filesystems:
        return None
    return {"disks": disks, "filesystems": filesystems}


def _direct_interfaces(obj):
    out = []
    raw = obj.get("interfaces")
    if isinstance(raw, list):
        index = 0
        for row in raw:
            if not isinstance(row, dict):
                continue
            name = _str(row.get("name"))
            if not name:
                continue
            index += 1
            state = (_str(row.get("state")) or "").lower()
            if state == "up":
                oper_status = 1
            elif state in ("down", "dormant", "lowerlayerdown", "notpresent"):
                oper_status = 0
            else:
                oper_status = None
            out.append({
                "index": index,
                "name": name,
                "alias": None,
                "mac_address": _str(row.get("mac")),
                "speed": None,
                "oper_status": oper_status,
                "port_type": None,
                "available": None,
            })
    return out or None


def _direct_addresses(obj):
    out = []
    raw = obj.get("addresses")
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            address = _str(row.get("address"))
            if not address:
                continue
            family = _str(row.get("family"))
            prefix = _num(row.get("prefix_length"))
            network = None
            broadcast = None
            if prefix is not None and family in ("ipv4", "ipv6"):
                try:
                    iface = ipaddress.ip_interface(f"{address}/{int(prefix)}")
                    network = str(iface.network.network_address)
                    broadcast = str(iface.network.broadcast_address)
                except ValueError:
                    network = None
                    broadcast = None
            out.append({
                "address": address,
                "device": _str(row.get("device")),
                "type": family,
                "network": network,
                "netmask": _str(row.get("netmask")),
                "prefix_length": prefix,
                "broadcast": broadcast,
            })
    out.sort(key=_addr_sort_key)
    return out or None


def _direct_packages(obj):
    out = []
    raw = obj.get("packages")
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            name = _str(row.get("name"))
            if not name:
                continue
            out.append({
                "name": name,
                "display_name": _str(row.get("display_name")) or name,
                "version": _str(row.get("version")),
                "vendor": _str(row.get("vendor")),
                "package_type": _str(row.get("package_type")),
                "install_date": _num(row.get("install_date")),
                "size": _num(row.get("size")),
                "language": _str(row.get("language")),
                "path": _str(row.get("path")),
            })
    out.sort(key=lambda p: ((p.get("display_name") or "").lower(), (p.get("version") or ""), (p.get("name") or "")))
    return out or None


def _direct_services(obj):
    out = []
    raw = obj.get("services")
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            name = _str(row.get("name"))
            if not name:
                continue
            out.append({
                "manager": _str(row.get("manager")),
                "name": name,
                "display_name": _str(row.get("display_name")),
                "state": _str(row.get("state")),
                "sub_state": _str(row.get("sub_state")),
                "start_mode": _str(row.get("start_mode")),
                "enabled_state": _str(row.get("enabled_state")),
            })
    out.sort(key=lambda s: ((s.get("manager") or ""), (s.get("name") or "")))
    return out or None


def read_direct_collection(direct_dir, hostname, max_bytes):
    if not direct_dir or not hostname_is_safe(hostname):
        return None
    base = Path(direct_dir)
    path = base / (hostname + ".json")
    try:
        if not path.is_file():
            return None
        if path.resolve().parent != base.resolve():
            return None
    except OSError:
        return None
    raw, err = read_source_file(path, max_bytes)
    if err is not None:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(obj, dict) or obj.get("schema") != DIRECT_COLLECTION_SCHEMA:
        return None
    return {"path": path, "data": obj}


def enrich_from_direct_collection(rec, direct_dir, max_bytes):
    loaded = read_direct_collection(direct_dir, rec.get("hostname"), max_bytes)
    if loaded is None:
        return
    obj = loaded["data"]
    inv = rec["inventory"]
    domains = rec["domains"]
    sources = inv.setdefault("sources", {})
    collected_iso = _direct_collected_at(obj)
    used = []

    def merge_dict_domain(domain, incoming):
        if not incoming:
            return
        existing = inv.get(domain) if isinstance(inv.get(domain), dict) else {}
        inv[domain] = _merge_dict_override(existing, incoming)
        domains[domain] = "ok"
        sources[domain] = DIRECT_COLLECTION_SOURCE
        used.append(domain)

    merge_dict_domain("os", _direct_os(obj))
    merge_dict_domain("system", _direct_system(obj))
    merge_dict_domain("cpu", _direct_cpu(obj))
    merge_dict_domain("memory", _direct_memory(obj))

    storage = _direct_storage(obj)
    if storage:
        existing = inv.get("storage") if isinstance(inv.get("storage"), dict) else {}
        merged = dict(existing)
        if storage.get("disks"):
            merged["disks"] = storage["disks"]
        if storage.get("filesystems"):
            merged["filesystems"] = storage["filesystems"]
        if merged.get("disks") or merged.get("filesystems"):
            inv["storage"] = merged
            domains["storage"] = "ok"
            sources["storage"] = DIRECT_COLLECTION_SOURCE
            used.append("storage")

    incoming = _direct_interfaces(obj)
    if incoming:
        inv["interfaces"] = incoming
        domains["interfaces"] = "ok"
        sources["interfaces"] = DIRECT_COLLECTION_SOURCE
        used.append("interfaces")

    incoming = _direct_addresses(obj)
    if incoming:
        inv["addresses"] = incoming
        domains["addresses"] = "ok"
        sources["addresses"] = DIRECT_COLLECTION_SOURCE
        used.append("addresses")

    incoming = _direct_packages(obj)
    if incoming:
        inv["packages"] = incoming
        domains["packages"] = "ok"
        sources["packages"] = DIRECT_COLLECTION_SOURCE
        used.append("packages")

    incoming = _direct_services(obj)
    if incoming:
        inv["services"] = incoming
        inv["services_collected_at"] = collected_iso
        inv["services_collection_status"] = "ok"
        domains["services"] = "ok"
        sources["services"] = DIRECT_COLLECTION_SOURCE
        used.append("services")

    rec["direct_collection"] = {
        "file": loaded["path"].name,
        "path": str(loaded["path"]),
        "mtime": mtime_iso(loaded["path"]),
        "collected_at": collected_iso,
        "domains_used": sorted(used),
    }
    if isinstance(rec.get("quality"), dict):
        rec["quality"]["missing_fields"] = build_missing_fields(domains, inv.get("status"))


def load_host_record(host_entry, inventory_dir, site, max_bytes, now, max_age_hours, generated_at,
                     direct_collection_dir=None):
    hostname = host_entry.get("name")
    record = {
        "asset_id": f"{site}:{hostname}",
        "source_site": site,
        "hostname": hostname,
        "monitoring": host_entry.get("monitoring"),
        "inventory": {
            "status": "missing",
            "source_file": None,
            "source_size_bytes": None,
            "source_mtime": None,
            "observed_at": None,
            "freshness": "unknown",
            "source_age_hours": None,
            "system": None,
            "os": None,
            "cpu": None,
            "memory": None,
            "storage": None,
            "interfaces": [],
            "addresses": [],
            "software": [],
            "packages": [],
            "services": [],
            "services_collected_at": None,
            "services_collection_status": None,
            "bios": None,
            "video": [],
            "network_adapters": [],
            "routes": [],
            "sources": {},
            "agent_cache": None,
            "cache_mtime": None,
        },
        "domains": {d: "unavailable" for d in DOMAINS},
        "quality": {"inventory": "missing", "missing_fields": [], "unmapped_paths": [], "errors": []},
        "provenance": {
            "adapter": INVENTORY_ADAPTER,
            "source": "local_file",
            "source_dir": str(inventory_dir),
            "source_format": SOURCE_TREE_FORMAT,
            "extracted_at": generated_at,
        },
        "lifecycle": "active",
    }

    def finish(status, message=None):
        record["inventory"]["status"] = status
        record["quality"]["inventory"] = status
        if message:
            record["quality"]["errors"].append(message)
        enrich_from_direct_collection(record, direct_collection_dir, max_bytes)
        record["quality"]["missing_fields"] = build_missing_fields(record["domains"], status)
        return record

    if not hostname_is_safe(hostname):
        return finish("invalid_hostname", "hostname rejected by filename safety check")

    inv_dir = Path(inventory_dir)
    try:
        inv_dir_resolved = inv_dir.resolve()
    except OSError:
        inv_dir_resolved = inv_dir
    chosen = None
    for suffix in (".json", ".json.gz"):
        cand = inv_dir / (hostname + suffix)
        try:
            if cand.is_file():
                chosen = cand
                break
        except OSError:
            continue
    if chosen is None:
        return finish("missing")
    try:
        if chosen.resolve().parent != inv_dir_resolved:
            return finish("invalid_hostname", "inventory path escapes inventory directory")
    except OSError:
        pass

    raw, err = read_source_file(chosen, max_bytes)
    if err is not None:
        return finish(err[0], err[1])
    try:
        tree = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return finish("malformed", f"JSON parse error: {exc}")
    if not isinstance(tree, dict) or not isinstance(tree.get("Nodes"), dict):
        return finish("unsupported", "inventory tree root is not a Checkmk tree object")

    domains, data, consumed, errors = normalize_inventory_tree(tree)
    all_paths = collect_node_paths(tree)
    unmapped = sorted(all_paths - consumed)
    freshness, age_hours = compute_freshness(None, now, max_age_hours)
    try:
        size = chosen.stat().st_size
    except OSError:
        size = None

    record["inventory"].update({
        "status": "ok",
        "source_file": chosen.name,
        "source_size_bytes": size,
        "source_mtime": mtime_iso(chosen),
        "observed_at": None,
        "freshness": freshness,
        "source_age_hours": age_hours,
        "system": data["system"],
        "os": data["os"],
        "cpu": data["cpu"],
        "memory": data["memory"],
        "storage": data["storage"],
        "interfaces": data["interfaces"],
        "addresses": data["addresses"],
        "software": data["software"],
        "packages": data["packages"],
        "services": data["services"],
        "services_collected_at": data["services_collected_at"],
        "services_collection_status": next((s.get("collection_status") for s in data["services"] if s.get("collection_status")), None),
        "bios": data["bios"],
        "video": data["video"],
        "network_adapters": data["network_adapters"],
        "routes": data["routes"],
    })
    record["domains"] = domains
    record["quality"]["inventory"] = "ok"
    record["quality"]["unmapped_paths"] = unmapped
    record["quality"]["errors"] = errors
    enrich_from_direct_collection(record, direct_collection_dir, max_bytes)
    record["quality"]["missing_fields"] = build_missing_fields(record["domains"], "ok")
    return record


## Host enumeration

LABEL_KEYS_KEEP = ("cmk/os_name", "cmk/os_version", "cmk/os_type", "cmk/os_family", "cmk/os_platform",
                   "cmk/device_type", "cmk/check_mk_server", "real_ip")


def _filter_labels(labels):
    if not isinstance(labels, dict):
        return None
    out = {}
    for key in LABEL_KEYS_KEEP:
        if labels.get(key) is not None:
            out[key] = _str(labels.get(key))
    return out or None


def build_monitoring(address, state, inventory_service, labels=None):
    result = {
        "state": state,
        "state_label": HOST_STATE_LABELS.get(state, "UNKNOWN") if isinstance(state, int) else None,
        "address": address,
        "inventory_service": inventory_service,
    }
    if labels:
        result["labels"] = labels
    return result


def run_lq(lq_bin, query, timeout):
    try:
        proc = subprocess.run([lq_bin], input=query, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:
        return None, str(exc)
    if proc.returncode != 0:
        return None, f"lq exited with code {proc.returncode}: {proc.stderr.strip()[:200]}"
    try:
        return json.loads(proc.stdout), None
    except Exception as exc:
        return None, f"invalid JSON from lq: {exc}"


def enumerate_livestatus(lq_bin, timeout=30):
    if "/" not in lq_bin:
        resolved = shutil.which(lq_bin)
        if resolved:
            lq_bin = resolved
    rows, err = run_lq(lq_bin, HOSTS_QUERY, timeout)
    if err:
        return None, f"livestatus host query failed: {err}"
    if not isinstance(rows, list):
        return None, "livestatus host query returned an unexpected payload"
    svc_rows, svc_err = run_lq(lq_bin, SERVICES_QUERY, timeout)
    services = {}
    if not svc_err and isinstance(svc_rows, list):
        for row in svc_rows:
            if not isinstance(row, list) or len(row) < 4:
                continue
            host_name, desc, state, last_check = row[0], row[1], row[2], row[3]
            services.setdefault(host_name, []).append((desc, state, last_check))
    hosts = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 3:
            continue
        name, address, state = row[0], row[1], row[2]
        labels = _filter_labels(row[3]) if len(row) > 3 else None
        if not isinstance(name, str) or not name:
            continue
        svc = None
        for desc, sstate, last_check in services.get(name, []):
            if isinstance(desc, str) and desc.endswith("HW/SW Inventory"):
                svc = {
                    "description": desc,
                    "state": sstate,
                    "state_label": SERVICE_STATE_LABELS.get(sstate, "UNKNOWN"),
                    "last_check": epoch_to_iso(last_check),
                }
                break
        hosts[name] = {
            "name": name,
            "address": address,
            "state": state,
            "monitoring": build_monitoring(address, state, svc, labels),
        }
    return {
        "source": "livestatus",
        "captured_at": iso_utc(utc_now()),
        "hosts": hosts,
        "services_error": svc_err,
    }, None


def load_host_list_json(path):
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"cannot read host list: {exc}"
    source = "file"
    captured = None
    rows = obj
    if isinstance(obj, dict):
        rows = obj.get("hosts")
        source = str(obj.get("source") or "file")
        captured = obj.get("captured_at")
    if not isinstance(rows, list):
        return None, "host list JSON must be a list or an object with a hosts list"
    hosts = {}
    for item in rows:
        inv_svc = None
        if isinstance(item, str):
            name, address, state = item, None, None
        elif isinstance(item, dict):
            name = item.get("name") or item.get("hostname")
            address = item.get("address")
            state = item.get("state")
            inv_svc = item.get("inventory_service")
        else:
            return None, "unsupported host list entry"
        if not isinstance(name, str) or not name:
            return None, "host list entry without name"
        hosts[name] = {
            "name": name,
            "address": address,
            "state": state,
            "monitoring": build_monitoring(address, state, inv_svc if isinstance(inv_svc, dict) else None),
        }
    return {
        "source": source,
        "captured_at": captured or iso_utc(utc_now()),
        "hosts": hosts,
        "services_error": None,
    }, None


## Change detection

def software_map(record):
    result = {}
    for entry in (record.get("inventory") or {}).get("software") or []:
        key = (entry.get("kind") or "", entry.get("name") or "")
        version = entry.get("version") if entry.get("version") is not None else ""
        result.setdefault(key, set()).add(str(version))
    return {key: sorted(values) for key, values in result.items()}


def interfaces_map(record):
    result = {}
    for item in (record.get("inventory") or {}).get("interfaces") or []:
        result[str(item.get("index"))] = {
            "name": item.get("name"),
            "alias": item.get("alias"),
            "mac_address": item.get("mac_address"),
            "speed": item.get("speed"),
            "oper_status": item.get("oper_status"),
            "port_type": item.get("port_type"),
        }
    return result


def addresses_map(record):
    result = {}
    for item in (record.get("inventory") or {}).get("addresses") or []:
        key = f"{item.get('device')}|{item.get('address')}"
        result[key] = {
            "type": item.get("type"),
            "network": item.get("network"),
            "netmask": item.get("netmask"),
            "prefix_length": item.get("prefix_length"),
            "broadcast": item.get("broadcast"),
        }
    return result


def services_map(record):
    result = {}
    for entry in (record.get("inventory") or {}).get("services") or []:
        key = "%s|%s" % (entry.get("manager") or "", entry.get("name") or "")
        result[key] = {
            "display_name": entry.get("display_name"),
            "state": entry.get("state"),
            "sub_state": entry.get("sub_state"),
            "start_mode": entry.get("start_mode"),
            "enabled_state": entry.get("enabled_state"),
        }
    return result


def packages_map(record):
    result = {}
    for entry in (record.get("inventory") or {}).get("packages") or []:
        key = entry.get("display_name") or entry.get("name") or ""
        version = entry.get("version") or ""
        result.setdefault(key, set()).add(str(version))
    return {key: sorted(values) for key, values in result.items()}


def _enumeration_complete(snapshot):
    enum = snapshot.get("enumeration") or {}
    return bool(enum.get("full")) and enum.get("status") == "ok"


def snapshot_diff(baseline, current):
    out = {
        "schema_version": SCHEMA_VERSION,
        "baseline_generated_at": baseline.get("generated_at"),
        "current_generated_at": current.get("generated_at"),
        "hosts_added": [],
        "hosts_removed": [],
        "changes": [],
        "suppressed": [],
    }
    base_full = _enumeration_complete(baseline)
    cur_full = _enumeration_complete(current)
    base_map = {h.get("asset_id"): h for h in baseline.get("hosts", [])}
    cur_map = {h.get("asset_id"): h for h in current.get("hosts", [])}
    out["hosts_added"] = sorted(aid for aid in cur_map if aid not in base_map)
    removed = sorted(aid for aid in base_map if aid not in cur_map)
    if base_full and cur_full:
        out["hosts_removed"] = removed
    else:
        for aid in removed:
            out["suppressed"].append({"asset_id": aid, "kind": "host_removed", "reason": "enumeration_not_complete_or_filtered"})

    for aid in sorted(set(base_map) & set(cur_map)):
        base, cur = base_map[aid], cur_map[aid]
        base_status = (base.get("inventory") or {}).get("status")
        cur_status = (cur.get("inventory") or {}).get("status")
        if base_status != "ok" or cur_status != "ok":
            if base_status == "ok" and cur_status != "ok":
                out["suppressed"].append({"asset_id": aid, "kind": "inventory_unavailable_current", "reason": f"current_status_{cur_status}"})
            elif base_status != "ok" and cur_status == "ok":
                out["changes"].append({"asset_id": aid, "domain": "inventory", "kind": "inventory_appeared", "before": base_status, "after": cur_status})
            continue
        base_domains = base.get("domains") or {}
        cur_domains = cur.get("domains") or {}

        if base_domains.get("software") == "ok" and cur_domains.get("software") == "ok":
            bmap = software_map(base)
            cmap = software_map(cur)
            for key in sorted(set(bmap) | set(cmap)):
                label = f"{key[0]}:{key[1]}"
                if key not in bmap:
                    out["changes"].append({"asset_id": aid, "domain": "software", "kind": "software_added", "item": label, "after": cmap[key]})
                elif key not in cmap:
                    out["changes"].append({"asset_id": aid, "domain": "software", "kind": "software_removed", "item": label, "before": bmap[key]})
                elif bmap[key] != cmap[key]:
                    out["changes"].append({"asset_id": aid, "domain": "software", "kind": "software_changed", "item": label, "before": bmap[key], "after": cmap[key]})
        elif software_map(base) != software_map(cur):
            out["suppressed"].append({"asset_id": aid, "domain": "software", "kind": "software_diff", "reason": "software_domain_not_available_in_both_snapshots"})

        if base_domains.get("packages") == "ok" and cur_domains.get("packages") == "ok":
            bmap = packages_map(base)
            cmap = packages_map(cur)
            for key in sorted(set(bmap) | set(cmap)):
                if key not in bmap:
                    out["changes"].append({"asset_id": aid, "domain": "packages", "kind": "package_added", "item": key, "after": cmap[key]})
                elif key not in cmap:
                    out["changes"].append({"asset_id": aid, "domain": "packages", "kind": "package_removed", "item": key, "before": bmap[key]})
                elif bmap[key] != cmap[key]:
                    out["changes"].append({"asset_id": aid, "domain": "packages", "kind": "package_changed", "item": key, "before": bmap[key], "after": cmap[key]})
        elif packages_map(base) != packages_map(cur):
            out["suppressed"].append({"asset_id": aid, "domain": "packages", "kind": "packages_diff", "reason": "packages_domain_not_available_in_both_snapshots"})

        if base_domains.get("services") == "ok" and cur_domains.get("services") == "ok":
            bmap = services_map(base)
            cmap = services_map(cur)
            for key in sorted(set(bmap) | set(cmap)):
                if key not in bmap:
                    out["changes"].append({"asset_id": aid, "domain": "services", "kind": "service_added", "item": key, "after": cmap[key]})
                elif key not in cmap:
                    out["changes"].append({"asset_id": aid, "domain": "services", "kind": "service_removed", "item": key, "before": bmap[key]})
                elif bmap[key] != cmap[key]:
                    out["changes"].append({"asset_id": aid, "domain": "services", "kind": "service_changed", "item": key, "before": bmap[key], "after": cmap[key]})
        elif services_map(base) != services_map(cur):
            out["suppressed"].append({"asset_id": aid, "domain": "services", "kind": "services_diff", "reason": "services_domain_not_available_in_both_snapshots"})

        if base_domains.get("interfaces") == "ok" and cur_domains.get("interfaces") == "ok":
            bmap = interfaces_map(base)
            cmap = interfaces_map(cur)
            for key in sorted(set(bmap) | set(cmap)):
                if key not in bmap:
                    out["changes"].append({"asset_id": aid, "domain": "interfaces", "kind": "interface_added", "item": key, "after": cmap[key]})
                elif key not in cmap:
                    out["changes"].append({"asset_id": aid, "domain": "interfaces", "kind": "interface_removed", "item": key, "before": bmap[key]})
                elif bmap[key] != cmap[key]:
                    out["changes"].append({"asset_id": aid, "domain": "interfaces", "kind": "interface_changed", "item": key, "before": bmap[key], "after": cmap[key]})
        elif interfaces_map(base) != interfaces_map(cur):
            out["suppressed"].append({"asset_id": aid, "domain": "interfaces", "kind": "interfaces_diff", "reason": "interfaces_domain_not_available_in_both_snapshots"})

        if base_domains.get("addresses") == "ok" and cur_domains.get("addresses") == "ok":
            bmap = addresses_map(base)
            cmap = addresses_map(cur)
            for key in sorted(set(bmap) | set(cmap)):
                if key not in bmap:
                    out["changes"].append({"asset_id": aid, "domain": "addresses", "kind": "address_added", "item": key, "after": cmap[key]})
                elif key not in cmap:
                    out["changes"].append({"asset_id": aid, "domain": "addresses", "kind": "address_removed", "item": key, "before": bmap[key]})
                elif bmap[key] != cmap[key]:
                    out["changes"].append({"asset_id": aid, "domain": "addresses", "kind": "address_changed", "item": key, "before": bmap[key], "after": cmap[key]})
        elif addresses_map(base) != addresses_map(cur):
            out["suppressed"].append({"asset_id": aid, "domain": "addresses", "kind": "addresses_diff", "reason": "addresses_domain_not_available_in_both_snapshots"})

        base_mem = (base.get("inventory") or {}).get("memory")
        cur_mem = (cur.get("inventory") or {}).get("memory")
        if base_mem != cur_mem:
            out["changes"].append({"asset_id": aid, "domain": "memory", "kind": "memory_changed", "before": base_mem, "after": cur_mem})

        base_host = ((base.get("inventory") or {}).get("system") or {}).get("hostname")
        cur_host = ((cur.get("inventory") or {}).get("system") or {}).get("hostname")
        if base_host != cur_host:
            out["changes"].append({"asset_id": aid, "domain": "system", "kind": "reported_hostname_changed", "before": base_host, "after": cur_host})

    out["summary"] = {
        "hosts_added": len(out["hosts_added"]),
        "hosts_removed": len(out["hosts_removed"]),
        "changes": len(out["changes"]),
        "suppressed": len(out["suppressed"]),
    }
    return out


## Output rendering

def compute_counts(records):
    counts = {
        "hosts_in_scope": len(records),
        "inventory_ok": 0,
        "inventory_missing": 0,
        "inventory_error": 0,
        "inventory_service_present": 0,
        "inventory_service_ok": 0,
        "freshness_fresh": 0,
        "freshness_stale": 0,
        "freshness_unknown": 0,
        "hosts_with_unmapped_paths": 0,
        "hosts_with_agent_cache": 0,
        "hosts_with_direct_collection": 0,
    }
    for rec in records:
        status = (rec.get("inventory") or {}).get("status")
        if status == "ok":
            counts["inventory_ok"] += 1
        elif status == "missing":
            counts["inventory_missing"] += 1
        else:
            counts["inventory_error"] += 1
        svc = ((rec.get("monitoring") or {}).get("inventory_service")) or None
        if svc:
            counts["inventory_service_present"] += 1
            if svc.get("state") == 0:
                counts["inventory_service_ok"] += 1
        freshness = (rec.get("inventory") or {}).get("freshness")
        if freshness == "fresh":
            counts["freshness_fresh"] += 1
        elif freshness == "stale":
            counts["freshness_stale"] += 1
        else:
            counts["freshness_unknown"] += 1
        if (rec.get("quality") or {}).get("unmapped_paths"):
            counts["hosts_with_unmapped_paths"] += 1
        if (rec.get("inventory") or {}).get("agent_cache"):
            counts["hosts_with_agent_cache"] += 1
        if rec.get("direct_collection"):
            counts["hosts_with_direct_collection"] += 1
    return counts


def _cache_section(data, name):
    pattern = re.compile(rb"^<<<" + re.escape(name.encode("ascii")) + rb"(?::[^>]*)?>>>\r?\n(.*?)(?=^<<<|\Z)", re.S | re.M)
    match = pattern.search(data)
    return match.group(1).decode("utf-8", "replace") if match else None


def _parse_mem_section(text):
    out = {}
    for line in text.splitlines():
        match = re.match(r"^\s*(MemTotal|SwapTotal):\s+(\d+)\s*kB", line)
        if match:
            out[match.group(1)] = int(match.group(2)) * 1024
    return out


def _parse_df_lines(text, tab_separated=False):
    filesystems = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t") if tab_separated else line.split(None, 6)
        if len(parts) < 7:
            continue
        device, fstype, total, used, avail, pct, mountpoint = [p.strip() for p in parts[:7]]
        try:
            size_bytes = int(total) * 1024
            used_bytes = int(used) * 1024
            avail_bytes = int(avail) * 1024
        except ValueError:
            continue
        filesystems.append({
            "device": device, "fstype": fstype, "mountpoint": mountpoint,
            "size_bytes": size_bytes, "used_bytes": used_bytes, "available_bytes": avail_bytes,
            "used_percent": pct.rstrip("%"),
        })
    filesystems.sort(key=lambda f: (f.get("mountpoint") or "", f.get("device") or ""))
    return filesystems


def _parse_systemd_units(text):
    unit_files = {}
    all_units = {}
    block = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            block = line[1:-1]
            continue
        if block == "list-unit-files":
            parts = line.split()
            if len(parts) >= 2:
                unit_files[parts[0]] = parts[1]
        elif block == "all":
            parts = line.split(None, 4)
            if len(parts) >= 4:
                all_units[parts[0]] = (parts[2], parts[3], parts[4] if len(parts) > 4 else "")
    services = []
    for unit, (active, sub, desc) in all_units.items():
        if not unit.endswith(".service"):
            continue
        services.append({
            "manager": "systemd", "name": unit, "display_name": desc,
            "state": active, "sub_state": sub, "start_mode": "",
            "enabled_state": unit_files.get(unit, ""), "collected_at": "", "collection_status": "ok",
        })
    for unit, state in unit_files.items():
        if unit in all_units or not unit.endswith(".service"):
            continue
        services.append({
            "manager": "systemd", "name": unit, "display_name": "",
            "state": "", "sub_state": "", "start_mode": "",
            "enabled_state": state, "collected_at": "", "collection_status": "ok",
        })
    services.sort(key=lambda s: ((s.get("manager") or ""), (s.get("name") or "")))
    return services


def _parse_windows_services(text):
    services = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        state, _, start_mode = parts[1].partition("/")
        services.append({
            "manager": "windows", "name": parts[0], "display_name": parts[2] if len(parts) > 2 else "",
            "state": state, "sub_state": "", "start_mode": start_mode,
            "enabled_state": "", "collected_at": "", "collection_status": "ok",
        })
    services.sort(key=lambda s: ((s.get("manager") or ""), (s.get("name") or "")))
    return services


def read_agent_cache(cache_dir, hostname, max_bytes):
    if not cache_dir or not hostname_is_safe(hostname):
        return None
    path = Path(cache_dir) / hostname
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    try:
        if path.resolve().parent != Path(cache_dir).resolve():
            return None
    except OSError:
        pass
    return {"path": path, "data": data}


def enrich_from_labels(rec):
    mon = rec.get("monitoring") or {}
    labels = mon.get("labels") or {}
    os_name = labels.get("cmk/os_name")
    if not os_name:
        return
    inv = rec["inventory"]
    if inv.get("os") is None:
        inv["os"] = {
            "name": os_name,
            "version": labels.get("cmk/os_version"),
            "vendor": None,
            "type": labels.get("cmk/os_type"),
            "arch": None,
            "kernel_version": None,
            "service_pack": None,
            "install_date": None,
        }
        inv.setdefault("sources", {})["os"] = "host_labels"
        if rec["domains"].get("os") != "ok":
            rec["domains"]["os"] = "ok"


def enrich_from_agent_cache(rec, cache_dir, max_bytes):
    cache = read_agent_cache(cache_dir, rec.get("hostname"), max_bytes)
    if cache is None:
        return
    data = cache["data"]
    mtime = mtime_iso(cache["path"])
    inv = rec["inventory"]
    domains = rec["domains"]
    sources = inv.setdefault("sources", {})
    used = []
    mem_text = _cache_section(data, "mem")
    if mem_text:
        parsed = _parse_mem_section(mem_text)
        if parsed.get("MemTotal"):
            mem = inv.get("memory") or {}
            if mem.get("total_ram_usable_bytes") is None:
                mem["total_ram_usable_bytes"] = parsed["MemTotal"]
            if mem.get("total_swap_bytes") is None and parsed.get("SwapTotal"):
                mem["total_swap_bytes"] = parsed["SwapTotal"]
            inv["memory"] = mem
            if domains.get("memory") != "ok":
                domains["memory"] = "ok"
                sources["memory"] = "checkmk_agent_cache"
            used.append("mem")
    df_text = _cache_section(data, "df_v2")
    tab_separated = False
    if not df_text:
        df_text = _cache_section(data, "df")
        tab_separated = True
    if df_text:
        filesystems = _parse_df_lines(df_text, tab_separated=tab_separated)
        if filesystems:
            storage = inv.get("storage") or {"disks": []}
            storage["filesystems"] = filesystems
            inv["storage"] = storage
            if domains.get("storage") != "ok":
                domains["storage"] = "partial"
                sources["storage"] = "checkmk_agent_cache"
            used.append("df" if tab_separated else "df_v2")
    services = []
    sysd_text = _cache_section(data, "systemd_units")
    if sysd_text:
        services = _parse_systemd_units(sysd_text)
        used.append("systemd_units")
    else:
        win_text = _cache_section(data, "services")
        if win_text:
            services = _parse_windows_services(win_text)
            used.append("services")
    if services and domains.get("services") != "ok":
        for svc in services:
            svc["collected_at"] = mtime or ""
        inv["services"] = services
        inv["services_collected_at"] = mtime
        domains["services"] = "ok"
        sources["services"] = "checkmk_agent_cache"
    inv["agent_cache"] = {"file": cache["path"].name, "mtime": mtime, "sections_used": used}
    inv["cache_mtime"] = mtime


def compute_coverage(records, required_domains):
    required = [d for d in required_domains if d in DOMAINS]
    incomplete = []
    for rec in records:
        inv = rec.get("inventory") or {}
        domains = rec.get("domains") or {}
        missing = [d for d in required if domains.get(d) != "ok"]
        if not missing:
            continue
        any_ok = any(domains.get(d) == "ok" for d in DOMAINS)
        reason = "domains_not_ok" if (inv.get("status") == "ok" or any_ok) else "inventory_missing"
        incomplete.append({"host": rec.get("hostname"), "reason": reason, "missing_domains": missing})
    return {
        "status": "complete" if not incomplete else "partial",
        "required_domains": required,
        "hosts_total": len(records),
        "hosts_incomplete": len(incomplete),
        "incomplete": incomplete,
    }


def write_json_file(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_csv_file(path, headers, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for row in rows:
            writer.writerow([csv_safe(v) for v in row])


def write_csv_tables(run_dir, records):
    hosts_rows = []
    for rec in records:
        inv = rec.get("inventory") or {}
        mon = rec.get("monitoring") or {}
        svc = mon.get("inventory_service") or {}
        mem = inv.get("memory") or {}
        domains = rec.get("domains") or {}
        missing_domains = sorted(d for d in DOMAINS if domains.get(d) != "ok")
        hosts_rows.append([
            rec.get("asset_id"), rec.get("hostname"), mon.get("state_label"), mon.get("address"),
            inv.get("status"), svc.get("state_label"), svc.get("last_check"), inv.get("freshness"),
            inv.get("source_file"), inv.get("source_size_bytes"), inv.get("source_mtime"), inv.get("observed_at"),
            ((inv.get("system") or {}).get("hostname")),
            mem.get("total_ram_usable_bytes"), mem.get("total_swap_bytes"),
            len(inv.get("interfaces") or []), len(inv.get("addresses") or []), len(inv.get("software") or []),
            ";".join(missing_domains), len((rec.get("quality") or {}).get("unmapped_paths") or []),
            ((inv.get("os") or {}).get("name")), ((inv.get("cpu") or {}).get("model")),
            len(inv.get("packages") or []), len((inv.get("storage") or {}).get("disks") or []),
            len(inv.get("services") or []),
        ])
    write_csv_file(run_dir / "hosts.csv", [
        "asset_id", "hostname", "monitoring_state", "monitoring_address", "inventory_status",
        "inventory_service_state", "inventory_service_last_check", "freshness", "source_file",
        "source_size_bytes", "source_mtime", "observed_at", "reported_hostname",
        "memory_total_ram_usable_bytes", "memory_total_swap_bytes",
        "interfaces_count", "addresses_count", "software_count", "missing_domains", "unmapped_paths_count",
        "os_name", "cpu_model", "packages_count", "disks_count", "services_count",
    ], hosts_rows)

    iface_rows = []
    addr_rows = []
    sw_rows = []
    miss_rows = []
    fs_rows = []
    for rec in records:
        inv = rec.get("inventory") or {}
        for itf in inv.get("interfaces") or []:
            iface_rows.append([
                rec.get("asset_id"), rec.get("hostname"), itf.get("index"), itf.get("name"), itf.get("alias"),
                itf.get("mac_address"), itf.get("speed"), itf.get("oper_status"), itf.get("port_type"), itf.get("available"),
            ])
        for addr in inv.get("addresses") or []:
            addr_rows.append([
                rec.get("asset_id"), rec.get("hostname"), addr.get("address"), addr.get("device"), addr.get("type"),
                addr.get("network"), addr.get("netmask"), addr.get("prefix_length"), addr.get("broadcast"),
            ])
        for fs in (inv.get("storage") or {}).get("filesystems") or []:
            fs_rows.append([
                rec.get("asset_id"), rec.get("hostname"), fs.get("device"), fs.get("fstype"), fs.get("mountpoint"),
                fs.get("size_bytes"), fs.get("used_bytes"), fs.get("available_bytes"), fs.get("used_percent"),
            ])
        for entry in inv.get("software") or []:
            details = entry.get("details") or {}
            detail_text = "; ".join(f"{k}={details[k]}" for k in sorted(details))
            sw_rows.append([rec.get("asset_id"), rec.get("hostname"), entry.get("kind"), entry.get("name"), entry.get("version"), detail_text])
        for pkg in inv.get("packages") or []:
            details = {}
            for key in ("name", "vendor", "package_type", "install_date", "size", "language", "path"):
                if pkg.get(key) not in (None, ""):
                    details[key] = pkg.get(key)
            detail_text = "; ".join(f"{k}={details[k]}" for k in sorted(details))
            sw_rows.append([rec.get("asset_id"), rec.get("hostname"), "package", pkg.get("display_name") or pkg.get("name"), pkg.get("version"), detail_text])
        for miss in (rec.get("quality") or {}).get("missing_fields") or []:
            miss_rows.append([rec.get("asset_id"), rec.get("hostname"), miss.get("field"), miss.get("reason")])

    write_csv_file(run_dir / "interfaces.csv", [
        "asset_id", "hostname", "index", "name", "alias", "mac_address", "speed", "oper_status", "port_type", "available",
    ], iface_rows)
    write_csv_file(run_dir / "addresses.csv", [
        "asset_id", "hostname", "address", "device", "type", "network", "netmask", "prefix_length", "broadcast",
    ], addr_rows)
    write_csv_file(run_dir / "software.csv", [
        "asset_id", "hostname", "kind", "name", "version", "details",
    ], sw_rows)
    svc_rows = []
    for rec in records:
        inv = rec.get("inventory") or {}
        for svc in inv.get("services") or []:
            svc_rows.append([
                rec.get("asset_id"), rec.get("hostname"), svc.get("manager"), svc.get("name"),
                svc.get("display_name"), svc.get("state"), svc.get("sub_state"),
                svc.get("start_mode"), svc.get("enabled_state"),
            ])
    write_csv_file(run_dir / "services.csv", [
        "asset_id", "hostname", "manager", "name", "display_name", "state", "sub_state", "start_mode", "enabled_state",
    ], svc_rows)
    write_csv_file(run_dir / "filesystems.csv", [
        "asset_id", "hostname", "device", "fstype", "mountpoint", "size_bytes", "used_bytes", "available_bytes", "used_percent",
    ], fs_rows)
    write_csv_file(run_dir / "missing_fields.csv", [
        "asset_id", "hostname", "field", "reason",
    ], miss_rows)


def _esc(value):
    if value is None:
        return ""
    return html.escape(str(value))


def _cell(value):
    if value is None:
        return "not collected"
    return html.escape(str(value))


def _html_table(headers, rows):
    out = ["<table>", "<thead><tr>" + "".join(f"<th>{_esc(h)}</th>" for h in headers) + "</tr></thead>", "<tbody>"]
    for row in rows:
        out.append("<tr>" + "".join(f"<td>{_cell(v)}</td>" for v in row) + "</tr>")
    out.append("</tbody></table>")
    return "\n".join(out)


def render_html(manifest, snapshot, changes):
    css = (
        "body{font-family:system-ui,Arial,sans-serif;margin:24px;color:#1b1f23;background:#fff}"
        "h1{font-size:22px}h2{font-size:18px;margin-top:28px}h3{font-size:15px;margin-top:18px}"
        "table{border-collapse:collapse;margin:8px 0;font-size:13px}"
        "th,td{border:1px solid #d0d7de;padding:4px 8px;text-align:left;vertical-align:top}"
        "th{background:#f6f8fa}.muted{color:#57606a}.warn{color:#9a6700}.err{color:#cf222e}.ok{color:#1a7f37}"
        "article{border-top:2px solid #d0d7de;margin-top:24px;padding-top:8px}code{font-size:12px}"
        "@media print{body{margin:8mm}article{page-break-inside:avoid}}"
    )
    parts = ["<!DOCTYPE html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
             f"<title>Documentary HW/SW inventory - {_esc(manifest.get('site'))}</title>",
             f"<style>{css}</style>", "</head>", "<body>"]
    parts.append("<h1>Documentary HW/SW inventory</h1>")
    parts.append(
        f'<p class="muted">Site: {_esc(manifest.get("site"))} | Checkmk: {_esc(manifest.get("checkmk_version"))} | '
        f'Generated: {_esc(manifest.get("generated_at"))} | Run: {_esc(manifest.get("run_id"))} | '
        f'Exporter: {_esc(manifest.get("exporter"))} {_esc(manifest.get("exporter_version"))} | '
        f'Status: {_esc(manifest.get("run_status"))}</p>'
    )
    enum = manifest.get("enumeration") or {}
    scope = manifest.get("scope") or {}
    parts.append("<h2>Scope and coverage</h2>")
    parts.append(_html_table(["item", "value"], [
        ["Reported hosts", enum.get("count")],
        ["Host enumeration source", enum.get("source")],
        ["Enumeration captured at", enum.get("captured_at")],
        ["Full enumeration (no filter)", scope.get("full_enumeration")],
        ["Selected hosts filter", ", ".join(scope.get("selected_hosts") or []) or "none"],
        ["Inventory source", manifest.get("inventory_adapter")],
        ["Inventory directory", manifest.get("inventory_dir")],
    ]))
    counts = manifest.get("counts") or {}
    parts.append(_html_table(["metric", "count"], [[k, v] for k, v in counts.items()]))
    if manifest.get("errors"):
        parts.append('<p class="warn">Run notes: ' + _esc("; ".join(str(e) for e in manifest.get("errors"))) + "</p>")

    if changes is not None:
        cs = changes.get("summary") or {}
        parts.append("<h2>Changes against baseline</h2>")
        parts.append(_html_table(["metric", "count"], [[k, v] for k, v in cs.items()]))
        change_rows = []
        for ch in changes.get("changes") or []:
            change_rows.append([ch.get("asset_id"), ch.get("domain"), ch.get("kind"), ch.get("item"),
                                json.dumps(ch.get("before"), ensure_ascii=False), json.dumps(ch.get("after"), ensure_ascii=False)])
        if change_rows:
            parts.append(_html_table(["host", "domain", "change", "item", "before", "after"], change_rows))
        if changes.get("suppressed"):
            parts.append("<h3>Suppressed changes</h3>")
            parts.append(_html_table(["host", "domain", "kind", "reason"],
                                     [[s.get("asset_id"), s.get("domain"), s.get("kind"), s.get("reason")] for s in changes.get("suppressed")]))
        if changes.get("hosts_added"):
            parts.append("<p>Hosts added: " + _esc(", ".join(changes.get("hosts_added"))) + "</p>")
        if changes.get("hosts_removed"):
            parts.append("<p>Hosts removed: " + _esc(", ".join(changes.get("hosts_removed"))) + "</p>")

    parts.append("<h2>Hosts</h2>")
    for rec in snapshot.get("hosts") or []:
        inv = rec.get("inventory") or {}
        mon = rec.get("monitoring") or {}
        svc = mon.get("inventory_service") or {}
        quality = rec.get("quality") or {}
        status = inv.get("status")
        status_class = "ok" if status == "ok" else ("warn" if status == "missing" else "err")
        parts.append(f'<article id="host-{_esc(rec.get("hostname"))}">')
        parts.append(f"<h2>{_esc(rec.get('hostname'))}</h2>")
        parts.append(
            f'<p>Asset: <code>{_esc(rec.get("asset_id"))}</code> | Inventory: <strong class="{status_class}">{_esc(status)}</strong> | '
            f'Freshness: {_esc(inv.get("freshness"))} | Monitoring state: {_esc(mon.get("state_label"))} | '
            f'Inventory service: {_esc(svc.get("state_label") or "absent")}</p>'
        )
        if status == "ok":
            system = inv.get("system") or {}
            mem = inv.get("memory") or {}
            os_info = inv.get("os") or {}
            cpu_info = inv.get("cpu") or {}
            bios_info = inv.get("bios") or {}
            storage_info = inv.get("storage") or {}
            parts.append("<h3>System and memory</h3>")
            parts.append(_html_table(["field", "value"], [
                ["reported hostname", system.get("hostname")],
                ["manufacturer", system.get("manufacturer")],
                ["model", system.get("model")],
                ["product", system.get("product")],
                ["serial", system.get("serial")],
                ["uuid", system.get("uuid")],
                ["total RAM usable (bytes)", mem.get("total_ram_usable_bytes")],
                ["total swap (bytes)", mem.get("total_swap_bytes")],
                ["total vmalloc (bytes)", mem.get("total_vmalloc_bytes")],
            ]))
            parts.append("<h3>Operating system and CPU</h3>")
            parts.append(_html_table(["field", "value"], [
                ["os name", os_info.get("name")],
                ["os version", os_info.get("version")],
                ["os vendor", os_info.get("vendor")],
                ["os type", os_info.get("type")],
                ["kernel / build", os_info.get("kernel_version")],
                ["architecture", os_info.get("arch")],
                ["cpu model", cpu_info.get("model")],
                ["cpu vendor", cpu_info.get("vendor")],
                ["cpu sockets", cpu_info.get("cpus")],
                ["cpu cores", cpu_info.get("cores")],
                ["cpu threads", cpu_info.get("threads")],
                ["bios vendor", bios_info.get("vendor")],
                ["bios version", bios_info.get("version")],
            ]))
            parts.append("<h3>Storage disks</h3>")
            disk_rows = [[d.get("fsnode"), d.get("product"), d.get("vendor"), d.get("bus"), d.get("size_bytes"), d.get("serial"), d.get("type")] for d in storage_info.get("disks") or []]
            parts.append(_html_table(["device", "product", "vendor", "bus", "size_bytes", "serial", "type"], disk_rows))
            parts.append("<h3>Interfaces</h3>")
            iface_rows = [[i.get("index"), i.get("name"), i.get("alias"), i.get("mac_address"), i.get("speed"),
                           i.get("oper_status"), i.get("port_type"), i.get("available")] for i in inv.get("interfaces") or []]
            parts.append(_html_table(["index", "name", "alias", "mac", "speed (source units)", "oper_state", "port_type", "available"], iface_rows))
            parts.append("<h3>Addresses</h3>")
            addr_rows = [[a.get("address"), a.get("device"), a.get("type"), a.get("network"), a.get("netmask"),
                          a.get("prefix_length"), a.get("broadcast")] for a in inv.get("addresses") or []]
            parts.append(_html_table(["address", "device", "type", "network", "netmask", "prefix_length", "broadcast"], addr_rows))
            if inv.get("network_adapters"):
                parts.append("<h3>Network adapters</h3>")
                na_rows = [[n.get("name"), n.get("mac_address"), n.get("speed"), n.get("type")] for n in inv.get("network_adapters") or []]
                parts.append(_html_table(["name", "mac", "speed (source units)", "type"], na_rows))
            if inv.get("routes"):
                parts.append("<h3>Routes</h3>")
                rt_rows = [[r.get("target"), r.get("gateway"), r.get("device"), r.get("type")] for r in inv.get("routes") or []]
                parts.append(_html_table(["target", "gateway", "device", "type"], rt_rows))
            parts.append("<h3>Componenti di monitoraggio (Checkmk)</h3>")
            sw_rows = []
            for entry in inv.get("software") or []:
                details = entry.get("details") or {}
                detail_text = "; ".join(f"{k}={details[k]}" for k in sorted(details))
                sw_rows.append([entry.get("kind"), entry.get("name"), entry.get("version"), detail_text])
            parts.append(_html_table(["kind", "name", "version", "details"], sw_rows))
            parts.append("<h3>Installed packages</h3>")
            pkg_rows = []
            for pkg in inv.get("packages") or []:
                pkg_rows.append([pkg.get("display_name"), pkg.get("version"), pkg.get("vendor"), pkg.get("package_type"), pkg.get("install_date")])
            parts.append(_html_table(["name", "version", "vendor", "type", "install_date"], pkg_rows))
            parts.append("<h3>System services</h3>")
            svc_rows = []
            for svc in inv.get("services") or []:
                svc_rows.append([svc.get("name"), svc.get("display_name"), svc.get("state"), svc.get("sub_state"), svc.get("start_mode"), svc.get("enabled_state")])
            parts.append(_html_table(["name", "display_name", "state", "sub_state", "start_mode", "enabled_state"], svc_rows))
        if quality.get("missing_fields"):
            parts.append("<h3>Missing fields</h3>")
            parts.append(_html_table(["field", "reason"], [[m.get("field"), m.get("reason")] for m in quality.get("missing_fields") or []]))
        if quality.get("unmapped_paths"):
            parts.append("<h3>Unmapped inventory paths</h3>")
            parts.append("<ul>" + "".join(f"<li><code>{_esc(p)}</code></li>" for p in quality.get("unmapped_paths") or []) + "</ul>")
        if quality.get("errors"):
            parts.append('<p class="err">Errors: ' + _esc("; ".join(str(e) for e in quality.get("errors") or [])) + "</p>")
        prov = rec.get("provenance") or {}
        parts.append("<h3>Provenance</h3>")
        parts.append(_html_table(["field", "value"], [
            ["adapter", prov.get("adapter")],
            ["source file", inv.get("source_file")],
            ["source file mtime (diagnostic only)", inv.get("source_mtime")],
            ["observed at (source)", inv.get("observed_at")],
            ["extracted at", prov.get("extracted_at")],
        ]))
        parts.append("</article>")
    parts.append('<hr><p class="muted">Read-only documentary export of Checkmk HW/SW inventory data. No Checkmk data was modified.</p>')
    parts.append("</body></html>")
    return "\n".join(parts)


## Run orchestration

def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=f"Documentary HW/SW inventory exporter for Checkmk v{VERSION}")
    parser.add_argument("--self-test", action="store_true", help="run built-in self-tests and exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--site", default=os.environ.get("OMD_SITE"),
                        help="Checkmk site name (default: $OMD_SITE)")
    parser.add_argument("--inventory-dir", default=None,
                        help="Checkmk inventory directory (default: $OMD_ROOT/var/check_mk/inventory)")
    parser.add_argument("--output-dir", default=None,
                        help="Output directory for run snapshots")
    parser.add_argument("--livestatus", action="store_true",
                        help="enumerate hosts and inventory services via local Livestatus (lq)")
    parser.add_argument("--lq", default="lq", help="path to the lq binary (default: lq)")
    parser.add_argument("--host-list-json", default=None,
                        help="JSON file with the host list (list of names or object with a hosts list)")
    parser.add_argument("--host", action="append", default=[],
                        help="restrict the export to this exact hostname (repeatable)")
    parser.add_argument("--formats", default="json,pdf,csv",
                        help="comma-separated output formats: json,pdf,csv,html (default: json,pdf,csv)")
    parser.add_argument("--language", default="it", choices=["it", "en"],
                        help="document language for the PDF (default: it)")
    parser.add_argument("--client", default=None,
                        help="client or perimeter label shown on the PDF cover")
    parser.add_argument("--document-title", default="Inventario hardware e software",
                        help="document title shown on the PDF cover")
    parser.add_argument("--revision", default="1.0",
                        help="document revision label shown on the PDF cover (default: 1.0)")
    parser.add_argument("--font-dir", default=None,
                        help="directory with TTF fonts (LiberationSans or DejaVuSans) for the PDF")
    parser.add_argument("--agent-cache-dir", default=None,
                        help="Checkmk agent cache directory used as fallback data source (default: $OMD_ROOT/tmp/check_mk/cache)")
    parser.add_argument("--direct-collection-dir", default=None,
                        help="directory with direct collector JSON files (<hostname>.json, schema documentary-direct-collection-1)")
    parser.add_argument("--ignore-hosts", default="",
                        help="comma-separated hostnames excluded from scope, coverage and counts")
    parser.add_argument("--required-domains", default="os,cpu,memory,storage,packages",
                        help="comma-separated domains required for coverage complete (default: os,cpu,memory,storage,packages)")
    parser.add_argument("--pdf-invariant", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--baseline", default=None,
                        help="previous inventory.json to compute changes against")
    parser.add_argument("--max-source-age-hours", type=float, default=48.0,
                        help="freshness threshold in hours when a source observation time is known (default: 48)")
    parser.add_argument("--max-file-bytes", type=int, default=10 * 1024 * 1024,
                        help="maximum inventory file size in bytes (default: 10485760)")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 when the run is partial or inventory errors were found")
    parser.add_argument("--checkmk-version", default=os.environ.get("OMD_VERSION", "unknown"),
                        help="Checkmk version label recorded in the manifest")
    return parser.parse_args(argv)


def _load_pdf_renderer():
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    except Exception:
        pass
    import documentary_inventory_pdf
    return documentary_inventory_pdf


def export_run(opts):
    site = opts.site
    if not site:
        print("ERROR: --site is required (or run in a site context with OMD_SITE set)", file=sys.stderr)
        return 2
    inventory_dir = opts.inventory_dir
    if not inventory_dir and os.environ.get("OMD_ROOT"):
        inventory_dir = str(Path(os.environ["OMD_ROOT"]) / "var" / "check_mk" / "inventory")
    if not inventory_dir:
        print("ERROR: --inventory-dir is required (or run in a site context with OMD_ROOT set)", file=sys.stderr)
        return 2
    if not opts.output_dir:
        print("ERROR: --output-dir is required", file=sys.stderr)
        return 2
    if bool(opts.livestatus) == bool(opts.host_list_json):
        print("ERROR: choose exactly one host source: --livestatus or --host-list-json", file=sys.stderr)
        return 2
    formats = [f.strip().lower() for f in (opts.formats or "").split(",") if f.strip()]
    if not formats or any(f not in VALID_FORMATS for f in formats):
        print(f"ERROR: --formats must be a subset of {', '.join(VALID_FORMATS)}", file=sys.stderr)
        return 2
    if "pdf" in formats:
        try:
            renderer = _load_pdf_renderer()
            pdf_ok, pdf_err = renderer.pdf_available()
        except Exception as exc:
            pdf_ok, pdf_err = False, str(exc)
        if not pdf_ok:
            print(f"ERROR: PDF format requested but the PDF renderer is unavailable: {pdf_err}", file=sys.stderr)
            return 2
    inv_dir = Path(inventory_dir)
    if not inv_dir.is_dir():
        print(f"ERROR: inventory directory not found: {inv_dir}", file=sys.stderr)
        return 2
    out_dir = Path(opts.output_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"ERROR: cannot create output directory: {exc}", file=sys.stderr)
        return 2
    lock_path = out_dir / ".lock"
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.close(fd)
    except FileExistsError:
        print(f"ERROR: another export holds the lock {lock_path}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"ERROR: cannot create lock file: {exc}", file=sys.stderr)
        return 2
    try:
        return export_locked(opts, out_dir, inv_dir, site, formats)
    finally:
        try:
            lock_path.unlink()
        except OSError:
            pass


def export_locked(opts, out_dir, inv_dir, site, formats):
    if opts.livestatus:
        enum, err = enumerate_livestatus(opts.lq, timeout=30)
    else:
        enum, err = load_host_list_json(opts.host_list_json)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    cache_dir = getattr(opts, "agent_cache_dir", None)
    if cache_dir is None and os.environ.get("OMD_ROOT"):
        cache_dir = str(Path(os.environ["OMD_ROOT"]) / "tmp" / "check_mk" / "cache")
    if cache_dir is None:
        try:
            candidate = inv_dir.resolve().parent.parent.parent / "tmp" / "check_mk" / "cache"
            if candidate.is_dir():
                cache_dir = str(candidate)
        except OSError:
            cache_dir = None
    now = utc_now()
    generated_at = iso_utc(now)
    requested = [h for h in (opts.host or []) if isinstance(h, str) and h]
    ignore_names = {h.strip() for h in (getattr(opts, "ignore_hosts", "") or "").split(",") if h.strip()}
    if requested:
        names = sorted(set(requested))
        full = False
    else:
        names = sorted(enum["hosts"].keys())
        full = True
    ignored_names = sorted(n for n in names if n in ignore_names)
    if ignored_names:
        ignored_set = set(ignored_names)
        names = [n for n in names if n not in ignored_set]
    missing_from_enum = [n for n in names if n not in enum["hosts"]] if requested else []
    run_notes = []
    if ignored_names:
        run_notes.append(f"hosts ignored by --ignore-hosts: {len(ignored_names)} ({', '.join(ignored_names)})")
    if enum.get("services_error"):
        run_notes.append(f"inventory service query failed: {enum.get('services_error')}")
    if missing_from_enum:
        run_notes.append("requested hosts not in enumeration: " + ", ".join(missing_from_enum))
    direct_collection_dir = getattr(opts, "direct_collection_dir", None)
    if direct_collection_dir and not Path(direct_collection_dir).is_dir():
        run_notes.append(f"direct collection directory not found: {direct_collection_dir}")

    enumeration = {
        "source": enum["source"],
        "captured_at": enum["captured_at"],
        "count": len(enum["hosts"]),
        "full": full,
        "filters": requested,
        "status": "ok",
        "hosts_not_in_enumeration": missing_from_enum,
    }

    records = []
    for name in names:
        entry = enum["hosts"].get(name)
        if entry is None:
            entry = {"name": name, "address": None, "state": None, "monitoring": build_monitoring(None, None, None)}
        rec = load_host_record(entry, inv_dir, site, opts.max_file_bytes, now, opts.max_source_age_hours, generated_at,
                               direct_collection_dir=direct_collection_dir)
        enrich_from_labels(rec)
        enrich_from_agent_cache(rec, cache_dir, opts.max_file_bytes)
        rec["quality"]["missing_fields"] = build_missing_fields(rec["domains"], rec["inventory"]["status"])
        records.append(rec)

    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "exporter": EXPORTER,
        "exporter_version": VERSION,
        "site": site,
        "generated_at": generated_at,
        "enumeration": enumeration,
        "hosts": records,
    }

    baseline = None
    if opts.baseline:
        try:
            baseline = json.loads(Path(opts.baseline).read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"ERROR: cannot read baseline snapshot: {exc}", file=sys.stderr)
            return 2
        if not isinstance(baseline, dict) or not isinstance(baseline.get("hosts"), list):
            print("ERROR: baseline snapshot is not a valid inventory.json", file=sys.stderr)
            return 2
        if baseline.get("schema_version") != SCHEMA_VERSION:
            print(f"ERROR: unsupported baseline schema version: {baseline.get('schema_version')}", file=sys.stderr)
            return 2

    changes = snapshot_diff(baseline, snapshot) if baseline is not None else None
    counts = compute_counts(records)
    run_status = "complete" if counts["inventory_error"] == 0 else "partial"
    required_domains = [d.strip() for d in (opts.required_domains or "").split(",") if d.strip()]
    coverage = compute_coverage(records, required_domains)

    run_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(2)
    run_dir = out_dir / "runs" / run_id
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        print(f"ERROR: cannot create run directory: {exc}", file=sys.stderr)
        return 2

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "exporter": EXPORTER,
        "exporter_version": VERSION,
        "run_id": run_id,
        "generated_at": generated_at,
        "site": site,
        "checkmk_version": opts.checkmk_version,
        "source_tree_format": SOURCE_TREE_FORMAT,
        "inventory_adapter": INVENTORY_ADAPTER,
        "inventory_dir": str(inv_dir),
        "direct_collection_dir": direct_collection_dir,
        "scope": {"selected_hosts": requested, "full_enumeration": full, "ignored_hosts": ignored_names},
        "enumeration": enumeration,
        "formats": formats,
        "baseline": opts.baseline,
        "max_source_age_hours": opts.max_source_age_hours,
        "max_file_bytes": opts.max_file_bytes,
        "run_status": run_status,
        "coverage": coverage,
        "counts": counts,
        "errors": run_notes,
        "changes": changes.get("summary") if changes is not None else None,
        "document": {
            "language": opts.language,
            "client": opts.client or site,
            "document_title": opts.document_title,
            "revision": opts.revision,
        },
    }

    written = []
    try:
        if "json" in formats:
            write_json_file(run_dir / "inventory.json", snapshot)
            written.append("inventory.json")
        if changes is not None:
            write_json_file(run_dir / "changes.json", changes)
            written.append("changes.json")
        if "csv" in formats:
            write_csv_tables(run_dir, records)
            written.extend(["hosts.csv", "interfaces.csv", "addresses.csv", "software.csv", "missing_fields.csv"])
        if "html" in formats:
            (run_dir / "index.html").write_text(render_html(manifest, snapshot, changes), encoding="utf-8")
            written.append("index.html")
        if "pdf" in formats:
            renderer = _load_pdf_renderer()
            pdf_opts = {
                "language": opts.language,
                "client": opts.client or site,
                "document_title": opts.document_title,
                "revision": opts.revision,
                "font_dir": opts.font_dir,
                "invariant": bool(getattr(opts, "pdf_invariant", False)),
            }
            renderer.render_pdf(manifest, snapshot, changes, pdf_opts, run_dir / "inventario.pdf")
            written.append("inventario.pdf")
        write_json_file(run_dir / "manifest.json", manifest)
        written.append("manifest.json")
    except OSError as exc:
        print(f"ERROR: failed to write outputs: {exc}", file=sys.stderr)
        return 2

    missing_files = [name for name in written if not (run_dir / name).is_file()]
    if missing_files:
        print(f"ERROR: outputs not written: {', '.join(missing_files)}", file=sys.stderr)
        return 2

    if run_status == "complete" and coverage.get("status") == "complete":
        pointer_tmp = out_dir / "LATEST.tmp"
        pointer_tmp.write_text(run_id + "\n", encoding="utf-8")
        os.replace(str(pointer_tmp), str(out_dir / "LATEST"))

    print(
        f"run_id={run_id} run_status={run_status} coverage={coverage.get('status')} hosts_in_scope={counts['hosts_in_scope']} "
        f"inventory_ok={counts['inventory_ok']} inventory_missing={counts['inventory_missing']} "
        f"inventory_error={counts['inventory_error']} ignored_hosts={len(ignored_names)} output_dir={run_dir}"
    )
    if opts.strict and (run_status != "complete" or coverage.get("status") != "complete"):
        return 1
    return 0


## Self-test

def _synthetic_tree(hostname="synthetic-host", ram=17179869184, with_software=True, extra_app=None):
    """Synthetic inventory tree with the verified Checkmk 2.5 node layout and fake values."""
    apps = {}
    if with_software:
        apps["demo-agent"] = {
            "Attributes": {"Pairs": {"version": "1.2.3"}},
            "Table": {},
            "Nodes": {
                "local_checks": {
                    "Attributes": {},
                    "Table": {"KeyColumns": ["name"], "Rows": [
                        {"name": "check_demo", "version": "unversioned", "cache_interval": None},
                    ]},
                    "Nodes": {},
                },
            },
        }
        apps["check_mk"] = {
            "Attributes": {"Pairs": {"num_versions": 1, "num_sites": 1}},
            "Table": {},
            "Nodes": {
                "sites": {"Attributes": {}, "Table": {"KeyColumns": ["site"], "Rows": [
                    {"site": "demo", "used_version": "9.9.9p1.community", "autostart": True},
                ]}, "Nodes": {}},
                "versions": {"Attributes": {}, "Table": {"KeyColumns": ["version"], "Rows": [
                    {"version": "9.9.9p1.community", "num_sites": 1, "number": "9.9.9p1", "edition": "community", "demo": False},
                ]}, "Nodes": {}},
                "cluster": {"Attributes": {"Pairs": {"is_cluster": False}}, "Table": {}, "Nodes": {}},
            },
        }
        if extra_app:
            apps[extra_app] = {"Attributes": {"Pairs": {"version": "0.1"}}, "Table": {}, "Nodes": {}}
    nodes = {
        "networking": {
            "Attributes": {"Pairs": {"hostname": hostname, "available_ethernet_ports": 0, "total_ethernet_ports": 1, "total_interfaces": 1}},
            "Table": {},
            "Nodes": {
                "interfaces": {"Attributes": {}, "Table": {"KeyColumns": ["index"], "Rows": [
                    {"index": 1, "description": "eth0", "alias": "eth0", "speed": 1000, "phys_address": "02:00:00:00:00:01", "oper_status": 1, "port_type": 6, "available": False},
                ]}, "Nodes": {}},
                "addresses": {"Attributes": {}, "Table": {"KeyColumns": ["address", "device"], "Rows": [
                    {"address": "198.51.100.10", "device": "eth0", "type": "ipv4", "network": "198.51.100.0", "netmask": "255.255.255.0", "prefixlength": 24, "broadcast": "198.51.100.255"},
                ]}, "Nodes": {}},
            },
        },
        "hardware": {
            "Attributes": {},
            "Table": {},
            "Nodes": {
                "memory": {"Attributes": {"Pairs": {"total_ram_usable": ram, "total_swap": 1073741824, "total_vmalloc": 35184372087808}}, "Table": {}, "Nodes": {}},
            },
        },
    }
    if with_software:
        nodes["software"] = {"Attributes": {}, "Table": {}, "Nodes": {"applications": {"Attributes": {}, "Table": {}, "Nodes": apps}}}
    return {"Attributes": {}, "Table": {}, "Nodes": nodes}


def _synthetic_full_tree(hostname="synthetic-full"):
    """Synthetic complete client tree (Windows-like) with fake values."""
    tree = _synthetic_tree(hostname)
    nodes = tree["Nodes"]
    nodes["hardware"]["Nodes"]["cpu"] = {"Attributes": {"Pairs": {"model": "Synthetic CPU", "vendor": "synthetic", "arch": "x86_64", "cpus": 1, "cores": 4, "threads": 8, "cores_per_cpu": 4, "threads_per_cpu": 8, "max_speed": 2000000000.0, "cache_size": 8192}}, "Table": {}, "Nodes": {}}
    nodes["hardware"]["Nodes"]["system"] = {"Attributes": {"Pairs": {"manufacturer": "Synthetic Vendor", "model": "Model X", "product": "Enclosure", "serial": "SERIAL-0001", "uuid": "00000000-0000-0000-0000-000000000001", "family": "family"}}, "Table": {}, "Nodes": {}}
    nodes["hardware"]["Nodes"]["storage"] = {"Attributes": {}, "Table": {}, "Nodes": {"disks": {"Attributes": {}, "Table": {"KeyColumns": ["fsnode"], "Rows": [{"fsnode": "\\\\.\\PHYSICALDRIVE0", "bus": "NVMe", "product": "Synthetic Disk", "vendor": "synthetic", "serial": "DISK-0001", "size": 512000000000, "type": "Fixed", "local": True}]}, "Nodes": {}}}}
    nodes["hardware"]["Nodes"]["video"] = {"Attributes": {}, "Table": {"KeyColumns": ["name"], "Rows": [{"name": "Synthetic GPU", "driver_version": "1.2.3", "driver_date": "2026-01-01", "graphic_memory": 1024}]}, "Nodes": {}}
    nodes["hardware"]["Nodes"]["nwadapter"] = {"Attributes": {}, "Table": {"KeyColumns": ["name"], "Rows": [{"name": "Synthetic NIC", "macaddress": "02:00:00:00:00:02", "speed": 1000000000, "type": "Ethernet 802.3", "gateway": ""}]}, "Nodes": {}}
    nodes["networking"]["Nodes"]["routes"] = {"Attributes": {}, "Table": {"KeyColumns": ["gateway", "target"], "Rows": [{"device": "eth0", "gateway": "198.51.100.1", "target": "0.0.0.0/0", "type": "indirect"}]}, "Nodes": {}}
    nodes["software"]["Nodes"]["os"] = {"Attributes": {"Pairs": {"name": "Synthetic OS", "version": "1.0", "vendor": "Synthetic", "type": "Linux", "arch": "x86_64", "kernel_version": "6.0.0", "service_pack": "", "install_date": 1700000000}}, "Table": {}, "Nodes": {}}
    nodes["software"]["Nodes"]["bios"] = {"Attributes": {"Pairs": {"vendor": "Synthetic BIOS", "version": "1.0", "model": "M", "date": 1700000000}}, "Table": {}, "Nodes": {}}
    nodes["software"]["Nodes"]["packages"] = {"Attributes": {}, "Table": {"KeyColumns": ["name"], "Rows": [
        {"name": "pkg-a", "version": "1.2", "vendor": "Vendor A", "package_type": "installer", "summary": "Package A", "install_date": 1700000000, "size": None, "language": "", "path": ""},
        {"name": "pkg-b", "version": "2.0", "vendor": "Vendor B", "package_type": "registry", "summary": "Package B", "install_date": None, "size": 1234, "language": "en", "path": "C:/x"},
    ]}, "Nodes": {}}
    nodes["software"]["Nodes"]["documentary_inventory"] = {"Attributes": {"Pairs": {"collected_at": "2026-01-01T00:00:00Z", "collection_status": "ok"}}, "Table": {}, "Nodes": {"services": {"Attributes": {"Pairs": {"collected_at": "2026-01-01T00:00:00Z", "collection_status": "ok"}}, "Table": {"KeyColumns": ["manager", "name"], "Rows": [
        {"manager": "systemd", "name": "nginx.service", "display_name": "nginx", "state": "active", "sub_state": "running", "start_mode": "enabled", "enabled_state": "enabled"},
        {"manager": "systemd", "name": "cups.service", "display_name": "CUPS", "state": "inactive", "sub_state": "dead", "start_mode": "disabled", "enabled_state": "disabled"},
    ]}, "Nodes": {}}}}
    return tree


def _synthetic_direct_collection(hostname="host-direct", ram=8589934592):
    """Synthetic direct collector JSON (schema documentary-direct-collection-1) with fake values."""
    return {
        "schema": "documentary-direct-collection-1",
        "hostname": hostname,
        "collected_at": 1767225600,
        "os": {"name": "Synthetic Linux", "version": "24.04", "family": "debian",
               "arch": "x86_64", "kernel_version": "6.8.0-test"},
        "system": {"manufacturer": "Synthetic Vendor", "model": "Direct Model",
                   "product": "Direct Product", "serial": "DIRECT-0001",
                   "uuid": "00000000-0000-0000-0000-000000000002"},
        "cpu": {"model": "Synthetic Direct CPU", "vendor": "synthetic", "arch": "x86_64",
                "cpus": 1, "cores": 2, "threads": 4},
        "memory": {"total_ram_usable_bytes": ram, "total_swap_bytes": 1073741824},
        "disks": [{"device": "sda", "size_bytes": 21474836480, "type": "disk", "model": "Synthetic Disk"}],
        "filesystems": [{"mountpoint": "/", "device": "/dev/sda1", "fstype": "ext4",
                         "total_bytes": 20000000000, "used_bytes": 5000000000,
                         "available_bytes": 15000000000, "use_percent": 25}],
        "interfaces": [{"name": "eth0", "mac": "02:00:00:00:00:10", "state": "up"},
                       {"name": "lo", "mac": "00:00:00:00:00:00", "state": "up"}],
        "addresses": [{"address": "198.51.100.20", "device": "eth0", "family": "ipv4",
                       "netmask": "255.255.255.0", "prefix_length": 24}],
        "packages": [{"name": "direct-pkg-a", "version": "1.0", "package_type": "dpkg"},
                     {"name": "direct-pkg-b", "version": "2.0", "package_type": "dpkg"}],
        "services": [
            {"manager": "systemd", "name": "ssh.service", "display_name": "OpenSSH", "state": "active",
             "sub_state": "running", "start_mode": "", "enabled_state": "enabled"},
            {"manager": "systemd", "name": "cron.service", "display_name": "Periodic", "state": "inactive",
             "sub_state": "dead", "start_mode": "", "enabled_state": "disabled"},
        ],
    }


def self_test():
    failures = []

    def check(name, cond, detail=""):
        print(f"{'PASS' if cond else 'FAIL'} {name}" + (f" [{detail}]" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    def run_cli(argv):
        args = list(argv)
        if "--formats" not in args and "--pdf-invariant" not in args:
            args = args + ["--formats", "json,html,csv"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = main(args)
        return rc, buf.getvalue()

    def read_json(path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def runs_of(out):
        base = out / "runs"
        return set(p.name for p in base.iterdir()) if base.is_dir() else set()

    now = utc_now()
    check("freshness unknown without observation time", compute_freshness(None, now, 48)[0] == "unknown")
    check("freshness stale", compute_freshness(iso_utc(now - datetime.timedelta(hours=72)), now, 48)[0] == "stale")
    check("freshness fresh", compute_freshness(iso_utc(now - datetime.timedelta(hours=1)), now, 48)[0] == "fresh")
    check("unsafe hostnames rejected", not hostname_is_safe("../etc/passwd") and not hostname_is_safe("a/b") and not hostname_is_safe(".hidden") and hostname_is_safe("host.example-1"))
    check("csv injection neutralized", csv_safe("=SUM(A1)") == "'=SUM(A1)" and csv_safe("+cmd") == "'+cmd" and csv_safe("plain") == "plain")

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        inv = tmp / "inv"
        inv.mkdir()
        out = tmp / "out"

        def put(path, obj, gz=False):
            data = json.dumps(obj).encode("utf-8")
            if gz:
                with gzip.open(path, "wb") as handle:
                    handle.write(data)
            else:
                path.write_bytes(data)

        put(inv / "host-a.json", _synthetic_tree("host-a"))
        put(inv / "host-b.json.gz", _synthetic_tree("host-b"), gz=True)
        (inv / "host-bad.json").write_text("{not json", encoding="utf-8")
        hosts_list = tmp / "hosts-mixed.json"
        hosts_list.write_text(json.dumps({"source": "test-fixture", "captured_at": "2026-01-01T00:00:00Z",
                                         "hosts": ["host-a", "host-b", "host-bad"]}), encoding="utf-8")
        base_args = ["--site", "demo", "--inventory-dir", str(inv), "--output-dir", str(out),
                     "--host-list-json", str(hosts_list)]

        before = runs_of(out)
        rc, log = run_cli(base_args)
        new = runs_of(out) - before
        check("partial run exits 0 without --strict", rc == 0, f"rc={rc} log={log[:200]}")
        check("run directory created", len(new) == 1)
        run_partial = out / "runs" / sorted(new)[0]
        check("LATEST not written on partial run", not (out / "LATEST").exists())
        manifest = read_json(run_partial / "manifest.json")
        counts = manifest.get("counts") or {}
        check("manifest counts for mixed run",
              counts.get("hosts_in_scope") == 3 and counts.get("inventory_ok") == 2
              and counts.get("inventory_missing") == 0 and counts.get("inventory_error") == 1,
              json.dumps(counts))
        check("run status partial", manifest.get("run_status") == "partial")
        snapshot = read_json(run_partial / "inventory.json")
        recs = {r["hostname"]: r for r in snapshot["hosts"]}
        host_a = recs["host-a"]
        check("synthetic host normalized",
              host_a["inventory"]["status"] == "ok"
              and host_a["inventory"]["memory"]["total_ram_usable_bytes"] == 17179869184
              and len(host_a["inventory"]["interfaces"]) == 1
              and len(host_a["inventory"]["addresses"]) == 1)
        kinds = sorted(e["kind"] for e in host_a["inventory"]["software"])
        check("software kinds extracted",
              kinds == ["application", "application", "application_setting", "checkmk_site", "local_check"], str(kinds))
        check("unmapped paths empty for verified layout", host_a["quality"]["unmapped_paths"] == [], str(host_a["quality"]["unmapped_paths"]))
        missing = sorted(m["field"] for m in host_a["quality"]["missing_fields"])
        check("unmapped domains reported in missing fields", missing == ["cpu", "os", "packages", "services", "storage"], str(missing))
        check("gz fallback read", recs["host-b"]["inventory"]["status"] == "ok"
              and recs["host-b"]["inventory"]["source_file"] == "host-b.json.gz")
        check("malformed json reported", recs["host-bad"]["inventory"]["status"] == "malformed")
        check("csv outputs written", all((run_partial / n).is_file() for n in
                                         ("hosts.csv", "interfaces.csv", "addresses.csv", "software.csv", "missing_fields.csv")))
        check("html output written", (run_partial / "index.html").is_file())

        rc, _ = run_cli(base_args + ["--strict"])
        check("strict returns 1 on partial run", rc == 1, f"rc={rc}")

        put(inv / "host-a.json", _synthetic_full_tree("host-a"))
        put(inv / "host-b.json.gz", _synthetic_full_tree("host-b"), gz=True)
        hosts_ok = tmp / "hosts-ok.json"
        hosts_ok.write_text(json.dumps(["host-a", "host-b"]), encoding="utf-8")
        args_ok = ["--site", "demo", "--inventory-dir", str(inv), "--output-dir", str(out),
                   "--host-list-json", str(hosts_ok)]
        before = runs_of(out)
        rc, _ = run_cli(args_ok)
        run1 = out / "runs" / sorted(runs_of(out) - before)[0]
        manifest1 = read_json(run1 / "manifest.json")
        check("complete run status", rc == 0 and manifest1.get("run_status") == "complete")
        check("LATEST updated on complete run", (out / "LATEST").is_file()
              and (out / "LATEST").read_text(encoding="utf-8").strip() == manifest1.get("run_id"))

        before = runs_of(out)
        rc, _ = run_cli(args_ok + ["--baseline", str(run1 / "inventory.json")])
        run2 = out / "runs" / sorted(runs_of(out) - before)[0]
        changes2 = read_json(run2 / "changes.json")
        summary2 = changes2.get("summary") or {}
        check("unchanged data yields no changes",
              summary2.get("changes") == 0 and summary2.get("hosts_added") == 0
              and summary2.get("hosts_removed") == 0 and summary2.get("suppressed") == 0, json.dumps(summary2))

        put(inv / "host-a.json", _synthetic_tree("host-a", with_software=True, extra_app="new-app"))
        before = runs_of(out)
        rc, _ = run_cli(args_ok + ["--baseline", str(run1 / "inventory.json")])
        run3 = out / "runs" / sorted(runs_of(out) - before)[0]
        changes3 = read_json(run3 / "changes.json")
        items = [(c.get("kind"), c.get("item")) for c in changes3.get("changes") or []]
        check("software added detected", ("software_added", "application:new-app") in items, str(items))

        put(inv / "host-a.json", _synthetic_tree("host-a", with_software=False))
        before = runs_of(out)
        rc, _ = run_cli(args_ok + ["--baseline", str(run1 / "inventory.json")])
        run4 = out / "runs" / sorted(runs_of(out) - before)[0]
        changes4 = read_json(run4 / "changes.json")
        removed_sw = [c for c in changes4.get("changes") or [] if c.get("kind") == "software_removed"]
        suppressed4 = changes4.get("suppressed") or []
        check("removals suppressed when software domain unavailable", removed_sw == []
              and any(s.get("kind") == "software_diff" for s in suppressed4), str(suppressed4))
        put(inv / "host-a.json", _synthetic_tree("host-a"))

        hosts_one = tmp / "hosts-one.json"
        hosts_one.write_text(json.dumps(["host-a"]), encoding="utf-8")
        args_one = ["--site", "demo", "--inventory-dir", str(inv), "--output-dir", str(out),
                    "--host-list-json", str(hosts_one)]
        before = runs_of(out)
        rc, _ = run_cli(args_one + ["--baseline", str(run1 / "inventory.json")])
        run5 = out / "runs" / sorted(runs_of(out) - before)[0]
        changes5 = read_json(run5 / "changes.json")
        check("host removal reported only with complete enumeration", "demo:host-b" in (changes5.get("hosts_removed") or []))

        before = runs_of(out)
        rc, _ = run_cli(args_ok + ["--host", "host-a", "--baseline", str(run1 / "inventory.json")])
        run6 = out / "runs" / sorted(runs_of(out) - before)[0]
        changes6 = read_json(run6 / "changes.json")
        check("filtered run suppresses host removal",
              (changes6.get("hosts_removed") or []) == []
              and any(s.get("kind") == "host_removed" for s in changes6.get("suppressed") or []))

        hosts_evil = tmp / "hosts-evil.json"
        hosts_evil.write_text(json.dumps(["../etc/passwd"]), encoding="utf-8")
        before = runs_of(out)
        rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv), "--output-dir", str(out),
                         "--host-list-json", str(hosts_evil)])
        run7 = out / "runs" / sorted(runs_of(out) - before)[0]
        snap7 = read_json(run7 / "inventory.json")
        check("path traversal hostname rejected", snap7["hosts"][0]["inventory"]["status"] == "invalid_hostname")

        before = runs_of(out)
        rc, _ = run_cli(args_ok + ["--max-file-bytes", "50"])
        run8 = out / "runs" / sorted(runs_of(out) - before)[0]
        snap8 = read_json(run8 / "inventory.json")
        check("oversize file reported as too_large", all(h["inventory"]["status"] == "too_large" for h in snap8["hosts"]))

        inv2 = tmp / "inv2"
        inv2.mkdir()
        put(inv2 / "host-x.json", _synthetic_tree("host-x", extra_app="<script>alert(1)</script>"))
        put(inv2 / "host-y.json", _synthetic_tree("host-y", extra_app="=SUM(A1)"))
        hosts_x = tmp / "hosts-x.json"
        hosts_x.write_text(json.dumps(["host-x", "host-y"]), encoding="utf-8")
        out2 = tmp / "out2"
        rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv2), "--output-dir", str(out2),
                         "--host-list-json", str(hosts_x)])
        run_x = sorted((out2 / "runs").iterdir())[0]
        html_text = (run_x / "index.html").read_text(encoding="utf-8")
        csv_text = (run_x / "software.csv").read_text(encoding="utf-8")
        check("html escaping applied", "<script>alert(1)</script>" not in html_text and "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text)
        check("csv formula injection neutralized in output", "'=SUM(A1)" in csv_text and "\n=SUM(" not in csv_text and ",=SUM(" not in csv_text)

        out3 = tmp / "out3"
        out3.mkdir()
        (out3 / ".lock").write_text("123\n", encoding="utf-8")
        rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv), "--output-dir", str(out3),
                         "--host-list-json", str(hosts_ok)])
        check("parallel run blocked by lock", rc == 2)

        stale_latest = (out / "LATEST").read_text(encoding="utf-8").strip() if (out / "LATEST").is_file() else None
        rc, _ = run_cli(base_args)
        check("failed/partial run keeps previous LATEST",
              (out / "LATEST").read_text(encoding="utf-8").strip() == stale_latest)

        inv3 = tmp / "inv3"
        inv3.mkdir()
        put(inv3 / "host-full.json", _synthetic_full_tree("host-full"))
        hosts_full = tmp / "hosts-full.json"
        hosts_full.write_text(json.dumps(["host-full"]), encoding="utf-8")
        out4 = tmp / "out4"
        rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv3), "--output-dir", str(out4),
                         "--host-list-json", str(hosts_full)])
        run_full = sorted((out4 / "runs").iterdir())[0]
        snap_full = read_json(run_full / "inventory.json")
        host_full = snap_full["hosts"][0]
        check("full tree domains mapped",
              all(host_full["domains"].get(d) == "ok" for d in ("system", "os", "cpu", "memory", "storage", "interfaces", "addresses", "software", "packages", "services")),
              json.dumps(host_full["domains"]))
        check("full tree no unmapped paths", host_full["quality"]["unmapped_paths"] == [], str(host_full["quality"]["unmapped_paths"]))
        check("os/cpu/system/storage extracted",
              host_full["inventory"]["os"]["name"] == "Synthetic OS"
              and host_full["inventory"]["cpu"]["cores"] == 4
              and host_full["inventory"]["system"]["serial"] == "SERIAL-0001"
              and host_full["inventory"]["storage"]["disks"][0]["size_bytes"] == 512000000000)
        pk_names = [p["display_name"] for p in host_full["inventory"]["packages"]]
        check("packages extracted", pk_names == ["Package A", "Package B"], str(pk_names))
        svc_names = [s["name"] for s in host_full["inventory"]["services"]]
        check("services extracted", svc_names == ["cups.service", "nginx.service"] and host_full["inventory"]["services_collected_at"] == "2026-01-01T00:00:00Z", str(svc_names))
        check("full tree missing fields empty", host_full["quality"]["missing_fields"] == [], str(host_full["quality"]["missing_fields"]))
        html_full = (run_full / "index.html").read_text(encoding="utf-8")
        check("packages and os rendered in html", "Package A" in html_full and "Synthetic OS" in html_full)
        sw_csv_full = (run_full / "software.csv").read_text(encoding="utf-8")
        check("packages in software.csv", "package,Package A,1.2" in sw_csv_full and "package,Package B,2.0" in sw_csv_full)

        put(inv3 / "host-full.json", _synthetic_tree("host-full"))
        before = runs_of(out4)
        rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv3), "--output-dir", str(out4),
                         "--host-list-json", str(hosts_full), "--baseline", str(run_full / "inventory.json")])
        run_full2 = out4 / "runs" / sorted(runs_of(out4) - before)[0]
        changes_full = read_json(run_full2 / "changes.json")
        check("package removal suppressed when packages domain unavailable",
              [c for c in changes_full.get("changes") or [] if c.get("kind") == "package_removed"] == []
              and any(s.get("kind") == "packages_diff" for s in changes_full.get("suppressed") or []))

        inv_basic = tmp / "inv_basic"
        inv_basic.mkdir()
        put(inv_basic / "host-basic.json", _synthetic_tree("host-basic"))
        hosts_basic = tmp / "hosts-basic.json"
        hosts_basic.write_text(json.dumps(["host-basic"]), encoding="utf-8")
        out_cov = tmp / "out_cov"
        rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv_basic), "--output-dir", str(out_cov),
                         "--host-list-json", str(hosts_basic)])
        run_cov = sorted((out_cov / "runs").iterdir())[0]
        man_cov = read_json(run_cov / "manifest.json")
        check("technical complete with partial coverage keeps LATEST unset",
              rc == 0 and man_cov.get("run_status") == "complete"
              and (man_cov.get("coverage") or {}).get("status") == "partial"
              and not (out_cov / "LATEST").exists(), json.dumps(man_cov.get("coverage"))[:200])
        rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv_basic), "--output-dir", str(out_cov),
                         "--host-list-json", str(hosts_basic), "--strict"])
        check("strict returns 1 when coverage is partial", rc == 1, f"rc={rc}")

        cache_test_dir = tmp / "agent_cache"
        cache_test_dir.mkdir()
        (cache_test_dir / "host-basic").write_text(
            "<<<mem>>>\nMemTotal: 1000 kB\nSwapTotal: 500 kB\n"
            "<<<df_v2>>>\n/dev/sda1 ext4 1000 400 600 40% /\n"
            "<<<systemd_units>>>\n[list-unit-files]\nnginx.service enabled enabled\ncups.service disabled enabled\n"
            "[all]\nnginx.service loaded active running The nginx web server\n"
            "cups.service loaded inactive dead CUPS print service\n", encoding="utf-8")
        out_cache = tmp / "out_cache"
        rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv_basic), "--output-dir", str(out_cache),
                         "--host-list-json", str(hosts_basic), "--agent-cache-dir", str(cache_test_dir)])
        run_cache = sorted((out_cache / "runs").iterdir())[0]
        hc = read_json(run_cache / "inventory.json")["hosts"][0]
        svc_names = [s["name"] for s in hc["inventory"]["services"]]
        check("agent cache fills services", svc_names == ["cups.service", "nginx.service"] and hc["domains"].get("services") == "ok", f"{svc_names} {hc['domains']}")
        check("agent cache fills filesystems as partial storage", hc["domains"].get("storage") == "partial"
              and (hc["inventory"]["storage"] or {}).get("filesystems", [{}])[0].get("mountpoint") == "/"
              and hc["inventory"]["sources"].get("services") == "checkmk_agent_cache")
        check("agent cache provenance recorded", (hc["inventory"].get("agent_cache") or {}).get("sections_used") == ["mem", "df_v2", "systemd_units"] and bool(hc["inventory"]["services_collected_at"]),
              str(hc["inventory"].get("agent_cache")))

        direct_dir = tmp / "direct"
        direct_dir.mkdir()
        (direct_dir / "host-direct.json").write_text(json.dumps(_synthetic_direct_collection("host-direct")), encoding="utf-8")
        (direct_dir / "host-a.json").write_text(json.dumps(_synthetic_direct_collection("host-a", ram=11111111111)), encoding="utf-8")
        bad_direct = tmp / "direct_bad"
        bad_direct.mkdir()
        (bad_direct / "host-a.json").write_text(json.dumps({"schema": "wrong-schema"}), encoding="utf-8")
        check("direct collection schema validated", read_direct_collection(str(bad_direct), "host-a", 1024 * 1024) is None)
        hosts_dc = tmp / "hosts-dc.json"
        hosts_dc.write_text(json.dumps(["host-a", "host-direct", "host-ignored"]), encoding="utf-8")
        out_dc = tmp / "out_dc"
        before = runs_of(out_dc)
        rc, log_dc = run_cli(["--site", "demo", "--inventory-dir", str(inv), "--output-dir", str(out_dc),
                              "--host-list-json", str(hosts_dc), "--direct-collection-dir", str(direct_dir),
                              "--ignore-hosts", "host-ignored"])
        run_dc = out_dc / "runs" / sorted(runs_of(out_dc) - before)[0]
        man_dc = read_json(run_dc / "manifest.json")
        snap_dc = read_json(run_dc / "inventory.json")
        recs_dc = {r["hostname"]: r for r in snap_dc["hosts"]}
        counts_dc = man_dc.get("counts") or {}
        check("direct collection fills missing host domains",
              rc == 0 and recs_dc["host-direct"]["inventory"]["status"] == "missing"
              and recs_dc["host-direct"]["inventory"]["source_file"] is None
              and all(recs_dc["host-direct"]["domains"].get(d) == "ok"
                      for d in ("os", "system", "cpu", "memory", "storage", "interfaces", "addresses", "packages", "services"))
              and [m["field"] for m in recs_dc["host-direct"]["quality"]["missing_fields"]] == ["software"],
              json.dumps({"domains": recs_dc["host-direct"]["domains"], "missing": recs_dc["host-direct"]["quality"]["missing_fields"]}))
        check("direct collection source recorded",
              all((recs_dc["host-direct"]["inventory"]["sources"] or {}).get(d) == "direct_collection"
                  for d in ("os", "system", "cpu", "memory", "storage", "interfaces", "addresses", "packages", "services"))
              and (recs_dc["host-direct"]["direct_collection"] or {}).get("file") == "host-direct.json"
              and (recs_dc["host-direct"]["direct_collection"] or {}).get("collected_at") == "2026-01-01T00:00:00Z",
              json.dumps(recs_dc["host-direct"].get("direct_collection")))
        check("direct collection extracts packages and services",
              [p["name"] for p in recs_dc["host-direct"]["inventory"]["packages"]] == ["direct-pkg-a", "direct-pkg-b"]
              and [s["name"] for s in recs_dc["host-direct"]["inventory"]["services"]] == ["cron.service", "ssh.service"]
              and recs_dc["host-direct"]["inventory"]["services_collected_at"] == "2026-01-01T00:00:00Z"
              and (recs_dc["host-direct"]["inventory"]["storage"].get("disks") or [{}])[0].get("size_bytes") == 21474836480
              and (recs_dc["host-direct"]["inventory"]["storage"].get("filesystems") or [{}])[0].get("used_percent") == "25")
        check("direct collection overrides tree domains it supplies",
              recs_dc["host-a"]["inventory"]["memory"]["total_ram_usable_bytes"] == 11111111111
              and (recs_dc["host-a"]["inventory"]["sources"] or {}).get("memory") == "direct_collection"
              and [i["name"] for i in recs_dc["host-a"]["inventory"]["interfaces"]] == ["eth0", "lo"]
              and [a["address"] for a in recs_dc["host-a"]["inventory"]["addresses"]] == ["198.51.100.20"]
              and (recs_dc["host-a"]["inventory"]["sources"] or {}).get("os") == "direct_collection"
              and recs_dc["host-a"]["domains"].get("os") == "ok"
              and recs_dc["host-a"]["quality"]["missing_fields"] == [],
              json.dumps(recs_dc["host-a"]["domains"]))
        check("direct collection keeps tree domain data it does not supply",
              recs_dc["host-a"]["domains"].get("software") == "ok"
              and (recs_dc["host-a"]["inventory"]["sources"] or {}).get("software") != "direct_collection"
              and len(recs_dc["host-a"]["inventory"]["software"]) == 5
              and recs_dc["host-a"]["inventory"]["memory"]["total_vmalloc_bytes"] == 35184372087808,
              json.dumps(recs_dc["host-a"]["inventory"].get("sources")))
        check("direct collection makes coverage complete",
              (man_dc.get("coverage") or {}).get("status") == "complete"
              and counts_dc.get("hosts_in_scope") == 2
              and counts_dc.get("hosts_with_direct_collection") == 2
              and "host-ignored" not in recs_dc,
              json.dumps({"coverage": man_dc.get("coverage"), "counts": counts_dc}))
        check("ignored host logged and excluded from scope",
              (man_dc.get("scope") or {}).get("ignored_hosts") == ["host-ignored"]
              and any("ignored by --ignore-hosts: 1" in str(e) for e in man_dc.get("errors") or []),
              json.dumps(man_dc.get("scope")))
        hosts_rows = list(csv.DictReader((run_dc / "hosts.csv").read_text(encoding="utf-8").splitlines()))
        direct_row = next((r for r in hosts_rows if r.get("hostname") == "host-direct"), {})
        check("direct collection counts in hosts.csv",
              direct_row.get("packages_count") == "2" and direct_row.get("services_count") == "2"
              and direct_row.get("disks_count") == "1" and direct_row.get("software_count") == "0",
              str(direct_row))
        sw_csv_dc = (run_dc / "software.csv").read_text(encoding="utf-8")
        svc_csv_dc = (run_dc / "services.csv").read_text(encoding="utf-8")
        check("direct collection rows in csv tables",
              "package,direct-pkg-a,1.0" in sw_csv_dc and "systemd,ssh.service" in svc_csv_dc)
        try:
            pdf_dc_mod = _load_pdf_renderer()
            check("pdf label for direct collection source",
                  getattr(pdf_dc_mod, "SOURCE_LABELS", {}).get("direct_collection") == "Raccolta diretta (script locale)")
            pdf_dc_ok, _pdf_dc_err = pdf_dc_mod.pdf_available()
        except Exception:
            pdf_dc_ok = False
        if pdf_dc_ok:
            out_dc_pdf = tmp / "out_dc_pdf"
            rc_dc_pdf, log_dc_pdf = run_cli(["--site", "demo", "--inventory-dir", str(inv), "--output-dir", str(out_dc_pdf),
                                             "--host-list-json", str(hosts_dc), "--direct-collection-dir", str(direct_dir),
                                             "--ignore-hosts", "host-ignored", "--host", "host-direct",
                                             "--formats", "json,pdf,csv", "--pdf-invariant"])
            run_dc_pdf = out_dc_pdf / "runs" / sorted((out_dc_pdf / "runs").iterdir())[0]
            pdf_dc_bytes = (run_dc_pdf / "inventario.pdf").read_bytes() if (run_dc_pdf / "inventario.pdf").is_file() else b""
            check("pdf generated with direct collection", rc_dc_pdf == 0 and pdf_dc_bytes.startswith(b"%PDF") and len(pdf_dc_bytes) > 5000,
                  f"rc={rc_dc_pdf} size={len(pdf_dc_bytes)} log={log_dc_pdf[:200]}")

        put(inv3 / "host-full.json", _synthetic_full_tree("host-full"))
        try:
            pdf_mod = _load_pdf_renderer()
            pdf_ok, _pdf_err = pdf_mod.pdf_available()
        except Exception:
            pdf_ok = False
        if pdf_ok:
            before_pdf = runs_of(out4)
            rc, log_pdf = run_cli(["--site", "demo", "--inventory-dir", str(inv3), "--output-dir", str(out4),
                                   "--host-list-json", str(hosts_full), "--host", "host-full",
                                   "--formats", "json,pdf,csv", "--pdf-invariant"])
            run_pdf = out4 / "runs" / sorted(runs_of(out4) - before_pdf)[0]
            pdf_path = run_pdf / "inventario.pdf"
            pdf_bytes = pdf_path.read_bytes() if pdf_path.is_file() else b""
            check("pdf generated with %PDF header", rc == 0 and pdf_bytes.startswith(b"%PDF") and len(pdf_bytes) > 5000, f"rc={rc} size={len(pdf_bytes)} log={log_pdf[:200]}")
            svc_csv = (run_pdf / "services.csv").read_text(encoding="utf-8")
            check("services in services.csv", "systemd,nginx.service" in svc_csv and "systemd,cups.service" in svc_csv)
        else:
            rc, _ = run_cli(["--site", "demo", "--inventory-dir", str(inv3), "--output-dir", str(out4),
                             "--host-list-json", str(hosts_full), "--host", "host-full", "--formats", "pdf"])
            check("pdf format fails cleanly without renderer", rc == 2)

        check("enumerate_livestatus is not exercised locally", True)

    print(f"SELF-TEST: {'OK' if not failures else 'FAILED'} ({len(failures)} failures)")
    return 0 if not failures else 1


def main(argv=None):
    opts = parse_args(argv)
    if opts.self_test:
        return self_test()
    return export_run(opts)


if __name__ == "__main__":
    sys.exit(main())
