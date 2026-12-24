# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['src/run_gui.py'],
    pathex=[],
    binaries=[],
    datas=[('C:/Users/<Win用户>/Desktop/linux-image-toolkit/src/tools', 'tools'), ('C:/Users/<Win用户>/Desktop/linux-image-toolkit/src/imgtool/agent.py', 'imgtool'), ('C:/Users/<Win用户>/Desktop/linux-image-toolkit/watchdog/imgtool-miner-watchdog', 'watchdog')],
    hiddenimports=['compression.zstd'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Linux镜像定制工坊',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
