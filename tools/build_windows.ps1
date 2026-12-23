<#
.SYNOPSIS
Build RawLidarProcessor (default) or the upstream LidarCamera360 package on Windows 10/11 x64.

.DESCRIPTION
Default: builds everything RawLidarProcessor needs and runs a smoke test.
  1. checks prerequisites and lists anything missing, with the command that installs it;
  2. .venv (Python 3.12) with requirements.txt, PyQt6, the desktop UI's widget packages
     (PyQt6-Fluent-Widgets, PyQt6-Frameless-Window) and pytest;
  3. vcpkg packages (PCL, OpenCV, yaml-cpp) for x64-windows;
  4. fastlivo2.exe, cloud_refine.exe and vulkan_colorizer.exe from native/ (CMake + Visual Studio);
  5. rcs_export.exe with tools/build_rcs_export.py (.NET SDK);
  6. copies the four tools and their DLLs into bin/, where rawlidarprocessor.pipeline.tool(),
     raven_app.cli.engine() and raven_app.vulkan_engine.get_vulkan_bin() all look;
  7. smoke test: version / probe output of every tool and where it landed.
Re-running is safe: finished steps are skipped or are quick no-ops.

-LidarCamera360Package keeps upstream's original behaviour of this script (native build with
MOLA, the Vulkan RF-DETR masker, build/portable-env and tools/package_app.py -> dist/), after
the same prerequisite check.

See docs/BUILD-WINDOWS.md.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_windows.ps1 -VcpkgRoot C:\vcpkg
#>
param(
    [string]$VcpkgRoot = $env:VCPKG_ROOT,
    # A Python 3.12 interpreter (path or command). Empty: the py launcher's 3.12 ("py -3.12").
    [string]$Python = '',
    # Empty: chosen from the newest Visual Studio with C++ tools (2022 or 2026).
    [string]$Generator = '',
    # Skip "vcpkg install" (only when the packages are known to be installed already).
    [switch]$SkipVcpkgInstall,
    # Stop after the prerequisite check.
    [switch]$CheckOnly,
    # Overlay ports for vcpkg (default: tools/vcpkg-overlays, which pins Eigen 3.4).
    [string]$OverlayPorts = '',
    # Upstream LidarCamera360 packaging (dist/LidarCamera360) instead of RawLidarProcessor.
    [switch]$LidarCamera360Package,
    [switch]$OneFile,
    # Accepted for compatibility with upstream's command line; vcpkg install now always runs.
    [switch]$InstallDependencies
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$Triplet = 'x64-windows'
$VcpkgPackages = @('pcl[core]:x64-windows', 'opencv4[core,calib3d,jpeg,png]:x64-windows', 'yaml-cpp:x64-windows')
# Eigen 5 (vcpkg's default since late 2026) breaks PCL 1.15 and the legacy Sophus, as on the Mac:
# tools/vcpkg-overlays/eigen3 pins the 3.4.1 port.
if (-not $OverlayPorts) { $OverlayPorts = Join-Path $projectRoot 'tools/vcpkg-overlays' }
# Without a Vulkan SDK: the headers come from vcpkg, the import library is made from the GPU
# driver's System32\vulkan-1.dll, and the committed shaders/*.spv are used instead of glslc.
# Nothing built on this PC runs during the build, which matters where Defender blocks new
# programs (vcpkg's vulkan-loader runs a helper it compiles; a vcpkg-built glslc is new too).
$VcpkgVulkanPackages = @('vulkan-headers:x64-windows')
$SourcePins = @(
    @{Name='Sophus'; Url='https://github.com/strasdat/Sophus.git'; Commit='a621ff2e56c56c839a6c40418d42c3c254424b5c'},
    @{Name='rpg_vikit'; Url='https://github.com/xuankuzcr/rpg_vikit.git'; Commit='6c886c8e5d83997806e00294826d528cea3581dd'}
)
# native/prepare_sources.py and the Python tools read some files without an explicit encoding.
$env:PYTHONUTF8 = '1'
$env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
$env:DOTNET_NOLOGO = '1'
# Python code passed with -c uses no double quotes: Windows PowerShell 5.1 does not escape them
# when it builds a native command line.
$PythonProbe = 'import sys; print(sys.executable); print(''%d.%d'' % sys.version_info[:2])'

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host ('=== ' + $Text) -ForegroundColor Cyan
}

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program $($Arguments -join ' ') failed with exit code $LASTEXITCODE" }
}

