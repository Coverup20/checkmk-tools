#!/usr/bin/env python3
#
# Copyright (C) 2025 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#
# Checkmk local addon plugin (InventoryPlugin) that maps the agent section
# <<<documentary_services:sep(124)>>> into the inventory node
# software/documentary_inventory/services.
#
# Install under:
#   /omd/sites/<site>/local/lib/python3/cmk_addons/plugins/documentary_inventory/agent_based/documentary_services.py

from collections.abc import Sequence
from dataclasses import dataclass

from cmk.agent_based.v2 import AgentSection, Attributes, InventoryPlugin, InventoryResult, StringTable, TableRow

VERSION = "0.1.0"
SERVICE_FIELDS = ("manager", "name", "display_name", "state", "sub_state", "start_mode", "enabled_state", "collected_at", "collection_status")


@dataclass(frozen=True)
class DocumentaryService:
    manager: str
    name: str
    display_name: str
    state: str
    sub_state: str
    start_mode: str
    enabled_state: str
    collected_at: str
    collection_status: str


def parse_documentary_services(string_table: StringTable) -> Sequence[DocumentaryService] | None:
    services = []
    for line in string_table:
        if len(line) < 2:
            continue
        padded = list(line) + [""] * (len(SERVICE_FIELDS) - len(line))
        fields = dict(zip(SERVICE_FIELDS, padded[: len(SERVICE_FIELDS)]))
        if not fields["name"]:
            continue
        services.append(DocumentaryService(**fields))
    if not services:
        return None
    return services


def inventory_documentary_services(section: Sequence[DocumentaryService]) -> InventoryResult:
    collected_at = ""
    status = "ok"
    rows = []
    for svc in section:
        if svc.collected_at and svc.collected_at > collected_at:
            collected_at = svc.collected_at
        if svc.collection_status and svc.collection_status != "ok":
            status = svc.collection_status
        if svc.name == "__collection__":
            continue
        rows.append(TableRow(
            path=["software", "documentary_inventory", "services"],
            key_columns={"manager": svc.manager, "name": svc.name},
            inventory_columns={
                "display_name": svc.display_name,
                "state": svc.state,
                "sub_state": svc.sub_state,
                "start_mode": svc.start_mode,
                "enabled_state": svc.enabled_state,
                "collected_at": svc.collected_at,
                "collection_status": svc.collection_status,
            },
            status_columns={},
        ))
    yield Attributes(
        path=["software", "documentary_inventory"],
        inventory_attributes={"collected_at": collected_at or None, "collection_status": status},
    )
    yield from rows


agent_section_documentary_services = AgentSection(
    name="documentary_services",
    parse_function=parse_documentary_services,
)

inventory_plugin_documentary_services = InventoryPlugin(
    name="documentary_services",
    inventory_function=inventory_documentary_services,
)
