# -*- mode: python ; coding: utf-8 -*-
import sys

datas = [("samples", "samples"), ("midi", "midi"), ("assets", "assets")]
hiddenimports = ["platform_input", "win_input", "midi_parser", "audio_preview", "ntp_sync", "updater", "version"]
if sys.platform != "win32":
    hiddenimports += ["pynput.keyboard._darwin", "pynput.mouse._darwin"]

a = Analysis(
    ["app.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["numpy", "scipy", "matplotlib", "pandas", "PIL", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

if sys.platform == "darwin":
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="PetitPlanet-MidiPlayer",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        console=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=True,
        name="PetitPlanet-MidiPlayer",
    )
    app = BUNDLE(
        coll,
        name="PetitPlanet-MidiPlayer.app",
        icon="assets/icon.icns",
        bundle_identifier="com.petitplanet.midiplayer",
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="PetitPlanet-MidiPlayer",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=False,
        uac_admin=True,
        icon="assets/icon.ico",
    )
