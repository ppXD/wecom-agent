"""Zero-dependency macOS Accessibility (AXUIElement), CGEvent, ImageIO & Clipboard wrapper."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_bool,
    c_char_p,
    c_double,
    c_int32,
    c_int64,
    c_uint16,
    c_uint32,
    c_uint64,
    c_void_p,
)
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

_ax = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
)
_cf = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
)
_cg = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
)
_imageio = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/ImageIO.framework/ImageIO"
)

# --- AXUIElement prototypes ---
_ax.AXIsProcessTrusted.restype = c_bool
_ax.AXUIElementCreateApplication.restype = c_void_p
_ax.AXUIElementCreateApplication.argtypes = [c_int32]
_ax.AXUIElementCopyAttributeValue.restype = c_int32
_ax.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, POINTER(c_void_p)]
_ax.AXUIElementCopyMultipleAttributeValues.restype = c_int32
_ax.AXUIElementCopyMultipleAttributeValues.argtypes = [c_void_p, c_void_p, c_uint32, POINTER(c_void_p)]
_ax.AXUIElementSetAttributeValue.restype = c_int32
_ax.AXUIElementSetAttributeValue.argtypes = [c_void_p, c_void_p, c_void_p]
_ax.AXUIElementIsAttributeSettable.restype = c_int32
_ax.AXUIElementIsAttributeSettable.argtypes = [c_void_p, c_void_p, POINTER(c_bool)]
_ax.AXUIElementPerformAction.restype = c_int32
_ax.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
_ax.AXValueGetValue.restype = c_bool
_ax.AXValueGetValue.argtypes = [c_void_p, c_int32, c_void_p]

# --- CoreFoundation prototypes ---
_cf.CFStringCreateWithCString.restype = c_void_p
_cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
_cf.CFStringGetLength.restype = c_int64
_cf.CFStringGetLength.argtypes = [c_void_p]
_cf.CFStringGetMaximumSizeForEncoding.restype = c_int64
_cf.CFStringGetMaximumSizeForEncoding.argtypes = [c_int64, c_uint32]
_cf.CFStringGetCString.restype = c_bool
_cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_int64, c_uint32]
_cf.CFArrayGetCount.restype = c_int64
_cf.CFArrayGetCount.argtypes = [c_void_p]
_cf.CFArrayGetValueAtIndex.restype = c_void_p
_cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_int64]
_cf.CFArrayCreate.restype = c_void_p
_cf.CFArrayCreate.argtypes = [c_void_p, POINTER(c_void_p), c_int64, c_void_p]
_cf.CFGetTypeID.restype = c_int64
_cf.CFGetTypeID.argtypes = [c_void_p]
_cf.CFStringGetTypeID.restype = c_int64
_cf.CFArrayGetTypeID.restype = c_int64
_cf.CFBooleanGetTypeID.restype = c_int64
_cf.CFBooleanGetValue.restype = c_bool
_cf.CFBooleanGetValue.argtypes = [c_void_p]
_cf.CFDictionaryGetValue.restype = c_void_p
_cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
_cf.CFNumberCreate.restype = c_void_p
_cf.CFNumberCreate.argtypes = [c_void_p, c_int64, c_void_p]
_cf.CFNumberGetValue.restype = c_bool
_cf.CFNumberGetValue.argtypes = [c_void_p, c_int64, c_void_p]
_cf.CFDataCreateMutable.restype = c_void_p
_cf.CFDataCreateMutable.argtypes = [c_void_p, c_int64]
_cf.CFDataGetLength.restype = c_int64
_cf.CFDataGetLength.argtypes = [c_void_p]
_cf.CFDataGetBytePtr.restype = c_void_p
_cf.CFDataGetBytePtr.argtypes = [c_void_p]
_cf.CFRetain.restype = c_void_p
_cf.CFRetain.argtypes = [c_void_p]
_cf.CFRelease.restype = None
_cf.CFRelease.argtypes = [c_void_p]


class AXRef(int):
    """Lightweight int-compatible CFTypeRef wrapper that releases on GC (prevents 24/7 leaks)."""

    def __new__(cls, ptr: int, retain: bool = False):
        if ptr and retain:
            _cf.CFRetain(ptr)
        return super().__new__(cls, ptr)

    def __del__(self) -> None:
        ptr = int(self)
        if ptr:
            try:
                _cf.CFRelease(ptr)
            except Exception:
                pass

kCFBooleanTrue = c_void_p.in_dll(_cf, "kCFBooleanTrue")
kCFBooleanFalse = c_void_p.in_dll(_cf, "kCFBooleanFalse")

kCFStringEncodingUTF8 = 0x08000100
kCFNumberSInt64Type = 4
kCFNumberFloat64Type = 13
kAXValueCGPointType = 1
kAXValueCGSizeType = 2

# Keycodes & modifier flags
KEYCODE_RETURN = 36
KEYCODE_ESCAPE = 53
KEYCODE_V = 9
KEYCODE_A = 0
KEYCODE_BACKSPACE = 51
FLAG_COMMAND = 0x100000


class CGPoint(Structure):
    _fields_ = [("x", c_double), ("y", c_double)]


class CGSize(Structure):
    _fields_ = [("width", c_double), ("height", c_double)]


class CGRect(Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]


# --- CoreGraphics prototypes ---
_cg.CGEventCreateKeyboardEvent.restype = c_void_p
_cg.CGEventCreateKeyboardEvent.argtypes = [c_void_p, c_uint16, c_bool]
_cg.CGEventKeyboardSetUnicodeString.restype = None
_cg.CGEventKeyboardSetUnicodeString.argtypes = [c_void_p, c_int64, POINTER(c_uint16)]
_cg.CGEventSetFlags.restype = None
_cg.CGEventSetFlags.argtypes = [c_void_p, c_int64]
_cg.CGEventPostToPid.restype = None
_cg.CGEventPostToPid.argtypes = [c_int32, c_void_p]
_cg.CGEventPost.restype = None
_cg.CGEventPost.argtypes = [c_uint32, c_void_p]
_cg.CGEventCreateMouseEvent.restype = c_void_p
_cg.CGEventCreateMouseEvent.argtypes = [c_void_p, c_uint32, CGPoint, c_uint32]
_cg.CGEventCreate.restype = c_void_p
_cg.CGEventCreate.argtypes = [c_void_p]
_cg.CGEventGetLocation.restype = CGPoint
_cg.CGEventGetLocation.argtypes = [c_void_p]
_cg.CGWarpMouseCursorPosition.restype = c_int32
_cg.CGWarpMouseCursorPosition.argtypes = [CGPoint]
_cg.CGEventCreateScrollWheelEvent.restype = c_void_p
_cg.CGEventCreateScrollWheelEvent.argtypes = [c_void_p, c_uint32, c_uint32, c_int32]
_ax.AXUIElementCopyActionNames.restype = c_int32
_ax.AXUIElementCopyActionNames.argtypes = [c_void_p, POINTER(c_void_p)]
_cg.CGPreflightScreenCaptureAccess.restype = c_bool
_cg.CGRequestScreenCaptureAccess.restype = c_bool
_cg.CGRectMakeWithDictionaryRepresentation.restype = c_bool
_cg.CGRectMakeWithDictionaryRepresentation.argtypes = [c_void_p, POINTER(CGRect)]
_cg.CGWindowListCopyWindowInfo.restype = c_void_p
_cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
_cg.CGWindowListCreateImage.restype = c_void_p
_cg.CGWindowListCreateImage.argtypes = [CGRect, c_uint32, c_uint32, c_uint32]
_cg.CGImageRelease.restype = None
_cg.CGImageRelease.argtypes = [c_void_p]

# --- ImageIO prototypes ---
_imageio.CGImageDestinationCreateWithData.restype = c_void_p
_imageio.CGImageDestinationCreateWithData.argtypes = [c_void_p, c_void_p, c_int64, c_void_p]
_imageio.CGImageDestinationAddImage.restype = None
_imageio.CGImageDestinationAddImage.argtypes = [c_void_p, c_void_p, c_void_p]
_imageio.CGImageDestinationFinalize.restype = c_bool
_imageio.CGImageDestinationFinalize.argtypes = [c_void_p]


def is_trusted() -> bool:
    return bool(_ax.AXIsProcessTrusted())


def has_screen_capture_permission() -> bool:
    return bool(_cg.CGPreflightScreenCaptureAccess())


def request_screen_capture_permission() -> bool:
    """Trigger macOS TCC Screen Recording registration/prompt via official CoreGraphics API."""
    return bool(_cg.CGRequestScreenCaptureAccess())


_CF_KEY_CACHE: dict[str, int] = {}
_CF_ARRAY_CACHE: dict[Tuple[str, ...], int] = {}
_CF_STRING_TYPE_ID: Optional[int] = None


def _intern_cfstr(name: str) -> int:
    ref = _CF_KEY_CACHE.get(name)
    if ref is None:
        ref = cfstr(name)
        _CF_KEY_CACHE[name] = ref
    return ref


def _intern_key_array(attrs: Tuple[str, ...]) -> int:
    arr = _CF_ARRAY_CACHE.get(attrs)
    if arr is None:
        ptrs = (c_void_p * len(attrs))(*(_intern_cfstr(a) for a in attrs))
        arr = _cf.CFArrayCreate(None, ptrs, len(attrs), None)
        _CF_ARRAY_CACHE[attrs] = arr
    return arr


def cfstr(text: str) -> int:
    return _cf.CFStringCreateWithCString(None, text.encode("utf-8"), kCFStringEncodingUTF8)


def cf_to_str(val: Optional[int]) -> Optional[str]:
    global _CF_STRING_TYPE_ID
    if not val:
        return None
    if _CF_STRING_TYPE_ID is None:
        _CF_STRING_TYPE_ID = _cf.CFStringGetTypeID()
    if _cf.CFGetTypeID(val) != _CF_STRING_TYPE_ID:
        return None
    length = _cf.CFStringGetLength(val)
    max_bytes = _cf.CFStringGetMaximumSizeForEncoding(length, kCFStringEncodingUTF8) + 1
    buf = ctypes.create_string_buffer(max(max_bytes, 16))
    if _cf.CFStringGetCString(val, buf, len(buf), kCFStringEncodingUTF8):
        return buf.value.decode("utf-8", errors="replace")
    return ""


def create_app_element(pid: int) -> AXRef:
    return AXRef(_ax.AXUIElementCreateApplication(pid), retain=False)


def get_attr_raw(el: int, name: str) -> Tuple[int, Optional[int]]:
    key = _intern_cfstr(name)
    out = c_void_p()
    err = _ax.AXUIElementCopyAttributeValue(el, key, byref(out))
    return err, out.value


def get_multi_attrs(el: int, attrs: Tuple[str, ...]) -> dict[str, object]:
    """Fetch multiple AX attributes in a SINGLE Mach IPC round-trip (AXUIElementCopyMultipleAttributeValues)."""
    cf_keys = _intern_key_array(attrs)
    out = c_void_p()
    res: dict[str, object] = {}
    err = _ax.AXUIElementCopyMultipleAttributeValues(el, cf_keys, 0, byref(out))
    if err != 0 or not out.value:
        return res
    try:
        cnt = _cf.CFArrayGetCount(out.value)
        n = min(cnt, len(attrs))
        for i in range(n):
            v = _cf.CFArrayGetValueAtIndex(out.value, i)
            if not v:
                continue
            name = attrs[i]
            if name == "AXPosition":
                pt = CGPoint()
                if _ax.AXValueGetValue(v, kAXValueCGPointType, byref(pt)):
                    res[name] = (float(pt.x), float(pt.y))
            elif name == "AXSize":
                sz = CGSize()
                if _ax.AXValueGetValue(v, kAXValueCGSizeType, byref(sz)):
                    res[name] = (float(sz.width), float(sz.height))
            else:
                s = cf_to_str(v)
                if s is not None:
                    res[name] = s
    finally:
        _cf.CFRelease(out.value)
    return res


def get_str(el: int, name: str) -> Optional[str]:
    err, val = get_attr_raw(el, name)
    if err != 0 or not val:
        return None
    try:
        return cf_to_str(val)
    finally:
        _cf.CFRelease(val)


def get_bool(el: int, name: str) -> Optional[bool]:
    err, val = get_attr_raw(el, name)
    if err != 0 or not val:
        return None
    try:
        if _cf.CFGetTypeID(val) == _cf.CFBooleanGetTypeID():
            return bool(_cf.CFBooleanGetValue(val))
        return None
    finally:
        _cf.CFRelease(val)


def get_float(el: int, name: str) -> Optional[float]:
    err, val = get_attr_raw(el, name)
    if err != 0 or not val:
        return None
    try:
        out = c_double()
        if _cf.CFNumberGetValue(val, kCFNumberFloat64Type, byref(out)):
            return float(out.value)
        return None
    finally:
        _cf.CFRelease(val)


def get_point(el: int, name: str = "AXPosition") -> Optional[Tuple[float, float]]:
    err, val = get_attr_raw(el, name)
    if err != 0 or not val:
        return None
    try:
        pt = CGPoint()
        if _ax.AXValueGetValue(val, kAXValueCGPointType, byref(pt)):
            return (pt.x, pt.y)
        return None
    finally:
        _cf.CFRelease(val)


def get_size(el: int, name: str = "AXSize") -> Optional[Tuple[float, float]]:
    err, val = get_attr_raw(el, name)
    if err != 0 or not val:
        return None
    try:
        sz = CGSize()
        if _ax.AXValueGetValue(val, kAXValueCGSizeType, byref(sz)):
            return (sz.width, sz.height)
        return None
    finally:
        _cf.CFRelease(val)


def get_array(el: int, attr: str) -> List[AXRef]:
    err, arr = get_attr_raw(el, attr)
    if err != 0 or not arr:
        return []
    try:
        if _cf.CFGetTypeID(arr) != _cf.CFArrayGetTypeID():
            return []
        count = _cf.CFArrayGetCount(arr)
        return [AXRef(_cf.CFArrayGetValueAtIndex(arr, i), retain=True) for i in range(count)]
    finally:
        _cf.CFRelease(arr)


def get_children(el: int) -> List[int]:
    return get_array(el, "AXChildren")


def get_rows(table_el: int) -> List[int]:
    rows = get_array(table_el, "AXRows")
    if rows:
        return rows
    return [c for c in get_children(table_el) if get_str(c, "AXRole") == "AXRow"]


def set_str(el: int, name: str, value: str) -> int:
    key = cfstr(name)
    val = cfstr(value)
    try:
        return int(_ax.AXUIElementSetAttributeValue(el, key, val))
    finally:
        if key:
            _cf.CFRelease(key)
        if val:
            _cf.CFRelease(val)


def set_bool(el: int, name: str, value: bool) -> int:
    key = cfstr(name)
    try:
        cf_val = kCFBooleanTrue if value else kCFBooleanFalse
        return int(_ax.AXUIElementSetAttributeValue(el, key, cf_val))
    finally:
        if key:
            _cf.CFRelease(key)


def set_float(el: int, name: str, value: float) -> int:
    key = cfstr(name)
    num = _cf.CFNumberCreate(None, kCFNumberFloat64Type, byref(c_double(value)))
    try:
        return int(_ax.AXUIElementSetAttributeValue(el, key, num))
    finally:
        if key:
            _cf.CFRelease(key)
        if num:
            _cf.CFRelease(num)


def get_action_names(el: int) -> List[str]:
    """Return the list of supported AXAction names on `el` (e.g. ['AXPress', 'AXShowMenu'])."""
    arr_ref = c_void_p()
    err = _ax.AXUIElementCopyActionNames(el, byref(arr_ref))
    if err != 0 or not arr_ref.value:
        return []
    out: List[str] = []
    try:
        cnt = _cf.CFArrayGetCount(arr_ref.value)
        for i in range(cnt):
            s = _cf.CFArrayGetValueAtIndex(arr_ref.value, i)
            if s:
                py_s = cf_to_str(s)
                if py_s:
                    out.append(py_s)
    finally:
        _cf.CFRelease(arr_ref.value)
    return out


def perform_action(el: int, action: str) -> int:
    act = cfstr(action)
    try:
        return int(_ax.AXUIElementPerformAction(el, act))
    finally:
        if act:
            _cf.CFRelease(act)


# --- Native Sub-Millisecond Focus, Mouse & Clipboard Preservation (Zero Subprocess for Focus/Mouse) ---

_OBJC_READY = False
_SEL_SHARED_WS: Any = None
_SEL_FRONTMOST_APP: Any = None
_SEL_PID: Any = None
_SEL_RUNNING_APP_PID: Any = None
_SEL_ACTIVATE_OPTS: Any = None
_SEL_GENERAL_PB: Any = None
_SEL_PB_TYPES: Any = None
_SEL_PB_CLEAR: Any = None
_SEL_COUNT: Any = None
_CLS_NSWORKSPACE: Any = None
_CLS_NSRUNNINGAPP: Any = None
_CLS_NSPASTEBOARD: Any = None
_MSG_PTR_0: Any = None
_MSG_I32_0: Any = None
_MSG_U64_0: Any = None
_MSG_PTR_I32: Any = None
_MSG_BOOL_U64: Any = None


def _ensure_objc_workspace() -> bool:
    global _OBJC_READY, _SEL_SHARED_WS, _SEL_FRONTMOST_APP, _SEL_PID
    global _SEL_RUNNING_APP_PID, _SEL_ACTIVATE_OPTS, _CLS_NSWORKSPACE, _CLS_NSRUNNINGAPP
    global _SEL_GENERAL_PB, _SEL_PB_TYPES, _SEL_PB_CLEAR, _SEL_COUNT, _CLS_NSPASTEBOARD
    global _MSG_PTR_0, _MSG_I32_0, _MSG_U64_0, _MSG_PTR_I32, _MSG_BOOL_U64
    if _OBJC_READY:
        return _CLS_NSWORKSPACE is not None
    _OBJC_READY = True
    try:
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.argtypes = [c_char_p]
        objc.objc_getClass.restype = c_void_p
        objc.sel_registerName.argtypes = [c_char_p]
        objc.sel_registerName.restype = c_void_p
        _CLS_NSWORKSPACE = objc.objc_getClass(b"NSWorkspace")
        _CLS_NSRUNNINGAPP = objc.objc_getClass(b"NSRunningApplication")
        _CLS_NSPASTEBOARD = objc.objc_getClass(b"NSPasteboard")
        _SEL_SHARED_WS = objc.sel_registerName(b"sharedWorkspace")
        _SEL_FRONTMOST_APP = objc.sel_registerName(b"frontmostApplication")
        _SEL_PID = objc.sel_registerName(b"processIdentifier")
        _SEL_RUNNING_APP_PID = objc.sel_registerName(b"runningApplicationWithProcessIdentifier:")
        _SEL_ACTIVATE_OPTS = objc.sel_registerName(b"activateWithOptions:")
        _SEL_GENERAL_PB = objc.sel_registerName(b"generalPasteboard")
        _SEL_PB_TYPES = objc.sel_registerName(b"types")
        _SEL_PB_CLEAR = objc.sel_registerName(b"clearContents")
        _SEL_COUNT = objc.sel_registerName(b"count")
        _MSG_PTR_0 = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p)(("objc_msgSend", objc))
        _MSG_I32_0 = ctypes.CFUNCTYPE(c_int32, c_void_p, c_void_p)(("objc_msgSend", objc))
        _MSG_U64_0 = ctypes.CFUNCTYPE(c_uint64, c_void_p, c_void_p)(("objc_msgSend", objc))
        _MSG_PTR_I32 = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_int32)(("objc_msgSend", objc))
        _MSG_BOOL_U64 = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, c_uint64)(("objc_msgSend", objc))
        return _CLS_NSWORKSPACE is not None
    except Exception:
        _CLS_NSWORKSPACE = None
        return False


def _pb_types_count() -> Optional[int]:
    """Return number of UTI types currently on NSPasteboard.generalPasteboard in <1ms (zero subprocess)."""
    if not _ensure_objc_workspace() or not _CLS_NSPASTEBOARD:
        return None
    try:
        pb = _MSG_PTR_0(_CLS_NSPASTEBOARD, _SEL_GENERAL_PB)
        if not pb:
            return None
        types = _MSG_PTR_0(pb, _SEL_PB_TYPES)
        if not types:
            return 0
        return int(_MSG_U64_0(types, _SEL_COUNT))
    except Exception:
        return None


def _pb_clear_native() -> bool:
    """Clear NSPasteboard.generalPasteboard in <1ms via libobjc (zero subprocess)."""
    if not _ensure_objc_workspace() or not _CLS_NSPASTEBOARD:
        return False
    try:
        pb = _MSG_PTR_0(_CLS_NSPASTEBOARD, _SEL_GENERAL_PB)
        if not pb:
            return False
        _MSG_U64_0(pb, _SEL_PB_CLEAR)
        return True
    except Exception:
        return False


def get_frontmost_pid() -> int:
    """Return the PID of the currently frontmost macOS application in ~2ms (zero subprocess)."""
    if not _ensure_objc_workspace():
        return 0
    try:
        ws = _MSG_PTR_0(_CLS_NSWORKSPACE, _SEL_SHARED_WS)
        if not ws:
            return 0
        front = _MSG_PTR_0(ws, _SEL_FRONTMOST_APP)
        if not front:
            return 0
        return int(_MSG_I32_0(front, _SEL_PID) or 0)
    except Exception:
        return 0


def activate_pid(pid: int) -> bool:
    """Activate a macOS application by PID in ~1ms via NSRunningApplication (zero subprocess)."""
    if not pid or pid <= 0 or not _ensure_objc_workspace():
        return False
    try:
        app = _MSG_PTR_I32(_CLS_NSRUNNINGAPP, _SEL_RUNNING_APP_PID, int(pid))
        if not app:
            return False
        # NSApplicationActivateIgnoringOtherApps = 1 << 1 = 2
        return bool(_MSG_BOOL_U64(app, _SEL_ACTIVATE_OPTS, 2))
    except Exception:
        return False


def get_mouse_location() -> Optional[Tuple[float, float]]:
    """Return current global mouse cursor position (x, y) via CoreGraphics."""
    try:
        ev = _cg.CGEventCreate(None)
        if not ev:
            return None
        try:
            pt = _cg.CGEventGetLocation(ev)
            return (float(pt.x), float(pt.y))
        finally:
            _cf.CFRelease(ev)
    except Exception:
        return None


def warp_mouse(x: float, y: float) -> bool:
    """Silently restore the mouse cursor position to (x, y) without generating click events."""
    try:
        return int(_cg.CGWarpMouseCursorPosition(CGPoint(float(x), float(y)))) == 0
    except Exception:
        return False


def press_menu_bar_item(
    app_el: int,
    menu_titles: Sequence[str],
    item_titles: Sequence[str],
) -> bool:
    """Trigger a native macOS AXMenuBar item (e.g. Edit -> Paste) in background via AXPress (zero focus/mouse)."""
    err, mb = get_attr_raw(app_el, "AXMenuBar")
    if err != 0 or not mb:
        return False
    want_menus = {t.strip().lower() for t in menu_titles if t}
    want_items = {t.strip().lower() for t in item_titles if t}
    try:
        for top in get_children(mb):
            t_name = (get_str(top, "AXTitle") or "").strip().lower()
            if want_menus and t_name not in want_menus:
                continue
            for sub in get_children(top):
                for mi in get_children(sub):
                    mi_name = (get_str(mi, "AXTitle") or "").strip().lower()
                    if mi_name in want_items:
                        if get_bool(mi, "AXEnabled") is False:
                            return False
                        return perform_action(mi, "AXPress") == 0
    except Exception:
        return False
    finally:
        _cf.CFRelease(mb)
    return False


def snapshot_clipboard() -> Optional[Dict[str, Any]]:
    """Snapshot user's current NSPasteboard (file URLs, PNG image, or UTF-8 text) so operations never clobber it."""
    if _pb_types_count() == 0:
        return {"kind": "empty", "files": [], "text": "", "has_png": False}
    tmp_png = Path(tempfile.gettempdir()) / f"wecom_pb_snap_{os.getpid()}_{int(time.time() * 1000)}.png"
    jxa = f"""
ObjC.import("AppKit");
ObjC.import("Foundation");
var pb = $.NSPasteboard.generalPasteboard;
var out = {{kind: "empty", files: [], text: "", has_png: false}};
try {{
  var fnames = pb.propertyListForType("NSFilenamesPboardType");
  if (fnames && fnames.count > 0) {{
    for (var i = 0; i < fnames.count; i++) {{
      var fp = ObjC.unwrap(fnames.objectAtIndex(i));
      if (fp) out.files.push(fp);
    }}
    if (out.files.length > 0) out.kind = "files";
  }}
}} catch (e) {{}}
if (out.kind === "empty") {{
  try {{
    var png = pb.dataForType("public.png");
    if (png && png.length > 0) {{
      png.writeToFileAtomically({json.dumps(str(tmp_png))}, true);
      out.has_png = true;
      out.kind = "image";
    }}
  }} catch (e) {{}}
}}
try {{
  var s = pb.stringForType("public.utf8-plain-text");
  if (s) {{
    out.text = ObjC.unwrap(s);
    if (out.kind === "empty") out.kind = "text";
  }}
}} catch (e) {{}}
JSON.stringify(out);
"""
    try:
        raw = subprocess.check_output(["osascript", "-l", "JavaScript", "-e", jxa], timeout=3.0).decode("utf-8", errors="replace").strip()
        snap = json.loads(raw) if raw else None
    except Exception:
        snap = None
    if not isinstance(snap, dict):
        try:
            tmp_png.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    if snap.get("has_png") and tmp_png.is_file():
        snap["png_path"] = str(tmp_png)
    else:
        try:
            tmp_png.unlink(missing_ok=True)
        except Exception:
            pass
    return snap


