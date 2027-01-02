"""离线检查版本、发布路径和打包行为：python -B tools/test_version_sync.py"""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from launcher import __version__ as VERSION
from tools.make_version_info import render_version_info

EXE = "BasaltLauncher.exe"
INNER = "BasaltLauncher-Ada/BasaltLauncher-Ada.exe"
SUMS = "SHA256SUMS.txt"
DEFAULT_TAG = f"v{VERSION}-ada.2"
SHELL = shutil.which("pwsh") or shutil.which("powershell")


def read(name):
    return (ROOT / name).read_text(encoding="utf-8-sig")


class VersionSync(unittest.TestCase):
    def test_windows_resource(self):
        generated = render_version_info(VERSION)
        quad = tuple(map(int, VERSION.split(".")))
        for field in ("filevers", "prodvers"):
            self.assertIn(f"{field}={quad}", generated)
        for field in ("FileVersion", "ProductVersion"):
            self.assertIn(f"StringStruct('{field}', '{VERSION}')", generated)
        # The resource is gitignored and absent on a clean checkout before build.ps1.
        if (ROOT / ".version_info.txt").exists():
            self.assertEqual(read(".version_info.txt"), generated)

    def test_no_silent_version_truncation(self):
        for invalid in ("1.2.3", "1.2.3.4.5", "1.2.3.4-ada.1", "1.2.3.65536"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                render_version_info(invalid)

    def test_readmes(self):
        for name, label in (("README.md", "本地修改版"), ("README.en.md", "Local build")):
            with self.subTest(name=name):
                text = read(name)
                self.assertIn(f"**{label} {VERSION}**", text)
                self.assertIn(f"/badge/version-{VERSION}-", text)
                self.assertIn(INNER.replace("/", "\\"), text)
                self.assertIn(f"../../releases/tag/{DEFAULT_TAG}", text)
                self.assertIn(f"BasaltLauncher-Ada-{DEFAULT_TAG}-windows-x64.zip", text)
                self.assertIn(r"Get-FileHash .\BasaltLauncher-Ada.exe -Algorithm SHA256", text)
                self.assertEqual(set(re.findall(r"\bv[\d.]+-ada\.\d+", text)), {DEFAULT_TAG})

    def test_winget(self):
        manifest = read("packaging/winget/Hjialiang.BasaltLauncher.yaml")
        self.assertIn(f"PackageVersion: {VERSION}\n", manifest)
        self.assertIn("RelativeFilePath: " + INNER.replace("/", "\\"), manifest)
        if re.search(r"(?m)^ +Installer(?:Url|Sha256): *$", manifest):
            self.assertIn("待正式公开 Release", manifest)
            for field in ("InstallerUrl", "InstallerSha256"):
                self.assertRegex(manifest, rf"(?m)^ +{field}: *$")
        else:
            self.assertIn(f"/BasaltLauncher-Ada-v{VERSION}", manifest)
            self.assertRegex(manifest, r"(?m)^ +InstallerSha256: [a-fA-F0-9]{64}$")

    def test_workflow_uses_only_this_build(self):
        workflow = read(".github/workflows/release.yml")
        self.assertIn("run: ./tools/build.ps1", workflow)
        self.assertIn("id: package", workflow)
        self.assertIn("$env:GITHUB_REF_TYPE -eq 'tag'", workflow)
        self.assertIn("$env:GITHUB_REF_NAME", workflow)
        self.assertIn("./tools/package.ps1 -Exe dist/BasaltLauncher.exe -Tag $tag", workflow)
        self.assertIn('"zip=$(Split-Path -Leaf $zip)" >> $env:GITHUB_OUTPUT', workflow)
        guard = "hashFiles(format('release/{0}', steps.package.outputs.zip)) == ''"
        self.assertIn("if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/') && "
                      + guard + "\n", workflow)
        self.assertIn("fail_on_unmatched_files: true", workflow)
        # A checked-in snapshot can suppress publication, never supply CI artifacts.
        self.assertNotIn("release/", workflow.replace(guard, "", 1))
        self.assertNotIn("checksums.ps1", workflow)  # Scans all files from previous builds too.
        # Read the three literal YAML lists without requiring a YAML package.
        expected = [f"dist/{EXE}", "dist/${{ steps.package.outputs.zip }}", f"dist/{SUMS}"]
        for key in ("subject-path", "path", "files"):
            with self.subTest(key=key):
                block = re.search(rf"(?m)^( +){key}: \|\n((?:\1  .+\n)+)", workflow)
                self.assertIsNotNone(block)
                self.assertCountEqual([line.strip() for line in block[2].splitlines()], expected)


@unittest.skipUnless(SHELL, "PowerShell required for the synthetic packaging tests")
class PortablePackage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        (self.folder / EXE).write_bytes(b"synthetic launcher fixture, not executable")

    def package(self, tag="", file_version=VERSION, product_version=VERSION):
        # Supply only the Windows version metadata. All ZIP and hash operations are real.
        command = r"""
        $ErrorActionPreference = 'Stop'
        function Get-Item([string]$LiteralPath) {
            $file = Microsoft.PowerShell.Management\Get-Item -LiteralPath $LiteralPath
            [pscustomobject]@{
                FullName = $file.FullName
                VersionInfo = @{
                    FileVersion = $env:TEST_FILE_VERSION
                    ProductVersion = $env:TEST_PRODUCT_VERSION
                }
            }
        }
        $zip = & $env:TEST_SCRIPT -Exe 'BasaltLauncher.exe' -OutDir . -Tag $env:TEST_TAG
        "zip=$(Split-Path -Leaf $zip)"
        """
        env = dict(os.environ, TEST_SCRIPT=str(ROOT / "tools/package.ps1"), TEST_TAG=tag,
                   TEST_FILE_VERSION=file_version, TEST_PRODUCT_VERSION=product_version)
        args = [SHELL, "-NoProfile", "-NonInteractive"]
        if os.name == "nt" and Path(SHELL).name.lower() == "powershell.exe":
            # Use Windows PowerShell's own modules even when called from PowerShell 7.
            env.pop("PSMODULEPATH", None)
            args.extend(["-ExecutionPolicy", "RemoteSigned"])
        return subprocess.run([*args, "-Command", command],
                              cwd=self.folder, env=env, capture_output=True, text=True,
                              errors="replace", timeout=30)

    def test_portable_zip_and_exact_checksums(self):
        (self.folder / "previous.zip").write_bytes(b"old package")
        (self.folder / SUMS).write_text("obsolete", encoding="ascii")
        for tag in ("", f"v{VERSION}", f"v{VERSION}-ada.23"):
            with self.subTest(tag=tag):
                result = self.package(tag)
                self.assertEqual(result.returncode, 0, result.stderr)
                name = f"BasaltLauncher-Ada-{tag or DEFAULT_TAG}-windows-x64.zip"
                self.assertIn(f"zip={name}", result.stdout.splitlines())
                with zipfile.ZipFile(self.folder / name) as archive:
                    self.assertCountEqual(archive.namelist(), [
                        INNER, "BasaltLauncher-Ada/data/", "BasaltLauncher-Ada/engines/",
                    ])
                    self.assertEqual(archive.read(INNER), (self.folder / EXE).read_bytes())
                lines = (self.folder / SUMS).read_text(encoding="ascii").splitlines()
                self.assertEqual(len(lines), 2)
                for filename in (EXE, name):
                    digest = hashlib.sha256((self.folder / filename).read_bytes()).hexdigest()
                    self.assertTrue(f"{digest}  {filename}" in lines, filename)
                self.assertFalse(list(self.folder.glob("*.tmp")))

    def test_reject_wrong_tag_or_stale_binary(self):
        for options, reason in (
            ({"tag": f"v{VERSION}.1"}, "Expected tag"),
            ({"file_version": "0.0.0.0"}, "EXE version differs"),
            ({"product_version": "0.0.0.0"}, "EXE version differs"),
        ):
            with self.subTest(**options):
                result = self.package(**options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertFalse(list(self.folder.glob("*.zip")))
                self.assertFalse((self.folder / SUMS).exists())


if __name__ == "__main__":
    unittest.main()
