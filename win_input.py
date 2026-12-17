"""
Windows input helpers using standard Win32 SendInput via ctypes.
Zero external dependencies.
"""

import ctypes
from ctypes import wintypes
import os
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

# Hardware scan codes for A S D F J K L
KEY_SCANCODES = {
    "A": 0x1E,
    "S": 0x1F,
    "D": 0x20,
    "F": 0x21,
    "J": 0x24,
    "K": 0x25,
    "L": 0x26,
}

VK_F9 = 0x78
VK_F10 = 0x79
VK_LBUTTON = 0x01
VK_ESCAPE = 0x1B

ULONG_PTR = wintypes.WPARAM


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


def key_down(letter: str) -> None:
    """Press and hold a hardware scan-code key for one of A S D F J K L."""
    sc = KEY_SCANCODES.get(letter.upper())
    if sc is None:
        return
    down = INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=KEYBDINPUT(0, sc, KEYEVENTF_SCANCODE, 0, 0)),
    )
    user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))


def key_up(letter: str) -> None:
    """Release a hardware scan-code key for one of A S D F J K L."""
    sc = KEY_SCANCODES.get(letter.upper())
    if sc is None:
        return
    up = INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=KEYBDINPUT(0, sc, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0, 0)),
    )
    user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))


def press_key(letter: str, hold_sec: float = 0.035) -> None:
    """Send a hardware scan-code keypress for one of A S D F J K L."""
    key_down(letter)
    time.sleep(hold_sec)
    key_up(letter)


def mouse_down_at(x: int, y: int) -> None:
    """Move cursor to (x, y) and press/hold the left mouse button."""
    user32.SetCursorPos(int(x), int(y))
    down = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, 0)),
    )
    user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))


def mouse_up() -> None:
    """Release the left mouse button."""
    up = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, 0)),
    )
    user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))


def click_at(x: int, y: int, hold_sec: float = 0.03) -> None:
    """Move cursor to (x, y) and perform a left click."""
    mouse_down_at(x, y)
    time.sleep(hold_sec)
    mouse_up()


def get_cursor_pos() -> tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def is_vk_pressed(vk_code: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk_code) & 0x8000)


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


DEFAULT_GAME_KEYWORDS = (
    "Petit Planet",
    "PetitPlanet",
    "星布谷地",
    "星布穀地",
    "プチプラネット",
    "쁘띠 플래닛",
)

_NON_GAME_EXES = {
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "code.exe",
    "explorer.exe",
    "windowsterminal.exe",
    "powershell.exe",
    "cmd.exe",
    "python.exe",
    "pythonw.exe",
    "discord.exe",
}

SW_RESTORE = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
VK_MENU = 0x12


def _get_process_basename(pid: int) -> str:
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(hproc)
    return ""


def _parse_keywords(keywords: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if keywords is None:
        return [k.lower() for k in DEFAULT_GAME_KEYWORDS]
    if isinstance(keywords, str):
        parts = [p.strip().lower() for p in keywords.replace(";", ",").split(",") if p.strip()]
        return parts or [k.lower() for k in DEFAULT_GAME_KEYWORDS]
    parts = [str(k).strip().lower() for k in keywords if str(k).strip()]
    return parts or [k.lower() for k in DEFAULT_GAME_KEYWORDS]


def focus_game_window(keywords: str | list[str] | tuple[str, ...] | None = None) -> str | None:
    """
    Find a visible top-level game window matching any keyword (title or process exe name),
    restore it if minimized, and bring it to the foreground.
    Returns the matched window title on success, or None if not found.
    """
    kw_list = _parse_keywords(keywords)
    own_pid = os.getpid()
    matches: list[tuple[int, int, str]] = []  # (score, hwnd, title)

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == own_pid:
            return True

        title_lo = title.lower()
        # Never accidentally focus another instance of our MIDI tool
        if "midiplayer" in title_lo or "midi-auto-player" in title_lo:
            return True

        exe_name = _get_process_basename(pid.value)
        title_hit = any(kw in title_lo for kw in kw_list)
        exe_hit = bool(exe_name) and any(kw.replace(" ", "") in exe_name for kw in kw_list)

        if not (title_hit or exe_hit):
            return True

        # Prioritize real game processes over browser/editor/explorer windows
        is_non_game = exe_name in _NON_GAME_EXES
        if is_non_game and not exe_hit:
            return True

        score = 0
        if exe_hit:
            score += 50
        if title_hit:
            score += 30
        if not is_non_game:
            score += 20
        matches.append((score, hwnd, title))
        return True

    user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
    if not matches:
        return None

    matches.sort(key=lambda x: x[0], reverse=True)
    _, hwnd, title = matches[0]

    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)

        if not user32.SetForegroundWindow(hwnd):
            fg_hwnd = user32.GetForegroundWindow()
            fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            cur_tid = kernel32.GetCurrentThreadId()
            target_tid = user32.GetWindowThreadProcessId(hwnd, None)

            attached_fg = False
            attached_tgt = False
            try:
                if fg_tid and fg_tid != cur_tid:
                    attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
                if target_tid and target_tid != cur_tid:
                    attached_tgt = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached_tgt:
                    user32.AttachThreadInput(cur_tid, target_tid, False)
                if attached_fg:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)

            # Last resort: brief ALT tap unlocks Windows foreground lock
            if user32.GetForegroundWindow() != hwnd:
                alt_down = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(VK_MENU, 0, 0, 0, 0)))
                alt_up = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(VK_MENU, 0, KEYEVENTF_KEYUP, 0, 0)))
                user32.SendInput(1, ctypes.byref(alt_down), ctypes.sizeof(INPUT))
                user32.SendInput(1, ctypes.byref(alt_up), ctypes.sizeof(INPUT))
                user32.SetForegroundWindow(hwnd)
    except Exception:
        return None

    return title
