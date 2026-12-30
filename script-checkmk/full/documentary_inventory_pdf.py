#!/usr/bin/python3
#
# Copyright (C) 2025 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#

# Italian PDF renderer (VA-report style) for check_documentary_inventory.py.
# ReportLab is available in the Checkmk site Python; the import is opportunistic
# so JSON/CSV runs keep working where ReportLab is missing.

import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

MODULE_VERSION = "0.4.0"
VERSION = MODULE_VERSION

try:
    from reportlab import rl_config
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas as pdfcanvas
    from reportlab.platypus import (BaseDocTemplate, Frame, KeepTogether, LongTable, PageBreak,
                                    PageTemplate, Paragraph, Spacer, Table, TableStyle)
    from reportlab.platypus.flowables import HRFlowable
    from reportlab.platypus.tableofcontents import TableOfContents
    _REPORTLAB_ERROR = None
except Exception as _exc:
    _REPORTLAB_ERROR = str(_exc)

COL_OK = "#0a7a3d"
COL_WARN = "#ff860d"
COL_ERR = "#f10d0c"
COL_MUTED = "#6c6c6c"
COL_HEADER_BG = "#f2f2ee"
COL_ALT_BG = "#fbfbf9"
COL_GRID = "#c9c9c4"
COL_RULE_SOFT = "#e8e8e3"
COL_TEXT = "#1b1b1b"

STATUS_LABELS = {
    "ok": "Disponibile",
    "missing": "Non raccolto",
    "malformed": "Errore di lettura (JSON non valido)",
    "too_large": "Errore: file oltre il limite",
    "unreadable": "Errore di lettura",
    "unsupported": "Formato non supportato",
    "invalid_hostname": "Nome host non valido",
}
DOMAIN_LABELS = {
    "ok": "Si",
    "partial": "Parziale",
    "not_collected": "No",
    "unavailable": "No",
}
DOMAIN_COLORS = {
    "ok": COL_OK,
    "partial": COL_WARN,
    "not_collected": COL_MUTED,
    "unavailable": COL_ERR,
}
REASON_LABELS = {
    "not_mapped_from_source_tree": "non presente nell'inventario raccolto",
    "missing_inventory": "inventario non disponibile",
    "partial": "dati parziali",
    "unavailable": "non disponibile",
}
KIND_LABELS = {
    "application": "Applicazione",
    "application_setting": "Impostazione applicazione",
    "checkmk_site": "Sito Checkmk",
    "local_check": "Local check",
    "package": "Pacchetto",
}
SOURCE_LABELS = {
    "direct_collection": "Raccolta diretta (script locale)",
}

_PDF_CONTEXT = {"title": "", "site": "", "client": "", "run_id": "", "font": "Helvetica", "font_bold": "Helvetica-Bold"}


def pdf_available():
    if _REPORTLAB_ERROR:
        return False, _REPORTLAB_ERROR
    return True, None


