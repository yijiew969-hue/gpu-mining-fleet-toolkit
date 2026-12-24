# -*- coding: utf-8 -*-
"""Apple HIG 风格主题层 — 局域网矿机监控 Tk 界面 (2026-12-10 美化改造).

设计依据 (GitHub agent skills, 克隆于 D:\\temp\\apple-skill-repos):
  - BDEfvox/apple-design-skill  (HIG 快照 2026-11, Liquid Glass 时代)
  - efey1ldirim/apple-skill     (tokens/apple-system-colors: HIG 精确系统色)

关键口径:
  * 系统色用 2025+ 值: 蓝 #0088FF(浅)/#0091FF(深), 不是过时的 #007AFF。
  * 深色模式 = 海拔阶梯: 基色 #1C1C1E → 卡片 #2C2C2E → 控件 #3A3A3C,
    分层靠"抬升变亮"表达, 不用阴影 (WWDC19 What's New in iOS Design)。
  * 跟随 Windows 系统外观 (设置→个人化→颜色模式), 不做法内深浅开关
    (HIG dark-mode 把"应用内开关"明确列为反模式)。
  * 小字对比度 ≥4.5:1: 浅色模式的绿/橙/红小字用 increased-contrast 变体
    (#008932 / #C55300 / #D70015), 深色模式用亮变体。
  * 圆角 = 超椭圆 (squircle, n=4 连续圆角), 不是四分之一圆; 只用于小件
    (统计卡/胶囊), 大面板用 1px 描边直角 (Tk 平台限制)。
  * 破坏性按钮 = 中性底+红字 (Danger.TButton), 永不红色实心;
    每屏只有一个 prominent 按钮 (Primary.TButton = 「应用到所选矿机」)。

Tk 平台限制 (相对 HIG 的已声明偏离):
  - 无 SF Pro / SF Symbols: 中文用 Microsoft YaHei UI (本机实测存在;
    注意 "Microsoft YaHei" 反而不存在), 纯数字/拉丁件用 Inter
    (SF Pro 的开源替身, 已按用户安装; 缺失时 Tk 自动回退不 tofu)。
  - Treeview tag 只能整行着色 → 格内状态用彩色圆点 emoji (原有机制保留)。
  - 系统 messagebox 保持 Windows 原生外观。
"""
import math
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

# ------------------------------------------------------------------ 调色板
# 每个模式内所有色值唯一 (主题热切换靠"旧值→新值"精确映射替换)。
DARK = {
    "window":        "#1C1C1E",  # systemGray6 dark — 基色背景
    "card":          "#2C2C2E",  # systemGray5 dark — 抬升卡片
    "control":       "#3A3A3C",  # systemGray4 dark — 按钮/控件
    "control_hover": "#48484A",  # systemGray3 dark — 悬停
    "border":        "#45454A",  # 面板 1px 描边
    "label":         "#F5F5F7",  # 主文本 (softened white)
    "secondary":     "#A1A1A7",  # 次要文本 (~7:1 on card)
    "tertiary":      "#86868C",  # 三级文本 (~4.7:1)
    "accent":        "#0091FF",  # blue dark (2025+)
    "accent_hover":  "#3DA5FF",
    "on_accent":     "#FFFFFF",
    "ok_text":       "#30D158",  # green dark
    "warn_text":     "#FF9230",  # orange dark
    "danger_text":   "#FF6165",  # red (IC dark 变体, 提亮保对比度)
    "danger_on_bg":  "#FF9EA1",  # 红字专门用在 danger_bg 上 (#FF6165 在其上仅 3.4:1)
    "info_text":     "#5CB8FF",  # blue (IC dark 变体)
    "mint_text":     "#00DAC3",  # mint dark — 电费行
    "danger_bg":     "#4D2F32",  # red@15% over card — 横幅/致命行
    "warn_bg":       "#46382F",  # orange@12% over card — 未供电行
    "sel_bg":        "#204868",  # accent@28% over card — 列表选中
    "heading_bg":    "#343436",  # 表头 (略高于 card)
    "field":         "#37373B",  # 输入框底
    "field_border":  "#4E4E54",
    "text_area":     "#161618",  # 日志区 (下沉, 比基色更暗)
    "text_fg":       "#D6D6DA",
    "disabled":      "#6E6E73",
}
LIGHT = {
    "window":        "#F2F2F7",  # systemGroupedBackground light
    "card":          "#FFFFFF",
    "control":       "#E4E4E7",  # iOS 浅色灰按钮底
    "control_hover": "#D5D5DA",
    "border":        "#E0E0E5",
    "label":         "#1D1D1F",
    "secondary":     "#5F5F64",  # ~6.5:1 on white
    "tertiary":      "#7C7C80",  # ~4.6:1
    "accent":        "#0088FF",  # blue light (2025+)
    "accent_hover":  "#3DA2FF",
    "on_accent":     "#FFFFFF",
    "ok_text":       "#008932",  # green IC light (4.54:1)
    "warn_text":     "#C55300",  # orange IC light (4.55:1)
    "danger_text":   "#D70015",  # red (~5.4:1 on white)
    "danger_on_bg":  "#C40018",  # 红字用在 danger_bg (#FFEBEB) 上保 ≥4.5:1
    "info_text":     "#1E6EF4",  # blue IC light (4.57:1)
    "mint_text":     "#008575",  # mint IC light
    "danger_bg":     "#FFEBEB",  # red@8% over white
    "warn_bg":       "#FFF4E5",
    "sel_bg":        "#DBEEFF",  # accent@14% over white
    "heading_bg":    "#ECECF1",
    "field":         "#FCFCFE",
    "field_border":  "#C7C7CC",  # gray3 light
    "text_area":     "#F8F8FA",
    "text_fg":       "#202024",
    "disabled":      "#AEAEB2",
}