# Run a program and return @{Code; Output} without stopping on a non-zero exit or on stderr text.
function Invoke-Capture([string]$Program, [string[]]$Arguments) {
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = & $Program @Arguments 2>&1 | ForEach-Object { "$_" }
        $code = $LASTEXITCODE
    } catch {
        $lines = @("$_")
        $code = -1
    } finally {
        $ErrorActionPreference = $saved
    }
    return @{ Code = $code; Output = (($lines | Where-Object { $_ -ne $null }) -join "`n").Trim() }
}

function Test-Command([string]$Name) {
    return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
}

# ---------------------------------------------------------------------------------------------
Write-Step 'Checking prerequisites'
$missing = New-Object System.Collections.Generic.List[string]
$warnings = New-Object System.Collections.Generic.List[string]
function Add-Missing([string]$What, [string]$How) { $missing.Add("- $What`n    $How") }

if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    Add-Missing ('Windows x64 (this PC reports ' + $env:PROCESSOR_ARCHITECTURE + ')') 'Only x64 Windows is supported; ARM64 Windows is not.'
}
foreach ($required in @('native/CMakeLists.txt', 'native/prepare_sources.py', 'FAST-LIVO2/config/eagle.yaml',
                        'FAST-LIVO2/src/LIVMapper.cpp', 'requirements.txt', 'tools/build_rcs_export.py',
                        'native/rcs_export/RcsExport.csproj', 'rawlidarprocessor/pipeline.py')) {
    if (-not (Test-Path -LiteralPath (Join-Path $projectRoot $required))) {
        Add-Missing "repository file $required" 'Run this script from a complete checkout of the mac-port branch (see docs/BUILD-WINDOWS.md).'
    }
}

if (-not (Test-Command git)) {
    Add-Missing 'Git' 'winget install --id Git.Git -e'
}

$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
if (-not (Test-Command cmake) -and (Test-Path -LiteralPath $vswhere)) {
    # Visual Studio ships CMake; use it when none is on PATH.
    $r = Invoke-Capture $vswhere @('-latest', '-products', '*', '-requires',
        'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationPath')
    $vsCmake = Join-Path $r.Output 'Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin'
    if ($r.Code -eq 0 -and $r.Output -and (Test-Path -LiteralPath (Join-Path $vsCmake 'cmake.exe'))) {
        $env:PATH = $vsCmake + ';' + $env:PATH
        Write-Host "Using Visual Studio's CMake: $vsCmake"
    }
}
$cmakeVersion = $null
if (Test-Command cmake) {
    $r = Invoke-Capture cmake @('--version')
    if ($r.Output -match 'cmake version (\d+\.\d+(\.\d+)?)') { $cmakeVersion = [version]$Matches[1] }
}
if (-not $cmakeVersion) {
    Add-Missing 'CMake 3.24 or newer on PATH' 'winget install --id Kitware.CMake -e   (then open a new terminal)'
} elseif ($cmakeVersion -lt [version]'3.24') {
    Add-Missing "CMake 3.24 or newer (found $cmakeVersion)" 'winget upgrade --id Kitware.CMake -e'
}

$vsVersion = $null
if (Test-Path -LiteralPath $vswhere) {
    $r = Invoke-Capture $vswhere @('-latest', '-products', '*', '-requires',
        'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationVersion')
    if ($r.Code -eq 0 -and $r.Output -match '^(\d+)\.') { $vsVersion = [int]$Matches[1] }
}
if (-not $vsVersion) {
    Add-Missing 'Visual Studio 2022 or 2026 with the C++ desktop tools (MSVC x64 and a Windows SDK)' ('winget install --id Microsoft.VisualStudio.2022.BuildTools -e --override "--passive --wait ' +
        '--add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"')
} elseif (-not $Generator) {
    $Generator = switch ($vsVersion) { 17 { 'Visual Studio 17 2022' } 18 { 'Visual Studio 18 2026' } default { '' } }
    if (-not $Generator) { Add-Missing "a CMake generator for Visual Studio major version $vsVersion" 'Pass -Generator "Visual Studio 17 2022" (or the name cmake --help lists).' }
}
if ($Generator -and $cmakeVersion) {
    $help = (Invoke-Capture cmake @('--help')).Output
    if (-not $help.Contains($Generator)) {
        Add-Missing "CMake that knows the generator '$Generator' (found CMake $cmakeVersion)" 'winget upgrade --id Kitware.CMake -e   (newer CMake), or pass -Generator "Visual Studio 17 2022" if VS 2022 is installed'
    }
}