def _register_fonts(font_dir=None):
    candidates = []
    if font_dir:
        candidates.append(Path(font_dir))
    candidates.extend([
        Path("/usr/share/fonts/truetype/liberation"),
        Path("/usr/share/fonts/truetype/dejavu"),
    ])
    for base in candidates:
        for reg_name, bold_name in (("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf"),
                                    ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")):
            reg = base / reg_name
            bold = base / bold_name
            if reg.is_file() and bold.is_file():
                try:
                    pdfmetrics.registerFont(TTFont("InvSans", str(reg)))
                    pdfmetrics.registerFont(TTFont("InvSans-Bold", str(bold)))
                    pdfmetrics.registerFontFamily("InvSans", normal="InvSans", bold="InvSans-Bold",
                                                  italic="InvSans", boldItalic="InvSans-Bold")
                    return "InvSans", "InvSans-Bold"
                except Exception:
                    continue
    return "Helvetica", "Helvetica-Bold"


if _REPORTLAB_ERROR is None:
    class NumberedCanvas(pdfcanvas.Canvas):
        def __init__(self, *args, **kwargs):
            pdfcanvas.Canvas.__init__(self, *args, **kwargs)
            self._saved_page_states = []

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                self._draw_header_footer(total)
                pdfcanvas.Canvas.showPage(self)
            pdfcanvas.Canvas.save(self)

        def _draw_header_footer(self, total):
            ctx = _PDF_CONTEXT
            page = self._pageNumber
            width, height = A4
            margin = 20 * mm
            if page == 1:
                return
            self.saveState()
            self.setFont(ctx["font"], 7.5)
            self.setFillColor(HexColor(COL_MUTED))
            head_left = ctx["title"] + ((" \u00b7 " + ctx["client"]) if ctx.get("client") else "")
            self.drawString(margin, height - 13 * mm, head_left)
            self.drawRightString(width - margin, height - 13 * mm, ctx["site"])
            self.setStrokeColor(HexColor(COL_GRID))
            self.setLineWidth(0.4)
            self.line(margin, height - 14.5 * mm, width - margin, height - 14.5 * mm)
            self.line(margin, 15 * mm, width - margin, 15 * mm)
            self.setFont(ctx["font"], 7.5)
            self.setFillColor(HexColor(COL_MUTED))
            self.drawString(margin, 11 * mm, "Riservato \u00b7 " + ctx["run_id"])
            self.drawRightString(width - margin, 11 * mm, "Pagina %d di %d" % (page, total))
            self.restoreState()


    class _InventoryDoc(BaseDocTemplate):
        def __init__(self, filename, **kwargs):
            BaseDocTemplate.__init__(self, filename, **kwargs)
            frame = Frame(20 * mm, 20 * mm, A4[0] - 40 * mm, A4[1] - 40 * mm, id="main",
                          leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
            self.addPageTemplates([PageTemplate(id="main", frames=[frame])])

        def afterFlowable(self, flowable):
            if isinstance(flowable, Paragraph):
                name = flowable.style.name
                text = flowable.getPlainText().strip()
                if name == "InvH1":
                    if text[:1].isdigit():
                        self.notify("TOCEntry", (0, text, self.page))
                elif name == "InvH2":
                    self.notify("TOCEntry", (1, text, self.page))


def _styles(font, font_bold):
    return {
        "CoverKicker": ParagraphStyle("CoverKicker", fontName=font_bold, fontSize=7.2, leading=10,
                                      spaceAfter=3, textColor=HexColor(COL_MUTED)),
        "CoverTitle": ParagraphStyle("CoverTitle", fontName=font_bold, fontSize=28, leading=34,
                                     spaceAfter=0, textColor=HexColor(COL_TEXT)),
        "CoverClient": ParagraphStyle("CoverClient", fontName=font, fontSize=18, leading=24,
                                      spaceBefore=4, spaceAfter=2, textColor=HexColor(COL_TEXT)),
        "CoverSub": ParagraphStyle("CoverSub", fontName=font, fontSize=12, leading=17,
                                   spaceAfter=6, textColor=HexColor(COL_MUTED)),
        "MetaKey": ParagraphStyle("MetaKey", fontName=font_bold, fontSize=6.8, leading=9.5,
                                  textColor=HexColor(COL_MUTED)),
        "MetaVal": ParagraphStyle("MetaVal", fontName=font, fontSize=8.6, leading=11.5,
                                  textColor=HexColor(COL_TEXT)),
        "InvH1": ParagraphStyle("InvH1", fontName=font_bold, fontSize=16, leading=20,
                                spaceBefore=12, spaceAfter=4, textColor=HexColor(COL_TEXT),
                                keepWithNext=1),
        "InvH2": ParagraphStyle("InvH2", fontName=font_bold, fontSize=13, leading=16,
                                spaceBefore=12, spaceAfter=4, textColor=HexColor(COL_TEXT),
                                keepWithNext=1),
        "InvH3": ParagraphStyle("InvH3", fontName=font_bold, fontSize=10.5, leading=13,
                                spaceBefore=9, spaceAfter=4, textColor=HexColor(COL_TEXT),
                                keepWithNext=1),
        "Body": ParagraphStyle("Body", fontName=font, fontSize=10, leading=14, spaceAfter=6),
        "BodySmall": ParagraphStyle("BodySmall", fontName=font, fontSize=8.5, leading=11.5,
                                    spaceAfter=4, textColor=HexColor(COL_MUTED)),
        "Cell": ParagraphStyle("Cell", fontName=font, fontSize=8, leading=10),
        "CellBold": ParagraphStyle("CellBold", fontName=font_bold, fontSize=8, leading=10),
        "CellHead": ParagraphStyle("CellHead", fontName=font_bold, fontSize=7, leading=9,
                                   textColor=HexColor(COL_TEXT)),
        "TOCH1": ParagraphStyle("TOCH1", fontName=font, fontSize=10, leading=15, leftIndent=0),
        "TOCH2": ParagraphStyle("TOCH2", fontName=font, fontSize=9, leading=13, leftIndent=14),
    }


def _v(value):
    if value is None or value == "":
        return "n.d."
    return str(value)


def _fmt_bytes(value):
    if value is None:
        return "n.d."
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    gib = num / (1024.0 ** 3)
    raw = "{:,}".format(int(num)).replace(",", ".")
    return "%.1f GiB (%s byte)" % (gib, raw)


def _fmt_epoch(value):
    if value is None:
        return "n.d."
    try:
        dt = datetime.datetime.fromtimestamp(float(value), datetime.timezone.utc)
        return dt.strftime("%d/%m/%Y")
    except Exception:
        return str(value)


def _fmt_iso(value):
    if not value:
        return "n.d."
    try:
        text = str(value).replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(text)
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc)
            return dt.strftime("%d/%m/%Y %H:%M UTC")
        return dt.strftime("%d/%m/%Y %H:%M")
    except Exception:
        return str(value)


def _fmt_gib(value):
    if value is None:
        return "n.d."
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    return ("%.1f" % (num / (1024.0 ** 3))).replace(".", ",") + " GiB"


def _fmt_maybe_iso(value):
    if value is None or value == "":
        return "n.d."
    text = str(value)
    if "T" in text and len(text) >= 16:
        return _fmt_iso(text)
    return text


def _tr_status_run(value):
    if not value:
        return "n.d."
    return {"complete": "Completata", "incomplete": "Incompleta",
            "partial": "Parziale", "error": "Errore"}.get(str(value).lower(), str(value))


def _tr_coverage(value):
    if not value:
        return "n.d."
    return {"complete": "Completa", "partial": "Parziale",
            "incomplete": "Incompleta", "error": "Errore"}.get(str(value).lower(), str(value))


def _tr_freshness(value):
    if not value:
        return "n.d."
    return {"fresh": "fresca", "stale": "obsoleta", "unknown": "sconosciuta"}.get(str(value).lower(), str(value))


def _tr_inventory_state(value):
    if not value:
        return "n.d."
    return {"OK": "OK", "WARNING": "Attenzione", "CRITICAL": "Critico",
            "UNKNOWN": "Sconosciuto"}.get(str(value).upper(), str(value))


def _tr_enabled(value):
    if not value:
        return value
    return {"enabled": "abilitato", "disabled": "disabilitato",
            "static": "statica"}.get(str(value).lower(), str(value))


def _fmt_detail(value):
    if value is None:
        return "n.d."
    if value is True:
        return "sì"
    if value is False:
        return "no"
    return str(value)


def _observed_epoch(rec):
    inv = rec.get("inventory") or {}
    observed = inv.get("observed_at") or inv.get("services_collected_at") or inv.get("cache_mtime")
    if not observed:
        direct = rec.get("direct_collection") or inv.get("direct_collection") or {}
        if direct.get("collected_at"):
            observed = direct.get("collected_at")
    return observed


def _p(text, style, raw=False):
    if raw:
        return Paragraph(text, style)
    return Paragraph(xml_escape("" if text is None else str(text)), style)


def _state_par(label, color, st):
    return _p('<font color="%s">%s</font>' % (color, xml_escape(label)), st["Cell"], raw=True)


def _domain_cell(state, st):
    color = DOMAIN_COLORS.get(state, COL_MUTED)
    label = DOMAIN_LABELS.get(state, "No")
    return _state_par(label, color, st)


def _table(rows, widths_mm, st, header=True):
    data = []
    for r_idx, row in enumerate(rows):
        line = []
        for value in row:
            if isinstance(value, str):
                if header and r_idx == 0:
                    line.append(_p(value.upper(), st["CellHead"]))
                else:
                    line.append(_p(value, st["Cell"]))
            else:
                line.append(value)
        data.append(line)
    t = LongTable(data, colWidths=[w * mm for w in widths_mm], repeatRows=1 if header else 0)
    cmds = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, HexColor(COL_RULE_SOFT)),
    ]
    if header:
        cmds.append(("BACKGROUND", (0, 0), (-1, 0), HexColor(COL_HEADER_BG)))
        cmds.append(("LINEBELOW", (0, 0), (-1, 0), 0.7, HexColor(COL_TEXT)))
        if len(rows) > 2:
            cmds.append(("ROWBACKGROUNDS", (0, 1), (-1, -1), [HexColor("#ffffff"), HexColor(COL_ALT_BG)]))
    t.setStyle(TableStyle(cmds))
    return t


