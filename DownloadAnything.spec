# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['/Users/cachemarra/Documents/Proyectos/programacion/DownloadAnything/main.py'],
    pathex=[],
    binaries=[('/Users/cachemarra/Documents/Proyectos/programacion/DownloadAnything/bin/ffmpeg', 'bin'), ('/Users/cachemarra/Documents/Proyectos/programacion/DownloadAnything/bin/ffprobe', 'bin')],
    datas=[('/Users/cachemarra/Documents/Proyectos/programacion/DownloadAnything/static', 'static'), ('/Users/cachemarra/Documents/Proyectos/programacion/DownloadAnything/templates', 'templates')],
    hiddenimports=['editor', 'uvicorn.logging', 'uvicorn.loops.auto', 'uvicorn.loops.asyncio', 'uvicorn.protocols.http.auto', 'uvicorn.protocols.http.h11_impl', 'uvicorn.protocols.websockets.auto', 'uvicorn.lifespan.on', 'uvicorn.lifespan.off', 'starlette', 'sse_starlette', 'fastapi', 'yt_dlp', 'webview', 'webview.platforms.cocoa', 'objc', 'Foundation', 'AppKit', 'WebKit', 'Quartz'],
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
    [],
    exclude_binaries=True,
    name='DownloadAnything',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['/Users/cachemarra/Documents/Proyectos/programacion/DownloadAnything/build/AppIcon.icns'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='DownloadAnything',
)
app = BUNDLE(
    coll,
    name='DownloadAnything.app',
    icon='/Users/cachemarra/Documents/Proyectos/programacion/DownloadAnything/build/AppIcon.icns',
    bundle_identifier='com.downloadanything.app',
)