if (-not $VcpkgRoot -and (Test-Path -LiteralPath 'C:\vcpkg\vcpkg.exe')) { $VcpkgRoot = 'C:\vcpkg' }
$vcpkgExe = if ($VcpkgRoot) { Join-Path $VcpkgRoot 'vcpkg.exe' } else { '' }
if (-not $vcpkgExe -or -not (Test-Path -LiteralPath $vcpkgExe)) {
    Add-Missing 'vcpkg (a standalone clone; pass -VcpkgRoot or set VCPKG_ROOT)' ('git clone https://github.com/microsoft/vcpkg C:\vcpkg ; C:\vcpkg\bootstrap-vcpkg.bat -disableMetrics ; ' +
        '[Environment]::SetEnvironmentVariable("VCPKG_ROOT", "C:\vcpkg", "User")')
} elseif ($VcpkgRoot -like '*Microsoft Visual Studio*') {
    Add-Missing "a standalone vcpkg clone (VCPKG_ROOT points at Visual Studio's bundled copy: $VcpkgRoot, which has no classic mode)" 'git clone https://github.com/microsoft/vcpkg C:\vcpkg ; C:\vcpkg\bootstrap-vcpkg.bat -disableMetrics ; then pass -VcpkgRoot C:\vcpkg'
}

$glslc = $null
$vulkanFromVcpkg = $false
if ($env:VULKAN_SDK) { $glslc = Join-Path $env:VULKAN_SDK 'Bin\glslc.exe' }
if (-not $glslc -or -not (Test-Path -LiteralPath $glslc)) {
    # No Vulkan SDK: headers from vcpkg, import library from the driver's DLL, committed shaders.
    $vulkanFromVcpkg = $true
    $VcpkgPackages += $VcpkgVulkanPackages
    if (-not (Test-Path -LiteralPath (Join-Path $env:SystemRoot 'System32\vulkan-1.dll'))) {
        Add-Missing 'the Vulkan SDK, or a GPU driver with Vulkan (System32\vulkan-1.dll)' 'Install the GPU vendor''s current driver, or: winget install --id KhronosGroup.VulkanSDK -e'
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $env:SystemRoot 'System32\vulkan-1.dll'))) {
    $warnings.Add('No Vulkan runtime (System32\vulkan-1.dll): install the GPU vendor''s current driver, or vulkan_colorizer --probe will fail.')
}

$dotnetOk = $false
if (Test-Command dotnet) {
    $r = Invoke-Capture dotnet @('--list-sdks')
    foreach ($line in ($r.Output -split "`n")) {
        if ($line -match '^(\d+)\.' -and [int]$Matches[1] -ge 10) { $dotnetOk = $true }
    }
}
if (-not $dotnetOk) {
    Add-Missing '.NET SDK 10 or newer' 'winget install --id Microsoft.DotNet.SDK.10 -e   (then open a new terminal)'
}