def _kv_table(pairs, st, first_width=48):
    data = [[Paragraph(xml_escape(str(k)), st["CellBold"]), Paragraph(xml_escape(_v(v)), st["Cell"])] for k, v in pairs]
    t = LongTable(data, colWidths=[first_width * mm, (170 - first_width) * mm])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LINEABOVE", (0, 0), (-1, 0), 0.4, HexColor(COL_GRID)),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, HexColor(COL_RULE_SOFT)),
    ]))
    try:
        return KeepTogether([t])
    except Exception:
        return t


def _cover_meta(pairs, st):
    data = [[Paragraph(xml_escape(str(k).upper()), st["MetaKey"]),
             Paragraph(xml_escape(_v(v)), st["MetaVal"])] for k, v in pairs]
    t = LongTable(data, colWidths=[58 * mm, 112 * mm])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LINEABOVE", (0, 0), (-1, 0), 0.5, HexColor(COL_GRID)),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, HexColor(COL_RULE_SOFT)),
    ]))
    return t


def _h1(num, text, st):
    return [Paragraph('<font color="%s">%s</font>&nbsp;&nbsp;%s' % (COL_MUTED, xml_escape(num), xml_escape(text)),
                      st["InvH1"]),
            HRFlowable(width="100%", thickness=0.7, color=HexColor(COL_TEXT), spaceBefore=1, spaceAfter=10)]