def restore_clipboard(snap: Optional[Dict[str, Any]]) -> None:
    """Restore a previously captured NSPasteboard snapshot and clean up any temp PNG."""
    if not isinstance(snap, dict):
        return
    png_path = snap.get("png_path")
    try:
        kind = snap.get("kind")
        if kind == "files" and snap.get("files"):
            existing = [p for p in snap["files"] if Path(p).exists()]
            if existing:
                set_clipboard_files(existing)
        elif kind == "image" and png_path and Path(png_path).is_file():
            set_clipboard_image(str(png_path))
        elif kind == "text":
            txt = str(snap.get("text") or "")
            proc = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
            proc.communicate(input=txt.encode("utf-8"), timeout=2.0)
        elif kind == "empty":
            clear_clipboard()
    except Exception:
        pass
    finally:
        if png_path:
            try:
                Path(png_path).unlink(missing_ok=True)
            except Exception:
                pass


@contextmanager
def preserve_user_context(
    wecom_pid: int,
    *,
    restore_focus: bool = True,
    restore_mouse: bool = True,
    restore_clipboard_flag: bool = False,
) -> Iterator[Dict[str, Any]]:
    """RAII guard capturing frontmost app, cursor coordinates, and optional clipboard, restoring them on exit."""
    enabled = os.environ.get("WECOM_AGENT_RESTORE_USER_CONTEXT", "1").strip().lower() not in ("0", "false", "no", "off")
    prev_pid = get_frontmost_pid() if (enabled and restore_focus) else 0
    prev_mouse = get_mouse_location() if (enabled and restore_mouse) else None
    prev_clip = snapshot_clipboard() if (enabled and restore_clipboard_flag) else None
    ctx = {"prev_pid": prev_pid, "prev_mouse": prev_mouse, "had_clipboard": prev_clip is not None}
    try:
        yield ctx
    finally:
        if prev_clip is not None:
            restore_clipboard(prev_clip)
        if prev_mouse is not None:
            warp_mouse(prev_mouse[0], prev_mouse[1])
        if prev_pid > 0 and prev_pid != wecom_pid:
            cur_pid = get_frontmost_pid()
            if cur_pid != prev_pid:
                activate_pid(prev_pid)


