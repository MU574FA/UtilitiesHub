"""Tab builders and preview/sheet-exclusion UI helpers for PrintDialog."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ..core import printing as P
from ..core.system import open_path, reveal
from .widgets import ScrollFrame, Tooltip


def build_printer_bar(dlg, outer: ttk.Frame) -> None:
    pbar = ttk.Frame(outer)
    pbar.pack(fill="x", pady=(0, 8))
    ttk.Label(pbar, text="Printer:", style="H3.TLabel").pack(side="left", padx=(0, 6))
    dlg.printer_cb = ttk.Combobox(pbar, textvariable=dlg.printer_disp_var, state="readonly", width=40)
    dlg.printer_cb.pack(side="left")
    dlg.printer_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_printer_changed())

    dlg.printer_status_lbl = ttk.Label(pbar, text="Ready", style="Badge.TLabel")
    dlg.printer_status_lbl.pack(side="left", padx=(8, 0))

    hide_btn = ttk.Button(pbar, text="Hide", style="Tiny.TButton", command=dlg.hide_dialog)
    hide_btn.pack(side="right")
    Tooltip(hide_btn, "Hide Print Center without losing your queue, page ticks, or settings (Ctrl+H)")
    ttk.Button(pbar, text="Test Page", style="Tiny.TButton", command=dlg._send_test_page).pack(side="right", padx=(0, 4))
    ttk.Button(
        pbar, text="Properties…", style="Tiny.TButton",
        command=lambda: P.open_printer_properties(dlg.current_settings().printer),
    ).pack(side="right", padx=(0, 4))
    ttk.Button(
        pbar, text="Queue…", style="Tiny.TButton",
        command=lambda: P.open_printer_queue(dlg.current_settings().printer),
    ).pack(side="right", padx=(0, 4))
    ttk.Button(pbar, text="↻ Refresh", style="Tiny.TButton", command=dlg._refresh_printers).pack(side="right", padx=(0, 4))


def build_bottom_bar(dlg, outer: ttk.Frame) -> None:
    bot = ttk.Frame(outer)
    bot.pack(side="bottom", fill="x", pady=(8, 0))
    dlg.summary_lbl = ttk.Label(bot, text="", style="Muted.TLabel")
    dlg.summary_lbl.pack(side="left")

    dlg.progress = ttk.Progressbar(bot, mode="determinate", length=150)

    dlg.print_btn = ttk.Button(bot, text="🖨 Print Now  (Ctrl+Enter)", style="Accent.TButton", command=dlg.start_print)
    dlg.print_btn.pack(side="right")
    dlg.close_btn = ttk.Button(bot, text="Close", command=dlg._on_cancel_or_close)
    dlg.close_btn.pack(side="right", padx=(0, 6))
    dlg.retry_btn = ttk.Button(bot, text="↻ Retry Failed", command=dlg.retry_failed)
    dlg.save_pdf_btn = ttk.Button(bot, text="💾 Save Print PDF…", command=dlg.save_print_pdf)
    dlg.save_pdf_btn.pack(side="right", padx=(0, 6))

    ttk.Separator(outer, orient="horizontal").pack(side="bottom", fill="x", pady=(6, 0))


def build_queue_tab(dlg) -> None:
    qbar = ttk.Frame(dlg._queue_tab)
    qbar.pack(fill="x", pady=(0, 6))
    ttk.Button(qbar, text="✔ All", style="Tiny.TButton", command=lambda: dlg._toggle_all(True)).pack(side="left")
    ttk.Button(qbar, text="☐ None", style="Tiny.TButton", command=lambda: dlg._toggle_all(False)).pack(side="left", padx=(4, 0))
    ttk.Separator(qbar, orient="vertical").pack(side="left", fill="y", padx=6, pady=1)
    ttk.Button(qbar, text="↑", width=3, style="Tiny.TButton", command=lambda: dlg._move_selected(-1)).pack(side="left")
    ttk.Button(qbar, text="↓", width=3, style="Tiny.TButton", command=lambda: dlg._move_selected(1)).pack(side="left", padx=(2, 0))
    ttk.Button(qbar, text="✎ Copies / Range…", style="Tiny.TButton", command=dlg._edit_item_overrides).pack(side="left", padx=(6, 0))

    dlg.sort_var = tk.StringVar(value=P.SORT_ORDERS[0][1])
    sort_cb = ttk.Combobox(
        qbar, textvariable=dlg.sort_var, values=[v for _, v in P.SORT_ORDERS], state="readonly", width=18,
    )
    sort_cb.pack(side="right")
    sort_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._apply_sort())
    ttk.Label(qbar, text="Order:", style="Muted.TLabel").pack(side="right", padx=(0, 4))

    host = ttk.Frame(dlg._queue_tab)
    host.pack(fill="both", expand=True)
    cols = ("sel", "name", "file", "pages", "copies", "range", "status")
    dlg.q_tree = ttk.Treeview(host, columns=cols, show="headings", selectmode="extended")
    ys = ttk.Scrollbar(host, orient="vertical", command=dlg.q_tree.yview)
    dlg.q_tree.configure(yscrollcommand=ys.set)
    ys.pack(side="right", fill="y")
    dlg.q_tree.pack(fill="both", expand=True)
    for col, head, w, anc in (
        ("sel", "✔", 28, "center"),
        ("name", "Name", 115, "w"),
        ("file", "File", 170, "w"),
        ("pages", "Pages", 48, "e"),
        ("copies", "Copies", 50, "e"),
        ("range", "Range", 66, "w"),
        ("status", "Status", 78, "w"),
    ):
        dlg.q_tree.heading(col, text=head)
        dlg.q_tree.column(col, width=w, anchor=anc, stretch=(col == "file"))
    p = dlg.app.theme.p
    dlg.q_tree.tag_configure("off", foreground=p["muted"])
    dlg.q_tree.tag_configure("ok", foreground=p["ok"])
    dlg.q_tree.tag_configure("err", foreground=p["err"])
    dlg.q_tree.bind("<Double-1>", dlg._on_q_double)

    menu = tk.Menu(dlg.q_tree, tearoff=False)
    menu.add_command(label="Toggle ✔", command=dlg._toggle_selected)
    menu.add_command(label="Set Copies / Page Range…", command=dlg._edit_item_overrides)
    menu.add_separator()
    menu.add_command(label="Open file", command=lambda: dlg._each_selected(lambda it: open_path(it.path)))
    menu.add_command(label="Show in folder", command=lambda: dlg._each_selected(lambda it: reveal(it.path)))
    menu.add_separator()
    menu.add_command(label="Remove from print list", command=dlg._remove_selected)
    dlg.q_tree.bind("<Button-3>", lambda e: dlg._popup_q(e, menu))


def _build_copies_group(dlg, body: ttk.Frame) -> None:
    g1 = ttk.LabelFrame(body, text="Copies & Quality", padding=8)
    g1.pack(fill="x", padx=4, pady=(4, 6))
    g1.columnconfigure(1, weight=1)
    g1.columnconfigure(3, weight=1)

    ttk.Label(g1, text="Copies:").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=3)
    ttk.Spinbox(g1, from_=1, to=99, width=6, textvariable=dlg.copies_var, command=dlg._on_setting_changed).grid(
        row=0, column=1, sticky="w", pady=3,
    )
    ttk.Checkbutton(
        g1, text="Collate (1,2,3  1,2,3)", variable=dlg.collate_var, command=dlg._on_setting_changed,
    ).grid(row=0, column=2, columnspan=2, sticky="w", padx=(10, 0), pady=3)

    ttk.Label(g1, text="Two-sided:").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=3)
    dup_cb = ttk.Combobox(g1, textvariable=dlg.duplex_var, values=[v for _, v in P.DUPLEX_MODES], state="readonly")
    dup_cb.grid(row=1, column=1, columnspan=3, sticky="ew", pady=3)
    dup_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_setting_changed())

    ttk.Label(g1, text="Color:").grid(row=2, column=0, sticky="w", padx=(0, 6), pady=3)
    col_cb = ttk.Combobox(g1, textvariable=dlg.color_var, values=[v for _, v in P.COLOR_MODES], state="readonly", width=22)
    col_cb.grid(row=2, column=1, sticky="ew", pady=3)
    col_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_setting_changed(preview=True))

    ttk.Label(g1, text="DPI:").grid(row=2, column=2, sticky="w", padx=(12, 6), pady=3)
    dpi_cb = ttk.Combobox(g1, textvariable=dlg.dpi_var, values=[150, 200, 300], state="readonly", width=8)
    dpi_cb.grid(row=2, column=3, sticky="w", pady=3)
    dpi_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_setting_changed())


def _build_layout_group(dlg, body: ttk.Frame) -> None:
    g2 = ttk.LabelFrame(body, text="Paper & Layout", padding=8)
    g2.pack(fill="x", padx=4, pady=(0, 6))
    g2.columnconfigure(1, weight=1)
    g2.columnconfigure(3, weight=1)

    ttk.Label(g2, text="Paper size:").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=3)
    pap_cb = ttk.Combobox(g2, textvariable=dlg.paper_var, values=[v for _, v in P.PAPER_SIZES], state="readonly")
    pap_cb.grid(row=0, column=1, sticky="ew", pady=3)
    pap_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_setting_changed(preview=True))

    ttk.Label(g2, text="Orientation:").grid(row=0, column=2, sticky="w", padx=(12, 6), pady=3)
    ori_cb = ttk.Combobox(g2, textvariable=dlg.orient_var, values=[v for _, v in P.ORIENTATIONS], state="readonly")
    ori_cb.grid(row=0, column=3, sticky="ew", pady=3)
    ori_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_setting_changed(preview=True))

    ttk.Label(g2, text="Scaling:").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=3)
    scl_cb = ttk.Combobox(g2, textvariable=dlg.scale_var, values=[v for _, v in P.SCALE_MODES], state="readonly")
    scl_cb.grid(row=1, column=1, columnspan=3, sticky="ew", pady=3)
    scl_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_setting_changed(preview=True))

    ttk.Label(g2, text="Margins / Shift (mm):").grid(row=2, column=0, sticky="nw", padx=(0, 6), pady=4)
    m_box = ttk.Frame(g2)
    m_box.grid(row=2, column=1, columnspan=3, sticky="ew", pady=3)
    m_specs = (
        ("Left:", dlg.margin_left_var, 0, 0),
        ("Top:", dlg.margin_top_var, 0, 2),
        ("Right:", dlg.margin_right_var, 1, 0),
        ("Bottom:", dlg.margin_bottom_var, 1, 2),
    )
    for lbl, mvar, r_i, c_i in m_specs:
        ttk.Label(m_box, text=lbl, style="Muted.TLabel").grid(row=r_i, column=c_i, sticky="w", padx=(0, 4), pady=2)
        sp = ttk.Spinbox(
            m_box, from_=0, to=100, increment=1, width=6, textvariable=mvar,
            command=lambda: dlg._on_setting_changed(preview=True),
        )
        sp.grid(row=r_i, column=c_i + 1, sticky="w", padx=(0, 12), pady=2)
        sp.bind("<Return>", lambda _e: dlg._on_setting_changed(preview=True))
        sp.bind("<FocusOut>", lambda _e: dlg._on_setting_changed(preview=True))
        Tooltip(sp, "Increase a side's margin (mm) to shift printed content away from a faded/unprinted printer edge.")
    ttk.Button(m_box, text="Reset 6mm", style="Tiny.TButton", command=dlg._reset_margins).grid(
        row=1, column=4, sticky="w", pady=2,
    )

    ttk.Label(g2, text="Pages / sheet:").grid(row=3, column=0, sticky="w", padx=(0, 6), pady=3)
    nup_row = ttk.Frame(g2)
    nup_row.grid(row=3, column=1, columnspan=3, sticky="w", pady=3)
    for n in (1, 2, 4):
        ttk.Radiobutton(
            nup_row, text=f"{n}-up", value=n, variable=dlg.nup_var,
            command=lambda: dlg._on_setting_changed(preview=True),
        ).pack(side="left", padx=(0, 10))
    ttk.Checkbutton(
        nup_row, text="Draw cell borders", variable=dlg.nup_border_var,
        command=lambda: dlg._on_setting_changed(preview=True),
    ).pack(side="left", padx=(6, 0))


def _build_page_selection_group(dlg, body: ttk.Frame) -> None:
    g3 = ttk.LabelFrame(body, text="Page Selection", padding=8)
    g3.pack(fill="x", padx=4, pady=(0, 6))
    g3.columnconfigure(1, weight=1)
    g3.columnconfigure(3, weight=1)

    ttk.Label(g3, text="Pages:").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=3)
    scp_cb = ttk.Combobox(g3, textvariable=dlg.scope_var, values=[v for _, v in P.PAGE_SCOPES], state="readonly")
    scp_cb.grid(row=0, column=1, sticky="ew", pady=3)
    scp_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_scope_changed())

    ttk.Label(g3, text="Range:").grid(row=0, column=2, sticky="w", padx=(12, 6), pady=3)
    dlg.range_entry = ttk.Entry(g3, textvariable=dlg.range_var)
    dlg.range_entry.grid(row=0, column=3, sticky="ew", pady=3)
    Tooltip(dlg.range_entry, "Examples: 1-3, 5, 7-")
    dlg.range_entry.bind("<FocusOut>", lambda _e: dlg._on_setting_changed(preview=True))

    ttk.Label(g3, text="Subset:").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=3)
    sub_cb = ttk.Combobox(g3, textvariable=dlg.subset_var, values=[v for _, v in P.PAGE_SUBSETS], state="readonly")
    sub_cb.grid(row=1, column=1, sticky="ew", pady=3)
    sub_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_setting_changed(preview=True))

    ttk.Checkbutton(
        g3, text="Reverse page order", variable=dlg.reverse_var,
        command=lambda: dlg._on_setting_changed(preview=True),
    ).grid(row=1, column=2, columnspan=2, sticky="w", padx=(12, 0), pady=3)


def build_settings_tab(dlg) -> None:
    sf = ScrollFrame(dlg._settings_tab)
    sf.pack(fill="both", expand=True)
    body = sf.body
    body.columnconfigure(0, weight=1)

    _build_copies_group(dlg, body)
    _build_layout_group(dlg, body)
    _build_page_selection_group(dlg, body)

    dlg._on_scope_changed(initial=True)
    for v in (dlg.copies_var, dlg.margin_left_var, dlg.margin_top_var, dlg.margin_right_var, dlg.margin_bottom_var):
        v.trace_add("write", lambda *_a: dlg._update_summary())
    sf.bind_children()


def build_extras_tab(dlg) -> None:
    g1 = ttk.LabelFrame(dlg._extras_tab, text="Cover Sheets & Headers / Footers", padding=8)
    g1.pack(fill="x", pady=(0, 6))
    g1.columnconfigure(1, weight=1)

    ttk.Label(g1, text="Separator:").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=3)
    sep_cb = ttk.Combobox(g1, textvariable=dlg.sep_var, values=[v for _, v in P.SEPARATOR_MODES], state="readonly")
    sep_cb.grid(row=0, column=1, sticky="ew", pady=3)
    sep_cb.bind("<<ComboboxSelected>>", lambda _e: dlg._on_setting_changed(preview=True))

    ttk.Label(g1, text="Header:").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=3)
    he = ttk.Entry(g1, textvariable=dlg.header_var)
    he.grid(row=1, column=1, sticky="ew", pady=3)
    he.bind("<FocusOut>", lambda _e: dlg._on_setting_changed(preview=True))

    ttk.Label(g1, text="Footer:").grid(row=2, column=0, sticky="w", padx=(0, 6), pady=3)
    f_row = ttk.Frame(g1)
    f_row.grid(row=2, column=1, sticky="ew", pady=3)
    f_row.columnconfigure(0, weight=1)
    fe = ttk.Entry(f_row, textvariable=dlg.footer_var)
    fe.grid(row=0, column=0, sticky="ew")
    fe.bind("<FocusOut>", lambda _e: dlg._on_setting_changed(preview=True))
    ttk.Button(f_row, text="Preset", style="Tiny.TButton", command=dlg._apply_footer_preset).grid(
        row=0, column=1, padx=(4, 0),
    )
    Tooltip(fe, "Placeholders: {name}, {file}, {page}, {total}, {date}")

    g2 = ttk.LabelFrame(dlg._extras_tab, text="Batching & Print Engine", padding=8)
    g2.pack(fill="x", pady=(0, 6))
    g2.columnconfigure(1, weight=1)

    ttk.Label(g2, text="Job batching:").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=3)
    ttk.Combobox(g2, textvariable=dlg.job_mode_var, values=[v for _, v in P.JOB_MODES], state="readonly").grid(
        row=0, column=1, sticky="ew", pady=3,
    )

    ttk.Label(g2, text="Engine:").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=3)
    ttk.Combobox(g2, textvariable=dlg.method_var, values=[v for _, v in P.PRINT_METHODS], state="readonly").grid(
        row=1, column=1, sticky="ew", pady=3,
    )

    ttk.Label(g2, text="Delay (sec):").grid(row=2, column=0, sticky="w", padx=(0, 6), pady=3)
    d_row = ttk.Frame(g2)
    d_row.grid(row=2, column=1, sticky="ew", pady=3)
    sp_d = ttk.Spinbox(
        d_row, from_=0, to=120, increment=0.5, width=7, textvariable=dlg.delay_var, command=dlg._on_setting_changed,
    )
    sp_d.pack(side="left")
    Tooltip(sp_d, "Pause (in seconds) between each file/batch (or copy). Works in all batching modes.")
    wait_cb = ttk.Checkbutton(
        d_row, text="Wait for printer before delay", variable=dlg.wait_job_var, command=dlg._on_setting_changed,
    )
    wait_cb.pack(side="left", padx=(10, 0))
    Tooltip(wait_cb, "Wait until the previous job leaves the Windows print spooler before starting the delay countdown.")
    dlg.delay_var.trace_add("write", lambda *_a: dlg._update_summary())

    g3 = ttk.LabelFrame(dlg._extras_tab, text="Active Printer Spooler Queue", padding=8)
    g3.pack(fill="both", expand=True)
    sbar = ttk.Frame(g3)
    sbar.pack(fill="x", pady=(0, 4))
    ttk.Button(sbar, text="↻ Refresh", style="Tiny.TButton", command=dlg._refresh_spooler).pack(side="left")
    ttk.Button(sbar, text="Pause", style="Tiny.TButton", command=lambda: dlg._pause_resume(True)).pack(side="left", padx=4)
    ttk.Button(sbar, text="Resume", style="Tiny.TButton", command=lambda: dlg._pause_resume(False)).pack(side="left")
    ttk.Button(sbar, text="Cancel Job", style="Tiny.TButton", command=dlg._cancel_spool_job).pack(side="right")

    dlg.spool_tree = ttk.Treeview(g3, columns=("id", "doc", "pages", "status"), show="headings", height=5, selectmode="browse")
    for col, head, w, anc in (
        ("id", "ID", 52, "e"),
        ("doc", "Document", 200, "w"),
        ("pages", "Pages", 55, "e"),
        ("status", "Status", 95, "w"),
    ):
        dlg.spool_tree.heading(col, text=head)
        dlg.spool_tree.column(col, width=w, anchor=anc, stretch=(col == "doc"))
    dlg.spool_tree.pack(fill="both", expand=True)


def build_preview_pane(dlg, paned: ttk.PanedWindow, viewer_cls) -> None:
    right = ttk.LabelFrame(paned, text="Live Print Preview", padding=6)
    paned.add(right, weight=4)

    pv_bar = ttk.Frame(right)
    pv_bar.pack(fill="x", pady=(0, 4))
    ttk.Button(pv_bar, text="↻ Refresh", style="Tiny.TButton", command=dlg.refresh_preview).pack(side="left")
    ttk.Separator(pv_bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=1)
    ttk.Button(
        pv_bar, text="◀", width=3, style="Tiny.TButton",
        command=lambda: dlg.viewer.goto(dlg.viewer.current_page() - 1),
    ).pack(side="left")
    dlg.pv_page_lbl = ttk.Label(pv_bar, text="– / –", width=9, anchor="center")
    dlg.pv_page_lbl.pack(side="left")
    ttk.Button(
        pv_bar, text="▶", width=3, style="Tiny.TButton",
        command=lambda: dlg.viewer.goto(dlg.viewer.current_page() + 1),
    ).pack(side="left")

    ttk.Button(pv_bar, text="+", width=2, style="Tiny.TButton", command=lambda: dlg.viewer.zoom_by(1.2)).pack(side="right")
    ttk.Button(pv_bar, text="Fit", style="Tiny.TButton", command=lambda: dlg.viewer.fit("page")).pack(side="right", padx=2)
    ttk.Button(pv_bar, text="−", width=2, style="Tiny.TButton", command=lambda: dlg.viewer.zoom_by(1 / 1.2)).pack(side="right")

    dlg.preview_info_lbl = ttk.Label(right, text="Preparing preview…", style="Muted.TLabel")
    dlg.preview_info_lbl.pack(side="bottom", anchor="w", pady=(4, 0))

    sel_bar = ttk.Frame(right)
    sel_bar.pack(fill="x", pady=(0, 4))
    dlg.pv_list_btn = ttk.Button(sel_bar, text="◀ Pages", style="Tiny.TButton", command=dlg._toggle_pv_list)
    dlg.pv_list_btn.pack(side="left", padx=(0, 6))
    Tooltip(dlg.pv_list_btn, "Show or hide the sheet checklist")
    dlg.pv_include_var = tk.BooleanVar(value=True)
    dlg.pv_include_cb = ttk.Checkbutton(
        sel_bar, text="Include sheet 1", variable=dlg.pv_include_var, command=dlg._toggle_current_preview_sheet,
    )
    dlg.pv_include_cb.pack(side="left")
    dlg.pv_excluded_lbl = ttk.Label(sel_bar, text="", style="Err.TLabel")
    dlg.pv_excluded_lbl.pack(side="left", padx=(6, 0))

    ttk.Button(sel_bar, text="Invert", style="Tiny.TButton", command=dlg._invert_preview_sheets).pack(side="right")
    ttk.Button(
        sel_bar, text="None", style="Tiny.TButton", command=lambda: dlg._set_all_preview_sheets(False),
    ).pack(side="right", padx=2)
    ttk.Button(
        sel_bar, text="All", style="Tiny.TButton", command=lambda: dlg._set_all_preview_sheets(True),
    ).pack(side="right")

    batch_bar = ttk.Frame(right)
    batch_bar.pack(fill="x", pady=(0, 4))
    dlg.pv_batch_badge = ttk.Label(batch_bar, text="", style="Badge.TLabel")
    dlg.pv_batch_badge.pack(side="left")
    dlg.pv_kept_lbl = ttk.Label(batch_bar, text="", style="Muted.TLabel")
    dlg.pv_kept_lbl.pack(side="right")

    dlg._pv_body = ttk.Frame(right)
    dlg._pv_body.pack(fill="both", expand=True)
    dlg._pv_body.rowconfigure(0, weight=1)
    dlg._pv_body.columnconfigure(0, weight=0, minsize=175)
    dlg._pv_body.columnconfigure(1, weight=1)

    dlg._pv_list_frame = ttk.Frame(dlg._pv_body)
    dlg._pv_list_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
    dlg.pv_pages_tree = ttk.Treeview(
        dlg._pv_list_frame, columns=("sel", "pg", "src"), show="headings", selectmode="browse",
    )
    pv_ys = ttk.Scrollbar(dlg._pv_list_frame, orient="vertical", command=dlg.pv_pages_tree.yview)
    dlg.pv_pages_tree.configure(yscrollcommand=pv_ys.set)
    pv_ys.pack(side="right", fill="y")
    dlg.pv_pages_tree.pack(fill="both", expand=True)
    for col, head, w, anc in (("sel", "✔", 26, "center"), ("pg", "#", 28, "e"), ("src", "Batch / Sheet", 112, "w")):
        dlg.pv_pages_tree.heading(col, text=head)
        dlg.pv_pages_tree.column(col, width=w, anchor=anc, stretch=(col == "src"))
    dlg.pv_pages_tree.tag_configure("group", foreground=dlg.app.theme.accent)
    dlg.pv_pages_tree.tag_configure("off", foreground=dlg.app.theme.p["muted"])
    dlg.pv_pages_tree.bind("<Button-1>", dlg._on_pv_tree_click)
    dlg.pv_pages_tree.bind("<<TreeviewSelect>>", dlg._on_pv_tree_select)
    dlg.pv_pages_tree.bind("<Double-1>", dlg._on_pv_tree_double)
    dlg.pv_pages_tree.bind("<space>", dlg._on_pv_tree_space)

    dlg.viewer = viewer_cls(dlg._pv_body, dlg.app, show_toolbar=False)
    dlg.viewer.mode = "page"
    dlg.viewer.grid(row=0, column=1, sticky="nsew")
    dlg.viewer.canvas.bind("<Configure>", lambda _e: dlg._sync_preview_page_lbl(), add="+")
    dlg.viewer.canvas.bind("<space>", dlg._on_viewer_space, add="+")
    dlg.after(250, dlg._poll_preview_page_lbl)


def build_batch_sections(
    preview_groups: list[tuple[str, str]],
) -> tuple[dict[str, list[int]], dict[str, tuple[int, str]], dict[int, tuple[str, str]], int]:
    """Compute batch-to-sheet index mapping, batch titles, and PageViewer section headers."""
    batch_sheets: dict[str, list[int]] = {}
    batch_titles: dict[str, tuple[int, str]] = {}
    batch_order: list[str] = []
    raw_titles: dict[str, str] = {}
    for idx, (bid, btitle) in enumerate(preview_groups):
        if bid not in batch_sheets:
            batch_order.append(bid)
            batch_sheets[bid] = []
            raw_titles[bid] = btitle
        batch_sheets[bid].append(idx)

    section_headers: dict[int, tuple[str, str]] = {}
    total_batches = len(batch_order)
    for bnum, bid in enumerate(batch_order, 1):
        idxs = batch_sheets[bid]
        btitle = raw_titles[bid]
        batch_titles[bid] = (bnum, btitle)
        banner_title = f"Batch {bnum}/{total_batches}  •  {btitle}" if total_batches > 1 else btitle
        section_headers[idxs[0]] = (banner_title, f"{len(idxs)} sheet(s)")
    return batch_sheets, batch_titles, section_headers, total_batches


def batch_mark(batch_sheets: dict[str, list[int]], excluded_sheets: set[int], bid: str) -> str:
    idxs = batch_sheets.get(bid, [])
    if not idxs:
        return "—"
    kept = sum(1 for i in idxs if i not in excluded_sheets)
    if kept == len(idxs):
        return "✔"
    if kept == 0:
        return "—"
    return "◐"