$pythonExe = $null
if ($Python) {
    $r = Invoke-Capture $Python @('-c', $PythonProbe)
} elseif (Test-Command py) {
    $r = Invoke-Capture py @('-3.12', '-c', $PythonProbe)
} else {
    $r = @{ Code = 1; Output = '' }
}
$lines = @($r.Output -split "`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
if ($r.Code -eq 0 -and $lines.Count -ge 2 -and $lines[-1] -eq '3.12') {
    $pythonExe = $lines[-2]
} else {
    Add-Missing 'Python 3.12 (64-bit, from python.org; found via the py launcher or -Python)' 'winget install --id Python.Python.3.12 -e   (then open a new terminal; check with: py -3.12 --version)'
}

$longPaths = Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name LongPathsEnabled -ErrorAction SilentlyContinue
if (-not $longPaths -or $longPaths.LongPathsEnabled -ne 1) {
    $warnings.Add('Windows long paths are off. Keep the checkout and vcpkg in short folders (for example C:\src\LidarCamera360 and C:\vcpkg).')
}

foreach ($w in $warnings) { Write-Host "WARNING: $w" -ForegroundColor Yellow }
if ($missing.Count -gt 0) {
    Write-Host ''
    Write-Host 'Missing prerequisites (install each, open a NEW terminal, then run this script again):' -ForegroundColor Red
    foreach ($m in $missing) { Write-Host $m }
    exit 1
}
$vulkanText = if ($vulkanFromVcpkg) { 'Vulkan from the driver + vcpkg headers (no SDK)' } else { "Vulkan SDK at $env:VULKAN_SDK" }
Write-Host "Git, CMake $cmakeVersion, $Generator, vcpkg at $VcpkgRoot, $vulkanText, .NET SDK, Python 3.12 at ${pythonExe}: OK"
if ($CheckOnly) { exit 0 }

# ---------------------------------------------------------------------------------------------
Write-Step 'Pinned sources (Sophus, rpg_vikit) in build/deps-src'
foreach ($dependency in $SourcePins) {
    $sourcePath = Join-Path $projectRoot ('build/deps-src/' + $dependency.Name)
    if (-not (Test-Path -LiteralPath $sourcePath)) {
        Invoke-Checked git @('clone', '--quiet', $dependency.Url, $sourcePath)
        Invoke-Checked git @('-C', $sourcePath, 'checkout', '--quiet', $dependency.Commit)
    }
    $actual = (Invoke-Capture git @('-C', $sourcePath, 'rev-parse', 'HEAD')).Output
    if ($actual -ne $dependency.Commit) {
        throw "Unexpected revision in $sourcePath ($actual). Expected $($dependency.Commit); preserve any local changes, then delete the folder and run again."
    }
    Write-Host "$($dependency.Name) $($dependency.Commit)"
}

# ---------------------------------------------------------------------------------------------
Write-Step "vcpkg packages ($Triplet); the first run builds PCL, Boost and OpenCV and can take an hour or more"
if ($SkipVcpkgInstall) {
    Write-Host 'Skipped (-SkipVcpkgInstall).'
} else {
    # Run outside the repository so vcpkg stays in classic mode.
    Push-Location -LiteralPath $VcpkgRoot
    try { Invoke-Checked $vcpkgExe (@('install') + $VcpkgPackages + @('--recurse', "--overlay-ports=$OverlayPorts")) } finally { Pop-Location }
}
$toolchain = Join-Path $VcpkgRoot 'scripts/buildsystems/vcpkg.cmake'

# ---------------------------------------------------------------------------------------------
Write-Step 'Python environment (.venv, Python 3.12)'
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (Test-Path -LiteralPath (Join-Path $projectRoot '.venv\bin')) {
    throw '.venv was copied from a Mac (it has .venv\bin). Delete the .venv folder and run this script again.'
}
if (-not (Test-Path -LiteralPath $venvPython)) {
    Invoke-Checked $pythonExe @('-m', 'venv', (Join-Path $projectRoot '.venv'))
}
$venvVersion = (Invoke-Capture $venvPython @('-c', 'import sys; print(''%d.%d'' % sys.version_info[:2])')).Output
if ($venvVersion -ne '3.12') {
    throw ".venv uses Python $venvVersion, not 3.12. Delete the .venv folder and run this script again."
}
Invoke-Checked $venvPython @('-m', 'pip', 'install', '--disable-pip-version-check', '--quiet', '--upgrade', 'pip')
Invoke-Checked $venvPython @('-m', 'pip', 'install', '--disable-pip-version-check', '--quiet', '-r', 'requirements.txt', 'PyQt6>=6.10',
               'PyQt6-Fluent-Widgets>=1.7.0', 'PyQt6-Frameless-Window>=0.8.0', 'pytest')
Write-Host "Python packages installed into $venvPython"

# ---------------------------------------------------------------------------------------------
Write-Step "Native build: fastlivo2, cloud_refine and vulkan_colorizer ($Generator)"
$nativeBuild = Join-Path $projectRoot 'build/native'
$cache = Join-Path $nativeBuild 'CMakeCache.txt'
if (Test-Path -LiteralPath $cache) {
    $cacheText = Get-Content -LiteralPath $cache -Raw
    $cachedGenerator = if ($cacheText -match '(?m)^CMAKE_GENERATOR:INTERNAL=(.*)$') { $Matches[1].Trim() } else { '' }
    $cachedHome = if ($cacheText -match '(?m)^CMAKE_HOME_DIRECTORY:INTERNAL=(.*)$') { $Matches[1].Trim() } else { '' }
    $expectedHome = (Join-Path $projectRoot 'native') -replace '\\', '/'
    if ($cachedGenerator -ne $Generator -or $cachedHome -ne $expectedHome) {
        Write-Host "build/native was configured elsewhere ('$cachedGenerator', '$cachedHome'); removing it (generated files only)."
        Remove-Item -LiteralPath $nativeBuild -Recurse -Force
    }
}
$buildMola = if ($LidarCamera360Package) { 'ON' } else { 'OFF' }
$configureArguments = @('-S', 'native', '-B', 'build/native', '-G', $Generator, '-A', 'x64',
    "-DCMAKE_TOOLCHAIN_FILE=$toolchain", "-DVCPKG_TARGET_TRIPLET=$Triplet",
    "-DPython3_EXECUTABLE=$venvPython", '-DRAVEN_BUILD_VULKAN=ON', "-DRAVEN_BUILD_MOLA=$buildMola")
if ($vulkanFromVcpkg) {
    # Import library for the driver's vulkan-1.dll, made with Visual Studio's dumpbin and lib.
    $importDir = Join-Path $projectRoot 'build/vulkan-import'
    $importLib = Join-Path $importDir 'vulkan-1.lib'
    if (-not (Test-Path -LiteralPath $importLib)) {
        New-Item -ItemType Directory -Force -Path $importDir | Out-Null
        $vsPath = (Invoke-Capture $vswhere @('-latest', '-products', '*', '-requires',
            'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationPath')).Output
        $vcvars = Join-Path $vsPath 'VC\Auxiliary\Build\vcvars64.bat'
        $dll = Join-Path $env:SystemRoot 'System32\vulkan-1.dll'
        $exportsFile = Join-Path $importDir 'exports.txt'
        $defFile = Join-Path $importDir 'vulkan-1.def'
        Invoke-Checked cmd.exe @('/c', "call `"$vcvars`" >nul 2>&1 && dumpbin /nologo /exports `"$dll`" > `"$exportsFile`"")
        $names = @(Get-Content -LiteralPath $exportsFile | ForEach-Object {
            if ($_ -match '^\s+\d+\s+[0-9A-F]+\s+[0-9A-F]{8}\s+(\S+)') { $Matches[1] } })
        if ($names -notcontains 'vkCreateInstance') { throw "No vkCreateInstance export found in $dll (see $exportsFile)." }
        Set-Content -LiteralPath $defFile -Encoding Ascii -Value (@('LIBRARY vulkan-1.dll', 'EXPORTS') + ($names | ForEach-Object { '    ' + $_ }))
        Invoke-Checked cmd.exe @('/c', "call `"$vcvars`" >nul 2>&1 && lib /nologo /def:`"$defFile`" /machine:x64 /out:`"$importLib`"")
        Write-Host "vulkan-1.lib made from $dll ($($names.Count) exports)."
    }
    $configureArguments += @(('-DVulkan_LIBRARY=' + ($importLib -replace '\\', '/')), '-DRAVEN_VULKAN_PREBUILT_SHADERS=ON')
}
Invoke-Checked cmake $configureArguments
if ($LidarCamera360Package) {
    Invoke-Checked cmake @('--build', 'build/native', '--config', 'Release', '--parallel')
} else {
    Invoke-Checked cmake @('--build', 'build/native', '--config', 'Release', '--parallel', '--target', 'fastlivo2', 'cloud_refine', 'vulkan_colorizer')
}
$fastlivoBuilt = Join-Path $projectRoot 'build/native/Release/fastlivo2.exe'
$refineBuilt = Join-Path $projectRoot 'build/native/Release/cloud_refine.exe'
$colorizerDir = Join-Path $projectRoot 'build/native/vulkan_colorizer/Release'
foreach ($built in @($fastlivoBuilt, $refineBuilt, (Join-Path $colorizerDir 'vulkan_colorizer.exe'))) {
    if (-not (Test-Path -LiteralPath $built)) { throw "The build finished but $built is missing." }
}

if ($LidarCamera360Package) {
    # Upstream LidarCamera360 packaging, unchanged apart from the shared steps above.
    Write-Step 'Upstream packaging: Vulkan RF-DETR masker, build/portable-env, tools/package_app.py'
    Invoke-Checked cmake @('-S', 'native/vulkan_rfdetr', '-B', 'build/vulkan-rfdetr', '-G', $Generator, '-A', 'x64')
    Invoke-Checked cmake @('--build', 'build/vulkan-rfdetr', '--config', 'Release', '--target', 'rfdetr-vulkan', '--parallel', '4')
    if (-not (Test-Path -LiteralPath 'build/portable-env/Scripts/python.exe')) {
        Invoke-Checked $pythonExe @('-m', 'venv', 'build/portable-env')
    }
    $buildPython = Join-Path $projectRoot 'build/portable-env/Scripts/python.exe'
    Invoke-Checked $buildPython @('-m', 'pip', 'install', '-r', 'requirements-build.txt')
    $packageArguments = @('tools/package_app.py', '--vcpkg-root', $VcpkgRoot)
    if ($OneFile) { $packageArguments += '--onefile' }
    Invoke-Checked $buildPython $packageArguments
    $binaryRelativePath = if ($OneFile) { 'dist/single-file/LidarCamera360.exe' } else { 'dist/LidarCamera360/LidarCamera360.exe' }
    Invoke-Checked (Join-Path $projectRoot $binaryRelativePath) @('--headless', 'doctor')
    exit 0
}

# ---------------------------------------------------------------------------------------------
Write-Step 'rcs_export (Ray2RCS engine, .NET, self-contained)'
# dotnet intermediates copied from a Mac carry Mac paths; they are regenerated.
$assets = Join-Path $projectRoot 'native/rcs_export/obj/project.assets.json'
if ((Test-Path -LiteralPath $assets) -and ((Get-Content -LiteralPath $assets -Raw) -match '"projectPath":\s*"/')) {
    Write-Host 'Removing native/rcs_export/obj and bin (restored on a Mac).'
    Remove-Item -LiteralPath (Join-Path $projectRoot 'native/rcs_export/obj') -Recurse -Force
    if (Test-Path -LiteralPath (Join-Path $projectRoot 'native/rcs_export/bin')) {
        Remove-Item -LiteralPath (Join-Path $projectRoot 'native/rcs_export/bin') -Recurse -Force
    }
}
Invoke-Checked $venvPython @('tools/build_rcs_export.py')
$rcsBuilt = Join-Path $projectRoot 'build/native/rcs_export.exe'
if (-not (Test-Path -LiteralPath $rcsBuilt)) { throw "tools/build_rcs_export.py finished but $rcsBuilt is missing." }

# ---------------------------------------------------------------------------------------------
Write-Step 'Copying the tools and their DLLs into bin/'
# rawlidarprocessor.pipeline.tool() looks in bin/ and build/native/ (not build/native/Release/),
# raven_app.cli.engine() in bin/ before build/native/Release/; one folder serves both.
$binDir = Join-Path $projectRoot 'bin'
$shaderDir = Join-Path $binDir 'shaders'
New-Item -ItemType Directory -Force -Path $binDir, $shaderDir | Out-Null
Copy-Item -LiteralPath $fastlivoBuilt -Destination $binDir -Force
Copy-Item -LiteralPath $refineBuilt -Destination $binDir -Force
Copy-Item -Path (Join-Path $projectRoot 'build/native/Release/*.dll') -Destination $binDir -Force -ErrorAction SilentlyContinue
Copy-Item -LiteralPath (Join-Path $colorizerDir 'vulkan_colorizer.exe') -Destination $binDir -Force
Copy-Item -Path (Join-Path $colorizerDir '*.dll') -Destination $binDir -Force -ErrorAction SilentlyContinue
Copy-Item -Path (Join-Path $colorizerDir 'shaders/*.spv') -Destination $shaderDir -Force
Copy-Item -Path (Join-Path $VcpkgRoot "installed/$Triplet/bin/*.dll") -Destination $binDir -Force
Copy-Item -LiteralPath $rcsBuilt -Destination $binDir -Force
Write-Host "bin/ now holds $(@(Get-ChildItem -LiteralPath $binDir -File).Count) files."

# ---------------------------------------------------------------------------------------------
Write-Step 'Smoke test'
$results = New-Object System.Collections.Generic.List[object]
function Test-Tool([string]$Name, [string]$Program, [string[]]$Arguments, [string]$Expect) {
    $r = Invoke-Capture $Program $Arguments
    $ok = ($r.Code -eq 0) -and ($r.Output -match $Expect)
    Write-Host ("[{0}] {1}" -f $(if ($ok) { ' OK ' } else { 'FAIL' }), $Name) -ForegroundColor $(if ($ok) { 'Green' } else { 'Red' })
    Write-Host ("       {0} {1}" -f $Program, ($Arguments -join ' '))
    foreach ($line in ($r.Output -split "`n")) { Write-Host "       > $line" }
    $results.Add([pscustomobject]@{ Name = $Name; Ok = $ok })
}
Test-Tool 'fastlivo2 (SLAM engine)' (Join-Path $binDir 'fastlivo2.exe') @('--version') 'fastlivo2 native'
Test-Tool 'cloud_refine (clean-up)' (Join-Path $binDir 'cloud_refine.exe') @('--version') 'cloud_refine 1'
Test-Tool 'vulkan_colorizer (GPU colour)' (Join-Path $binDir 'vulkan_colorizer.exe') @('--probe') 'Vulkan device:'
Test-Tool 'rcs_export (E57/RCS writer)' (Join-Path $binDir 'rcs_export.exe') @('--version') 'rcs_export \(Ray2RCS engine'
Test-Tool 'RawLidarProcessor package' $venvPython @('-m', 'rawlidarprocessor', '--version') 'RawLidarProcessor'
Test-Tool 'Python modules (numpy, scipy, cv2, rosbags, yaml, av, open3d, PyQt6, qfluentwidgets, qframelesswindow)' $venvPython @('-c',
    ('import numpy, scipy, cv2, rosbags, yaml, av, open3d; from PyQt6 import QtWidgets; ' +
     'import qfluentwidgets, qframelesswindow; print(''imports ok'')')) 'imports ok'
Test-Tool 'Where the pipeline finds the tools' $venvPython @('-c', ('from rawlidarprocessor import pipeline; ' +
    'from raven_app.cli import engine; from raven_app.vulkan_engine import get_vulkan_bin; ' +
    'print(''pipeline.tool(fastlivo2) ='', pipeline.tool(''fastlivo2'')); ' +
    'print(''pipeline.tool(rcs_export) ='', pipeline.tool(''rcs_export'')); ' +
    'print(''cli.engine() ='', engine()); print(''get_vulkan_bin() ='', get_vulkan_bin())')) 'pipeline.tool\(rcs_export\)'
Test-Tool 'lidarcamera360 doctor' $venvPython @('lidarcamera360.py', '--headless', 'doctor') '"ready": true[\s\S]*"native_exit_code": 0'

$failed = @($results | Where-Object { -not $_.Ok })
Write-Host ''
if ($failed.Count -gt 0) {
    Write-Host "Smoke test: $($failed.Count) of $($results.Count) checks failed: $(($failed | ForEach-Object { $_.Name }) -join '; ')" -ForegroundColor Red
    Write-Host 'See "Troubleshooting" in docs/BUILD-WINDOWS.md.'
    exit 1
}
Write-Host "Smoke test: all $($results.Count) checks passed. Tools are in $binDir" -ForegroundColor Green
Write-Host 'Next: .venv\Scripts\python.exe -m rawlidarprocessor CAPTURE_FOLDER OUTPUT_FOLDER'
