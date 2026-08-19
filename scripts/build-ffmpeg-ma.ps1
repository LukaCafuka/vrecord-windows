#Requires -Version 5.1
<#
.SYNOPSIS
  Build a DeckLink-enabled ffmpeg-ma (MediaArea-style) for Windows with MSYS2 MinGW64.

.DESCRIPTION
  Recreates the working Windows build:
    FFmpeg 8.0 + MediaArea ffmpeg-ma-patch (skip 0006) + local DeckLink SDK
    headers (midl) + MinGW configure with --enable-decklink --progs-suffix=-ma.

  Prerequisites:
    - MSYS2 with MinGW64 toolchain (gcc, g++, make, nasm, zlib, git, patch)
    - Visual Studio Build Tools (or VS) with VC tools — for midl.exe
    - Blackmagic DeckLink SDK (Win\include) — default: this repo's SDKs folder
    - Blackmagic Desktop Video installed at runtime (drivers should match SDK major)

.PARAMETER BuildRoot
  Working directory for sources and generated headers. Default: C:\dev\ffmpeg-ma-build

.PARAMETER Prefix
  Install prefix for make install. Default: C:\tools\ffmpeg-ma

.PARAMETER SdkInclude
  Path to DeckLink SDK Win\include (contains DeckLinkAPI.idl).

.PARAMETER MsysRoot
  MSYS2 install root. Default: C:\msys64

.PARAMETER FFmpegVersion
  FFmpeg release to download. Default: 8.0

.PARAMETER PatchCommit
  MediaArea/ffmpeg-ma-patch commit. Default matches homebrew-mediaarea ffmpeg-ma.rb.

.PARAMETER Jobs
  Parallel make jobs. Default: number of logical processors.

.PARAMETER Clean
  Delete the FFmpeg source tree under BuildRoot and re-extract before building.

.PARAMETER SkipDownload
  Reuse existing ffmpeg-<ver> and ffmpeg-ma-patch trees (still reconfigure/rebuild).

.PARAMETER InstallDeps
  Run pacman to install MinGW64 build dependencies (may prompt for elevation/confirm).

.PARAMETER PackageZip
  After install, create a flat scoop-style zip under BuildRoot (ffmpeg-ma-<ver>-win64.zip).

.EXAMPLE
  .\scripts\build-ffmpeg-ma.ps1

.EXAMPLE
  .\scripts\build-ffmpeg-ma.ps1 -Clean -PackageZip
