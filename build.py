"""
Cross-Platform Build Script for Download Anything
===================================================
1. Ensures platform-specific static `ffmpeg` (and optional `ffprobe`) exists in `bin/`.
2. On macOS, generates `AppIcon.icns` from `static/logo_icon.png`.
3. Compiles DownloadAnything into a standalone executable / `.app` bundle.
4. On macOS, packages `DownloadAnything.app` + Applications shortcut into a `.dmg` installer.
"""

from __future__ import annotations

import gzip
import os
import pathlib
import platform
import plistlib
import shutil
import ssl
import subprocess
import sys
import urllib.request

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PROJECT_ROOT = pathlib.Path(__file__).parent.resolve()
BIN_DIR = PROJECT_ROOT / "bin"
BIN_DIR.mkdir(exist_ok=True)
BUILD_DIR = PROJECT_ROOT / "build"
BUILD_DIR.mkdir(exist_ok=True)
DIST_DIR = PROJECT_ROOT / "dist"

FFMPEG_GZ_URLS: dict[tuple[str, str], str] = {
    ("darwin", "arm64"): "https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1/ffmpeg-darwin-arm64.gz",
    ("darwin", "x86_64"): "https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1/ffmpeg-darwin-x64.gz",
    ("linux", "x86_64"): "https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1/ffmpeg-linux-x64.gz",
    ("linux", "arm64"): "https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1/ffmpeg-linux-arm64.gz",
    ("win32", "x86_64"): "https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1/ffmpeg-win32-x64.gz",
}


def get_version() -> str:
    env_ver = os.getenv("APP_VERSION")
    if env_ver:
        return env_ver if env_ver.startswith("v") else f"v{env_ver}"
    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        from main import __version__
        return f"v{__version__}"
    except Exception:
        return "v2.0.0"


def get_platform_key() -> tuple[str, str]:
    if sys.platform.startswith("win"):
        os_name = "win32"
    elif sys.platform.startswith("darwin"):
        os_name = "darwin"
    else:
        os_name = "linux"

    mach = platform.machine().lower()
    arch = "arm64" if mach in ("arm64", "aarch64") else "x86_64"
    return os_name, arch


def _create_ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        try:
            return ssl.create_default_context()
        except Exception:
            return ssl._create_unverified_context()


def ensure_ffmpeg() -> pathlib.Path:
    ffmpeg_exe = "ffmpeg.exe" if sys.platform.startswith("win") else "ffmpeg"
    target_bin = BIN_DIR / ffmpeg_exe

    if target_bin.exists() and os.access(target_bin, os.X_OK):
        print(f"[OK] Found working ffmpeg binary at: {target_bin}")
        return target_bin

    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        print(f"[OK] Copying system ffmpeg from {system_ffmpeg} to {target_bin}")
        shutil.copy2(system_ffmpeg, target_bin)
        target_bin.chmod(0o755)
        return target_bin

    plat_key = get_platform_key()
    url = FFMPEG_GZ_URLS.get(plat_key) or FFMPEG_GZ_URLS.get((plat_key[0], "x86_64"))
    if not url:
        raise RuntimeError(f"No prebuilt ffmpeg found for platform {plat_key}")

    print(f"[+] Downloading static ffmpeg for {plat_key[0]}-{plat_key[1]} from {url} ...")
    gz_archive = BIN_DIR / f"{ffmpeg_exe}.gz"

    ctx = _create_ssl_context()
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (DownloadAnything Build)"})
    with urllib.request.urlopen(req, context=ctx) as resp, open(gz_archive, "wb") as f_out:
        shutil.copyfileobj(resp, f_out)

    print(f"[*] Extracting {gz_archive.name} -> {target_bin.name} ...")
    with gzip.open(gz_archive, "rb") as f_in, open(target_bin, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)

    gz_archive.unlink(missing_ok=True)
    target_bin.chmod(0o755)
    return target_bin


def ensure_ffprobe() -> pathlib.Path | None:
    ffprobe_exe = "ffprobe.exe" if sys.platform.startswith("win") else "ffprobe"
    target_bin = BIN_DIR / ffprobe_exe
    if target_bin.exists() and os.access(target_bin, os.X_OK):
        return target_bin
    system_ffprobe = shutil.which("ffprobe")
    if system_ffprobe:
        print(f"[OK] Copying system ffprobe from {system_ffprobe} to {target_bin}")
        shutil.copy2(system_ffprobe, target_bin)
        target_bin.chmod(0o755)
        return target_bin
    return None


