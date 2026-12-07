"""Read-only Windows browser-window discovery for Beyonder v17.

Window identity is never inferred from a Chromium process command line: several
profiles can share that process. Prefer per-window relaunch properties and AppID;
for other browsers use explicit profile arguments or a newly observed window.
"""
import ctypes as C
from ctypes import wintypes as W
import os
import re
import threading
import time
import uuid

DEFAULT = '_beyonder_default'


def norm(path):
    return os.path.normcase(os.path.realpath(path)) if path else ''


def same_exe(expected, actual):
    a, b = norm(expected), norm(actual)
    if a == b and a:
        return True
    # Opera's launcher and versioned opera.exe can be in different directories.
    if os.path.basename(a).lower() in ('opera.exe', 'launcher.exe') and os.path.basename(b).lower() == 'opera.exe':
        root = os.path.dirname(a)
        if re.fullmatch(r'\d+(?:\.\d+)+', os.path.basename(root)):
            root = os.path.dirname(root)
        return os.path.dirname(b) == root or (os.path.dirname(os.path.dirname(b)) == root and
               bool(re.fullmatch(r'\d+(?:\.\d+)+', os.path.basename(os.path.dirname(b)))))
    return False


def arg_value(args, *flags):
    for i, arg in enumerate(args):
        low = arg.lower()
        for flag in flags:
            if low == flag and i + 1 < len(args):
                return args[i + 1]
            if low.startswith(flag + '='):
                return arg[len(flag)+1:]
    return ''


def explicit_match(browser, profile, args):
    """True/False for explicit profile information, None if none is available."""
    kind = browser['kind']
    key = profile['key']
    if key == DEFAULT:
        return None
    if kind == 'chromium':
        val = arg_value(args, '--profile-directory')
        directory = arg_value(args, '--user-data-dir')
        if directory and browser.get('data_dir') and norm(directory) != norm(browser['data_dir']):
            return False
        return val.casefold() == key.casefold() if val else None
    if kind == 'opera_gx':
        val = arg_value(args, '--side-profile-name')
        return val.casefold() == key.casefold() if val else None
    if kind == 'firefox':
        path = arg_value(args, '--profile', '-profile')
        name = arg_value(args, '-p', '--p')
        expected = arg_value(profile.get('args', []), '--profile', '-profile')
        expected_name = arg_value(profile.get('args', []), '-p', '--p')
        if path:
            return norm(path) == norm(expected) if expected else os.path.basename(os.path.normpath(path)).casefold() == key.casefold()
        if name:
            return name.casefold() == (expected_name or profile.get('source_name', '')).casefold()
    return None


def chromium_id_match(browser, profile, appid):
    if browser['kind'] != 'chromium' or not appid or profile['key'] == DEFAULT:
        return False
    # Chromium's shell integration sanitizes the data/profile basenames to ASCII
    # letters, digits and periods. Match the complete suffix, not a display name.
    data = os.path.basename(os.path.normpath(browser.get('data_dir') or 'User Data'))
    suffix = re.sub(r'[^A-Za-z0-9.]', '', data + '.' + profile['key']).lower()
    if suffix and appid.lower().endswith('.' + suffix):
        return True
    # The initial profile in the standard directory has the browser's bare ID.
    # Restrict this shortcut to established IDs, not arbitrary shared IDs.
    if profile['key'].casefold() == 'default' and data.casefold() == 'user data':
        stem = os.path.basename(browser['exe']).lower()
        bases = {'chrome.exe': ('Chrome',), 'msedge.exe': ('MSEdge',),
                 'brave.exe': ('Brave', 'BraveSoftware.Brave-Browser'),
                 'vivaldi.exe': ('Vivaldi',), 'chromium.exe': ('Chromium',)}.get(stem, ())
        return any(re.fullmatch(re.escape(base) + r'(?:\.[A-Z0-9]{16,32})?', appid, re.I) for base in bases)
    return False


def window_key(w):
    return (w['hwnd'], w['pid'], w['exe'])


