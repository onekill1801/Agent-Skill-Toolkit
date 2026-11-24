"""Run an interactive CLI behind a pseudo-terminal and talk to it from code (stdlib only).

    s = PtySession([exe, "setup-token"], env=env, cols=400)
    s.wait_for(regex, timeout=30)   # -> match or None (screen text, ANSI codes removed)
    s.send("code\\r")
    s.close()

Windows: ConPTY (CreatePseudoConsole, Windows 10 1809+) through ctypes. macOS/Linux: pty.openpty.
Some CLIs (Ink-based, e.g. `claude setup-token`) print nothing when stdout is a plain pipe — they need a
terminal. A wide terminal (cols) keeps long tokens/URLs on one line.
"""

import os
import re
import subprocess
import threading
import time

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def clean(screen: str) -> str:
    return _ANSI.sub("", screen or "").replace("\r", "")


class PtySession:
    def __init__(self, argv: list, env: dict = None, cols: int = 400, rows: int = 50, cwd: str = None):
        self._buf = bytearray()
        self._lock = threading.Lock()
        self.exit_code = None
        self._closed = False
        if os.name == "nt":
            self._start_windows(argv, env, cols, rows, cwd)
        else:
            self._start_posix(argv, env, cols, rows, cwd)
        threading.Thread(target=self._pump, daemon=True).start()

    # ------------------------------------------------------------------ public
    def text(self) -> str:
        with self._lock:
            return clean(self._buf.decode("utf-8", "replace"))

    def wait_for(self, rx, timeout: float = 30.0, flat: bool = False):
        """First match of rx in the screen text (flat=True: line breaks removed). None on timeout/exit."""
        rx = re.compile(rx) if isinstance(rx, str) else rx
        end = time.time() + timeout
        while True:
            t = self.text()
            m = rx.search(t.replace("\n", "") if flat else t)
            if m:
                return m
            if self.exit_code is not None or time.time() >= end:
                return None
            time.sleep(0.2)

    def send(self, data: str) -> None:
        raw = data.encode("utf-8")
        if os.name == "nt":
            import ctypes
            n = ctypes.c_ulong(0)
            ctypes.windll.kernel32.WriteFile(self._in_w, raw, len(raw), ctypes.byref(n), None)
        else:
            os.write(self._fd, raw)

    def alive(self) -> bool:
        return self.exit_code is None and not self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if os.name == "nt":
            k = self._k32
            try:
                if self.exit_code is None:
                    k.TerminateProcess(self._hproc, 1)
            finally:
                if self._hpc:
                    k.ClosePseudoConsole(self._hpc)
                    self._hpc = None
                for h in (self._in_w, self._out_r, self._hproc, self._hthread):
                    k.CloseHandle(h)
        else:
            try:
                if self._proc.poll() is None:
                    self._proc.kill()
            finally:
                try:
                    os.close(self._fd)
                except OSError:
                    pass

    # ------------------------------------------------------------------ reading
    def _pump(self):
        while True:
            chunk = self._read()
            if not chunk:
                break
            with self._lock:
                self._buf += chunk
        self._reap()

    def _read(self) -> bytes:
        if os.name == "nt":
            import ctypes
            buf = ctypes.create_string_buffer(4096)
            n = ctypes.c_ulong(0)
            ok = self._k32.ReadFile(self._out_r, buf, 4096, ctypes.byref(n), None)
            return buf.raw[:n.value] if ok and n.value else b""
        try:
            return os.read(self._fd, 4096)
        except OSError:                              # EIO: child closed the terminal
            return b""

    def _reap(self):
        if os.name == "nt":
            import ctypes
            self._k32.WaitForSingleObject(self._hproc, 0xFFFFFFFF)
            code = ctypes.c_ulong(0)
            self._k32.GetExitCodeProcess(self._hproc, ctypes.byref(code))
            self.exit_code = code.value
        else:
            self.exit_code = self._proc.wait()

    def _watch_exit_windows(self):
        """ConPTY keeps the output pipe open after the child exits: close the console so ReadFile ends."""
        self._k32.WaitForSingleObject(self._hproc, 0xFFFFFFFF)
        time.sleep(0.5)                              # let the last output drain
        if not self._closed and self._hpc:
            self._k32.ClosePseudoConsole(self._hpc)
            self._hpc = None

    # ------------------------------------------------------------------ POSIX
    def _start_posix(self, argv, env, cols, rows, cwd):
        import fcntl
        import pty
        import struct
        import termios
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self._proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                                      start_new_session=True, close_fds=True)
        os.close(slave)
        self._fd = master

    # ------------------------------------------------------------------ Windows (ConPTY)
    def _start_windows(self, argv, env, cols, rows, cwd):
        import ctypes
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32 = k
        HANDLE = w.HANDLE

        class COORD(ctypes.Structure):
            _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

        class STARTUPINFOW(ctypes.Structure):
            _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
                        ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
                        ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
                        ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD),
                        ("lpReserved2", ctypes.c_void_p), ("hStdInput", HANDLE), ("hStdOutput", HANDLE),
                        ("hStdError", HANDLE)]

        class STARTUPINFOEXW(ctypes.Structure):
            _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [("hProcess", HANDLE), ("hThread", HANDLE), ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]

        k.CreatePseudoConsole.argtypes = [COORD, HANDLE, HANDLE, w.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        k.CreatePseudoConsole.restype = ctypes.c_long
        k.ClosePseudoConsole.argtypes = [ctypes.c_void_p]
        k.CreatePipe.argtypes = [ctypes.POINTER(HANDLE), ctypes.POINTER(HANDLE), ctypes.c_void_p, w.DWORD]
        k.ReadFile.argtypes = [HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        k.WriteFile.argtypes = [HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        k.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.c_size_t)]
        k.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, w.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                                ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        k.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, w.BOOL, w.DWORD,
                                     ctypes.c_void_p, w.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p]
        k.WaitForSingleObject.argtypes = [HANDLE, w.DWORD]
        k.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(w.DWORD)]
        k.TerminateProcess.argtypes = [HANDLE, ctypes.c_uint]
        k.CloseHandle.argtypes = [HANDLE]

        in_r, in_w, out_r, out_w = HANDLE(), HANDLE(), HANDLE(), HANDLE()
        if not k.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), None, 0) or \
                not k.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), None, 0):
            raise OSError(ctypes.get_last_error(), "CreatePipe failed")
        hpc = ctypes.c_void_p()
        hr = k.CreatePseudoConsole(COORD(cols, rows), in_r, out_w, 0, ctypes.byref(hpc))
        if hr != 0:
            raise OSError(hr, "CreatePseudoConsole failed (Windows 10 1809+ required)")
        k.CloseHandle(in_r)
        k.CloseHandle(out_w)

        size = ctypes.c_size_t(0)
        k.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attrs = ctypes.create_string_buffer(size.value)
        if not k.InitializeProcThreadAttributeList(attrs, 1, 0, ctypes.byref(size)):
            raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList failed")
        PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
        if not k.UpdateProcThreadAttribute(attrs, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, hpc,
                                           ctypes.sizeof(ctypes.c_void_p), None, None):
            raise OSError(ctypes.get_last_error(), "UpdateProcThreadAttribute failed")

        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.lpAttributeList = ctypes.cast(attrs, ctypes.c_void_p)
        si.StartupInfo.dwFlags = 0x00000100          # STARTF_USESTDHANDLES with NULL handles: when our own
        #                                              std handles are pipes the child would inherit them
        #                                              instead of the pseudo console
        pi = PROCESS_INFORMATION()
        envblock = None
        if env is not None:
            envblock = ctypes.create_unicode_buffer("".join(f"{a}={b}\0" for a, b in env.items()) + "\0")
        EXTENDED_STARTUPINFO_PRESENT, CREATE_UNICODE_ENVIRONMENT = 0x00080000, 0x00000400
        cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        if not k.CreateProcessW(None, cmdline, None, None, False,
                                EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
                                envblock, cwd, ctypes.byref(si), ctypes.byref(pi)):
            err = ctypes.get_last_error()
            k.ClosePseudoConsole(hpc)
            raise OSError(err, f"CreateProcessW failed for {argv[0]}")
        self._attrs = attrs                          # keep alive while the process starts
        self._hpc, self._in_w, self._out_r = hpc, in_w, out_r
        self._hproc, self._hthread = pi.hProcess, pi.hThread
        threading.Thread(target=self._watch_exit_windows, daemon=True).start()
