"""
Pure-Python GitHub Releases auto-updater (stdlib urllib + subprocess).
Checks latest GitHub Release, downloads the new binary with progress,
and atomically swaps & restarts on frozen Windows .exe builds.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Callable

from version import APP_VERSION, GITHUB_REPO


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    version: str
    html_url: str
    asset_name: str
    asset_url: str
    asset_size: int
    notes: str


def parse_version(text: str) -> tuple[int, ...]:
    """Parse 'v1.2.3' or '1.2.3-beta' into a comparable tuple of ints."""
    cleaned = text.strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", cleaned)]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest_tag: str, current_version: str = APP_VERSION) -> bool:
    a = parse_version(latest_tag)
    b = parse_version(current_version)
    max_len = max(len(a), len(b))
    a_pad = a + (0,) * (max_len - len(a))
    b_pad = b + (0,) * (max_len - len(b))
    return a_pad > b_pad


def can_self_update_windows() -> bool:
    """True when running as a packaged Windows .exe that can replace itself."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def check_for_update(
    current_version: str = APP_VERSION,
    repo: str = GITHUB_REPO,
    timeout: float = 5.0,
) -> ReleaseInfo | None:
    """
    Query GitHub Releases API for the latest release.
    Returns ReleaseInfo if a newer version exists, otherwise None.
    """
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"PetitPlanet-MidiPlayer/{current_version}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))

    tag = str(payload.get("tag_name") or "").strip()
    if not tag or not is_newer_version(tag, current_version):
        return None

    html_url = str(payload.get("html_url") or f"https://github.com/{repo}/releases/latest")
    notes = str(payload.get("body") or "").strip()
    assets = payload.get("assets") or []

    preferred_ext = ".exe" if sys.platform == "win32" else (".dmg" if sys.platform == "darwin" else "")
    chosen_name = ""
    chosen_url = ""
    chosen_size = 0

    if preferred_ext:
        for asset in assets:
            name = str(asset.get("name") or "")
            dl = str(asset.get("browser_download_url") or "")
            size = int(asset.get("size") or 0)
            if name.lower().endswith(preferred_ext) and dl:
                chosen_name = name
                chosen_url = dl
                chosen_size = size
                if "petitplanet" in name.lower():
                    break

    return ReleaseInfo(
        tag=tag,
        version=tag.lstrip("vV"),
        html_url=html_url,
        asset_name=chosen_name,
        asset_url=chosen_url,
        asset_size=chosen_size,
        notes=notes,
    )


def download_release_asset(
    release: ReleaseInfo,
    dest_path: str,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    timeout: float = 20.0,
) -> str:
    """Download release asset to `dest_path` with streaming progress & PE validation on Windows."""
    if not release.asset_url:
        raise ValueError("No downloadable asset URL found for this platform.")

    req = urllib.request.Request(
        release.asset_url,
        headers={"User-Agent": f"PetitPlanet-MidiPlayer/{APP_VERSION}"},
    )
    tmp_part = dest_path + ".part"
    downloaded = 0

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or release.asset_size or 0)
            with open(tmp_part, "wb") as out_f:
                while True:
                    if cancel_check and cancel_check():
                        raise RuntimeError("Update download cancelled.")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out_f.write(chunk)
                    downloaded += len(chunk)
                    if on_progress:
                        on_progress(downloaded, total)

        if downloaded < 1024:
            raise ValueError("Downloaded update file is unexpectedly small.")

        # Validate Windows PE executable header before allowing self-replacement
        if dest_path.lower().endswith(".exe"):
            with open(tmp_part, "rb") as f:
                magic = f.read(2)
            if magic != b"MZ":
                raise ValueError("Downloaded file is not a valid Windows executable.")

        os.replace(tmp_part, dest_path)
        return dest_path
    except Exception:
        if os.path.exists(tmp_part):
            try:
                os.remove(tmp_part)
            except OSError:
                pass
        raise


def launch_windows_self_update(new_exe_path: str) -> None:
    """
    Spawn a detached hidden batch helper that waits for the current .exe to exit,
    replaces it with `new_exe_path`, relaunches the updated .exe, and cleans itself up.
    """
    if not can_self_update_windows():
        raise RuntimeError("Self-update is only available in packaged Windows .exe builds.")

    cur_exe = os.path.abspath(sys.executable)
    new_exe = os.path.abspath(new_exe_path)
    pid = os.getpid()

    bat_fd, bat_path = tempfile.mkstemp(prefix=f"pp_update_{pid}_", suffix=".bat")
    os.close(bat_fd)

    # Escape percent signs for batch safety
    cur_safe = cur_exe.replace("%", "%%")
    new_safe = new_exe.replace("%", "%%")

    script = (
        "@echo off\r\n"
        "setlocal\r\n"
        f"set PID={pid}\r\n"
        "set /a TRIES=0\r\n"
        ":waitloop\r\n"
        'tasklist /FI "PID eq %PID%" 2>NUL | find /I "%PID%" >NUL\r\n'
        "if not errorlevel 1 (\r\n"
        "  set /a TRIES+=1\r\n"
        "  if %TRIES% LSS 40 (\r\n"
        "    ping 127.0.0.1 -n 2 >NUL\r\n"
        "    goto waitloop\r\n"
        "  )\r\n"
        ")\r\n"
        "set /a MVTRIES=0\r\n"
        ":moveloop\r\n"
        f'move /Y "{new_safe}" "{cur_safe}" >NUL 2>&1\r\n'
        "if errorlevel 1 (\r\n"
        "  set /a MVTRIES+=1\r\n"
        "  if %MVTRIES% LSS 15 (\r\n"
        "    ping 127.0.0.1 -n 2 >NUL\r\n"
        "    goto moveloop\r\n"
        "  )\r\n"
        ")\r\n"
        f'start "" "{cur_safe}"\r\n'
        'del "%~f0" >NUL 2>&1\r\n'
    )

    with open(bat_path, "w", encoding="mbcs", errors="replace") as f:
        f.write(script)

    creationflags = 0x08000000 | 0x00000008  # CREATE_NO_WINDOW | DETACHED_PROCESS
    subprocess.Popen(
        ["cmd.exe", "/c", bat_path],
        creationflags=creationflags,
        close_fds=True,
    )