def _host_kpis(rec, st):
    inv = rec.get("inventory") or {}
    cpu = inv.get("cpu") or {}
    mem = inv.get("memory") or {}
    os_info = inv.get("os") or {}
    packages = inv.get("packages") or []
    os_label = ((os_info.get("name") or "n.d.") + (" " + str(os_info.get("version")) if os_info.get("version") else "")).strip()
    cpu_label = str(cpu.get("model") or "n.d.")
    if cpu.get("cores"):
        cpu_label += " \u00b7 %s core" % cpu.get("cores")
    labels = ["SISTEMA OPERATIVO", "CPU", "RAM", "PACCHETTI", "RACCOLTA"]
    values = [os_label, cpu_label, _fmt_gib(mem.get("total_ram_usable_bytes")),
              str(len(packages)) if packages else "n.d.", _fmt_iso(_observed_epoch(rec))]
    data = [[Paragraph(l, st["MetaKey"]) for l in labels], [Paragraph(xml_escape(v), st["Cell"]) for v in values]]
    t = Table(data, colWidths=[34 * mm, 48 * mm, 22 * mm, 22 * mm, 44 * mm])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LINEABOVE", (0, 0), (-1, 0), 0.4, HexColor(COL_GRID)),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, HexColor(COL_RULE_SOFT)),
    ]))
    return t


def _missing_reason(reason):
    return REASON_LABELS.get(reason, str(reason))


def _host_identity_pairs(rec):
    inv = rec.get("inventory") or {}
    mon = rec.get("monitoring") or {}
    svc = mon.get("inventory_service") or {}
    system = inv.get("system") or {}
    os_info = inv.get("os") or {}
    return [
        ("Nome host Checkmk", rec.get("hostname")),
        ("Identificativo inventario", rec.get("asset_id")),
        ("Indirizzo monitorato", mon.get("address")),
        ("Stato monitoraggio", mon.get("state_label")),
        ("Indirizzo reale (label)", (mon.get("labels") or {}).get("real_ip")),
        ("Servizio HW/SW Inventory", _tr_inventory_state(svc.get("state_label")) if svc else "assente"),
        ("Hostname riportato dal sistema", system.get("hostname")),
        ("Produttore", system.get("manufacturer")),
        ("Modello", system.get("model")),
        ("Prodotto", system.get("product")),
        ("Numero di serie", system.get("serial")),
        ("UUID", system.get("uuid")),
        ("Sistema operativo", (os_info.get("name") or "n.d.") + (" " + str(os_info.get("version")) if os_info.get("version") else "") if os_info else "n.d."),
        ("Produttore OS", os_info.get("vendor")),
        ("Tipo OS", os_info.get("type")),
        ("Kernel / build", os_info.get("kernel_version")),
        ("Architettura", os_info.get("arch")),
        ("Data installazione OS", _fmt_epoch(os_info.get("install_date")) if os_info.get("install_date") is not None else "n.d."),
    ]