THEME = dict(DARK)      # 当前生效调色板 (apply/热切换时原地更新)
_root = None
_mode = None
_SKINS = []             # 重上色闭包列表, 主题切换时重跑

FAMILY_UI = "Microsoft YaHei UI"   # 中文界面字体 (本机实测存在)
FAMILY_NUM = "Inter"               # 仅纯数字/拉丁件 (SF Pro 开源替身)
FAMILY_MONO = "Consolas"


def ui_font(size=10, weight=None):
    return (FAMILY_UI, size, weight) if weight else (FAMILY_UI, size)


def num_font(size=10, weight=None):
    return (FAMILY_NUM, size, weight) if weight else (FAMILY_NUM, size)


def mono_font(size=9):
    return (FAMILY_MONO, size)


def system_mode():
    """Windows 系统外观: 设置→个人化→颜色模式 (深色/浅色)。"""
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            v, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            return "light" if int(v) else "dark"
    except Exception:
        return "dark"


def register(fn):
    """登记一个重上色闭包: 立即执行一次, 主题切换时重跑。"""
    _SKINS.append(fn)
    try:
        fn()
    except Exception:
        pass
    return fn


def _set_palette(mode):
    THEME.clear()
    THEME.update(DARK if mode == "dark" else LIGHT)


def _set_fonts():
    """全局默认字体: 之后创建的 widget (含各弹窗) 自动使用。"""
    named = {
        "TkDefaultFont": ui_font(10),
        "TkTextFont": ui_font(10),
        "TkFixedFont": mono_font(9),
        "TkMenuFont": ui_font(9),
        "TkHeadingFont": ui_font(10, "bold"),
        "TkSmallCaptionFont": ui_font(9),
        "TkTooltipFont": ui_font(9),
    }
    for name, f in named.items():
        try:
            tkfont.nametofont(name).configure(
                family=f[0], size=f[1], weight=f[2] if len(f) > 2 else "normal")
        except Exception:
            pass


