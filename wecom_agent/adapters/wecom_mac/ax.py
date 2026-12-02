"""Zero-dependency macOS Accessibility (AXUIElement) & CGEvent wrapper via ctypes."""

from __future__ import annotations

import ctypes
import time
from ctypes import (
    Structure,
    byref,
    c_bool,
    c_char_p,
    c_double,
    c_int32,
    c_int64,
    c_uint16,
    c_uint32,
    c_void_p,
    POINTER,
)
from typing import Any, List, Optional, Tuple

_ax = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
)
_cf = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
)
_cg = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
)

# AXUIElement prototypes
_ax.AXIsProcessTrusted.restype = c_bool
_ax.AXUIElementCreateApplication.restype = c_void_p
_ax.AXUIElementCreateApplication.argtypes = [c_int32]
_ax.AXUIElementCopyAttributeValue.restype = c_int32
_ax.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, POINTER(c_void_p)]
_ax.AXUIElementSetAttributeValue.restype = c_int32
_ax.AXUIElementSetAttributeValue.argtypes = [c_void_p, c_void_p, c_void_p]
_ax.AXUIElementIsAttributeSettable.restype = c_int32
_ax.AXUIElementIsAttributeSettable.argtypes = [c_void_p, c_void_p, POINTER(c_bool)]
_ax.AXUIElementPerformAction.restype = c_int32
_ax.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
_ax.AXValueGetValue.restype = c_bool
_ax.AXValueGetValue.argtypes = [c_void_p, c_int32, c_void_p]

# CoreFoundation prototypes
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
_cf.CFGetTypeID.restype = c_int64
_cf.CFGetTypeID.argtypes = [c_void_p]
_cf.CFStringGetTypeID.restype = c_int64
_cf.CFArrayGetTypeID.restype = c_int64
_cf.CFBooleanGetTypeID.restype = c_int64
_cf.CFBooleanGetValue.restype = c_bool
_cf.CFBooleanGetValue.argtypes = [c_void_p]
_cf.CFRelease.restype = None
_cf.CFRelease.argtypes = [c_void_p]

kCFBooleanTrue = c_void_p.in_dll(_cf, "kCFBooleanTrue")
kCFBooleanFalse = c_void_p.in_dll(_cf, "kCFBooleanFalse")

# CoreGraphics keyboard event prototypes
_cg.CGEventCreateKeyboardEvent.restype = c_void_p
_cg.CGEventCreateKeyboardEvent.argtypes = [c_void_p, c_uint16, c_bool]
_cg.CGEventSetFlags.restype = None
_cg.CGEventSetFlags.argtypes = [c_void_p, c_int64]
_cg.CGEventPostToPid.restype = None
_cg.CGEventPostToPid.argtypes = [c_int32, c_void_p]

kCFStringEncodingUTF8 = 0x08000100
kAXValueCGPointType = 1
kAXValueCGSizeType = 2


class CGPoint(Structure):
    _fields_ = [("x", c_double), ("y", c_double)]


class CGSize(Structure):
    _fields_ = [("width", c_double), ("height", c_double)]


class CGRect(Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]


_cg.CGPreflightScreenCaptureAccess.restype = c_bool
_cg.CGWindowListCopyWindowInfo.restype = c_void_p
_cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
_cg.CGWindowListCreateImage.restype = c_void_p
_cg.CGWindowListCreateImage.argtypes = [CGRect, c_uint32, c_uint32, c_uint32]
_cg.CGImageRelease.restype = None
_cg.CGImageRelease.argtypes = [c_void_p]

_cf.CFDictionaryGetValue.restype = c_void_p
_cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
_cf.CFNumberGetValue.restype = c_bool
_cf.CFNumberGetValue.argtypes = [c_void_p, c_int64, c_void_p]
_cf.CFDataCreateMutable.restype = c_void_p
_cf.CFDataCreateMutable.argtypes = [c_void_p, c_int64]
_cf.CFDataGetLength.restype = c_int64
_cf.CFDataGetLength.argtypes = [c_void_p]
_cf.CFDataGetBytePtr.restype = c_void_p
_cf.CFDataGetBytePtr.argtypes = [c_void_p]

_imageio = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/ImageIO.framework/ImageIO"
)
_imageio.CGImageDestinationCreateWithData.restype = c_void_p
_imageio.CGImageDestinationCreateWithData.argtypes = [c_void_p, c_void_p, c_int64, c_void_p]
_imageio.CGImageDestinationAddImage.restype = None
_imageio.CGImageDestinationAddImage.argtypes = [c_void_p, c_void_p, c_void_p]
_imageio.CGImageDestinationFinalize.restype = c_bool
_imageio.CGImageDestinationFinalize.argtypes = [c_void_p]


def has_screen_capture_permission() -> bool:
    return bool(_cg.CGPreflightScreenCaptureAccess())


