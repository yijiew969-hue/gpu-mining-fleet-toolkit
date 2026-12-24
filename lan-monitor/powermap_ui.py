#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""功率拓扑窗口 —— 整合进矿机监控主界面。

左边：米家计量插排（勾选 = 计入电费）
右边：本机监控到的矿机
中间：多对多连线（一个插排带多台机器；一台机器可有多路供电）

数据源：
  插排  C:/Users/14737/mienergy/energy_now.json（米家采集端每 60 秒刷新）
  矿机  主程序 core.rows()（实时）
配置：C:/Users/14737/mienergy/powermap/config.json（勾选 + 连线）
"""
import json
import os
import time
import tkinter as tk
from tkinter import ttk
import apple_theme as at          # Apple HIG 主题层 (2026-12-10 接入)

ENERGY_NOW = r"C:\Users\14737\mienergy\energy_now.json"
CONFIG = r"C:\Users\14737\mienergy\powermap\config.json"

DEFAULT_SEED = {
    "checked": ["3070x4+big", "3070-12 3900xt", "3070-15",
                "3070-1（1×4050m） 7900xtx", "7卡"],
    "links": [["3070x4+big", "big"], ["3070x4+big", "3070x4"],
              ["3070-12 3900xt", "3070-12"], ["3070-12 3900xt", "3900xt"],
              ["3070-15", "3070-15"], ["3070-3", "3070-3"], ["5700g", "5700g"]],
}


def _load_cfg():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("checked", [])
        d.setdefault("links", [])
        return d
    except Exception:
        return {k: (v if isinstance(v, list) else []) for k, v in DEFAULT_SEED.items()}


def _save_cfg(cfg):
    try:
        os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
        tmp = CONFIG + ".new"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CONFIG)
    except Exception:
        pass


def _read_plugs():
    try:
        with open(ENERGY_NOW, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return []
    out = []
    for name, v in (d.get("devices") or {}).items():
        if not isinstance(v, dict):
            continue
        out.append({"name": name, "power_w": v.get("power_w"),
                    "kwh": v.get("counter_kwh"), "model": v.get("model") or ""})
    out.sort(key=lambda x: -(x["power_w"] or 0))
    return out


class PowerMapWindow(tk.Toplevel):
    def __init__(self, master, core):
        tk.Toplevel.__init__(self, master)
        self.title("功率拓扑 —— 插排 ⇄ 矿机")
        self.geometry("1180x720")
        self.configure(bg=at.THEME["window"])
        self.core = core
        self.cfg = _load_cfg()
        self.checked = set(self.cfg.get("checked") or [])
        self.links = [list(x) for x in (self.cfg.get("links") or []) if len(x) == 2]
        self.sel_plug = None
        self.plugs = []
        self.rigs = []
        self._line_items = {}          # (plug, rig) -> canvas item id
        self._build()
        self._refresh()
        self.after(250, lambda: at.dark_titlebar(self))   # Win10 深色标题栏
        self.after(3000, self._tick)

    # ---------------- 界面 ----------------
    def _build(self):
        top = tk.Frame(self)
        top.pack(fill="x", padx=10, pady=(8, 4))
        self.lbl_total = tk.Label(top, text="", font=at.ui_font(11, "bold"),
                                  bg=at.THEME["window"], fg=at.THEME["label"])
        self.lbl_total.pack(side="left")
        tk.Label(top, text="  点插排 → 点矿机 = 连线；再点一次取消；点连线删除",
                 fg=at.THEME["secondary"], bg=at.THEME["window"],
                 font=at.ui_font(9)).pack(side="left")
        ttk.Button(top, text="刷新", command=self._refresh,
                   style="Tool.TButton").pack(side="right")

        body = tk.Frame(self)
        body.pack(fill="both", expand=True, padx=10, pady=6)
        body.columnconfigure(0, weight=3, minsize=380)
        body.columnconfigure(1, weight=0, minsize=240)
        body.columnconfigure(2, weight=3, minsize=380)
        body.rowconfigure(1, weight=1)

        tk.Label(body, text="计量插排（勾选 = 计入电费）", anchor="w",
                 font=at.ui_font(9, "bold"), fg=at.THEME["secondary"],
                 bg=at.THEME["window"]).grid(
            row=0, column=0, sticky="ew")
        tk.Label(body, text="矿机", anchor="w", font=at.ui_font(9, "bold"),
                 fg=at.THEME["secondary"],
                 bg=at.THEME["window"]).grid(row=0, column=2, sticky="ew")

        self.tv_plugs = ttk.Treeview(body, columns=("chk", "name", "w"),
                                     show="headings", selectmode="browse")
        for c, t, wd in (("chk", "计费", 46), ("name", "插排", 230), ("w", "功率", 80)):
            self.tv_plugs.heading(c, text=t)
            self.tv_plugs.column(c, width=wd, anchor="center" if c != "name" else "w")
        self.tv_plugs.grid(row=1, column=0, sticky="nsew")
        self.tv_plugs.bind("<Button-1>", self._on_plug_click)
        self.tv_plugs.tag_configure("dim", foreground=at.THEME["tertiary"])
        self.tv_plugs.tag_configure("sel", background=at.THEME["sel_bg"])

        self.canvas = tk.Canvas(body, bg=at.THEME["window"],
                                highlightthickness=0, bd=0)
        self.canvas.grid(row=1, column=1, sticky="nsew", padx=4)

        self.tv_rigs = ttk.Treeview(body, columns=("name", "cards", "hr", "st"),
                                    show="headings", selectmode="none")
        for c, t, wd in (("name", "矿机", 130), ("cards", "卡", 40),
                         ("hr", "算力", 110), ("st", "状态", 80)):
            self.tv_rigs.heading(c, text=t)
            self.tv_rigs.column(c, width=wd, anchor="center" if c != "name" else "w")
        self.tv_rigs.grid(row=1, column=2, sticky="nsew")
        self.tv_rigs.bind("<Button-1>", self._on_rig_click)
        self.tv_rigs.tag_configure("dim", foreground=at.THEME["tertiary"])
        self.tv_rigs.tag_configure("ok", foreground=at.THEME["ok_text"])
        self.tv_rigs.tag_configure("warn", foreground=at.THEME["warn_text"])
        self.tv_rigs.tag_configure("nopwr", background=at.THEME["warn_bg"])

        tk.Label(self, text="插排功率来自米家云（60 秒刷新）；矿机数据来自本监控（实时）",
                 fg=at.THEME["tertiary"], bg=at.THEME["window"],
                 font=at.ui_font(9), anchor="w").pack(fill="x", padx=12, pady=(0, 8))

        # 窗口尺寸变化 / 滚动时重画连线（否则线会错位）
        self.bind("<Configure>", lambda e: self.after(60, self._draw))
        for tv in (self.tv_plugs, self.tv_rigs):
            tv.bind("<MouseWheel>", lambda e: self.after(60, self._draw), add="+")
            tv.bind("<Configure>", lambda e: self.after(60, self._draw), add="+")

    # ---------------- 数据 ----------------
    def _refresh(self):
        self.plugs = _read_plugs()
        try:
            rows = self.core.rows()
        except Exception:
            rows = []
        self.rigs = []
        for r in rows:
            h = r.get("health") or {}
            self.rigs.append({"name": r.get("name"), "gpus": r.get("gpus"),
                              "hr": r.get("hashrate"), "online": r.get("online"),
                              "health": h.get("title") or "",
                              "level": h.get("level") or ""})
        self.rigs.sort(key=lambda x: x["name"] or "")

        names_p = {p["name"] for p in self.plugs}
        names_r = {r["name"] for r in self.rigs}
        self.links = [l for l in self.links if l[0] in names_p and l[1] in names_r]

        self._fill()
        # 刚建窗口时 Treeview 还没完成布局, bbox() 返回空 → 线画不出来,
        # 所以刷新后延迟一点再画, 并绑定 <Configure> 兜底。
        self.after(120, self._draw)
        self._summary()

    def _fill(self):
        cur = None
        sel = self.tv_plugs.selection()
        if sel:
            vals = self.tv_plugs.item(sel[0], "values")
            cur = vals[1] if vals else None
        self.tv_plugs.delete(*self.tv_plugs.get_children())
        linked_plugs = {l[0] for l in self.links}
        for p in self.plugs:
            chk = "☑" if p["name"] in self.checked else "☐"
            w = "—" if p["power_w"] is None else "%d W" % round(p["power_w"])
            tags = []
            if p["name"] not in linked_plugs:
                tags.append("dim")           # 没连任何矿机 → 置灰, 一眼看出
            if p["name"] == cur:
                tags.append("sel")
            iid = self.tv_plugs.insert("", "end", values=(chk, p["name"], w), tags=tuple(tags))
            if p["name"] == cur:
                self.tv_plugs.selection_set(iid)

        self.tv_rigs.delete(*self.tv_rigs.get_children())
        linked_rigs = {l[1] for l in self.links}
        for r in self.rigs:
            st = ("在线" if r["online"] else "离线")
            if r["health"]:
                st += "·" + r["health"][:4]
            tags = []
            if not r["online"]:
                tags.append("dim")
            elif r["level"] == "good":
                tags.append("ok")
            elif r["level"] in ("warn", "fatal", "bad"):
                tags.append("warn")
            if r["name"] not in linked_rigs:
                tags.append("nopwr")         # 没有插排给它供电
            self.tv_rigs.insert("", "end",
                                values=(r["name"], r["gpus"], r["hr"] or "", st),
                                tags=tuple(tags))

    def _summary(self):
        total = sum((p["power_w"] or 0) for p in self.plugs if p["name"] in self.checked)
        linked = len({l[1] for l in self.links})
        self.lbl_total.config(
            text="计入合计 %.0f W    %.1f kWh/天    %.1f 元/天(0.55)    已连线矿机 %d/%d"
                 % (total, total * 24 / 1000, total * 24 / 1000 * 0.55,
                    linked, len(self.rigs)))

    # ---------------- 连线绘制 ----------------
    def _row_y(self, tv, iid):
        bb = tv.bbox(iid)
        if not bb:
            return None
        return bb[1] + bb[3] // 2

    def _draw(self):
        c = self.canvas
        c.delete("all")
        self._line_items = {}
        dy = self.tv_plugs.winfo_y() - c.winfo_y()
        W = max(c.winfo_width(), 10)
        for plug, rig in self.links:
            ip = self._iid_plug(plug)
            ir = self._iid_rig(rig)
            if not ip or not ir:
                continue
            y1 = self._row_y(self.tv_plugs, ip)
            y2 = self._row_y(self.tv_rigs, ir)
            if y1 is None or y2 is None:
                continue
            y1 += dy
            y2 += self.tv_rigs.winfo_y() - c.winfo_y()
            mid = W // 2
            pts = (0, y1, mid // 2, y1, mid + mid // 2, y2, W, y2)
            # 平滑曲线（二次贝塞尔近似，用多段线）
            _wire = at.THEME["accent"]
            line = c.create_line(*pts, smooth=True, width=2, fill=_wire, tags=("wire",))
            c.create_oval(2, y1 - 3, 8, y1 + 3, fill=_wire, outline="")
            c.create_oval(W - 8, y2 - 3, W - 2, y2 + 3, fill=_wire, outline="")
            c.tag_bind(line, "<Button-1>", lambda e, p=plug, r=rig: self._del_link(p, r))
            self._line_items[(plug, rig)] = line

    def _iid_plug(self, name):
        for iid in self.tv_plugs.get_children():
            if self.tv_plugs.item(iid, "values")[1] == name:
                return iid
        return None

    def _iid_rig(self, name):
        for iid in self.tv_rigs.get_children():
            if self.tv_rigs.item(iid, "values")[0] == name:
                return iid
        return None

    # ---------------- 交互 ----------------
    def _on_plug_click(self, ev):
        iid = self.tv_plugs.identify_row(ev.y)
        if not iid:
            return
        col = self.tv_plugs.identify_column(ev.x)
        vals = self.tv_plugs.item(iid, "values")
        name = vals[1]
        if col == "#1":                       # 点的是勾选列
            if name in self.checked:
                self.checked.discard(name)
            else:
                self.checked.add(name)
            self._persist()
            self._fill()
            self._summary()
            self._draw()
            return
        self.sel_plug = None if self.sel_plug == name else name
        self.tv_plugs.selection_set(iid) if self.sel_plug else self.tv_plugs.selection_remove(iid)

    def _on_rig_click(self, ev):
        if not self.sel_plug:
            return
        iid = self.tv_rigs.identify_row(ev.y)
        if not iid:
            return
        name = self.tv_rigs.item(iid, "values")[0]
        self._toggle_link(self.sel_plug, name)
        self.sel_plug = None
        try:
            self.tv_plugs.selection_remove(*self.tv_plugs.selection())
        except Exception:
            pass

    def _toggle_link(self, plug, rig):
        key = [plug, rig]
        if key in self.links:
            self.links.remove(key)
        else:
            self.links.append(key)
        self._persist()
        self._draw()
        self._summary()

    def _del_link(self, plug, rig):
        key = [plug, rig]
        if key in self.links:
            self.links.remove(key)
            self._persist()
            self._draw()
            self._summary()

    def _persist(self):
        _save_cfg({"checked": sorted(self.checked), "links": self.links})

    def _tick(self):
        try:
            self._refresh()
        except Exception:
            pass
        self.after(3000, self._tick)