# --- Keyboard & Mouse & Scroll CGEvents ---

def send_key_to_pid(pid: int, keycode: int, flags: int = 0) -> None:
    down = _cg.CGEventCreateKeyboardEvent(None, keycode, True)
    up = _cg.CGEventCreateKeyboardEvent(None, keycode, False)
    if flags:
        _cg.CGEventSetFlags(down, flags)
        _cg.CGEventSetFlags(up, flags)
    _cg.CGEventPostToPid(pid, down)
    time.sleep(0.03)
    _cg.CGEventPostToPid(pid, up)
    _cf.CFRelease(down)
    _cf.CFRelease(up)


def type_unicode_to_pid(pid: int, text: str) -> None:
    """Send arbitrary Unicode characters (e.g. '@Alice') directly to `pid`."""
    utf16 = text.encode("utf-16-le")
    units = [int.from_bytes(utf16[i : i + 2], "little") for i in range(0, len(utf16), 2)]
    arr_type = c_uint16 * len(units)
    buf = arr_type(*units)
    down = _cg.CGEventCreateKeyboardEvent(None, 0, True)
    up = _cg.CGEventCreateKeyboardEvent(None, 0, False)
    _cg.CGEventKeyboardSetUnicodeString(down, len(units), buf)
    _cg.CGEventKeyboardSetUnicodeString(up, len(units), buf)
    _cg.CGEventPostToPid(pid, down)
    time.sleep(0.03)
    _cg.CGEventPostToPid(pid, up)
    _cf.CFRelease(down)
    _cf.CFRelease(up)