def find_main_window_id(pid: int) -> Optional[int]:
    """Find the primary on-screen layer-0 CGWindowID for `pid`."""
    arr = _cg.CGWindowListCopyWindowInfo(16, 0)  # kCGWindowListExcludeDesktopElements
    if not arr:
        return None
    k_pid = cfstr("kCGWindowOwnerPID")
    k_num = cfstr("kCGWindowNumber")
    k_lyr = cfstr("kCGWindowLayer")
    k_ons = cfstr("kCGWindowIsOnscreen")
    fallback = None
    try:
        n = _cf.CFArrayGetCount(arr)
        for i in range(n):
            d = _cf.CFArrayGetValueAtIndex(arr, i)
            v_pid = _cf.CFDictionaryGetValue(d, k_pid)
            if not v_pid:
                continue
            p_val = c_int64()
            _cf.CFNumberGetValue(v_pid, 4, byref(p_val))
            if p_val.value != pid:
                continue
            v_lyr = _cf.CFDictionaryGetValue(d, k_lyr)
            l_val = c_int64()
            if v_lyr:
                _cf.CFNumberGetValue(v_lyr, 4, byref(l_val))
            if l_val.value != 0:
                continue
            v_num = _cf.CFDictionaryGetValue(d, k_num)
            w_val = c_int64()
            if v_num:
                _cf.CFNumberGetValue(v_num, 4, byref(w_val))
            v_ons = _cf.CFDictionaryGetValue(d, k_ons)
            if v_ons:
                return int(w_val.value)
            if fallback is None:
                fallback = int(w_val.value)
        return fallback
    finally:
        for k in (k_pid, k_num, k_lyr, k_ons):
            _cf.CFRelease(k)
        _cf.CFRelease(arr)


def capture_window_rect_png(pid: int, x: float, y: float, w: float, h: float) -> Optional[bytes]:
    """Crop a screen-coordinate rect directly from `pid`'s window as PNG bytes."""
    if not has_screen_capture_permission():
        return None
    wid = find_main_window_id(pid)
    if not wid or w <= 0 or h <= 0:
        return None
    rect = CGRect(CGPoint(x, y), CGSize(w, h))
    # kCGWindowListOptionIncludingWindow = 1 << 3 = 8; kCGWindowImageBoundsIgnoreFraming = 1
    img = _cg.CGWindowListCreateImage(rect, 8, wid, 1)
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


def is_trusted() -> bool:
    return bool(_ax.AXIsProcessTrusted())


def cfstr(text: str) -> int:
    return _cf.CFStringCreateWithCString(None, text.encode("utf-8"), kCFStringEncodingUTF8)


def cf_to_str(val: Optional[int]) -> Optional[str]:
    if not val:
        return None
    if _cf.CFGetTypeID(val) != _cf.CFStringGetTypeID():
        return None
    length = _cf.CFStringGetLength(val)
    max_bytes = _cf.CFStringGetMaximumSizeForEncoding(length, kCFStringEncodingUTF8) + 1
    buf = ctypes.create_string_buffer(max(max_bytes, 16))
    if _cf.CFStringGetCString(val, buf, len(buf), kCFStringEncodingUTF8):
        return buf.value.decode("utf-8", errors="replace")
    return ""


def create_app_element(pid: int) -> int:
    return _ax.AXUIElementCreateApplication(pid)


def get_attr_raw(el: int, name: str) -> Tuple[int, Optional[int]]:
    key = cfstr(name)
    out = c_void_p()
    try:
        err = _ax.AXUIElementCopyAttributeValue(el, key, byref(out))
        return err, out.value
    finally:
        if key:
            _cf.CFRelease(key)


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


def get_array(el: int, attr: str) -> List[int]:
    """Return CFArray of AXUIElement pointers for any array attribute (e.g. AXChildren, AXRows)."""
    err, arr = get_attr_raw(el, attr)
    if err != 0 or not arr:
        return []
    if _cf.CFGetTypeID(arr) != _cf.CFArrayGetTypeID():
        _cf.CFRelease(arr)
        return []
    count = _cf.CFArrayGetCount(arr)
    return [_cf.CFArrayGetValueAtIndex(arr, i) for i in range(count)]


def get_children(el: int) -> List[int]:
    """Return child AXUIElement pointers."""
    return get_array(el, "AXChildren")


def get_rows(table_el: int) -> List[int]:
    """Return AXRow elements of an AXTable in a single IPC call (falls back to AXChildren)."""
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


def perform_action(el: int, action: str) -> int:
    act = cfstr(action)
    try:
        return int(_ax.AXUIElementPerformAction(el, act))
    finally:
        if act:
            _cf.CFRelease(act)


def send_key_to_pid(pid: int, keycode: int, flags: int = 0) -> None:
    """Post a key down + key up CGEvent directly to a target PID."""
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
