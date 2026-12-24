"""预设: 保存/读取全部定制项, 支持多个卡槽 (slot), 密码不落明文.

结构 (多槽):
{
  "version": 2,
  "active": "默认",
  "slots": {
     "默认": { ...全部表单字段..., "password_enc": "...", "protected": true },
     "8卡矿机": { ... }
  }
}

兼容旧版单预设文件 (顶层直接是字段): 读取时自动迁移为单槽 "默认"。

Windows 上密码经 DPAPI (CryptProtectData, 当前用户作用域) 加密后存 base64;
非 Windows 平台降级 base64 并在对应槽里标记 protected=false。
文件位置: %LOCALAPPDATA%/imgtool/presets.json (可用 path 参数覆盖, 便于测试).
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time

PW_KEY = "password"
PW_ENC_KEY = "password_enc"
PROT_KEY = "protected"

VERSION = 2
DEFAULT_SLOT = "默认"
MAX_SLOTS = 12


class PresetError(Exception):
    pass


def preset_path() -> str:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "imgtool", "presets.json")
    return os.path.join(os.path.expanduser("~"), ".config", "imgtool",
                        "presets.json")


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_byte))]

    buf = (ctypes.c_char * len(data)).from_buffer_copy(data)
    blob_in = DATA_BLOB(len(data),
                        ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = DATA_BLOB()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None, None, None, None,
            0x1,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(blob_out))
    if not ok:
        err = ctypes.get_last_error()
        act = "加密" if protect else "解密"
        raise PresetError(f"DPAPI {act}失败 (错误码 {err}); "
                          "可能换了 Windows 账户, 请重新输入密码保存")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _protect(plain: str) -> tuple[str, bool]:
    if not plain:
        return "", False
    raw = plain.encode("utf-8")
    if sys.platform == "win32":
        # Windows 上必须 DPAPI: 瞬时文件锁重试; 仍失败则报错,
        # 绝不静默降级为 base64 明文 (安全底线).
        last: Exception | None = None
        for _ in range(3):
            try:
                return base64.b64encode(_dpapi(raw, True)).decode("ascii"), True
            except PresetError:
                raise
            except OSError as e:            # 瞬时锁/IO 抖动
                last = e
                time.sleep(0.4)
        raise PresetError(f"DPAPI 加密失败 (已重试): {last}")
    return base64.b64encode(raw).decode("ascii"), False


def _unprotect(payload: str, protected: bool) -> str:
    if not payload:
        return ""
    try:
        raw = base64.b64decode(payload, validate=True)
    except Exception as e:  # noqa: BLE001
        raise PresetError(f"预设密文损坏: {e}") from e
    if protected:
        if sys.platform != "win32":
            raise PresetError("预设由 Windows DPAPI 加密, 无法在其他系统解密")
        raw = _dpapi(raw, False)
    return raw.decode("utf-8")


# ---------------- 底层读写 (给单槽与多槽共用) ----------------

def _read_doc(path: str) -> dict:
    """读文件并统一成多槽结构 (旧版单预设自动迁移)."""
    if not os.path.exists(path):
        return {"version": VERSION, "active": DEFAULT_SLOT, "slots": {}}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("格式错误")
    except PresetError:
        raise
    except (ValueError, OSError) as e:
        raise PresetError(f"预设文件损坏, 无法读取: {e}") from e
    # 新版
    if isinstance(data.get("slots"), dict):
        data.setdefault("version", VERSION)
        data.setdefault("active", DEFAULT_SLOT)
        return data
    # 旧版: 顶层即字段 → 迁移到单槽
    if data:
        return {"version": VERSION, "active": DEFAULT_SLOT,
                "slots": {DEFAULT_SLOT: data}}
    return {"version": VERSION, "active": DEFAULT_SLOT, "slots": {}}


def _write_doc(doc: dict, path: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def _decrypt_slot(entry: dict) -> dict:
    out = dict(entry)
    enc = str(out.pop(PW_ENC_KEY, ""))
    prot = bool(out.pop(PROT_KEY, False))
    out[PW_KEY] = _unprotect(enc, prot)
    return out


# ---------------- 多槽 API ----------------

def list_slots(path: str | None = None) -> list[str]:
    """返回所有卡槽名 (按文件内顺序)."""
    doc = _read_doc(path or preset_path())
    return list(doc.get("slots", {}).keys())


def active_slot(path: str | None = None) -> str:
    doc = _read_doc(path or preset_path())
    return doc.get("active") or DEFAULT_SLOT


def set_active_slot(name: str, path: str | None = None) -> None:
    p = path or preset_path()
    doc = _read_doc(p)
    name = (name or "").strip()
    if name not in doc.get("slots", {}):
        raise PresetError(f"卡槽不存在: {name!r}")
    doc["active"] = name
    _write_doc(doc, p)


def save_slot(data: dict, name: str = DEFAULT_SLOT,
              path: str | None = None, overwrite: bool = True) -> str:
    """把表单数据存进指定卡槽 (密码 DPAPI 加密). 返回文件路径."""
    p = path or preset_path()
    name = (name or "").strip() or DEFAULT_SLOT
    if len(name) > 40:
        raise PresetError("卡槽名过长 (≤40 字)")
    doc = _read_doc(p)
    slots = doc.setdefault("slots", {})
    if name not in slots and len(slots) >= MAX_SLOTS:
        raise PresetError(f"卡槽已达上限 {MAX_SLOTS} 个, 请先删除不用的")
    if name in slots and not overwrite:
        raise PresetError(f"卡槽 {name!r} 已存在")
    out = dict(data)
    pw = str(out.pop(PW_KEY, "") or "")
    enc, prot = _protect(pw)
    out[PW_ENC_KEY] = enc
    out[PROT_KEY] = prot
    slots[name] = out
    doc["active"] = name
    return _write_doc(doc, p)


def load_slot(name: str = DEFAULT_SLOT, path: str | None = None) -> dict | None:
    """读取指定卡槽并解密密码; 不存在 → None."""
    doc = _read_doc(path or preset_path())
    entry = doc.get("slots", {}).get(name)
    if entry is None:
        return None
    return _decrypt_slot(entry)


def delete_slot(name: str, path: str | None = None) -> bool:
    p = path or preset_path()
    doc = _read_doc(p)
    slots = doc.get("slots", {})
    if name not in slots:
        return False
    del slots[name]
    if doc.get("active") == name:
        doc["active"] = next(iter(slots), DEFAULT_SLOT)
    _write_doc(doc, p)
    return True


def rename_slot(old: str, new: str, path: str | None = None) -> None:
    p = path or preset_path()
    new = (new or "").strip()
    if not new:
        raise PresetError("新卡槽名不能为空")
    if len(new) > 40:
        raise PresetError("卡槽名过长 (≤40 字)")
    doc = _read_doc(p)
    slots = doc.get("slots", {})
    if old not in slots:
        raise PresetError(f"卡槽不存在: {old!r}")
    if new in slots and new != old:
        raise PresetError(f"卡槽 {new!r} 已存在")
    # 保序重建
    new_slots = {}
    for k, v in slots.items():
        new_slots[new if k == old else k] = v
    doc["slots"] = new_slots
    if doc.get("active") == old:
        doc["active"] = new
    _write_doc(doc, p)


# ---------------- 旧 API (向后兼容, 操作 active 槽) ----------------

def save_preset(data: dict, path: str | None = None) -> str:
    """[兼容] 存进当前 active 槽 (无槽时用默认名)."""
    p = path or preset_path()
    doc = _read_doc(p)
    name = doc.get("active") or DEFAULT_SLOT
    return save_slot(data, name=name, path=p)


def load_preset(path: str | None = None) -> dict | None:
    """[兼容] 读当前 active 槽; 没有任何槽 → None."""
    p = path or preset_path()
    doc = _read_doc(p)
    slots = doc.get("slots", {})
    if not slots:
        return None
    name = doc.get("active") or next(iter(slots))
    entry = slots.get(name) or next(iter(slots.values()))
    return _decrypt_slot(entry)


def delete_preset(path: str | None = None) -> bool:
    """[兼容] 删除所有卡槽 (等价清空预设文件)."""
    p = path or preset_path()
    if not os.path.exists(p):
        return False
    os.remove(p)
    return True