def click_point(x: float, y: float, right_click: bool = False) -> None:
    """Click a screen coordinate using CoreGraphics mouse events."""
    pt = CGPoint(x, y)
    # Left: down=1, up=2, button=0; Right: down=3, up=4, button=1
    ev_down = 3 if right_click else 1
    ev_up = 4 if right_click else 2
    btn = 1 if right_click else 0
    down = _cg.CGEventCreateMouseEvent(None, ev_down, pt, btn)
    up = _cg.CGEventCreateMouseEvent(None, ev_up, pt, btn)
    _cg.CGEventPost(0, down)  # kCGHIDEventTap = 0
    time.sleep(0.04)
    _cg.CGEventPost(0, up)
    _cf.CFRelease(down)
    _cf.CFRelease(up)


def send_scroll_wheel(delta_lines: int) -> None:
    """Post a vertical scroll wheel event (positive=up, negative=down)."""
    ev = _cg.CGEventCreateScrollWheelEvent(None, 1, 1, delta_lines)  # kCGScrollEventUnitLine = 1
    if ev:
        _cg.CGEventPost(0, ev)
        _cf.CFRelease(ev)


# --- Native macOS Clipboard Helpers (zero external deps via osascript/AppKit) ---

def get_clipboard_text() -> str:
    try:
        return subprocess.check_output(["pbpaste"]).decode("utf-8", errors="replace")
    except Exception:
        return ""


