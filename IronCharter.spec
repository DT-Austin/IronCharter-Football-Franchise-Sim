# PyInstaller onedir spec — build on Windows:  py -3.13 -m PyInstaller IronCharter.spec
# build-exe.bat builds to a temp dir, then merges into ./IronCharter/ =
# IronCharter.exe (only loose file) + folders, no dist nesting:
#   game-data/ (PyInstaller internals, renamed from _internal), saves/, mods/,
#   voices/, docs/ — the last four added by build-exe.bat / first run.
import os
from PyInstaller.utils.hooks import collect_all

ROOT = os.path.abspath(SPECPATH)

# Kokoro chain needs its data/native libs collected, not just hidden
# imports -- hiddenimports alone produced an EXE where the package
# "existed" but could not load, so voices silently never registered.
_extra_datas, _extra_bins, _extra_hidden = [], [], []
for _pkg in ("kokoro_onnx", "espeakng_loader", "phonemizer", "onnxruntime"):
    try:
        _d, _b, _h = collect_all(_pkg)
        _extra_datas += _d; _extra_bins += _b; _extra_hidden += _h
    except Exception:
        pass  # not installed: build still succeeds, system voices only

a = Analysis(
    [os.path.join(ROOT, "game.py")],
    pathex=[ROOT],
    binaries=_extra_bins,
    datas=[
        (os.path.join(ROOT, "ui"), "ui"),
        (os.path.join(ROOT, "assets"), "assets"),
        (os.path.join(ROOT, "mods"), "shipped_mods"),
    ] + _extra_datas,
    hiddenimports=[
        "webview", "webview.platforms.edgechromium", "clr_loader", "pythonnet",
        # optional Kokoro voices — bundled only if installed in the build env
        "kokoro_onnx", "onnxruntime", "numpy", "phonemizer", "espeakng_loader",
    ] + _extra_hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "test", "unittest"],
    noarchive=False,
)
# Drop optional voice deps that aren't installed instead of failing the build.
a.pure = [p for p in a.pure]
pyz = PYZ(a.pure)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="IronCharter",
    debug=False,
    strip=False,
    upx=False,
    console=False,               # no black console window
    icon=os.path.join(ROOT, "assets", "icon", "iron-charter.ico"),
    contents_directory="game-data",  # human name instead of _internal
)
coll = COLLECT(
    exe, a.binaries, a.datas,
    strip=False, upx=False,
    name="IronCharter",
)