def _host_section(index, rec, st):
    inv = rec.get("inventory") or {}
    mon = rec.get("monitoring") or {}
    quality = rec.get("quality") or {}
    domains = rec.get("domains") or {}
    hostname = rec.get("hostname") or ""
    flow = [Paragraph('<font color="%s">2.%d</font>&nbsp;&nbsp;%s' % (COL_MUTED, index, xml_escape(hostname)), st["InvH2"]),
            HRFlowable(width="100%", thickness=0.7, color=HexColor(COL_TEXT), spaceBefore=1, spaceAfter=8),
            _host_kpis(rec, st), Spacer(1, 5)]
    status = inv.get("status")
    any_data = any((domains or {}).get(d) == "ok" for d in ("system", "os", "cpu", "memory", "storage", "interfaces", "addresses", "software", "packages", "services"))
    if status != "ok":
        label = STATUS_LABELS.get(status, str(status))
        if not any_data:
            flow.append(_p("Inventario non disponibile per questo host: %s. L'host è comunque riportato nel riepilogo di copertura." % label, st["Body"]))
            flow.append(_kv_table([
                ("Nome host Checkmk", rec.get("hostname")),
                ("Identificativo inventario", rec.get("asset_id")),
                ("Indirizzo monitorato", mon.get("address")),
                ("Stato monitoraggio", mon.get("state_label")),
                ("Esito inventario", label),
                ("Errori", "; ".join(quality.get("errors") or []) or "nessuno"),
            ], st))
            return flow
        if rec.get("direct_collection"):
            note = "Nessun albero HW/SW Inventory disponibile per questo host (%s): i dati riportati provengono dalla raccolta diretta locale e dalle altre fonti Checkmk disponibili." % label
        else:
            note = "Nessun albero HW/SW Inventory disponibile per questo host (%s): i dati riportati provengono dalle fonti Checkmk disponibili (etichette host e cache agente)." % label
        flow.append(_p(note, st["Body"]))

    flow.append(_p("Identità e sistema", st["InvH3"]))
    flow.append(_kv_table(_host_identity_pairs(rec), st))

    cpu = inv.get("cpu") or {}
    mem = inv.get("memory") or {}
    bios = inv.get("bios") or {}
    flow.append(_p("CPU e memoria", st["InvH3"]))
    flow.append(_kv_table([
        ("Modello CPU", cpu.get("model")),
        ("Produttore CPU", cpu.get("vendor")),
        ("Architettura CPU", cpu.get("arch")),
        ("Socket", cpu.get("cpus")),
        ("Core", cpu.get("cores")),
        ("Thread", cpu.get("threads")),
        ("Frequenza massima", cpu.get("max_speed")),
        ("Cache (byte)", cpu.get("cache_size")),
        ("RAM totale utilizzabile", _fmt_bytes(mem.get("total_ram_usable_bytes"))),
        ("Swap totale", _fmt_bytes(mem.get("total_swap_bytes"))),
        ("Memoria virtuale", _fmt_bytes(mem.get("total_vmalloc_bytes"))),
        ("BIOS", ("%s %s" % (bios.get("vendor") or "", bios.get("version") or "")).strip() or None),
    ], st))

    storage = inv.get("storage") or {}
    disks = storage.get("disks") or []
    filesystems = storage.get("filesystems") or []
    flow.append(_p("Dischi e filesystem", st["InvH3"]))
    if disks:
        rows = [["Dispositivo", "Prodotto", "Bus", "Dimensione", "Numero di serie", "Tipo"]]
        for d in disks:
            rows.append([d.get("fsnode"), d.get("product"), d.get("bus"), _fmt_gib(d.get("size_bytes")),
                         d.get("serial"), d.get("type")])
        flow.append(_table(rows, [30, 34, 14, 30, 34, 28], st))
    if filesystems:
        flow.append(Spacer(1, 4))
        rows = [["Filesystem", "Tipo", "Mountpoint", "Dimensione", "Usato", "Disponibile", "Uso %"]]
        for fs in filesystems:
            rows.append([fs.get("device"), fs.get("fstype"), fs.get("mountpoint"), _fmt_gib(fs.get("size_bytes")),
                         _fmt_gib(fs.get("used_bytes")), _fmt_gib(fs.get("available_bytes")), fs.get("used_percent")])
        flow.append(_table(rows, [34, 18, 34, 30, 20, 20, 14], st))
    if not disks and not filesystems:
        flow.append(_p("Nessun disco o filesystem riportato.", st["BodySmall"]))

    flow.append(_p("Rete", st["InvH3"]))
    ifaces = inv.get("interfaces") or []
    addrs = inv.get("addresses") or []
    if ifaces:
        rows = [["Indice", "Nome", "MAC", "Velocità (unità sorgente)", "Stato", "Tipo porta"]]
        for itf in ifaces:
            rows.append([itf.get("index"), itf.get("name"), itf.get("mac_address"), itf.get("speed"),
                         itf.get("oper_status"), itf.get("port_type")])
        flow.append(_table(rows, [14, 56, 34, 28, 16, 22], st))
    if addrs:
        rows = [["Indirizzo", "Dispositivo", "Tipo", "Rete", "Netmask", "Prefisso"]]
        for a in addrs:
            rows.append([a.get("address"), a.get("device"), a.get("type"), a.get("network"),
                         a.get("netmask"), a.get("prefix_length")])
        flow.append(Spacer(1, 4))
        flow.append(_table(rows, [32, 52, 14, 28, 26, 18], st))

    packages = inv.get("packages") or []
    flow.append(_p("Software installato (pacchetti)", st["InvH3"]))
    if packages:
        rows = [["Nome", "Versione", "Produttore", "Tipo", "Data installazione"]]
        for pkg in packages:
            rows.append([pkg.get("display_name") or pkg.get("name"), pkg.get("version"), pkg.get("vendor"),
                         pkg.get("package_type"), _fmt_epoch(pkg.get("install_date")) if pkg.get("install_date") is not None else "n.d."])
        flow.append(_p("Pacchetti rilevati: %d. Elenco completo ricavato dall'inventario dell'agente." % len(packages), st["BodySmall"]))
        flow.append(_table(rows, [57, 30, 37, 16, 30], st))
    else:
        flow.append(_p("Pacchetti non raccolti: l'inventario di questo host non contiene l'elenco dei pacchetti installati (componente di raccolta HW/SW non presente).", st["Body"]))

    services = inv.get("services") or []
    flow.append(_p("Servizi di sistema", st["InvH3"]))
    if services:
        rows = [["Nome", "Descrizione", "Stato", "Sotto-stato", "Avvio", "Abilitazione"]]
        for svc in services:
            rows.append([svc.get("name"), svc.get("display_name"), svc.get("state"), svc.get("sub_state"),
                         svc.get("start_mode"), _tr_enabled(svc.get("enabled_state"))])
        flow.append(_p("Servizi rilevati: %d. I dati riflettono la data di raccolta indicata nella provenienza." % len(services), st["BodySmall"]))
        flow.append(_table(rows, [36, 52, 18, 20, 22, 22], st))
    else:
        flow.append(_p("Servizi di sistema non raccolti: il collector dedicato dei servizi non è presente nell'inventario di questo host.", st["Body"]))

    software = inv.get("software") or []
    flow.append(_p("Componenti di monitoraggio (Checkmk)", st["InvH3"]))
    if software:
        rows = [["Tipo", "Nome", "Versione", "Dettagli"]]
        for entry in software:
            details = entry.get("details") or {}
            detail_text = "; ".join("%s: %s" % (k, _fmt_detail(details[k])) for k in sorted(details))
            version = entry.get("version")
            if version == "unversioned":
                version = "senza versione"
            rows.append([KIND_LABELS.get(entry.get("kind"), entry.get("kind")), entry.get("name"), version, detail_text])
        flow.append(_p("Applicazioni e local check del sistema di monitoraggio Checkmk: non rappresentano il software installato sul sistema operativo.", st["BodySmall"]))
        flow.append(_table(rows, [30, 46, 30, 64], st))

    missing = quality.get("missing_fields") or []
    flow.append(_p("Dati mancanti e qualità", st["InvH3"]))
    if missing:
        rows = [["Campo", "Motivo"]]
        for m in missing:
            rows.append([m.get("field"), _missing_reason(m.get("reason"))])
        flow.append(_table(rows, [40, 130], st))
    else:
        flow.append(_p("Nessun dato mancante segnalato.", st["BodySmall"]))
    if quality.get("unmapped_paths"):
        flow.append(_p("Percorsi di inventario non mappati: " + ", ".join(quality.get("unmapped_paths") or []), st["BodySmall"]))
    if quality.get("errors"):
        flow.append(_p("Errori di qualità: " + "; ".join(str(e) for e in quality.get("errors") or []), st["BodySmall"]))

    prov = rec.get("provenance") or {}
    direct = rec.get("direct_collection") or inv.get("direct_collection") or {}
    flow.append(_p("Provenienza", st["InvH3"]))
    observed = inv.get("observed_at") or inv.get("services_collected_at") or inv.get("cache_mtime")
    if not observed and direct.get("collected_at"):
        observed = direct.get("collected_at")
    sources = inv.get("sources") or {}
    sources_text = "; ".join("%s=%s" % (k, SOURCE_LABELS.get(v, v)) for k, v in sorted(sources.items())) or "inventory_tree"
    cache = inv.get("agent_cache") or {}
    prov_rows = [
        ("Adapter", prov.get("adapter")),
        ("File sorgente", inv.get("source_file")),
        ("Data modifica file (diagnostica)", _fmt_maybe_iso(inv.get("source_mtime"))),
        ("Data raccolta (sorgente)", _fmt_iso(observed) if observed else "non determinabile"),
        ("Cache agente Checkmk", (cache.get("file") or "") + (" " + _fmt_maybe_iso(cache.get("mtime")) if cache.get("mtime") else "")),
    ]
    if direct:
        direct_label = direct.get("path") or direct.get("file") or ""
        if direct.get("mtime"):
            direct_label = (direct_label + " " + _fmt_maybe_iso(direct.get("mtime"))).strip()
        prov_rows.append(("Raccolta diretta (script locale)", direct_label))
        prov_rows.append(("Data raccolta diretta", _fmt_iso(direct.get("collected_at")) if direct.get("collected_at") else "non determinabile"))
    prov_rows.extend([
        ("Fonti per dominio", sources_text),
        ("Freschezza", _tr_freshness(inv.get("freshness"))),
        ("Generato il", _fmt_maybe_iso(prov.get("extracted_at"))),
    ])
    flow.append(_kv_table(prov_rows, st))
    return flow