def clear_clipboard() -> None:
    """Clear macOS general pasteboard cleanly (<1ms native AppKit, with osascript fallback)."""
    if _pb_clear_native():
        return
    try:
        subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", 'ObjC.import("AppKit"); $.NSPasteboard.generalPasteboard.clearContents();'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
        )
    except Exception:
        pass


def sniff_media_file(path: Path) -> Tuple[str, str, str]:
    """Detect (kind, mime, canonical_ext) from file magic bytes with extension fallback."""
    try:
        head = path.read_bytes()[:32]
    except Exception:
        head = b""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image", "image/png", ".png")
    if head.startswith(b"\xff\xd8\xff"):
        return ("image", "image/jpeg", ".jpg")
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ("image", "image/gif", ".gif")
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ("image", "image/webp", ".webp")
    if len(head) >= 12 and head[4:8] == b"ftyp":
        # MP4 / QuickTime MOV (serve as video/mp4 so Chromium & Safari both play natively)
        return ("video", "video/mp4", ".mp4")
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return ("video", "video/webm", ".webm")
    if head.startswith((b"\x02#!SILK_V3", b"#!SILK_V3")):
        return ("audio", "audio/silk", ".silk")
    if head.startswith(b"#!AMR"):
        return ("audio", "audio/amr", ".amr")
    if head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3")):
        return ("audio", "audio/mpeg", ".mp3")
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return ("audio", "audio/wav", ".wav")
    if head.startswith(b"%PDF"):
        return ("file", "application/pdf", ".pdf")
    ext = path.suffix.lower()
    if ext in (".mp4", ".mov", ".m4v", ".webm"):
        return ("video", "video/mp4" if ext in (".mp4", ".mov", ".m4v") else "video/webm", ".mp4" if ext == ".mov" else ext)
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        return ("image", f"image/{'jpeg' if ext in ('.jpg', '.jpeg') else ext.lstrip('.')}", ext)
    if ext in (".mp3", ".m4a", ".wav", ".ogg", ".aac"):
        return ("audio", "audio/mpeg", ext)
    return ("file", "application/octet-stream", ext or ".bin")


