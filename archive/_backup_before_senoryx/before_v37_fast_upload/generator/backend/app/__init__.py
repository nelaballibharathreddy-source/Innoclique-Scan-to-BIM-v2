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


def _use_pure_python_ezdxf_if_blocked() -> None:
    if os.environ.get("EZDXF_DISABLE_C_EXT"):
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
        print(f"ezdxf speed-ups cannot load on this computer ({exc}); using ezdxf's pure-Python code.", flush=True)


_use_pure_python_ezdxf_if_blocked()
