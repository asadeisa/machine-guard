"""Windows only: how busy each graphics card is, as Task Manager shows it.

The numbers come from the Windows "GPU Engine" performance counters (PDH), taking each card's busiest engine, so 3D,
copy and the video encoder all count. Each card is named (Intel, AMD, NVIDIA) by matching its LUID through DXGI.
Everything is read through ctypes from Windows system DLLs; nothing is installed and nothing leaves the machine.

    engines = GpuEngines(); time.sleep(1); engines.read()   ->  {"Intel": 12.0, "NVIDIA": 40.0}
"""
import ctypes
from ctypes import wintypes

VENDORS = {0x10DE: "NVIDIA", 0x8086: "Intel", 0x1002: "AMD"}
COUNTER_PATH = "\\GPU Engine(*)\\Utilization Percentage"
PDH_FMT_DOUBLE = 0x200
PDH_MORE_DATA = 0x800007D2


class _Luid(ctypes.Structure):
    _fields_ = [("low", wintypes.DWORD), ("high", wintypes.LONG)]


class _AdapterDesc(ctypes.Structure):
    _fields_ = [("Description", ctypes.c_wchar * 128), ("VendorId", ctypes.c_uint), ("DeviceId", ctypes.c_uint),
                ("SubSysId", ctypes.c_uint), ("Revision", ctypes.c_uint), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", _Luid)]


class _Guid(ctypes.Structure):
    _fields_ = [("a", ctypes.c_ulong), ("b", ctypes.c_ushort), ("c", ctypes.c_ushort), ("d", ctypes.c_ubyte * 8)]


def _vcall(obj, index, restype, *args):
    """Call method number `index` of a COM object; every argument is an int or a pointer."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *[ctypes.c_void_p] * len(args))(vtbl[index])
    return fn(obj, *[a if isinstance(a, int) else ctypes.cast(a, ctypes.c_void_p) for a in args])


def adapters():
    """{'0x00000000_0x000191B1': 'NVIDIA', ...}: LUID text as it appears in the counter names -> vendor name."""
    out = {}
    try:
        iid = _Guid(0x7B7166EC, 0x21C7, 0x44AE, (ctypes.c_ubyte * 8)(0xB2, 0x1A, 0xC9, 0xAE, 0x32, 0x1A, 0xE3, 0x69))
        factory = ctypes.c_void_p()
        if ctypes.windll.dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)) & 0xFFFFFFFF:
            return out
        i = 0
        while True:
            ad = ctypes.c_void_p()
            if _vcall(factory, 7, ctypes.c_long, i, ctypes.pointer(ad)):  # IDXGIFactory::EnumAdapters
                break
            d = _AdapterDesc()
            _vcall(ad, 8, ctypes.c_long, ctypes.pointer(d))  # IDXGIAdapter::GetDesc
            _vcall(ad, 2, ctypes.c_ulong)  # Release
            name = VENDORS.get(d.VendorId)
            if name:
                out[f"0x{d.AdapterLuid.high & 0xFFFFFFFF:08X}_0x{d.AdapterLuid.low:08X}"] = name
            i += 1
        _vcall(factory, 2, ctypes.c_ulong)
    except Exception:
        pass
    return out


class _FmtValue(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("double", ctypes.c_double)]


class _FmtItem(ctypes.Structure):
    _fields_ = [("name", ctypes.c_wchar_p), ("value", _FmtValue)]


class GpuEngines:
    def __init__(self):
        self.names = adapters()
        self.pdh = ctypes.windll.pdh
        self.q, self.c = ctypes.c_void_p(), ctypes.c_void_p()
        self.ok = bool(self.names) and (
            self.pdh.PdhOpenQueryW(None, None, ctypes.byref(self.q)) == 0 and
            self.pdh.PdhAddEnglishCounterW(self.q, COUNTER_PATH, None, ctypes.byref(self.c)) == 0)
        if self.ok:
            self.pdh.PdhCollectQueryData(self.q)

    def read(self):
        """{vendor name: busiest engine %} since the previous read."""
        if not self.ok or self.pdh.PdhCollectQueryData(self.q):
            return {}
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        r = self.pdh.PdhGetFormattedCounterArrayW(self.c, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), None)
        if (r & 0xFFFFFFFF) != PDH_MORE_DATA:
            return {}
        buf = (ctypes.c_byte * size.value)()
        if self.pdh.PdhGetFormattedCounterArrayW(self.c, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), buf):
            return {}
        items = ctypes.cast(buf, ctypes.POINTER(_FmtItem))
        engines = {}  # (luid, engine type) -> sum over processes
        for j in range(count.value):
            n = items[j].name or ""
            if "_luid_" not in n or items[j].value.CStatus not in (0, 1):
                continue
            luid = n.split("_luid_")[1][:21]
            kind = n.split("engtype_")[-1] or "other"
            engines[(luid, kind)] = engines.get((luid, kind), 0.0) + items[j].value.double
        out = {}
        for (luid, _kind), v in engines.items():
            name = self.names.get(luid)
            if name:
                out[name] = max(out.get(name, 0.0), min(100.0, v))
        return out