def read_clipboard_media(out_dir: str) -> Dict[str, Any]:
    """Read file URL, raw image (PNG/TIFF/NSImage), or text from macOS NSPasteboard."""
    import shutil
    import uuid

    dest_dir = Path(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp_img = dest_dir / f"clip_{uuid.uuid4().hex[:10]}.png"
    jxa = f"""
ObjC.import("AppKit");
ObjC.import("Foundation");
var pb = $.NSPasteboard.generalPasteboard;
var out = {{kind: "none", files: [], image_saved: false, text: ""}};
try {{
  var fnames = pb.propertyListForType("NSFilenamesPboardType");
  if (fnames && fnames.count > 0) {{
    for (var i = 0; i < fnames.count; i++) {{
      var fp = ObjC.unwrap(fnames.objectAtIndex(i));
      if (fp) out.files.push(fp);
    }}
  }}
}} catch (e) {{}}
if (out.files.length === 0) {{
  try {{
    var furl = pb.stringForType("public.file-url");
    if (furl) {{
      var uObj = $.NSURL.URLWithString(furl);
      if (uObj && uObj.isFileURL) {{
        var fp2 = ObjC.unwrap(uObj.path);
        if (fp2) out.files.push(fp2);
      }}
    }}
  }} catch (e) {{}}
}}
if (out.files.length === 0) {{
  try {{
    var urls = pb.readObjectsForClasses_options_($([$.NSURL]), $.NSDictionary.dictionary);
    if (urls && urls.count > 0) {{
      for (var i = 0; i < urls.count; i++) {{
        var u = urls.objectAtIndex(i);
        if (u.isFileURL) {{
          var p = ObjC.unwrap(u.path);
          if (p) out.files.push(p);
        }}
      }}
    }}
  }} catch (e) {{}}
}}
if (out.files.length === 0) {{
  try {{
    var pngData = pb.dataForType("public.png");
    if (pngData && pngData.length > 0) {{
      pngData.writeToFileAtomically({json.dumps(str(tmp_img))}, true);
      out.image_saved = true;
    }} else {{
      var img = $.NSImage.alloc.initWithPasteboard(pb);
      if (img && img.isValid) {{
        var tiff = img.TIFFRepresentation;
        if (tiff) {{
          var rep = $.NSBitmapImageRep.imageRepWithData(tiff);
          if (rep) {{
            var data = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $.NSDictionary.dictionary);
            if (data && data.length > 0) {{
              data.writeToFileAtomically({json.dumps(str(tmp_img))}, true);
              out.image_saved = true;
            }}
          }}
        }}
      }}
    }}
  }} catch (e) {{}}
}}
try {{
  var s = pb.stringForType("public.utf8-plain-text");
  if (s) out.text = ObjC.unwrap(s);
}} catch (e) {{}}
JSON.stringify(out);
"""
    try:
        raw = subprocess.check_output(["osascript", "-l", "JavaScript", "-e", jxa], timeout=6.0).decode("utf-8", errors="replace").strip()
        info = json.loads(raw) if raw else {}
    except Exception:
        info = {}

    files = [Path(p) for p in (info.get("files") or []) if p and Path(p).is_file()]
    if files:
        src = files[0]
        kind, mime, canon_ext = sniff_media_file(src)
        stored = dest_dir / f"ext_{uuid.uuid4().hex[:10]}{canon_ext}"
        shutil.copy2(src, stored)
        return {
            "kind": kind,
            "path": str(stored),
            "stored_name": stored.name,
            "name": src.name,
            "mime": mime,
            "size": stored.stat().st_size,
            "text": (info.get("text") or "").strip(),
        }

    if info.get("image_saved") and tmp_img.is_file() and tmp_img.stat().st_size > 0:
        kind, mime, canon_ext = sniff_media_file(tmp_img)
        return {
            "kind": kind,
            "path": str(tmp_img),
            "stored_name": tmp_img.name,
            "name": tmp_img.name,
            "mime": mime,
            "size": tmp_img.stat().st_size,
            "text": (info.get("text") or "").strip(),
        }
    if tmp_img.exists():
        try:
            tmp_img.unlink()
        except Exception:
            pass

    txt = (info.get("text") or "").strip()
    if txt:
        return {"kind": "text", "text": txt}
    return {"kind": "none"}


def set_clipboard_files(filepaths: Sequence[str]) -> bool:
    """Place one or more local files onto macOS NSPasteboard as NSURL objects."""
    abs_paths = [str(Path(p).expanduser().resolve()) for p in filepaths]
    for p in abs_paths:
        if not Path(p).exists():
            raise FileNotFoundError(f"File not found: {p}")
    paths_json = json.dumps(abs_paths)
    script = f"""
use framework "AppKit"
use framework "Foundation"
set pb to current application's NSPasteboard's generalPasteboard()
pb's clearContents()
set jsonData to (current application's NSString's stringWithString:{json.dumps(paths_json)})'s dataUsingEncoding:(current application's NSUTF8StringEncoding)
set pathList to current application's NSJSONSerialization's JSONObjectWithData:jsonData options:0 |error|:(missing value)
set urlArr to current application's NSMutableArray's array()
repeat with p in pathList
    urlArr's addObject:(current application's NSURL's fileURLWithPath:p)
end repeat
return pb's writeObjects:urlArr
"""
    out = subprocess.check_output(["osascript", "-e", script]).decode().strip().lower()
    return out == "true"


def set_clipboard_image(image_path: str) -> bool:
    """Place an image file onto macOS NSPasteboard as an NSImage."""
    abs_path = str(Path(image_path).expanduser().resolve())
    if not Path(abs_path).is_file():
        raise FileNotFoundError(f"Image not found: {abs_path}")
    script = f"""
use framework "AppKit"
set img to current application's NSImage's alloc()'s initWithContentsOfFile:{json.dumps(abs_path)}
if img is missing value then return false
set pb to current application's NSPasteboard's generalPasteboard()
pb's clearContents()
return pb's writeObjects:{{img}}
"""
    out = subprocess.check_output(["osascript", "-e", script]).decode().strip().lower()
    return out == "true"


# --- AX Context Menu Helper (Supports both standard AXMenu & WeCom custom AXWindow/AXUnknown) ---

def find_open_menu_items(app_el: int, fallback_el: Optional[int] = None) -> List[Tuple[str, int, str]]:
    """Find open menu items as (title, element, kind['menu_item'|'custom_row'])."""
    items: List[Tuple[str, int, str]] = []

    # 1. WeCom Mac custom borderless popup menu: AXWindow(AXUnknown) -> AXTable -> AXRow -> AXStaticText
    for w in get_array(app_el, "AXWindows"):
        if get_str(w, "AXSubrole") == "AXUnknown":
            def _collect_rows(el: int, depth: int = 0) -> None:
                if depth > 4:
                    return
                r = get_str(el, "AXRole")
                if r == "AXTable":
                    for row in get_rows(el):
                        for cell in get_children(row):
                            for ch in get_children(cell):
                                if get_str(ch, "AXRole") == "AXStaticText":
                                    txt = (get_str(ch, "AXValue") or "").strip()
                                    if txt:
                                        items.append((txt, row, "custom_row"))
                    return
                for c in get_children(el):
                    _collect_rows(c, depth + 1)

            _collect_rows(w)

    if items:
        return items

    # 2. Fallback: standard macOS NSMenu / AXMenu
    candidates: List[int] = []
    for root in [c for c in (fallback_el, app_el) if c]:
        for ch in get_children(root):
            role = get_str(ch, "AXRole")
            if role == "AXMenu":
                candidates.append(ch)
            elif role == "AXWindow":
                for wch in get_children(ch):
                    if get_str(wch, "AXRole") == "AXMenu":
                        candidates.append(wch)
    for menu in candidates:
        for mi in get_children(menu):
            if get_str(mi, "AXRole") == "AXMenuItem":
                title = (get_str(mi, "AXTitle") or "").strip()
                if title:
                    items.append((title, mi, "menu_item"))
    return items


def click_context_menu_at(
    app_el: int,
    x: float,
    y: float,
    keywords: Sequence[str],
    pid: Optional[int] = None,
) -> Optional[str]:
    """Right-click screen coordinate (x, y), trigger matching popup item, and restore cursor immediately."""
    prev_mouse = get_mouse_location()
    try:
        click_point(x, y, right_click=True)
        time.sleep(0.24)
        items = find_open_menu_items(app_el)
        for title, el, kind in items:
            for kw in keywords:
                if kw in title:
                    if kind == "custom_row":
                        # Try zero-mouse AXPress first before falling back to coordinate click
                        if perform_action(el, "AXPress") == 0:
                            time.sleep(0.16)
                            return title
                        pt = get_point(el)
                        sz = get_size(el)
                        if pt and sz:
                            click_point(pt[0] + sz[0] / 2.0, pt[1] + sz[1] / 2.0, right_click=False)
                            time.sleep(0.16)
                            return title
                    perform_action(el, "AXPress")
                    time.sleep(0.16)
                    return title
        if pid:
            send_key_to_pid(pid, KEYCODE_ESCAPE)
        return None
    finally:
        if prev_mouse is not None:
            warp_mouse(prev_mouse[0], prev_mouse[1])


def click_context_menu_item(
    app_el: int, target_el: int, keywords: Sequence[str], pid: Optional[int] = None
) -> Optional[str]:
    """Open context menu on target_el — preferring zero-mouse AXShowMenu when supported, then coordinate click."""
    # 1. Zero-mouse AXShowMenu fast path whenever element advertises AXShowMenu (e.g. WeCom AXTextArea)
    actions = get_action_names(target_el)
    if "AXShowMenu" in actions and perform_action(target_el, "AXShowMenu") == 0:
        time.sleep(0.22)
        items = find_open_menu_items(app_el, target_el)
        if items:
            prev_mouse = get_mouse_location()
            try:
                for title, el, kind in items:
                    for kw in keywords:
                        if kw in title:
                            if kind == "custom_row":
                                if perform_action(el, "AXPress") == 0:
                                    time.sleep(0.16)
                                    return title
                                rpt, rsz = get_point(el), get_size(el)
                                if rpt and rsz:
                                    click_point(rpt[0] + rsz[0] / 2.0, rpt[1] + rsz[1] / 2.0)
                                    time.sleep(0.16)
                                    return title
                            perform_action(el, "AXPress")
                            time.sleep(0.16)
                            return title
                if pid:
                    send_key_to_pid(pid, KEYCODE_ESCAPE)
                return None
            finally:
                if prev_mouse is not None:
                    warp_mouse(prev_mouse[0], prev_mouse[1])

    # 2. Coordinate right-click fallback (with automatic cursor restore inside click_context_menu_at)
    pt = get_point(target_el)
    sz = get_size(target_el)
    if pt and sz and pt[1] >= 0:
        return click_context_menu_at(app_el, pt[0] + sz[0] / 2.0, pt[1] + sz[1] / 2.0, keywords, pid=pid)
    return None


# --- Window ID & Screen Capture ---

def find_main_window_id(pid: int) -> Optional[int]:
    arr = _cg.CGWindowListCopyWindowInfo(16, 0)
    if not arr:
        return None
    k_pid = cfstr("kCGWindowOwnerPID")
    k_num = cfstr("kCGWindowNumber")
    k_lyr = cfstr("kCGWindowLayer")
    k_ons = cfstr("kCGWindowIsOnscreen")
    k_bnd = cfstr("kCGWindowBounds")
    best_onscreen: Optional[Tuple[float, int]] = None
    best_any: Optional[Tuple[float, int]] = None
    try:
        n = _cf.CFArrayGetCount(arr)
        for i in range(n):
            d = _cf.CFArrayGetValueAtIndex(arr, i)
            v_pid = _cf.CFDictionaryGetValue(d, k_pid)
            if not v_pid:
                continue
            p_val = c_int64()
            _cf.CFNumberGetValue(v_pid, kCFNumberSInt64Type, byref(p_val))
            if p_val.value != pid:
                continue
            v_lyr = _cf.CFDictionaryGetValue(d, k_lyr)
            l_val = c_int64()
            if v_lyr:
                _cf.CFNumberGetValue(v_lyr, kCFNumberSInt64Type, byref(l_val))
            if l_val.value != 0:
                continue
            v_num = _cf.CFDictionaryGetValue(d, k_num)
            w_val = c_int64()
            if v_num:
                _cf.CFNumberGetValue(v_num, kCFNumberSInt64Type, byref(w_val))
            area = 0.0
            v_bnd = _cf.CFDictionaryGetValue(d, k_bnd)
            if v_bnd:
                r = CGRect()
                if _cg.CGRectMakeWithDictionaryRepresentation(v_bnd, byref(r)):
                    area = float(r.size.width * r.size.height)
            wid = int(w_val.value)
            if best_any is None or area > best_any[0]:
                best_any = (area, wid)
            v_ons = _cf.CFDictionaryGetValue(d, k_ons)
            if v_ons and (best_onscreen is None or area > best_onscreen[0]):
                best_onscreen = (area, wid)
        if best_onscreen is not None:
            return best_onscreen[1]
        return best_any[1] if best_any is not None else None
    finally:
        for k in (k_pid, k_num, k_lyr, k_ons, k_bnd):
            _cf.CFRelease(k)
        _cf.CFRelease(arr)


def capture_window_rect_png(pid: int, x: float, y: float, w: float, h: float) -> Optional[bytes]:
    if not has_screen_capture_permission():
        return None
    wid = find_main_window_id(pid)
    if not wid or w <= 0 or h <= 0:
        return None
    rect = CGRect(CGPoint(x, y), CGSize(w, h))
    # kCGWindowListOptionIncludingWindow (8), BoundsIgnoreFraming | BestResolution (1 | 16)
    img = _cg.CGWindowListCreateImage(rect, 8, wid, 17)
    if not img:
        return None
    data = _cf.CFDataCreateMutable(None, 0)
    uti = cfstr("public.png")
    try:
        dest = _imageio.CGImageDestinationCreateWithData(data, uti, 1, None)
        if not dest:
            return None
        try:
            _imageio.CGImageDestinationAddImage(dest, img, None)
            if not _imageio.CGImageDestinationFinalize(dest):
                return None
        finally:
            _cf.CFRelease(dest)
        length = _cf.CFDataGetLength(data)
        ptr = _cf.CFDataGetBytePtr(data)
        if not ptr or length <= 0:
            return None
        return ctypes.string_at(ptr, length)
    finally:
        _cf.CFRelease(uti)
        _cf.CFRelease(data)
        _cg.CGImageRelease(img)


_cg.CGEventSourceSecondsSinceLastEventType.argtypes = [c_int32, ctypes.c_uint32]
_cg.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double


def get_user_idle_seconds() -> float:
    """Return macOS seconds since last keyboard/mouse HID input (0.01ms, zero permissions)."""
    try:
        # kCGEventSourceStateCombinedSessionState = 0, kCGAnyInputEventType = 0xFFFFFFFF
        return max(0.0, float(_cg.CGEventSourceSecondsSinceLastEventType(0, 0xFFFFFFFF)))
    except Exception:
        return 0.0


_WECOM_STAT_CACHE_TS: float = 0.0
_WECOM_STAT_PATHS: List[str] = []


def probe_wecom_activity_mtime_ns() -> int:
    """Zero-read filesystem mtime wakeup bell on macOS WeCom container metadata.

    Strictly calls os.stat() only on WeCom database/WAL paths (reads only tiny
    `Profiles/setting.json` every 30s to resolve `CurrentProfile` and avoid stat'ing
    stale historical profile directories).
    Returns max mtime_ns across watched paths, or 0 if unavailable.
    """
    import glob
    import json
    import os

    global _WECOM_STAT_CACHE_TS, _WECOM_STAT_PATHS
    now = time.time()
    if not _WECOM_STAT_PATHS or (now - _WECOM_STAT_CACHE_TS) > 30.0:
        container = os.path.expanduser("~/Library/Containers/com.tencent.WeWorkMac/Data")
        base = os.path.join(container, "Documents")
        if not os.path.isdir(base):
            return 0
        found: List[str] = [
            os.path.join(base, "local_storage_index.db"),
            os.path.join(base, "local_storage_index.db-wal"),
        ]
        active_profile = ""
        setting_path = os.path.join(base, "Profiles", "setting.json")
        if os.path.isfile(setting_path):
            try:
                with open(setting_path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    cand = str(raw.get("CurrentProfile") or "").strip()
                    if cand and os.path.isdir(os.path.join(base, "Profiles", cand)):
                        active_profile = cand
            except Exception:
                active_profile = ""

        prof_glob = active_profile if active_profile else "*"
        for pat in (
            os.path.join(base, "Profiles", prof_glob, "Messages*", "Info.db-wal"),
            os.path.join(base, "Profiles", prof_glob, "Messages*", "Session.db-wal"),
            os.path.join(base, "Profiles", prof_glob, "Messages*", "SessionFTS.db-wal"),
            os.path.join(base, "Profiles", prof_glob, "Messages*", "Info.db"),
            os.path.join(base, "Profiles", prof_glob, "Messages*", "Session.db"),
            os.path.join(base, "Profiles", prof_glob, "Contact", "Contact.db-wal"),
            os.path.join(base, "Profiles", prof_glob, "ai_chunks_embedding.db-wal"),
        ):
            found.extend(glob.glob(pat)[:8])

        # Also stat the most recently updated WXWork/Data/<vid>/Data/{message,session}.db if present
        wx_data = os.path.join(container, "Library", "Application Support", "WXWork", "Data")
        if os.path.isdir(wx_data):
            best_pair: List[str] = []
            best_mt = 0
            for msg_db in glob.glob(os.path.join(wx_data, "*", "Data", "message.db"))[:12]:
                try:
                    mt = os.stat(msg_db).st_mtime_ns
                    if mt > best_mt:
                        best_mt = mt
                        data_dir = os.path.dirname(msg_db)
                        best_pair = [
                            msg_db,
                            f"{msg_db}-wal",
                            os.path.join(data_dir, "session.db"),
                            os.path.join(data_dir, "session.db-wal"),
                        ]
                except OSError:
                    pass
            found.extend(best_pair)

        # Deduplicate preserving order
        _WECOM_STAT_PATHS = list(dict.fromkeys(found))
        _WECOM_STAT_CACHE_TS = now

    max_ns = 0
    for path in _WECOM_STAT_PATHS:
        try:
            st = os.stat(path)
            if st.st_mtime_ns > max_ns:
                max_ns = st.st_mtime_ns
        except OSError:
            pass
    return max_ns
