# PyInstaller spec: bundles Python, all libraries, the MetaTrader5 bridge package, the UI and the WebView2 glue.
# Build:  pyinstaller --noconfirm xtrader.spec     ->  dist/ExnessTrader/ExnessTrader.exe
from PyInstaller.utils.hooks import collect_all, collect_submodules

datas, binaries, hiddenimports = [("xtrader/ui", "xtrader/ui")], [], []
for pkg in ("MetaTrader5", "webview", "pandas", "numpy"):
    try:
        d, b, h = collect_all(pkg)
        datas += d; binaries += b; hiddenimports += h
    except Exception as e:                      # package absent on this platform
        print(f"[spec] skipping {pkg}: {e}")
hiddenimports += collect_submodules("xtrader")

a = Analysis(["app.py"], pathex=["."], binaries=binaries, datas=datas, hiddenimports=hiddenimports,
             excludes=["tkinter", "matplotlib", "scipy", "IPython", "pytest"], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ExnessTrader", console=False, disable_windowed_traceback=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="ExnessTrader")