def _coverage_rows(records, st):
    rows = [[_p(h, st["CellBold"]) for h in ("Host", "Inventario", "OS", "CPU", "Memoria", "Dischi",
                                             "Pacchetti", "Servizi", "Componenti", "Data raccolta")]]
    for rec in records:
        inv = rec.get("inventory") or {}
        domains = rec.get("domains") or {}
        status = inv.get("status")
        if status == "ok":
            inv_cell = _state_par(STATUS_LABELS.get(status), COL_OK, st)
        elif status == "missing":
            inv_cell = _state_par(STATUS_LABELS.get(status), COL_MUTED, st)
        else:
            inv_cell = _state_par(STATUS_LABELS.get(status, str(status)), COL_ERR, st)
        observed = inv.get("observed_at") or inv.get("services_collected_at") or inv.get("cache_mtime")
        direct = rec.get("direct_collection") or inv.get("direct_collection") or {}
        if not observed and direct.get("collected_at"):
            observed = direct.get("collected_at")
        rows.append([
            _p(rec.get("hostname"), st["Cell"]),
            inv_cell,
            _domain_cell(domains.get("os"), st),
            _domain_cell(domains.get("cpu"), st),
            _domain_cell(domains.get("memory"), st),
            _domain_cell(domains.get("storage"), st),
            _domain_cell(domains.get("packages"), st),
            _domain_cell(domains.get("services"), st),
            _domain_cell(domains.get("software"), st),
            _p(_fmt_iso(observed) if observed else "n.d.", st["Cell"]),
        ])
    return rows