class WindowTracker:
    def __init__(self, native=None):
        self.native = native if native is not None else NativeWindows()
        self.lock = threading.RLock()
        self.observed = {}  # exact HWND+PID+path -> (browser name, profile key), in memory only

    def _match(self, browsers, windows):
        live = {window_key(w) for w in windows}
        self.observed = {k: v for k, v in self.observed.items() if k in live}
        result = {}
        firefox_observed = {}
        for ident, target in self.observed.items():
            firefox_observed.setdefault((ident[1], ident[2]), set()).add(target)
        for w in windows:
            identity = window_key(w)
            for b in browsers:
                if not same_exe(b['exe'], w['exe']):
                    continue
                profiles = [p for p in b['profiles'] if not p.get('dead')]
                specific = [p for p in profiles if p['key'] != DEFAULT]
                explicit = []
                for p in specific:
                    rel = explicit_match(b, p, w.get('relaunch', []))
                    # Firefox processes are profile-specific; Opera GX processes can be shared.
                    if rel is None and b['kind'] == 'firefox':
                        rel = explicit_match(b, p, w.get('process_args', []))
                    if rel is True or (rel is None and chromium_id_match(b, p, w.get('appid', ''))):
                        explicit.append(p['key'])
                matched = set(explicit) if len(explicit) == 1 else set()
                remembered = self.observed.get(identity)
                if not remembered and b['kind'] == 'firefox':
                    known = firefox_observed.get((w['pid'], w['exe']), set())
                    if len(known) == 1:
                        remembered = next(iter(known))
                if remembered and remembered[0] == b['name'] and any(p['key'] == remembered[1] for p in profiles):
                    record = next(p for p in profiles if p['key'] == remembered[1])
                    contradicts = explicit_match(b, record, w.get('relaunch', [])) is False
                    if b['kind'] == 'firefox':
                        contradicts = contradicts or explicit_match(b, record, w.get('process_args', [])) is False
                    if remembered[1] == DEFAULT or (not matched and not contradicts):
                        matched.add(remembered[1])
                # A launcher-only browser has no distinct profile to disambiguate.
                # For multi-profile browsers the synthetic Default card is not a real profile;
                # alias it to the actual Default only if that identity is known.
                if any(p['key'] == DEFAULT for p in profiles):
                    if not specific or (b['kind'] == 'chromium' and any(k.casefold() == 'default' for k in matched)):
                        matched.add(DEFAULT)
                for key in matched:
                    result.setdefault((b['name'], key), []).append(w)
        return result

    def scan(self, browsers):
        with self.lock:
            windows = self.native.list_windows(browsers)
            return windows, self._match(browsers, windows)

    def active(self, browsers):
        return [list(k) for k in self.scan(browsers)[1]]

    def launch_or_focus(self, browsers, browser, profile, spawn):
        """Returns 'focused', 'launched' or None. Serializes launches including tray/bulk."""
        with self.lock:
            before, matches = self.scan(browsers)
            target = (browser['name'], profile['key'])
            existing = matches.get(target, [])
            if existing:
                for w in existing:  # EnumWindows order is Z-order (frontmost first)
                    if self.native.focus(w):
                        return 'focused'
                # If the window disappeared during activation, launch normally.
                _, current = self.scan(browsers)
                if current.get(target):
                    return 'focus_blocked'
                before, matches = self.scan(browsers)
            if not spawn():
                return None
            old = {window_key(w) for w in before}
            # Some browsers send the command to an existing process. Wait for the
            # actual top-level window, never the short-lived launcher process.
            until = time.monotonic() + 7.0
            candidate = None
            while time.monotonic() < until:
                time.sleep(.16)
                windows, current = self.scan(browsers)
                if current.get(target):
                    break
                claimed = {window_key(w) for k, ws in current.items() if k != target for w in ws}
                new = [w for w in windows if same_exe(browser['exe'], w['exe']) and window_key(w) not in old
                       and (window_key(w) not in claimed or profile['key'] == DEFAULT)
                       and explicit_match(browser, profile, w.get('relaunch', [])) is not False
                       and (browser['kind'] != 'firefox' or explicit_match(browser, profile, w.get('process_args', [])) is not False)]
                # Give browser shell properties time to settle before using the
                # single-new-window fallback. Do not assign ambiguous windows.
                if len(new) == 1:
                    token = window_key(new[0])
                    if candidate == token:
                        self.observed[token] = target
                        break
                    candidate = token
                else:
                    candidate = None
            return 'launched'


class GUID(C.Structure):
    _fields_ = [('data', C.c_ubyte * 16)]

    @classmethod
    def make(cls, text):
        return cls((C.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le))