def _set_styles():
    s = ttk.Style()
    try:
        s.theme_use("clam")
    except Exception:
        pass
    t = THEME
    ui10, ui9 = ui_font(10), ui_font(9)
    s.configure("TFrame", background=t["window"])
    s.configure("TLabel", background=t["window"], foreground=t["label"], font=ui10)
    # --- 按钮: 扁平; 破坏性=中性底+红字; prominent=accent 实心(每屏一个) ---
    s.configure("TButton", background=t["control"], foreground=t["label"],
                borderwidth=0, relief="flat", padding=(10, 5), font=ui10,
                anchor="center")
    s.map("TButton", background=[("active", t["control_hover"]),
                                 ("pressed", t["control_hover"])],
          foreground=[("disabled", t["disabled"])])
    # 工具栏专用紧凑版: 13 键+开关+状态一行要排下 — 10pt 时"自动重启"开关
    # 和状态文字被挤出窗口右缘 (2026-12-11 截图取证), 9pt+窄内边距才放得下
    s.configure("Tool.TButton", background=t["control"], foreground=t["label"],
                borderwidth=0, relief="flat", padding=(8, 4), font=ui9,
                anchor="center")
    s.map("Tool.TButton", background=[("active", t["control_hover"]),
                                      ("pressed", t["control_hover"])],
          foreground=[("disabled", t["disabled"])])
    s.configure("Danger.TButton", background=t["control"],
                foreground=t["danger_text"], borderwidth=0, relief="flat",
                padding=(8, 4), font=ui9)
    s.map("Danger.TButton", background=[("active", t["control_hover"]),
                                        ("pressed", t["control_hover"])])
    s.configure("Primary.TButton", background=t["accent"],
                foreground=t["on_accent"], borderwidth=0, relief="flat",
                padding=(14, 5), font=ui_font(10, "bold"))
    s.map("Primary.TButton", background=[("active", t["accent_hover"]),
                                         ("pressed", t["accent_hover"])],
          foreground=[("disabled", t["disabled"])])
    # --- 表格 ---
    s.configure("Treeview", background=t["card"], fieldbackground=t["card"],
                foreground=t["label"], rowheight=28, borderwidth=0, font=ui10)
    s.map("Treeview", background=[("selected", t["sel_bg"])],
          foreground=[("selected", t["label"])])
    # 表头: 探针实证 (2026-12-10) 只配 "Treeheading"/"Treeheading.cell" 时
    # clam 仍画默认浅灰 (#DCDAD5); 5 个候选样式名全配上, 生效的那个说了算,
    # 其余惰性无害。
    for hstyle in ("Treeheading", "Treeheading.cell", "Treeview.Heading",
                   "THeading", "Heading"):
        s.configure(hstyle, background=t["heading_bg"],
                    foreground=t["secondary"], borderwidth=0,
                    font=ui_font(9, "bold"), padding=(6, 5))
        s.map(hstyle, background=[("active", t["heading_bg"])])
    # --- 滚动条 ---
    for name in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        s.configure(name, background=t["control"], troughcolor=t["window"],
                    borderwidth=0, relief="flat", arrowcolor=t["secondary"],
                    gripcount=0)
        s.map(name, background=[("active", t["control_hover"]),
                                ("pressed", t["control_hover"])])
    # --- 输入 ---
    s.configure("TEntry", fieldbackground=t["field"], foreground=t["label"],
                insertcolor=t["label"], bordercolor=t["field_border"],
                lightcolor=t["field_border"], darkcolor=t["field_border"])
    s.configure("TCombobox", fieldbackground=t["card"], background=t["control"],
                foreground=t["label"], arrowcolor=t["secondary"],
                bordercolor=t["field_border"], lightcolor=t["control"],
                darkcolor=t["control"], insertcolor=t["label"])
    s.map("TCombobox", fieldbackground=[("readonly", t["card"])])
    s.configure("TRadiobutton", background=t["window"], foreground=t["label"],
                selectcolor=t["accent"])


def _option_db():
    """裸 tk widget 的默认色 — 之后创建的 (各弹窗) 自动带上主题。
    实测 option_add 后加的条目优先, 热切换后新弹窗拿到新配色。"""
    if _root is None:
        return
    o = _root.option_add
    t = THEME
    o("*background", t["window"])
    o("*foreground", t["label"])
    o("*Toplevel.background", t["window"])
    o("*Button.background", t["control"])
    o("*Button.foreground", t["label"])
    o("*Button.activeBackground", t["control_hover"])
    o("*Button.activeForeground", t["label"])
    o("*Button.relief", "flat")
    o("*Button.borderWidth", 0)
    o("*Button.disabledforeground", t["disabled"])
    o("*Checkbutton.background", t["window"])
    o("*Checkbutton.foreground", t["label"])
    o("*Checkbutton.activeBackground", t["window"])
    o("*Checkbutton.selectcolor", t["accent"])
    o("*Checkbutton.disabledforeground", t["disabled"])
    o("*Entry.background", t["field"])
    o("*Entry.foreground", t["label"])
    o("*Entry.insertBackground", t["label"])
    o("*Entry.highlightThickness", 1)
    o("*Entry.highlightBackground", t["field_border"])
    o("*Entry.highlightColor", t["accent"])
    o("*Text.background", t["text_area"])
    o("*Text.foreground", t["text_fg"])
    o("*Text.insertBackground", t["label"])