def _build_story(manifest, snapshot, changes, options, st):
    records = snapshot.get("hosts") or []
    counts = manifest.get("counts") or {}
    enum = manifest.get("enumeration") or {}
    coverage = manifest.get("coverage") or {}
    title = options.get("document_title") or "Inventario hardware e software"
    site = manifest.get("site") or ""
    run_id = manifest.get("run_id") or ""
    generated = manifest.get("generated_at") or ""
    client = options.get("client") or site
    revision = options.get("revision") or "1.0"
    flow = []

    flow.append(Spacer(1, 26 * mm))
    bar = Table([[""]], colWidths=[170 * mm], rowHeights=[0.5 * mm])
    bar.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), HexColor(COL_TEXT))]))
    flow.append(bar)
    flow.append(Spacer(1, 8 * mm))
    flow.append(_p("Documentazione tecnica · Inventario IT", st["CoverKicker"]))
    flow.append(Spacer(1, 3 * mm))
    flow.append(_p(title, st["CoverTitle"]))
    flow.append(_p(str(client), st["CoverClient"]))
    flow.append(_p("Documentazione tecnica dell'infrastruttura monitorata", st["CoverSub"]))
    flow.append(Spacer(1, 12 * mm))
    _ver = manifest.get("checkmk_version")
    if str(_ver or "").lower() in ("", "unknown"):
        _ver = "sconosciuta"
    cover_rows = [
        ("Cliente / perimetro", client),
        ("Sito Checkmk", site),
        ("Versione Checkmk", _ver),
        ("Data documento", _fmt_iso(generated)),
        ("ID rapporto", run_id),
        ("Versione documento", revision),
        ("Esito esportazione", _tr_status_run(manifest.get("run_status"))),
        ("Copertura", _tr_coverage(coverage.get("status"))),
        ("Classificazione", "Riservato"),
    ]
    flow.append(_cover_meta(cover_rows, st))
    flow.append(Spacer(1, 75 * mm))
    flow.append(_p("Riservato - documento a uso interno. Generato da %s %s." % (manifest.get("exporter"), manifest.get("exporter_version")), st["BodySmall"]))
    flow.append(_p("Può contenere dati personali e informazioni confidenziali, trattati nel rispetto del Regolamento (UE) 2016/679 (GDPR) e del D.Lgs. 196/2003 e s.m.i. È vietata la diffusione a terzi non autorizzati.", st["BodySmall"]))
    flow.append(PageBreak())

    flow.append(_p("Indice", st["InvH1"]))
    toc = TableOfContents()
    toc.dotsMinLevel = 0
    toc.levelStyles = [st["TOCH1"], st["TOCH2"]]
    flow.append(toc)
    flow.append(Spacer(1, 6 * mm))
    flow.append(_p("Controllo del documento", st["InvH1"]))
    flow.append(_table([["Versione", "Data", "Descrizione"],
                        [revision, _fmt_iso(generated), "Emissione del rapporto"]], [25, 45, 100], st))
    flow.append(Spacer(1, 6))
    flow.append(_p("Il documento è generato automaticamente in sola lettura dai dati di inventario Checkmk. La data del documento è la data di generazione dell'esportazione e non coincide necessariamente con la data di raccolta sui singoli host.", st["BodySmall"]))
    flow.append(Spacer(1, 4 * mm))
    flow.append(_p("Tutela dei dati e della riservatezza", st["InvH3"]))
    flow.append(_p("Il documento è classificato come Riservato e destinato esclusivamente agli incaricati del trattamento autorizzati. I dati in esso contenuti sono trattati secondo i principi di minimizzazione, esattezza, integrità e riservatezza del Regolamento (UE) 2016/679 (GDPR) e del D.Lgs. 196/2003 e s.m.i., con misure di sicurezza adeguate ai sensi dell'art. 32 GDPR e, ove applicabile, del D.Lgs. 138/2024 (NIS2). È vietata la riproduzione o la comunicazione a terzi senza autorizzazione.", st["Body"]))
    flow.append(PageBreak())

    flow.extend(_h1("1.", "Riepilogo copertura", st))
    flow.append(_p("Sono stati esaminati %d host: %d con inventario disponibile, %d non raccolti, %d con errore di lettura. Copertura completa dei domini richiesti: %s." % (
        int(counts.get("hosts_in_scope") or 0), int(counts.get("inventory_ok") or 0),
        int(counts.get("inventory_missing") or 0), int(counts.get("inventory_error") or 0),
        "si" if coverage.get("status") == "complete" else "no"), st["Body"]))
    flow.append(_table(_coverage_rows(records, st), [29, 20, 8, 9, 14, 12, 15, 12, 19, 32], st))
    flow.append(Spacer(1, 4))
    flow.append(_p("La colonna \"Componenti\" indica la presenza di applicazioni/local check Checkmk (non software del sistema operativo). La data di raccolta è mostrata solo quando il dato sorgente la espone.", st["BodySmall"]))

    flow.append(PageBreak())
    flow.extend(_h1("2.", "Inventario per host", st))
    flow.append(_p("Di seguito il dettaglio per ciascun host, in ordine alfabetico.", st["Body"]))
    flow.append(Spacer(1, 4 * mm))
    for idx, rec in enumerate(records, start=1):
        if idx > 1:
            flow.append(PageBreak())
        flow.extend(_host_section(idx, rec, st))

    flow.extend(_h1("3.", "Differenze rispetto al rapporto precedente", st))
    if changes is None:
        flow.append(_p("Nessun rapporto di confronto fornito: l'esportazione è stata eseguita senza uno snapshot di riferimento.", st["Body"]))
    else:
        summary = changes.get("summary") or {}
        flow.append(_p("Confronto con lo snapshot generato il %s: host aggiunti %d, host rimossi %d, modifiche %d, confronti soppressi %d." % (
            _fmt_iso(changes.get("baseline_generated_at")), int(summary.get("hosts_added") or 0),
            int(summary.get("hosts_removed") or 0), int(summary.get("changes") or 0),
            int(summary.get("suppressed") or 0)), st["Body"]))
        change_rows = [["Host", "Ambito", "Tipo", "Elemento", "Prima", "Dopo"]]
        for ch in changes.get("changes") or []:
            before = ch.get("before")
            after = ch.get("after")
            change_rows.append([ch.get("asset_id"), ch.get("domain"), ch.get("kind"), ch.get("item"),
                                "" if before is None else str(before), "" if after is None else str(after)])
        if len(change_rows) > 1:
            flow.append(_table(change_rows, [34, 18, 26, 36, 28, 28], st))
        suppressed = changes.get("suppressed") or []
        if suppressed:
            flow.append(_p("Confronti soppressi (dati non confrontabili o esecuzione filtrata): %d." % len(suppressed), st["BodySmall"]))
            rows = [["Host", "Ambito", "Tipo", "Motivo"]]
            for s in suppressed:
                rows.append([s.get("asset_id"), s.get("domain"), s.get("kind"), s.get("reason")])
            flow.append(_table(rows, [42, 22, 36, 70], st))
    return flow


def render_pdf(manifest, snapshot, changes, options, out_path):
    ok, err = pdf_available()
    if not ok:
        raise RuntimeError("ReportLab non disponibile: %s" % err)
    if options.get("invariant"):
        rl_config.invariant = 1
    font, font_bold = _register_fonts(options.get("font_dir"))
    _PDF_CONTEXT.update({
        "title": options.get("document_title") or "Inventario hardware e software",
        "site": "Sito " + str(manifest.get("site") or ""),
        "client": str(options.get("client") or manifest.get("site") or ""),
        "run_id": str(manifest.get("run_id") or ""),
        "font": font,
        "font_bold": font_bold,
    })
    st = _styles(font, font_bold)
    doc = _InventoryDoc(str(out_path), pagesize=A4, title=options.get("document_title") or "Inventario hardware e software",
                        author="check_documentary_inventory", subject="Inventario hardware e software")
    story = _build_story(manifest, snapshot, changes, options, st)
    doc.multiBuild(story, canvasmaker=NumberedCanvas)
    return out_path
