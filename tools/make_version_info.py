"""从 launcher.__version__ 生成 PyInstaller 的版本资源文件。"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from launcher import __version__  # noqa: E402


def render_version_info(version: str) -> str:
    # Windows 的固定版本字段是四个 WORD，不能截断修订号或静默补零。
    parts = version.split(".")
    if len(parts) != 4 or any(
        not re.fullmatch(r"0|[1-9][0-9]{0,4}", part) or int(part) > 65535 for part in parts
    ):
        raise ValueError("launcher.__version__ must contain four integers in 0..65535")
    quad = ", ".join(parts)
    return f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers=({quad}), prodvers=({quad}), mask=0x3f, flags=0x0,
                    OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Hjialiang'),
      StringStruct('FileDescription', 'Basalt Launcher'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('InternalName', 'BasaltLauncher'),
      StringStruct('LegalCopyright', 'Apache-2.0'),
      StringStruct('OriginalFilename', 'BasaltLauncher.exe'),
      StringStruct('ProductName', 'Basalt Launcher'),
      StringStruct('ProductVersion', '{version}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


if __name__ == "__main__":
    out = ROOT / ".version_info.txt"
    out.write_text(render_version_info(__version__), encoding="utf-8")
    print(out)