_COLOR_OPTS = ("background", "foreground", "activebackground",
               "activeforeground", "selectbackground", "selectforeground",
               "insertbackground", "highlightbackground", "highlightcolor",
               "troughcolor", "disabledforeground")


def _walk(w, cmap):
    """主题热切换兜底: 递归把已存在 widget 上的旧色值换成新色值
    (含 Treeview 行 tag 与 Canvas 绘制物)。ttk widget 跳过 — 样式已全局重配。"""
    for c in w.winfo_children():
        try:
            cls = c.winfo_class()
        except Exception:
            continue
        if cls.startswith("T") and cls not in ("Treeview", "Toplevel", "Text"):
            # ttk 组件: 样式已全局重配, 只递归不改选项。
            # 注意 tk.Text 的类名也是 "Text" (T 开头), 曾被误当成 ttk 跳过,
            # 导致日志区热切换后仍是旧主题色 (2026-12-10 实证)。
            _walk(c, cmap)
            continue
        if cls == "Treeview":
            try:
                for tag in c.tags:
                    for opt in ("foreground", "background"):
                        v = c.tag_cget(tag, opt)
                        if isinstance(v, str) and v.lower() in cmap:
                            c.tag_configure(tag, **{opt: cmap[v.lower()]})
            except Exception:
                pass
        elif cls == "Canvas":
            try:
                bg = c.cget("background")
                if isinstance(bg, str) and bg.lower() in cmap:
                    c.configure(background=cmap[bg.lower()])
                for iid in c.find_all():
                    for opt in ("fill", "outline"):
                        try:
                            v = c.itemcget(iid, opt)
                        except Exception:
                            continue      # window 项没有 fill/outline, 别中断循环
                        if isinstance(v, str) and v.lower() in cmap:
                            c.itemconfigure(iid, **{opt: cmap[v.lower()]})
            except Exception:
                pass
        else:
            for opt in _COLOR_OPTS:
                try:
                    v = c.cget(opt)
                except Exception:
                    continue
                if isinstance(v, str) and v.lower() in cmap:
                    try:
                        c.configure(**{opt: cmap[v.lower()]})
                    except Exception:
                        pass
        _walk(c, cmap)


def apply(root, mode=None):
    """整套主题应用 (启动时用; 热切换也走这里 — 内部做旧→新色映射替换)。"""
    global _root, _mode
    old = dict(THEME)
    _root = root
    m = mode or system_mode()
    _mode = m
    _set_palette(m)
    _set_fonts()
    _set_styles()
    _option_db()
    # 旧值→新值 映射: walk 用它替换"已存在"的 widget (skins 更精确, walk 兜底)
    cmap = {}
    for k, nv in THEME.items():
        ov = old.get(k)
        if ov and ov.lower() != nv.lower():
            cmap.setdefault(ov.lower(), nv)
    for fn in list(_SKINS):
        try:
            fn()
        except Exception:
            pass
    try:
        # root 自身的背景也要换 — _walk 只遍历子 widget, 不含 root 本身;
        # 漏掉它的话, 分区标题行/面板缝隙会透出旧主题底色 (2026-12-10 实证)。
        root.configure(bg=THEME["window"])
    except Exception:
        pass
    try:
        _walk(root, cmap)
    except Exception:
        pass
    try:
        dark_titlebar(root)     # 标题栏跟随主题 (深→黑, 浅→白)
    except Exception:
        pass
    return m


def watch(root, interval_ms=5000):
    """跟随 Windows 系统深浅色实时切换 (HIG: 尊重系统外观, 不做法内开关)。"""
    def _poll():
        try:
            m = system_mode()
            if m != _mode:
                apply(root, m)
        except Exception:
            pass
        try:
            root.after(interval_ms, _poll)
        except Exception:
            pass
    root.after(interval_ms, _poll)