def generate_macos_icns() -> pathlib.Path | None:
    """Convert static/logo_icon.png into build/AppIcon.icns using sips + iconutil."""
    src_png = PROJECT_ROOT / "static" / "logo_icon.png"
    if not src_png.is_file():
        print("[!] static/logo_icon.png not found; skipping .icns generation.")
        return None

    iconset_dir = BUILD_DIR / "AppIcon.iconset"
    if iconset_dir.exists():
        shutil.rmtree(iconset_dir)
    iconset_dir.mkdir(parents=True, exist_ok=True)

    sizes = [
        (16, "icon_16x16.png"),
        (32, "icon_16x16@2x.png"),
        (32, "icon_32x32.png"),
        (64, "icon_32x32@2x.png"),
        (128, "icon_128x128.png"),
        (256, "icon_128x128@2x.png"),
        (256, "icon_256x256.png"),
        (512, "icon_256x256@2x.png"),
        (512, "icon_512x512.png"),
        (1024, "icon_512x512@2x.png"),
    ]
    for px, filename in sizes:
        out_png = iconset_dir / filename
        subprocess.run(
            ["sips", "-z", str(px), str(px), str(src_png), "--out", str(out_png)],
            check=True,
            capture_output=True,
        )

    icns_path = BUILD_DIR / "AppIcon.icns"
    subprocess.run(
        ["iconutil", "-c", "icns", str(iconset_dir), "-o", str(icns_path)],
        check=True,
        capture_output=True,
    )
    shutil.rmtree(iconset_dir, ignore_errors=True)
    print(f"[OK] Generated macOS icon at: {icns_path}")
    return icns_path


def _patch_macos_plist(app_bundle: pathlib.Path, version_str: str) -> None:
    plist_path = app_bundle / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return
    clean_ver = version_str.lstrip("v")
    with open(plist_path, "rb") as f:
        plist = plistlib.load(f)
    plist["CFBundleDisplayName"] = "Download Anything"
    plist["CFBundleName"] = "Download Anything"
    plist["CFBundleShortVersionString"] = clean_ver
    plist["CFBundleVersion"] = clean_ver
    plist["NSHighResolutionCapable"] = True
    with open(plist_path, "wb") as f:
        plistlib.dump(plist, f)
    print(f"[OK] Patched Info.plist ({clean_ver}, NSHighResolutionCapable=True)")


def create_macos_dmg(app_bundle: pathlib.Path, version_str: str) -> pathlib.Path:
    _, arch = get_platform_key()
    dmg_name = f"DownloadAnything-{version_str}-macos-{arch}.dmg"
    dmg_path = DIST_DIR / dmg_name
    staging_dir = DIST_DIR / "dmg_staging"

    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    if dmg_path.exists():
        dmg_path.unlink()

    staged_app = staging_dir / app_bundle.name
    shutil.copytree(app_bundle, staged_app, symlinks=True)
    os.symlink("/Applications", staging_dir / "Applications")

    print(f"[>] Creating macOS installer image: {dmg_path} ...")
    subprocess.run(
        [
            "hdiutil",
            "create",
            "-volname",
            "Download Anything",
            "-srcfolder",
            str(staging_dir),
            "-ov",
            "-format",
            "UDZO",
            str(dmg_path),
        ],
        check=True,
    )
    shutil.rmtree(staging_dir, ignore_errors=True)
    print(f"[OK] Created macOS DMG installer at: {dmg_path}")
    return dmg_path


def run_pyinstaller():
    import PyInstaller.__main__

    version_str = get_version()
    ffmpeg_bin = ensure_ffmpeg()
    ffprobe_bin = ensure_ffprobe()

    sep = ";" if sys.platform.startswith("win") else ":"

    add_data = [
        f"{PROJECT_ROOT / 'static'}{sep}static",
        f"{PROJECT_ROOT / 'templates'}{sep}templates",
    ]

    add_binary = [
        f"{ffmpeg_bin}{sep}bin",
    ]
    if ffprobe_bin:
        add_binary.append(f"{ffprobe_bin}{sep}bin")

    hidden_imports = [
        "editor",
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.loops.asyncio",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.http.h11_impl",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
        "uvicorn.lifespan.off",
        "starlette",
        "sse_starlette",
        "fastapi",
        "yt_dlp",
    ]

    if sys.platform.startswith("darwin"):
        app_name = "DownloadAnything"
        icns_path = generate_macos_icns()
        hidden_imports.extend([
            "webview",
            "webview.platforms.cocoa",
            "objc",
            "Foundation",
            "AppKit",
            "WebKit",
            "Quartz",
        ])
        args = [
            str(PROJECT_ROOT / "main.py"),
            f"--name={app_name}",
            "--windowed",
            "--noconfirm",
            "--clean",
            "--osx-bundle-identifier=com.downloadanything.app",
        ]
        if icns_path:
            args.append(f"--icon={icns_path}")
    else:
        app_name = f"DownloadAnything-{version_str}"
        args = [
            str(PROJECT_ROOT / "main.py"),
            f"--name={app_name}",
            "--onefile",
            "--noconfirm",
            "--clean",
        ]

    for d in add_data:
        args.append(f"--add-data={d}")

    for b in add_binary:
        args.append(f"--add-binary={b}")

    for h in hidden_imports:
        args.append(f"--hidden-import={h}")

    print(f"[>] Running PyInstaller for {app_name} with args:", args)
    PyInstaller.__main__.run(args)

    if sys.platform.startswith("darwin"):
        app_bundle = DIST_DIR / f"{app_name}.app"
        _patch_macos_plist(app_bundle, version_str)
        # Editing Info.plist breaks PyInstaller's ad-hoc signature, so sign again.
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app_bundle)], check=True)
        create_macos_dmg(app_bundle, version_str)


if __name__ == "__main__":
    ensure_ffmpeg()
    run_pyinstaller()