class PROPERTYKEY(C.Structure):
    _fields_ = [('fmtid', GUID), ('pid', W.DWORD)]


class PROPVARIANT(C.Structure):
    _fields_ = [('vt', C.c_ushort), ('reserved', C.c_ushort * 3), ('value', C.c_void_p * 2)]


class UNICODE_STRING(C.Structure):
    _fields_ = [('length', C.c_ushort), ('maximum', C.c_ushort), ('buffer', C.c_void_p)]


class NativeWindows:
    def __init__(self):
        self.u = C.WinDLL('user32', use_last_error=True)
        self.k = C.WinDLL('kernel32', use_last_error=True)
        self.s = C.WinDLL('shell32')
        self.o = C.WinDLL('ole32')
        self.n = C.WinDLL('ntdll')
        self.callback = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        def sig(dll, name, args, result):
            fn = getattr(dll, name)
            fn.argtypes, fn.restype = args, result
            return fn
        sig(self.u, 'EnumWindows', [self.callback, W.LPARAM], W.BOOL)
        sig(self.u, 'GetWindowThreadProcessId', [W.HWND, C.POINTER(W.DWORD)], W.DWORD)
        sig(self.u, 'IsWindowVisible', [W.HWND], W.BOOL)
        sig(self.u, 'IsWindow', [W.HWND], W.BOOL)
        sig(self.u, 'GetWindow', [W.HWND, W.UINT], W.HWND)
        sig(self.u, 'GetClassNameW', [W.HWND, W.LPWSTR, C.c_int], C.c_int)
        sig(self.u, 'GetForegroundWindow', [], W.HWND)
        sig(self.u, 'ShowWindowAsync', [W.HWND, C.c_int], W.BOOL)
        sig(self.u, 'SetForegroundWindow', [W.HWND], W.BOOL)
        sig(self.u, 'BringWindowToTop', [W.HWND], W.BOOL)
        sig(self.u, 'AttachThreadInput', [W.DWORD, W.DWORD, W.BOOL], W.BOOL)
        sig(self.k, 'GetCurrentThreadId', [], W.DWORD)
        sig(self.k, 'OpenProcess', [W.DWORD, W.BOOL, W.DWORD], W.HANDLE)
        sig(self.k, 'CloseHandle', [W.HANDLE], W.BOOL)
        sig(self.k, 'QueryFullProcessImageNameW', [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)], W.BOOL)
        sig(self.k, 'LocalFree', [C.c_void_p], C.c_void_p)
        sig(self.s, 'CommandLineToArgvW', [W.LPCWSTR, C.POINTER(C.c_int)], C.POINTER(W.LPWSTR))
        sig(self.s, 'SHGetPropertyStoreForWindow', [W.HWND, C.POINTER(GUID), C.POINTER(C.c_void_p)], C.c_long)
        sig(self.o, 'CoInitializeEx', [C.c_void_p, W.DWORD], C.c_long)
        sig(self.o, 'CoUninitialize', [], None)
        sig(self.o, 'PropVariantClear', [C.POINTER(PROPVARIANT)], C.c_long)
        sig(self.n, 'NtQueryInformationProcess', [W.HANDLE, W.ULONG, C.c_void_p, W.ULONG, C.POINTER(W.ULONG)], C.c_long)
        self.iid = GUID.make('886d8eeb-8cf2-4446-8d02-cdba1dbdcf99')
        self.fmtid = GUID.make('9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3')

    def _argv(self, line):
        if not line:
            return []
        n = C.c_int()
        ptr = self.s.CommandLineToArgvW(line, C.byref(n))
        if not ptr:
            return []
        try:
            return [ptr[i] for i in range(n.value)]
        finally:
            self.k.LocalFree(C.cast(ptr, C.c_void_p))

    def _props(self, hwnd):
        ptr = C.c_void_p()
        if self.s.SHGetPropertyStoreForWindow(hwnd, C.byref(self.iid), C.byref(ptr)) < 0 or not ptr.value:
            return '', []
        table = C.cast(ptr, C.POINTER(C.POINTER(C.c_void_p))).contents
        release = C.WINFUNCTYPE(W.ULONG, C.c_void_p)(table[2])
        get = C.WINFUNCTYPE(C.c_long, C.c_void_p, C.POINTER(PROPERTYKEY), C.POINTER(PROPVARIANT))(table[5])
        def read(pid):
            key, value = PROPERTYKEY(self.fmtid, pid), PROPVARIANT()
            try:
                if get(ptr, C.byref(key), C.byref(value)) >= 0 and value.vt == 31 and value.value[0]:
                    return C.wstring_at(value.value[0])
                return ''
            finally:
                self.o.PropVariantClear(C.byref(value))
        try:
            return read(5), self._argv(read(2))  # AppUserModel.ID, RelaunchCommand
        finally:
            release(ptr)

    def _process(self, pid, browsers):
        handle = self.k.OpenProcess(0x1000, False, pid)
        if not handle:
            return '', []
        try:
            buf, size = C.create_unicode_buffer(32768), W.DWORD(32768)
            if not self.k.QueryFullProcessImageNameW(handle, 0, buf, C.byref(size)):
                return '', []
            exe = norm(buf.value)
            firefox = any(b['kind'] == 'firefox' and same_exe(b['exe'], exe) for b in browsers)
            if not firefox:
                return exe, []
            size = W.ULONG()
            self.n.NtQueryInformationProcess(handle, 60, None, 0, C.byref(size))
            if not (C.sizeof(UNICODE_STRING) <= size.value <= 1024 * 1024):
                return exe, []
            data = C.create_string_buffer(size.value)
            if self.n.NtQueryInformationProcess(handle, 60, data, size, C.byref(size)) < 0:
                return exe, []
            us = UNICODE_STRING.from_buffer(data)
            start = C.addressof(data)
            if not us.buffer or not (start <= us.buffer and us.buffer + us.length <= start + C.sizeof(data)):
                return exe, []
            return exe, self._argv(C.wstring_at(us.buffer, us.length // 2))
        finally:
            self.k.CloseHandle(handle)

    def list_windows(self, browsers):
        if not browsers:
            return []
        windows, processes = [], {}
        initialized = self.o.CoInitializeEx(None, 2)
        def visit(hwnd, _):
            try:
                if not self.u.IsWindowVisible(hwnd) or self.u.GetWindow(hwnd, 4):  # GW_OWNER
                    return True
                cls = C.create_unicode_buffer(256)
                self.u.GetClassNameW(hwnd, cls, len(cls))
                if cls.value not in ('Chrome_WidgetWin_1', 'MozillaWindowClass', 'OperaWindowClass'):
                    return True
                pid = W.DWORD()
                self.u.GetWindowThreadProcessId(hwnd, C.byref(pid))
                if pid.value not in processes:
                    processes[pid.value] = self._process(pid.value, browsers)
                exe, args = processes[pid.value]
                if not any(same_exe(b['exe'], exe) for b in browsers):
                    return True
                appid, relaunch = self._props(hwnd)
                windows.append({'hwnd': int(hwnd), 'pid': pid.value, 'exe': exe, 'appid': appid,
                                'relaunch': relaunch, 'process_args': args})
            except Exception:
                # A browser may close during enumeration. Skip that window only.
                pass
            return True
        try:
            self.u.EnumWindows(self.callback(visit), 0)
        finally:
            if initialized >= 0:
                self.o.CoUninitialize()
        return windows

    def focus(self, window):
        hwnd = window['hwnd']
        pid = W.DWORD()
        if not self.u.IsWindow(hwnd) or not self.u.GetWindowThreadProcessId(hwnd, C.byref(pid)) or pid.value != window['pid']:
            return False
        self.u.ShowWindowAsync(hwnd, 3)  # SW_MAXIMIZE (also restores a minimized window)
        self.u.SetForegroundWindow(hwnd)
        for _ in range(3):
            if self.u.GetForegroundWindow() == hwnd:
                return True
            time.sleep(.04)
            self.u.SetForegroundWindow(hwnd)
        fg = self.u.GetForegroundWindow()
        tid = self.u.GetWindowThreadProcessId(fg, None) if fg else 0
        own = self.k.GetCurrentThreadId()
        attached = bool(tid and tid != own and self.u.AttachThreadInput(own, tid, True))
        try:
            self.u.BringWindowToTop(hwnd)
            self.u.SetForegroundWindow(hwnd)
            time.sleep(.05)
            return self.u.GetForegroundWindow() == hwnd
        finally:
            if attached:
                self.u.AttachThreadInput(own, tid, False)