# ------------------------------------------------------------------ 形状
def squircle(canvas, x1, y1, x2, y2, r, fill, outline="", width=1,
             n=4.0, steps=10, tags=()):
    """超椭圆圆角矩形 — Apple 的"连续圆角"(squircle, n≈4): 四角为超椭圆
    四分之一, 边保持直线。返回 polygon item id (供热切换重上色)。"""
    e = 2.0 / n
    r = min(r, (x2 - x1) / 2.0 - 0.5, (y2 - y1) / 2.0 - 0.5)
    r = max(r, 0.5)

    def corner(cx, cy, a0, a1):
        pts = []
        for i in range(steps + 1):
            a = math.radians(a0 + (a1 - a0) * i / steps)
            ca, sa = math.cos(a), math.sin(a)
            pts.append(cx + r * math.copysign(abs(ca) ** e, ca))
            pts.append(cy + r * math.copysign(abs(sa) ** e, sa))
        return pts

    p = [x1 + r, y1, x2 - r, y1]                       # 上边
    p += corner(x2 - r, y1 + r, -90, 0)                # 右上
    p += [x2, y2 - r]                                  # 右边
    p += corner(x2 - r, y2 - r, 0, 90)                 # 右下
    p += [x1 + r, y2]                                  # 下边
    p += corner(x1 + r, y2 - r, 90, 180)               # 左下
    p += [x1, y1 + r]                                  # 左边
    p += corner(x1 + r, y1 + r, 180, 270)              # 左上
    return canvas.create_polygon(p, fill=fill, outline=outline,
                                 width=width, smooth=False, tags=tags)


