"""Start everything: the recorder and the in-game GPS, in one window.

  NWN-GPS.exe  /  python -m nwngps  /  start_gps.cmd

Both wait for the game, so you can start this before or after NWN. A part that
crashes is restarted after a few seconds. Ctrl+C (or closing the window) stops
both; the parts are in a job object, so they can't outlive the launcher.
Logs: Documents\\NWN GPS\\logs.
"""
import subprocess
import sys
import time

from . import __version__, config

PARTS = {"recorder": "recorder", "in-game GPS": "ingame", "map window": "mapwindow"}
RESTART_DELAY = 5.0
FAST_CRASH = 15.0        # seconds: dying sooner than this after starting counts as a startup crash
MAX_FAST_CRASHES = 3     # then stop restarting that part and show why

NOTICE = """
=====================================================================
 NWN GPS - please read once
=====================================================================
 * NWN GPS reads the game's memory to see where you are, and loads a
   small add-on into the running game to draw its panel. It never
   changes game files, saves or characters, and stops cleanly when
   you close it.
 * Some servers' rules restrict third-party tools that read or modify
   the game client. Check your server's rules before you use it.
   You use it at your own risk.
 * Start the game normally (not "as administrator").
 * Once a day it asks GitHub whether a newer version is out (GitHub
   sees your IP address, nothing else). Nothing is downloaded. You
   can turn this off in Settings (press S in this window).
 * Settings:  {settings}
 * Maps to share / receive:  {share}
=====================================================================
"""


def kill_with_launcher_job():
    """A Windows job object that kills every process in it when the launcher exits, however it
    exits (Ctrl+C, closing the window, a crash). The parts run without a console window, so they
    never hear about the window being closed and used to keep running on their own. None if
    unavailable (non-Windows, or the job can't be created): then we just don't get the guarantee."""
    if sys.platform != "win32":
        return None
    import ctypes
    import ctypes.wintypes as wt

    class LIMIT(ctypes.Structure):     # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (x64 layout)
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD),
                    ("SchedulingClass", wt.DWORD), ("IoCounters", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = LIMIT(LimitFlags=0x2000)    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        return None                    # 9 = JobObjectExtendedLimitInformation
    return lambda proc: bool(k32.AssignProcessToJobObject(job, int(proc._handle)))


JOB = None


def command(part):
    if config.frozen():
        return [sys.executable, part]
    return [sys.executable, "-u", "-m", "nwngps", part]


def start(part):
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = open(config.LOG_DIR / f"{part}.log", "a", encoding="utf-8")
    log.write(f"\n===== started by launcher {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
    log.flush()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if config.frozen() else 0
    p = subprocess.Popen(command(part), stdout=log, stderr=subprocess.STDOUT, creationflags=flags,
                         cwd=config.app_dir())       # so `-m nwngps` finds the package from any folder
    p.started_at = time.time()
    if JOB:
        JOB(p)
    return p


def log_tail(part, lines=12):
    """The last lines a part wrote (its log, plus any crash report)."""
    out = []
    for name in (f"{part}.log", f"crash-{part}.log"):
        try:
            text = (config.LOG_DIR / name).read_text(encoding="utf-8", errors="replace").splitlines()
            out = text[-lines:] if text else out
        except OSError:
            continue
    return out


def first_run_notice():
    s = config.load_settings()
    if s.get("accepted_notice"):
        return True
    print(NOTICE.format(settings=config.SETTINGS_FILE, share=config.SHARE_DIR))
    try:
        answer = input(" Type YES to continue (anything else quits): ").strip().lower()
    except EOFError:
        answer = ""
    if answer != "yes":
        print(" Not started.")
        return False
    s["accepted_notice"] = True
    config.save_settings(s)
    return True


def console_keys():
    """A function returning the key pressed in this console window (or None), if there is one."""
    if sys.platform != "win32" or not sys.stdin or not sys.stdin.isatty():
        return None
    import msvcrt

    def read():
        if not msvcrt.kbhit():
            return None
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):        # arrow / function keys come as two characters
            msvcrt.getwch()
            return None
        return ch
    return read


def update_check():
    """Background: tell the player when a newer release is out (never blocks starting up)."""
    from . import updates
    try:
        status, version, url = updates.check(config.load_settings())
    except Exception:
        return
    if status == "new":
        print(time.strftime("%H:%M:%S"), f"NWN GPS {version} is available (you have {__version__}). "
                                         f"Download it from {url}")


def main():
    from .single import single_instance
    single_instance("launcher")
    if not first_run_notice():
        return
    game = config.game_dir()
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW(f"NWN GPS {__version__}")
    except (AttributeError, OSError):
        pass
    print(f"NWN GPS {__version__}: starting the map recorder and the in-game GPS. "
          "Leave this window open; Ctrl+C stops both.")
    print(f"  game: {game or 'not found yet (it will be picked up when you start the game)'}")
    print(f"  logs: {config.LOG_DIR}")
    from . import hotkeys
    hk = hotkeys.resolve(config.load_settings()["hotkeys"], warn=lambda m: print("  " + m))
    print("  in game: " + ", ".join(f"{v[2]} {hotkeys.LABELS[a].lower()}" for a, v in hk.items()))
    keys = console_keys()
    if keys:
        print("  press S in this window to open Settings")
    import threading
    threading.Thread(target=update_check, name="update-check", daemon=True).start()
    global JOB
    JOB = kill_with_launcher_job()
    procs = {name: start(part) for name, part in PARTS.items()}
    settings_window = None
    died_at, fast_crashes, given_up = {}, {name: 0 for name in PARTS}, set()
    try:
        while True:
            for name, part in PARTS.items():
                p = procs[name]
                if name in given_up or p.poll() is None:
                    continue
                if name not in died_at:
                    died_at[name] = time.time()
                    quick = time.time() - p.started_at < FAST_CRASH
                    fast_crashes[name] = fast_crashes[name] + 1 if quick else 0
                    print(time.strftime("%H:%M:%S"), f"{name} stopped (code {p.returncode}).")
                    if fast_crashes[name] >= MAX_FAST_CRASHES:
                        given_up.add(name)
                        print(f"  {name} keeps failing at startup, so it won't be restarted. Last lines of its log:")
                        for line in log_tail(part):
                            print("    " + line)
                        print(f"  Full logs: {config.LOG_DIR}")
                        continue
                if time.time() - died_at[name] >= RESTART_DELAY:
                    print(time.strftime("%H:%M:%S"), f"restarting {name}")
                    procs[name] = start(part)
                    died_at.pop(name)
            if len(given_up) == len(PARTS):
                print("Nothing left running. Close this window, fix the problem above, and start NWN GPS again.")
                break
            for _ in range(5):
                if keys and keys() in ("s", "S") and (settings_window is None or settings_window.poll() is not None):
                    print(time.strftime("%H:%M:%S"), "opening Settings")
                    settings_window = subprocess.Popen(command("settings"), cwd=config.app_dir())
                time.sleep(0.2)
    except KeyboardInterrupt:
        print("stopping...")
    finally:
        for name, p in procs.items():
            if p.poll() is None:
                try:
                    p.wait(timeout=8)     # children got the same Ctrl+C and clean up (DLL unload)
                except subprocess.TimeoutExpired:
                    p.kill()              # the DLL hides its panel by itself 3 s after updates stop
            print(f"{name} stopped")


if __name__ == "__main__":
    main()
