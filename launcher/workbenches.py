"""Windows 桌面工作台。只有检测和系统选择器能引入新路径。"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
import tempfile
import threading

from . import settings


# 显示名、安装目录、实际桌面程序、开始菜单名称。不要搜索 PATH 或运行候选。
_APPS = (
    ("OpenCode Desktop", "OpenCode", "opencode-desktop.exe", "OpenCode"),
    ("Visual Studio Code", "Microsoft VS Code", "Code.exe", "Visual Studio Code"),
    ("Visual Studio Code Insiders", "Microsoft VS Code Insiders", "Code - Insiders.exe", "Visual Studio Code Insiders"),
    ("Cursor", "Cursor", "Cursor.exe", "Cursor"),
    ("Windsurf", "Windsurf", "Windsurf.exe", "Windsurf"),
    ("VSCodium", "VSCodium", "VSCodium.exe", "VSCodium"),
    ("Zed", "Zed", "Zed.exe", "Zed"),
)
_PICK_LOCK = threading.Lock()
_MAX_BYTES = 1024 * 1024
_FIELDS = {"scan": set(), "pick": set(), "rename": {"id", "name"}, "remove": {"id"},
           "default": {"id"}, "auto": {"enabled"}, "open": {"id"}}


class _Failure(OSError):
    """可直接显示的错误；底层异常可能包含文件系统路径。"""


def _key(path: str) -> str:
    return hashlib.sha256(os.path.normcase(path).encode()).hexdigest()[:32]


def _absolute(raw: str) -> Path:
    """不访问文件系统，排除 UNC、设备、流和命令行片段。"""
    if not isinstance(raw, str) or not re.match(r"^[a-zA-Z]:[\\/]", raw) or len(raw) > 32767:
        raise ValueError
    path = Path(raw)
    if (re.search(r'[<>:"|?*\x00-\x1f\ud800-\udfff]', raw[2:]) or len(path.parts) < 2
            or any(part.endswith((".", " ")) for part in path.parts[1:])
            or (os.path.isreserved(raw) if hasattr(os.path, 'isreserved') else path.is_reserved())):
        raise ValueError
    return path


def _local_file(raw: str) -> Path:
    # 在 stat/resolve 前排除映射网络盘。逐层拒绝重解析点，防止父目录联接重定向。
    path = _absolute(raw)
    if ct.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3):
        raise ValueError
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
    if not stat.S_ISREG(info.st_mode):
        raise ValueError
    return path.resolve(strict=True)


def _gui_image(stream) -> bool:
    """检查 x86/x64 PE 可执行映像、可选头和 Windows GUI 子系统，不加载映像。"""
    dos = stream.read(64)
    if len(dos) != 64 or dos[:2] != b'MZ':
        return False
    offset = struct.unpack_from('<I', dos, 60)[0]
    if offset < 64 or offset > 1024 * 1024:
        return False
    stream.seek(offset)
    header = stream.read(94)
    if len(header) < 94 or header[:4] != b'PE\0\0':
        return False
    machine, sections, size, flags, magic, subsystem = struct.unpack_from('<HH12xHHH66xH', header, 4)
    return (0 < sections <= 96 and size >= 70 and flags & 0x2002 == 2 and subsystem == 2
            and (machine, magic) in ((0x8664, 0x20b), (0x14c, 0x10b))
            and offset + 24 + size + sections * 40 <= stream.seek(0, os.SEEK_END))


def _desktop(raw: str) -> Path | None:
    try:
        if not isinstance(raw, str) or Path(raw).suffix.lower() != '.exe':
            return None
        path = _local_file(raw)
        if path.suffix.lower() != '.exe' or path.name.lower() in ('opencode.exe', 'opencode-cli.exe'):
            return None
        with path.open('rb') as stream:
            return path if _gui_image(stream) else None
    except (OSError, ValueError, RuntimeError):
        return None


def _shortcut(path: Path) -> str:
    """只读 MS-SHLLINK 的本地 LinkInfo。拒绝参数、提权、环境展开和网络目标。

    不经 Shell 解析、搜索失效链接、访问图标或执行任何快捷方式。
    """
    try:
        with _local_file(str(path)).open('rb') as stream:
            data = stream.read(65536)
        if data[:20] != bytes.fromhex('4c000000 01140200 00000000 c0000000 00000046'):
            return ''
        flags = struct.unpack_from('<I', data, 20)[0]
        if not flags & 2 or flags & (0x20 | 0x100 | 0x200 | 0x1000 | 0x2000):
            return ''
        start = 76
        if flags & 1:  # LinkTargetIDList
            start += 2 + struct.unpack_from('<H', data, start)[0]
        length, header, kind, _, ansi, _, suffix = struct.unpack_from('<7I', data, start)
        if kind != 1 or not 28 <= header <= length <= len(data) - start:
            return ''
        info = data[start:start + length]
        if not header <= suffix < length or info[suffix]:
            return ''  # 仅接受 LocalBasePath 已含完整路径的本地链接
        wide = struct.unpack_from('<I', info, 28)[0] if header >= 36 else 0
        if wide:
            if not header <= wide < length:
                return ''
            for end in range(wide, length - 1, 2):
                if info[end:end + 2] == b'\0\0':
                    return info[wide:end].decode('utf-16-le')
            return ''
        if header <= ansi < length:
            return info[ansi:info.index(b'\0', ansi)].decode('mbcs')
    except (ValueError, OSError, struct.error, RuntimeError):
        pass
    return ''


def _candidates(folder: str, exe: str, menu: str):
    for key in ('LOCALAPPDATA', 'ProgramFiles', 'ProgramFiles(x86)'):
        root = os.environ.get(key)
        if root:
            yield str(Path(root) / folder / exe)
            if key == 'LOCALAPPDATA':
                yield str(Path(root) / 'Programs' / folder / exe)
    for key in ('APPDATA', 'ProgramData'):
        root = os.environ.get(key)
        if root:
            programs = Path(root) / 'Microsoft/Windows/Start Menu/Programs'
            for name in ((menu, 'OpenCode Desktop') if menu == 'OpenCode' else (menu,)):
                for parent in (programs, programs / menu):
                    yield _shortcut(parent / (name + '.lnk'))


def _discover() -> list[tuple[str, str]]:
    found = {}
    for name, folder, exe, menu in _APPS:
        for raw in _candidates(folder, exe, menu):
            if Path(raw).name.lower() != exe.lower():
                continue
            path = _desktop(raw)
            if path and path.name.lower() == exe.lower():
                found.setdefault(path, (name, str(path)))
    return list(found.values())


class _OpenFileName(ct.Structure):
    _fields_ = [
        ('lStructSize', wt.DWORD), ('hwndOwner', wt.HWND), ('hInstance', wt.HINSTANCE),
        ('lpstrFilter', wt.LPCWSTR), ('lpstrCustomFilter', wt.LPWSTR), ('nMaxCustFilter', wt.DWORD),
        ('nFilterIndex', wt.DWORD), ('lpstrFile', ct.POINTER(ct.c_wchar)), ('nMaxFile', wt.DWORD),
        ('lpstrFileTitle', wt.LPWSTR), ('nMaxFileTitle', wt.DWORD), ('lpstrInitialDir', wt.LPCWSTR),
        ('lpstrTitle', wt.LPCWSTR), ('Flags', wt.DWORD), ('nFileOffset', wt.WORD),
        ('nFileExtension', wt.WORD), ('lpstrDefExt', wt.LPCWSTR), ('lCustData', wt.LPARAM),
        ('lpfnHook', wt.LPVOID), ('lpTemplateName', wt.LPCWSTR), ('pvReserved', wt.LPVOID),
        ('dwReserved', wt.DWORD), ('FlagsEx', wt.DWORD),
    ]


def _pick() -> str:
    buf = ct.create_unicode_buffer(32768)
    ofn = _OpenFileName(lStructSize=ct.sizeof(_OpenFileName), lpstrFile=buf, nMaxFile=len(buf),
                        lpstrTitle='选择工作台桌面程序', lpstrFilter='应用程序 (*.exe)\0*.exe\0\0',
                        nFilterIndex=1, lpstrDefExt='exe',
                        # Explorer, 单文件、路径必须存在，不改目录、不跟随快捷方式、不加到最近使用
                        Flags=0x80000 | 0x1000 | 0x800 | 0x4 | 0x8 | 0x100000 | 0x2000000)
    dialog = ct.windll.comdlg32
    if dialog.GetOpenFileNameW(ct.byref(ofn)):
        return buf.value
    if dialog.CommDlgExtendedError():
        raise _Failure('无法打开工作台选择器')
    return ''


# 只继承桌面应用需要的 Windows 用户和系统目录等。不要将启动器、引擎、
# Python、模型仓库或第三方服务的变量/凭据转交工作台。
_ENV = frozenset('''SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC PATHEXT TEMP TMP OS
    USERPROFILE HOMEDRIVE HOMEPATH USERNAME USERDOMAIN COMPUTERNAME APPDATA LOCALAPPDATA
    ALLUSERSPROFILE PROGRAMDATA PUBLIC PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432
    COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) COMMONPROGRAMW6432 PROCESSOR_ARCHITECTURE
    NUMBER_OF_PROCESSORS'''.split())


def _launch(path: str) -> None:
    env = {k: os.environ[k] for k in _ENV if k in os.environ}
    exclude = {os.path.normcase(os.path.normpath(p)) for p in
               (getattr(sys, '_MEIPASS', ''), os.environ.get('BASALT_FIX_DIR', ''))}
    env['PATH'] = os.pathsep.join(p for p in os.environ.get('PATH', '').split(os.pathsep)
                                  if p and os.path.normcase(os.path.normpath(p.strip('"'))) not in exclude)
    subprocess.Popen([path], executable=path, cwd=str(Path(path).parent), env=env,
                     shell=False, close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class _Blob(ct.Structure):
    _fields_ = [('size', wt.DWORD), ('data', ct.c_void_p)]

    @classmethod
    def wrap(cls, data: bytes):
        return cls(len(data), ct.cast(ct.c_char_p(data), ct.c_void_p))


def _dpapi(data: bytes, purpose: str, *, protect: bool) -> bytes:
    """当前用户的 Windows DPAPI，并绑定本地数据目录、操作和登记 ID。"""
    folder = settings.DATA_DIR.stat()
    context = f'Basalt/workbenches/1:{folder.st_dev}:{folder.st_ino}:{purpose}'
    source, entropy, output = _Blob.wrap(data), _Blob.wrap(context.encode()), _Blob()
    crypt = ct.windll.crypt32
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    # CRYPTPROTECT_UI_FORBIDDEN；不使用机器范围的共享密钥。
    if not fn(ct.byref(source), None, ct.byref(entropy), None, None, 1, ct.byref(output)):
        if not protect:
            return b''  # 其他机器、目录或用户的清单必须重新检测或手选
        raise OSError
    try:
        return ct.string_at(output.data, output.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(output.data))


def _stamp(path: Path) -> bytes:
    s = path.stat()
    return hashlib.sha256(f'{s.st_dev}:{s.st_ino}:{s.st_size}:{s.st_mtime_ns}'.encode()).digest()


def _digest(stream) -> bytes:
    sha = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        sha.update(block)
    return sha.digest()


@contextmanager
def _read_exclusive(path: Path):
    """校验到 CreateProcess 期间只共享读，防止校验后原地写入或替换文件。"""
    import msvcrt

    kernel = ct.WinDLL('kernel32')
    create = kernel.CreateFileW
    create.restype = wt.HANDLE
    # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT
    handle = create(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    if handle == ct.c_void_p(-1).value:
        raise OSError
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDONLY)
    except OSError:
        kernel.CloseHandle(wt.HANDLE(handle))
        raise
    with os.fdopen(fd, 'rb') as stream:
        yield stream


def _name(value: str) -> str:
    name = value.strip() if isinstance(value, str) else ''
    if not 1 <= len(name) <= 80 or re.search(r'[\x00-\x1f\x7f\ud800-\udfff]', name):
        raise ValueError('请输入 1–80 个字符的工作台名称')
    return name


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _read(file: Path) -> dict:
    try:
        info = file.lstat()
    except FileNotFoundError:
        return dict(version=1, items=[], default_id='', consent='')
    if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError
    with file.open('rb') as stream:
        data = stream.read(_MAX_BYTES + 1)
    try:
        if len(data) > _MAX_BYTES:
            raise ValueError
        db = json.loads(data.decode('utf-8-sig'), object_pairs_hook=_unique)
        if (not isinstance(db, dict) or db.keys() != {'version', 'items', 'default_id', 'consent'}
                or type(db['version']) is not int or db['version'] != 1
                or not isinstance(db['items'], list) or len(db['items']) > 256
                or not re.fullmatch(r'(?:[0-9a-f]{2}){0,4096}', db['consent'])):
            raise ValueError
        ids = set()
        for row in db['items']:
            if (not isinstance(row, dict) or row.keys() != {'id', 'path', 'name', 'source', 'proof'}
                    or _absolute(row['path']).suffix.lower() != '.exe'
                    or row['id'] != _key(row['path']) or row['id'] in ids
                    or row['name'] != _name(row['name']) or row['source'] not in ('custom', 'detected')
                    or not re.fullmatch(r'(?:[0-9a-f]{2}){1,4096}', row['proof'])):
                raise ValueError
            ids.add(row['id'])
        if db['default_id'] != '' and db['default_id'] not in ids:
            raise ValueError
        return db
    except (ValueError, TypeError, RecursionError):
        raise _Failure('工作台登记文件损坏，请先备份并检查 workbenches.json') from None


def _save(file: Path, db: dict) -> None:
    data = (json.dumps(db, ensure_ascii=False, indent=2) + '\n').encode()
    if len(data) > _MAX_BYTES or len(db['items']) > 256:
        raise ValueError('工作台清单过大，请先移除不需要的登记')
    tmp = tempfile.NamedTemporaryFile(dir=file.parent, prefix='workbenches-', suffix='.tmp', delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, file)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


@contextmanager
def _locked():
    """同一目录的线程与启动器进程串行读改写；只读和取消均无需创建锁文件。"""
    file = settings.DATA_DIR / 'workbenches.json'
    kernel = ct.WinDLL('kernel32')
    kernel.CreateMutexW.restype = wt.HANDLE
    name = 'Global\\BasaltLauncher.Workbenches.' + _key(str(file.parent.resolve()))
    mutex = wt.HANDLE(kernel.CreateMutexW(None, False, name))
    if not mutex:
        raise _Failure('无法锁定工作台清单')
    try:
        if kernel.WaitForSingleObject(mutex, 15000) not in (0, 0x80):  # 包括上个进程意外退出
            raise _Failure('工作台清单正忙，请稍后重试')
        try:
            yield file
        finally:
            kernel.ReleaseMutex(mutex)
    finally:
        kernel.CloseHandle(mutex)


class _Registry:
    """一次持锁操作的快照。列表仅核对登记和文件属性，打开时复核完整内容。"""

    def __init__(self, db: dict):
        self.items = {row['id']: row for row in db['items']}
        self.ready = {}
        for key, row in self.items.items():
            claim = _dpapi(bytes.fromhex(row['proof']), 'app:' + key, protect=False)
            if len(claim) != 64:
                continue
            path = _desktop(row['path'])
            try:
                if path and _key(str(path)) == key and claim[:32] == _stamp(path):
                    self.ready[key] = claim
            except OSError:
                continue  # 卸载或更新中的单项不应阻断其他程序
        # 保留登记偏好。临时离线时仍可取消默认，其他操作也不会抹掉授权。
        self.default = db['default_id']
        self.consent = db['consent']

    def _confirmation(self) -> bytes:
        # 授权对应本次登记；同路径重装后旧的授权不能沿用。
        return hashlib.sha256(bytes.fromhex(self.items[self.default]['proof'])).digest()

    def auto_target(self) -> str:
        if self.default not in self.ready or not self.consent:
            return ''
        current = _dpapi(bytes.fromhex(self.consent), 'auto:' + self.default, protect=False)
        return self.default if current == self._confirmation() else ''

    def public(self) -> dict:
        items = [dict(id=k, name=v['name'], path=v['path'], source=v['source'], available=k in self.ready)
                 for k, v in self.items.items()]
        return dict(ok=True, items=items, default_id=self.default, auto_open=bool(self.auto_target()))

    def register(self, raw: str, detected_name: str = '') -> None:
        path = _desktop(raw)
        if not path:
            if detected_name:
                return
            raise ValueError('请选择有效的本机 Windows 桌面程序（.exe）')
        key = _key(str(path))
        try:
            with _read_exclusive(path) as stream:
                claim = _stamp(path) + _digest(stream)
        except OSError:
            if detected_name:
                return  # 更新器可能在发现、登记之间独占或删除了候选
            raise
        if self.ready.get(key) == claim:
            return
        old = self.items.get(key)
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        proof = _dpapi(claim, 'app:' + key, protect=True).hex()
        name = old['name'] if old else _name(detected_name or path.stem[:80])
        source = old['source'] if old else ('detected' if detected_name else 'custom')
        self.items[key] = dict(id=key, path=str(path), name=name, source=source, proof=proof)
        self.ready[key] = claim

    def launch(self, key: str) -> bool:
        if key not in self.ready:
            return False
        path = Path(self.items[key]['path'])
        with _read_exclusive(path) as stream:
            if _desktop(str(path)) != path or _stamp(path) + _digest(stream) != self.ready[key]:
                return False
            _launch(str(path))
        return True

    def change(self, action: str, body: dict) -> None:
        key = body.get('id', '')
        if key and key not in self.items:
            raise ValueError('工作台未登记，请刷新清单')
        if action == 'rename':
            self.items[key] = dict(self.items[key], name=_name(body['name']))
        elif action == 'remove':
            del self.items[key]
            if self.default == key:
                self.default = self.consent = ''
        elif action == 'default':
            if key and key not in self.ready:
                raise ValueError('请指定可用的工作台')
            if key != self.default:
                self.default, self.consent = key, ''
        elif action == 'auto':
            if not body['enabled']:
                self.consent = ''
            elif self.default not in self.ready:
                raise ValueError('请先指定可用的默认工作台')
            elif not self.auto_target():
                self.consent = _dpapi(self._confirmation(), 'auto:' + self.default, protect=True).hex()
        elif action == 'open' and not self.launch(key):
            raise ValueError('工作台不可用或程序已更改，请重新检测或选择')


@contextmanager
def _safe_io():
    if os.name != 'nt':
        raise _Failure('工作台仅支持 Windows')
    try:
        yield
    except _Failure:
        raise
    except (OSError, subprocess.SubprocessError, ct.ArgumentError):
        raise OSError('工作台操作失败，请检查本机程序和目录权限') from None


def snapshot() -> dict:
    with _safe_io(), _locked() as file:
        return _Registry(_read(file)).public()


def apply(action: str, body: dict) -> dict:
    if (not isinstance(action, str) or action not in _FIELDS or not isinstance(body, dict)
            or body.keys() != _FIELDS[action]
            or ('enabled' in body and type(body['enabled']) is not bool)
            or ('id' in body and (not isinstance(body['id'], str) or (not body['id'] and action != 'default')))):
        raise ValueError('工作台操作参数无效')
    with _safe_io():
        # 不持清单锁等待原生窗口；确认后必须重读期间发生的更改。
        if action == 'pick':
            if not _PICK_LOCK.acquire(blocking=False):
                raise ValueError('请选择或关闭已有的工作台选择窗口')
            try:
                selected = _pick()
            finally:
                _PICK_LOCK.release()
            if selected == '':
                return dict(snapshot(), cancelled=True)
        elif action == 'scan':
            found = _discover()
        with _locked() as file:
            db = _read(file)
            registry = _Registry(db)
            if action == 'pick':
                registry.register(selected)
            elif action == 'scan':
                for name, raw in found:
                    registry.register(raw, name)
            else:
                registry.change(action, body)
            if action != 'open':
                updated = dict(version=1, items=list(registry.items.values()), default_id=registry.default,
                               consent=registry.consent)
                if updated != db:
                    _save(file, updated)
            return registry.public()


def auto_target() -> str:
    with _safe_io(), _locked() as file:
        return _Registry(_read(file)).auto_target()


def open_if_enabled(expected_id: str) -> bool:
    if not isinstance(expected_id, str) or not expected_id:
        return False
    with _safe_io(), _locked() as file:
        registry = _Registry(_read(file))
        return registry.auto_target() == expected_id and registry.launch(expected_id)