def stat_card(parent, title, value_var, sub_var=None, width=<IP>, height=66,
              value_font=None, value_color_key="label", radius=14):
    """Apple 风格统计卡: 小标题 + 大数字 + 注脚, 超椭圆圆角, 画在 window 底色上。
    返回 {"canvas","title","value","sub"}; value 标签 fg 可由调用方动态改 (_tick)。"""
    c = tk.Canvas(parent, width=width, height=height,
                  highlightthickness=0, bd=0)
    pid = squircle(c, 0.5, 0.5, width - 0.5, height - 0.5, radius,
                   fill=THEME["card"])
    inner = tk.Frame(c, bg=THEME["card"], bd=0, highlightthickness=0)
    # 左对齐锚定 (anchor="w"): 数值长短变化时文本不左右抖动 (Apple 卡片是
    # 固定左边距; 居中锚定会让每次刷新都横移)
    c.create_window(0, height // 2, window=inner, anchor="w")
    tl = tk.Label(inner, text=title, font=ui_font(9),
                  fg=THEME["secondary"], bg=THEME["card"], anchor="w")
    vl = tk.Label(inner, textvariable=value_var,
                  font=value_font or num_font(13, "bold"),
                  fg=THEME[value_color_key], bg=THEME["card"], anchor="w")
    sv = sub_var if sub_var is not None else tk.StringVar(value="")
    sl = tk.Label(inner, textvariable=sv, font=ui_font(9),
                  fg=THEME["tertiary"], bg=THEME["card"], anchor="w")
    tl.pack(fill="x", padx=13, pady=(6, 0))
    vl.pack(fill="x", padx=13)
    sl.pack(fill="x", padx=13, pady=(0, 4))

    def _re():
        c.configure(background=THEME["window"])
        c.itemconfigure(pid, fill=THEME["card"])
        inner.configure(bg=THEME["card"])
        tl.configure(fg=THEME["secondary"], bg=THEME["card"])
        vl.configure(fg=THEME[value_color_key], bg=THEME["card"])
        sl.configure(fg=THEME["tertiary"], bg=THEME["card"])
    register(_re)
    c.pack(side="left", padx=(0, 10))
    return {"canvas": c, "title": tl, "value": vl, "sub": sl}


def pill(parent, text, font=None, fg_key="secondary", bg_key="control",
         padx=10, pady=4):
    """胶囊标签 (收集端地址等)。r=h/2 的超椭圆 ≈ 胶囊。调用方负责 pack。"""
    f = font or ui_font(9)
    m = tkfont.Font(font=f)
    tw, th = m.measure(text), m.metrics()["linespace"]
    w, h = tw + padx * 2, th + pady * 2
    c = tk.Canvas(parent, width=w, height=h, highlightthickness=0, bd=0)
    pid = squircle(c, 0.5, 0.5, w - 0.5, h - 0.5, h / 2.0 - 0.5,
                   fill=THEME[bg_key])
    lbl = tk.Label(c, text=text, font=f, fg=THEME[fg_key], bg=THEME[bg_key])
    c.create_window(w / 2, h / 2, window=lbl)

    def _re():
        c.configure(background=THEME["window"])
        c.itemconfigure(pid, fill=THEME[bg_key])
        lbl.configure(fg=THEME[fg_key], bg=THEME[bg_key])
    register(_re)
    return c


def apple_check(parent, text, variable, fg_key="label", bg_key="window",
                font=None, on_toggle=None):
    """Apple 风格自绘复选框: ON=accent 蓝底白勾, OFF=field 底色描边。
    为什么不用 Tk 原生: 实证 (2026-12-11) tk.Checkbutton 未勾选时指示器
    也被 selectcolor 整格填满 → 蓝色实心看着像"已开启", 状态误导;
    ttk clam 的指示器又是浅色块, 深色背景上刺眼。自绘最可控。"""
    f = font or ui_font(9)
    m = tkfont.Font(font=f)
    th = m.metrics()["linespace"]
    tw = m.measure(text)
    box = th + 4
    W = 3 + box + 6 + tw + 2
    H = th + 8
    c = tk.Canvas(parent, width=W, height=H, highlightthickness=0, bd=0,
                  cursor="hand2", bg=THEME[bg_key])
    txt = tk.Label(c, text=text, font=f, bg=THEME[bg_key],
                   fg=THEME[fg_key])

    def _draw():
        c.configure(bg=THEME[bg_key])
        c.delete("all")
        cy = H // 2
        x0, y0 = 3, cy - box // 2
        x1, y1 = x0 + box, cy + box // 2
        on = bool(variable.get())
        if on:
            squircle(c, x0, y0, x1, y1, 5, fill=THEME["accent"],
                     outline=THEME["accent"], width=1)
            # 白色对勾 (折线, 比例随 box 缩放)
            p = [x0 + 0.24 * box, cy + 0.02 * box,
                 x0 + 0.42 * box, cy + 0.22 * box,
                 x0 + 0.76 * box, cy - 0.24 * box]
            c.create_line(p, fill=THEME["on_accent"], width=2,
                          capstyle="round", joinstyle="round")
        else:
            squircle(c, x0, y0, x1, y1, 5, fill=THEME["field"],
                     outline=THEME["field_border"], width=1)
        c.create_window(x0 + box + 6, cy, window=txt, anchor="w")

    def _toggle(_e=None):
        variable.set(not variable.get())
        _draw()
        if on_toggle:
            try:
                on_toggle()
            except Exception:
                pass

    def _re():
        txt.configure(bg=THEME[bg_key], fg=THEME[fg_key])
        _draw()
    register(_re)
    c.bind("<Button-1>", _toggle)
    txt.bind("<Button-1>", _toggle)
    return c


def panel(parent, bg_key="card"):
    """1px 描边大面板容器 (表格/超频面板等): 直角+描边, 圆角留给小件。"""
    f = tk.Frame(parent, bg=THEME[bg_key], highlightthickness=1,
                 highlightbackground=THEME["border"],
                 highlightcolor=THEME["border"])

    def _re():
        f.configure(bg=THEME[bg_key],
                    highlightbackground=THEME["border"],
                    highlightcolor=THEME["border"])
    register(_re)
    return f


def section_header(parent, text, padx=17):
    """分组标题 (小号·次级色) — macOS 分组列表样式。自带 pack。
    padx: 与内容卡边缘对齐用 (直接挂 root 时 17; 挂列容器里传 1)。"""
    l = tk.Label(parent, text=text, font=ui_font(9, "bold"),
                 fg=THEME["secondary"], bg=THEME["window"], anchor="w")
    register(lambda: l.configure(fg=THEME["secondary"], bg=THEME["window"]))
    l.pack(anchor="w", padx=padx, pady=(5, 1))
    return l


def dark_titlebar(window, dark=None):
    """Win10/11 深色标题栏 — Tk 默认不启用 (DWMWA_USE_IMMERSIVE_DARK_MODE),
    深色界面配白标题栏很刺眼。探针实证 (2026-12-10): hwnd 必须用
    GetParent(winfo_id()) (直接用 winfo_id 报 E_INVALIDARG); 首次下发后
    标题栏可能仍白, 500ms 后二次下发触发 DWM 重绘。
    属性 20=Win10 20H1+, 19=旧版回退。dark=None → 按当前主题模式。"""
    try:
        import ctypes
        if dark is None:
            dark = (_mode == "dark")
        u32 = ctypes.windll.user32

        def _apply():
            try:
                wid = int(window.winfo_id())
                gp = u32.GetParent(wid) or wid
                val = ctypes.c_int(1 if dark else 0)
                for attr in (20, 19):
                    hr = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                        ctypes.c_void_p(gp), attr, ctypes.byref(val), 4)
                    if hr == 0:
                        break
            except Exception:
                pass
        _apply()
        window.after(500, _apply)
    except Exception:
        pass