#>
[CmdletBinding()]
param(
    [string] $BuildRoot = 'C:\dev\ffmpeg-ma-build',
    [string] $Prefix = 'C:\tools\ffmpeg-ma',
    [string] $SdkInclude = '',
    [string] $MsysRoot = 'C:\msys64',
    [string] $FFmpegVersion = '8.0',
    [string] $PatchCommit = 'a3e4ea5dec804d85e0ee5bbfa056b5731622ffc2',
    [int] $Jobs = 0,
    [switch] $Clean,
    [switch] $SkipDownload,
    [switch] $InstallDeps,
    [switch] $PackageZip
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-Step([string] $Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function ConvertTo-MsysPath([string] $WinPath) {
    $full = [System.IO.Path]::GetFullPath($WinPath)
    if ($full -notmatch '^([A-Za-z]):\\(.*)$') {
        throw "Cannot convert path to MSYS form: $WinPath"
    }
    $drive = $Matches[1].ToLowerInvariant()
    $rest = ($Matches[2] -replace '\\', '/')
    return "/$drive/$rest"
}

function Invoke-Msys64 {
    param(
        [Parameter(Mandatory)][string] $Command,
        [string] $WorkingDirectory = ''
    )
    $bash = Join-Path $MsysRoot 'usr\bin\bash.exe'
    if (-not (Test-Path $bash)) {
        throw "MSYS2 bash not found: $bash (set -MsysRoot)"
    }

    $prevMsystem = $env:MSYSTEM
    $prevChere = $env:CHERE_INVOKING
    $env:MSYSTEM = 'MINGW64'
    $env:CHERE_INVOKING = '1'
    try {
        $prelude = @'
export MSYSTEM=MINGW64
export PATH="/mingw64/bin:/usr/bin:$PATH"
set -euo pipefail
'@
        if ($WorkingDirectory) {
            $msysWd = ConvertTo-MsysPath $WorkingDirectory
            $prelude += "`ncd `"$msysWd`"`n"
        }
        $script = $prelude + $Command
        & $bash -lc $script
        if ($LASTEXITCODE -ne 0) {
            throw "MSYS2 command failed (exit $LASTEXITCODE)"
        }
    }
    finally {
        if ($null -eq $prevMsystem) { Remove-Item Env:MSYSTEM -ErrorAction SilentlyContinue }
        else { $env:MSYSTEM = $prevMsystem }
        if ($null -eq $prevChere) { Remove-Item Env:CHERE_INVOKING -ErrorAction SilentlyContinue }
        else { $env:CHERE_INVOKING = $prevChere }
    }
}

function Find-VcVars64 {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (-not (Test-Path $vswhere)) {
        throw "vswhere.exe not found. Install Visual Studio Build Tools with C++ workload."
    }
    $installPath = & $vswhere -latest -products * `
        -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 `
        -property installationPath
    if (-not $installPath) {
        throw "No VS install with VC tools found. Install 'Desktop development with C++' / Build Tools."
    }
    $vcvars = Join-Path $installPath 'VC\Auxiliary\Build\vcvars64.bat'
    if (-not (Test-Path $vcvars)) {
        throw "vcvars64.bat not found at $vcvars"
    }
    return $vcvars
}

function Resolve-SdkInclude {
    if ($SdkInclude) {
        if (-not (Test-Path (Join-Path $SdkInclude 'DeckLinkAPI.idl'))) {
            throw "DeckLinkAPI.idl not found under -SdkInclude: $SdkInclude"
        }
        return (Resolve-Path $SdkInclude).Path
    }

    $repoRoot = Split-Path $PSScriptRoot -Parent
    $candidates = @(
        (Join-Path $repoRoot 'SDKs\Blackmagic_DeckLink_SDK_16.0\Blackmagic DeckLink SDK 16.0\Win\include'),
        (Join-Path $repoRoot 'SDKs\Blackmagic DeckLink SDK 16.0\Win\include')
    )
    foreach ($c in $candidates) {
        if (Test-Path (Join-Path $c 'DeckLinkAPI.idl')) {
            return (Resolve-Path $c).Path
        }
    }
    throw "Could not find DeckLink SDK Win\include. Pass -SdkInclude path containing DeckLinkAPI.idl."
}

function Write-Utf8NoBom([string] $Path, [string] $Text) {
    $enc = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($Path, $Text, $enc)
}

function Ensure-Directory([string] $Path) {
    if (-not (Test-Path $Path)) {
        New-Item -ItemType Directory -Path $Path | Out-Null
    }
}

# --- defaults ---
if ($Jobs -le 0) { $Jobs = [Environment]::ProcessorCount }
$SdkInclude = Resolve-SdkInclude
$FFmpegDir = Join-Path $BuildRoot "ffmpeg-$FFmpegVersion"
$PatchDir = Join-Path $BuildRoot 'ffmpeg-ma-patch'
$DeckLinkWin = Join-Path $BuildRoot 'decklink-win'
$FFmpegSha256 = 'b2751fccb6cc4c77708113cd78b561059b6fa904b24162fa0be2d60273d27b8e'
$FFmpegUrl = "https://ffmpeg.org/releases/ffmpeg-$FFmpegVersion.tar.xz"
$FFmpegArchive = Join-Path $BuildRoot "ffmpeg-$FFmpegVersion.tar.xz"
$PatchRepo = 'https://github.com/MediaArea/ffmpeg-ma-patch.git'

Write-Host "ffmpeg-ma Windows build"
Write-Host "  BuildRoot   : $BuildRoot"
Write-Host "  Prefix      : $Prefix"
Write-Host "  SdkInclude  : $SdkInclude"
Write-Host "  MsysRoot    : $MsysRoot"
Write-Host "  FFmpeg      : $FFmpegVersion @ patch $PatchCommit"
Write-Host "  Jobs        : $Jobs"

Ensure-Directory $BuildRoot
Ensure-Directory $Prefix

# --- deps ---
Write-Step "Checking MSYS2 MinGW64"
$bash = Join-Path $MsysRoot 'usr\bin\bash.exe'
if (-not (Test-Path $bash)) {
    throw "MSYS2 not found at $MsysRoot. Install from https://www.msys2.org/ and re-run."
}

if ($InstallDeps) {
    Write-Step "Installing MinGW64 build dependencies via pacman"
    Invoke-Msys64 @'
pacman -S --needed --noconfirm \
  git make patch tar xz \
  mingw-w64-x86_64-gcc \
  mingw-w64-x86_64-nasm \
  mingw-w64-x86_64-zlib
'@
}

Invoke-Msys64 @'
command -v gcc >/dev/null
command -v g++ >/dev/null
command -v make >/dev/null
command -v nasm >/dev/null
command -v git >/dev/null
command -v patch >/dev/null
gcc -dumpmachine | grep -q mingw
echo "toolchain ok: $(gcc -dumpversion) $(gcc -dumpmachine)"
'@

# --- sources ---
if ($Clean -and (Test-Path $FFmpegDir)) {
    Write-Step "Removing existing FFmpeg tree (-Clean)"
    Remove-Item -Recurse -Force $FFmpegDir
}

if (-not $SkipDownload) {
    if (-not (Test-Path $FFmpegDir)) {
        Write-Step "Downloading FFmpeg $FFmpegVersion"
        if (-not (Test-Path $FFmpegArchive)) {
            Invoke-WebRequest -Uri $FFmpegUrl -OutFile $FFmpegArchive -UseBasicParsing
        }
        $hash = (Get-FileHash -Algorithm SHA256 $FFmpegArchive).Hash.ToLowerInvariant()
        if ($FFmpegVersion -eq '8.0' -and $hash -ne $FFmpegSha256) {
            throw "FFmpeg archive SHA256 mismatch.`n  expected $FFmpegSha256`n  got      $hash"
        }
        Write-Step "Extracting $($FFmpegArchive)"
        # tar.xz: use MSYS tar (Windows tar may struggle with xz depending on version)
        $msysArchive = ConvertTo-MsysPath $FFmpegArchive
        $msysBuild = ConvertTo-MsysPath $BuildRoot
        Invoke-Msys64 "tar -xJf `"$msysArchive`" -C `"$msysBuild`""
    }
    else {
        Write-Host "Using existing $FFmpegDir"
    }

    Write-Step "Fetching MediaArea ffmpeg-ma-patch @ $PatchCommit"
    if (-not (Test-Path (Join-Path $PatchDir '.git'))) {
        Invoke-Msys64 "git clone `"$PatchRepo`" `"$(ConvertTo-MsysPath $PatchDir)`""
    }
    Invoke-Msys64 @"
cd "$(ConvertTo-MsysPath $PatchDir)"
git fetch --all --tags
git checkout --force "$PatchCommit"
"@
}
elseif (-not (Test-Path $FFmpegDir)) {
    throw "FFmpeg tree missing at $FFmpegDir (omit -SkipDownload or extract sources first)"
}

# --- DeckLink headers via midl ---
Write-Step "Generating DeckLink Windows headers with midl"
$vcvars = Find-VcVars64
Ensure-Directory $DeckLinkWin

# midl writes into decklink-win; Version.h is copied from SDK; v14 stub is hand-written
$idl = Join-Path $SdkInclude 'DeckLinkAPI.idl'
$versionH = Join-Path $SdkInclude 'DeckLinkAPIVersion.h'
if (-not (Test-Path $versionH)) {
    throw "DeckLinkAPIVersion.h not found next to IDL: $SdkInclude"
}

$midlCmd = @"
call "$vcvars" >nul
midl /nologo /W1 /h DeckLinkAPI.h /iid DeckLinkAPI_i.c /out "$DeckLinkWin" "$idl"
if errorlevel 1 exit /b 1
"@
$midlBat = Join-Path $BuildRoot '_run_midl.bat'
Set-Content -Path $midlBat -Value $midlCmd -Encoding ASCII
cmd.exe /c "`"$midlBat`""
if ($LASTEXITCODE -ne 0) {
    throw "midl failed generating DeckLinkAPI.h (widl is not a substitute on this SDK)"
}
Copy-Item -Force $versionH (Join-Path $DeckLinkWin 'DeckLinkAPIVersion.h')

$stub = @'
/* Windows: versioned interfaces are already in midl-generated DeckLinkAPI.h */
#ifndef BMD_DECKLINKAPI_v14_2_1_H_STUB
#define BMD_DECKLINKAPI_v14_2_1_H_STUB
#include "DeckLinkAPI.h"
#endif
'@
Write-Utf8NoBom (Join-Path $DeckLinkWin 'DeckLinkAPI_v14_2_1.h') ($stub.Trim() + "`n")

foreach ($name in @('DeckLinkAPI.h', 'DeckLinkAPI_i.c', 'DeckLinkAPIVersion.h', 'DeckLinkAPI_v14_2_1.h')) {
    $p = Join-Path $DeckLinkWin $name
    if (-not (Test-Path $p)) { throw "Missing expected DeckLink header/source: $p" }
}
Write-Host "DeckLink include dir ready: $DeckLinkWin"

# --- apply MediaArea patches (skip 0006: vendored SDK headers; we use local midl headers) ---
Write-Step "Applying MediaArea patches (skipping 0006)"
$msysFFmpeg = ConvertTo-MsysPath $FFmpegDir
$msysPatch = ConvertTo-MsysPath $PatchDir
Invoke-Msys64 @"
cd "$msysFFmpeg"
# Already-patched trees (manual build or prior script run): detect via v14 include from patch 0000.
if [ -f .ffmpeg_ma_patches_applied ] || grep -q 'DeckLinkAPI_v14_2_1.h' libavdevice/decklink_enc.cpp 2>/dev/null; then
  echo "MediaArea patches already present — skipping"
  touch .ffmpeg_ma_patches_applied
else
  shopt -s nullglob
  for p in "$msysPatch"/0*.patch; do
    base=`$(basename "`$p")
    case "`$base" in
      0006-*) echo "skip `$base (local DeckLink SDK via midl)"; continue ;;
    esac
    echo "apply `$base"
    patch -p1 < "`$p"
  done
  touch .ffmpeg_ma_patches_applied
fi
"@

# --- Windows IID_IUnknown fix (COM already defines it) ---
Write-Step "Applying Windows IID_IUnknown guard"
$iidNew = @"
#ifndef _WIN32
#define IID_IUnknown (REFIID){0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0xC0,0x00,0x00,0x00,0x00,0x00,0x00,0x46}
#endif
"@.Trim()

foreach ($rel in @('libavdevice\decklink_enc.cpp', 'libavdevice\decklink_dec.cpp')) {
    $file = Join-Path $FFmpegDir $rel
    if (-not (Test-Path $file)) { throw "Missing $file (patches not applied?)" }
    $text = [System.IO.File]::ReadAllText($file)
    if ($text -match '(?m)^#ifndef _WIN32\r?\n#define IID_IUnknown') {
        Write-Host "  already patched: $rel"
        continue
    }
    $replaced = [regex]::Replace(
        $text,
        '(?ms)^#ifndef(?: _WIN32\r?\n#ifndef)? IID_IUnknown\r?\n#define IID_IUnknown \(REFIID\)\{0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0xC0,0x00,0x00,0x00,0x00,0x00,0x00,0x46\}\r?\n#endif(?:\r?\n#endif)?',
        $iidNew
    )
    if ($replaced -eq $text -or $replaced -notmatch '(?m)^#ifndef _WIN32\r?\n#define IID_IUnknown') {
        throw "Could not find/replace IID_IUnknown block in $rel"
    }
    Write-Utf8NoBom $file $replaced
    Write-Host "  patched: $rel"
}

# --- configure / build / install ---
Write-Step "Configuring FFmpeg (MINGW64, decklink, progs-suffix=-ma)"
$msysPrefix = ConvertTo-MsysPath $Prefix
$msysDl = ConvertTo-MsysPath $DeckLinkWin

Invoke-Msys64 @"
cd "$msysFFmpeg"
./configure \
  --prefix="$msysPrefix" \
  --progs-suffix=-ma \
  --disable-autodetect \
  --disable-debug \
  --disable-shared \
  --enable-static \
  --enable-gpl \
  --enable-version3 \
  --enable-nonfree \
  --enable-zlib \
  --enable-decklink \
  --disable-w32threads \
  --enable-pthreads \
  --extra-cflags="-I${msysDl}" \
  --extra-cxxflags="-I${msysDl}" \
  --extra-libs="-lstdc++ -lole32 -loleaut32 -lstrmiids -lpthread"
"@ -WorkingDirectory $FFmpegDir

Write-Step "Building (make -j$Jobs)"
Invoke-Msys64 "make -j$Jobs" -WorkingDirectory $FFmpegDir

Write-Step "Installing to $Prefix"
Invoke-Msys64 "make install" -WorkingDirectory $FFmpegDir

$ffmpegMa = Join-Path $Prefix 'bin\ffmpeg-ma.exe'
$ffprobeMa = Join-Path $Prefix 'bin\ffprobe-ma.exe'
if (-not (Test-Path $ffmpegMa)) {
    throw "Install did not produce $ffmpegMa"
}

Write-Step "Verifying decklink device"
& $ffmpegMa -hide_banner -devices
$devicesOut = & $ffmpegMa -hide_banner -devices 2>&1 | Out-String
if ($devicesOut -notmatch 'decklink') {
    throw "ffmpeg-ma built but 'decklink' not listed in -devices"
}

Write-Host ""
Write-Host "Build OK." -ForegroundColor Green
Write-Host "  $ffmpegMa"
Write-Host "  $ffprobeMa"
Write-Host ""
Write-Host "Point vrecord-windows FFmpeg path at:"
Write-Host "  $ffmpegMa"
Write-Host ""
Write-Host "Note: -sources decklink needs Desktop Video drivers matching the SDK"
Write-Host "      (SDK 16.x typically needs Desktop Video 16.0+)."

if ($PackageZip) {
    Write-Step "Creating scoop-style zip"
    $zipName = "ffmpeg-ma-$FFmpegVersion-win64.zip"
    $zipPath = Join-Path $BuildRoot $zipName
    if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
    $stage = Join-Path $BuildRoot '_zip_stage'
    if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
    Ensure-Directory $stage
    Copy-Item $ffmpegMa $stage
    Copy-Item $ffprobeMa $stage
    Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $zipPath
    Remove-Item -Recurse -Force $stage
    $zipHash = (Get-FileHash -Algorithm SHA256 $zipPath).Hash.ToLowerInvariant()
    Write-Host "Zip:  $zipPath"
    Write-Host "SHA256: $zipHash"
}

Write-Host ""
Write-Host "Done."
