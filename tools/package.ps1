# Package one Windows build, its portable Ada ZIP and SHA256SUMS.txt.
#
#   powershell -ExecutionPolicy Bypass -File tools\package.ps1
#   ./tools/package.ps1 -Exe dist/BasaltLauncher.exe -Tag $env:GITHUB_REF_NAME
param(
    [string]$Exe = "",
    [string]$OutDir = "",
    [string]$Version = "",
    [ValidatePattern('^[a-z0-9][a-z0-9_-]*\z')]
    [string]$Platform = "windows-x64",
    [string]$Tag = ""
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (-not $Exe) { $Exe = Join-Path $repo 'dist\BasaltLauncher.exe' }
if (-not $OutDir) { $OutDir = Join-Path $repo 'dist' }

$init = Join-Path $repo 'launcher\__init__.py'
$pattern = '^__version__\s*=\s*["'']([0-9]+(?:\.[0-9]+){3})["'']\s*(?:#.*)?$'
$source = @(Select-String -LiteralPath $init -CaseSensitive -Pattern $pattern)
if ($source.Count -ne 1) { throw 'Expected one four-part launcher version' }
$sourceVersion = $source[0].Matches[0].Groups[1].Value
if ($Version -and $Version -cne $sourceVersion) { throw 'Version differs from launcher.__version__' }
$Version = $sourceVersion
if (-not $Tag) { $Tag = "v$Version-ada.2" }
if ($Tag -cnotmatch ('^v' + [regex]::Escape($Version) + '(-ada\.[1-9][0-9]*)?\z')) {
    throw "Expected tag v$Version or v$Version-ada.<revision>"
}

$build = Get-Item -LiteralPath $Exe
if ($build.VersionInfo.FileVersion -cne $Version -or $build.VersionInfo.ProductVersion -cne $Version) {
    throw "EXE version differs from launcher.__version__ ($Version); rebuild before packaging"
}
$OutDir = (New-Item -ItemType Directory -Path $OutDir -Force).FullName
$standalone = Join-Path $OutDir 'BasaltLauncher.exe'
if ($build.FullName -ne $standalone) { Copy-Item -LiteralPath $build.FullName -Destination $standalone }

# Write only the intended entries, without walking a shared staging directory.
$zip = Join-Path $OutDir "BasaltLauncher-Ada-$Tag-$Platform.zip"
$tempZip = "$zip.$([guid]::NewGuid()).tmp"
$entry = 'BasaltLauncher-Ada/BasaltLauncher-Ada.exe'
Add-Type -AssemblyName System.IO.Compression.FileSystem
try {
    $archive = [IO.Compression.ZipFile]::Open($tempZip, 'Create')
    try {
        [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $standalone, $entry)
        [void]$archive.CreateEntry('BasaltLauncher-Ada/data/')
        [void]$archive.CreateEntry('BasaltLauncher-Ada/engines/')
    } finally {
        $archive.Dispose()
    }

    $exeHash = (Get-FileHash -LiteralPath $standalone -Algorithm SHA256).Hash
    $archive = [IO.Compression.ZipFile]::OpenRead($tempZip)
    try {
        $stream = $archive.GetEntry($entry).Open()
        try {
            $innerHash = (Get-FileHash -InputStream $stream -Algorithm SHA256).Hash
        } finally {
            $stream.Dispose()
        }
        if ($innerHash -ne $exeHash) { throw 'ZIP and standalone executables differ' }
    } finally {
        $archive.Dispose()
    }
    Move-Item -LiteralPath $tempZip -Destination $zip -Force
} finally {
    if (Test-Path -LiteralPath $tempZip) { Remove-Item -LiteralPath $tempZip -Force }
}

# Never include stale archives, installers or other executables from previous builds.
$zipHash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash
@(
    '{0}  {1}' -f $exeHash.ToLowerInvariant(), (Split-Path -Leaf $standalone)
    '{0}  {1}' -f $zipHash.ToLowerInvariant(), (Split-Path -Leaf $zip)
) | Set-Content -LiteralPath (Join-Path $OutDir 'SHA256SUMS.txt') -Encoding ascii
Write-Host "Verified BasaltLauncher.exe, $(Split-Path -Leaf $zip) and SHA256SUMS.txt"
Write-Output $zip
