"""Innoclique backend.

ezdxf (DWG / DXF reading) ships optional compiled speed-ups in ezdxf/acc. On Windows, Smart App Control (an
"Application Control policy") can block some of these files while allowing others. ezdxf only tests one of them before
using them all, so the first DWG or DXF then failed with "DLL load failed ... An Application Control policy has blocked
this file" and the upload answered "Internal Server Error". Every speed-up is tried here, before ezdxf is used anywhere
else; if any of them is blocked, ezdxf is switched to its own pure-Python code (EZDXF_DISABLE_C_EXT=1), which gives the
same results, a little slower. Where nothing is blocked, the speed-ups stay on.
"""
import importlib
import importlib.util
import os
import sys
import warnings

# PyMuPDF 2 warns, on every start, that its old module name `fitz` (still used by some of the PDF code) is deprecated.
# It still works; the warning only made the server's first lines look like an error.
warnings.filterwarnings("ignore", message=".*`fitz` API is deprecated", category=FutureWarning)


# Written when the speed-ups were found blocked, so later starts do not try them again: every blocked attempt makes
# Windows show a "Part of this app has been blocked" notice. Delete the file to try them again.
_BLOCKED_MARKER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", ".speedups_blocked")


def _use_pure_python_ezdxf_if_blocked() -> None:
    if os.environ.get("EZDXF_DISABLE_C_EXT"):
        return
    if os.path.isfile(_BLOCKED_MARKER):
        os.environ["EZDXF_DISABLE_C_EXT"] = "1"
        os.environ.setdefault("IJSON_BACKEND", "python")
        return
    try:
        import ezdxf  # noqa: F401  (loads most speed-ups through ezdxf.math)
        from ezdxf.acc import USE_C_EXT
        if USE_C_EXT:
            for name in ("vector", "matrix44", "bezier4p", "bezier3p", "bspline", "construct",
                         "linetypes", "mapbox_earcut", "np_support"):
                full = "ezdxf.acc." + name
                if importlib.util.find_spec(full) is not None:
                    importlib.import_module(full)
    except (ImportError, OSError) as exc:
        for loaded in [m for m in sys.modules if m == "ezdxf" or m.startswith("ezdxf.")]:
            del sys.modules[loaded]
        os.environ["EZDXF_DISABLE_C_EXT"] = "1"
        # The same policy blocks ijson's compiled JSON reader (_yajl2), and each attempt to load it pops up a
        # "Part of this app has been blocked" notice: use ijson's pure-Python reader straight away.
        os.environ.setdefault("IJSON_BACKEND", "python")
        try:
            os.makedirs(os.path.dirname(_BLOCKED_MARKER), exist_ok=True)
            with open(_BLOCKED_MARKER, "w", encoding="utf-8") as marker:
                marker.write(f"{exc}\n")
        except OSError:
            pass
        print(f"ezdxf speed-ups cannot load on this computer ({exc}); using ezdxf's pure-Python code.", flush=True)


_use_pure_python_ezdxf_if_blocked()

# ezdxf warns once per dimension it copies out of a block ("copy process ignored DIMASSOC ... may cause problems in
# AutoCAD"): thousands of lines in the server window for one drawing set, none of them about the 3D model.
import logging  # noqa: E402

logging.getLogger("ezdxf").setLevel(logging.ERROR)


def full_speed(process_handle=None) -> bool:
    """
    Ask Windows not to run a process in its power-saving "efficiency mode" (EcoQoS). Windows puts processes it counts
    as background work - the server in its window, its worker processes and the hidden ODA converter - on slow,
    power-saving settings, above all on a laptop on battery, and reading a drawing set then took twenty times longer
    than the same work elsewhere. process_handle: a child process (Popen._handle); None for this process.
    Documented call (SetProcessInformation, ProcessPowerThrottling); does nothing elsewhere or if it fails.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class _PowerThrottling(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetProcessInformation.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess() if process_handle is None else wintypes.HANDLE(int(process_handle))
        # version 1; control: execution speed; state 0: never throttle it. 4 = ProcessPowerThrottling
        state = _PowerThrottling(1, 0x1, 0x0)
        return bool(kernel32.SetProcessInformation(handle, 4, ctypes.byref(state), ctypes.sizeof(state)))
    except Exception:
        return False


full_speed()
