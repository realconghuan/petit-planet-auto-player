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


def launch_windows_self_update(new_exe_path: str, elevate: bool = True) -> None:
    """
    Spawn a detached hidden PowerShell helper that:
    1. Waits for BOTH the Python process PID and its PyInstaller --onefile parent bootloader PID to exit.
    2. Atomically replaces the current .exe with `new_exe_path` (with retries while AV/bootloader releases locks).
    3. Removes the temporary downloaded file so no duplicate .exe is left behind.
    4. Relaunches the updated .exe with Administrator privileges (`-Verb RunAs`).
    5. Deletes its own temporary .ps1 helper script.
    """
    if not can_self_update_windows():
        raise RuntimeError("Self-update is only available in packaged Windows .exe builds.")

    cur_exe = os.path.abspath(sys.executable)
    new_exe = os.path.abspath(new_exe_path)
    child_pid = os.getpid()
    parent_pid = os.getppid()

    ps_fd, ps_path = tempfile.mkstemp(prefix=f"pp_update_{child_pid}_", suffix=".ps1")
    os.close(ps_fd)

    # Escape single quotes for PowerShell single-quoted string literals
    cur_ps = cur_exe.replace("'", "''")
    new_ps = new_exe.replace("'", "''")
    self_ps = ps_path.replace("'", "''")
    verb_arg = " -Verb RunAs" if elevate else ""

    script = (
        "$ErrorActionPreference = 'SilentlyContinue'\r\n"
        f"$cur = '{cur_ps}'\r\n"
        f"$new = '{new_ps}'\r\n"
        f"$self = '{self_ps}'\r\n"
        f"$pids = @({child_pid}, {parent_pid}) | Where-Object {{ $_ -gt 0 }} | Select-Object -Unique\r\n"
        "$curName = [System.IO.Path]::GetFileNameWithoutExtension($cur)\r\n"
        "\r\n"
        "# Wait up to 30s for both Python worker and PyInstaller bootloader parent to exit\r\n"
        "for ($i = 0; $i -lt 120; $i++) {\r\n"
        "    $alive = $false\r\n"
        "    foreach ($p in $pids) {\r\n"
        "        $proc = Get-Process -Id $p -ErrorAction SilentlyContinue\r\n"
        "        if ($proc -and ($proc.ProcessName -eq $curName -or $p -eq " + str(child_pid) + ")) {\r\n"
        "            $alive = $true\r\n"
        "        }\r\n"
        "    }\r\n"
        "    if (-not $alive) { break }\r\n"
        "    Start-Sleep -Milliseconds 250\r\n"
        "}\r\n"
        "Start-Sleep -Milliseconds 350\r\n"
        "\r\n"
        "# Replace old .exe with new .exe cleanly (retry up to 20s in case bootloader/AV holds a brief lock)\r\n"
        "$replaced = $false\r\n"
        "for ($i = 0; $i -lt 40; $i++) {\r\n"
        "    try {\r\n"
        "        Copy-Item -LiteralPath $new -Destination $cur -Force -ErrorAction Stop\r\n"
        "        $replaced = $true\r\n"
        "        break\r\n"
        "    } catch {\r\n"
        "        Start-Sleep -Milliseconds 500\r\n"
        "    }\r\n"
        "}\r\n"
        "\r\n"
        "if ($replaced) {\r\n"
        "    Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue\r\n"
        "    $launchTarget = $cur\r\n"
        "} else {\r\n"
        "    $launchTarget = $new\r\n"
        "}\r\n"
        "\r\n"
        "# Relaunch updated app as Administrator\r\n"
        "try {\r\n"
        f"    Start-Process -FilePath $launchTarget -WorkingDirectory ([System.IO.Path]::GetDirectoryName($launchTarget)){verb_arg}\r\n"
        "} catch {\r\n"
        "    Start-Process -FilePath $launchTarget -WorkingDirectory ([System.IO.Path]::GetDirectoryName($launchTarget))\r\n"
        "}\r\n"
        "\r\n"
        "Remove-Item -LiteralPath $self -Force -ErrorAction SilentlyContinue\r\n"
    )

    with open(ps_path, "w", encoding="utf-8-sig") as f:
        f.write(script)

    creationflags = 0x08000000 | 0x00000008  # CREATE_NO_WINDOW | DETACHED_PROCESS
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            ps_path,
        ],
        creationflags=creationflags,
        close_fds=True,
    )
