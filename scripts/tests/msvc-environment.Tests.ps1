$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../windows-sdk.ps1"

$microsoft = 'C:\Program Files\Microsoft Visual Studio\VC\bin\Hostx64\x64\link.exe'
$unix = 'C:\Program Files\Git\usr\bin\link.exe'
function Get-Command {
    param($Name, $CommandType, $ErrorAction)
    if ($Name -eq 'clang-cl.exe') { return $global:NotoirFixtureCompilers }
    if ($Name -ne 'link.exe') { throw "Unexpected command lookup: $Name" }
    return $global:NotoirFixtureLinkers
}

try {
    $global:NotoirFixtureLinkers = @([pscustomobject]@{ Source = $microsoft }, [pscustomobject]@{ Source = $unix })
    $actual = Get-NotoirWindowsLinker -Expected $microsoft
    if ($actual -cne $microsoft) { throw "Did not select the first PATH match: $actual" }
    Write-Host 'PASS: Microsoft linker first, Unix linker later'

    $global:NotoirFixtureLinkers = @([pscustomobject]@{ Source = $unix }, [pscustomobject]@{ Source = $microsoft })
    $rejected = $false
    try { Get-NotoirWindowsLinker -Expected $microsoft | Out-Null }
    catch {
        if ($_.Exception.Message -notlike 'Wrong Windows linker:*') { throw }
        $rejected = $true
    }
    if (-not $rejected) { throw 'Accepted the Unix linker before the Microsoft linker.' }
    Write-Host 'PASS: Unix linker first is rejected'

    $clang = 'C:\Program Files\LLVM\bin\clang-cl.exe'
    $otherClang = 'C:\Other LLVM\bin\clang-cl.exe'
    $global:NotoirFixtureCompilers = @([pscustomobject]@{ Source = $clang }, [pscustomobject]@{ Source = $otherClang })
    if ((Get-NotoirWindowsCCompiler -Expected $clang) -cne $clang) { throw 'Did not choose the first Clang-CL PATH match.' }
    $global:NotoirFixtureCompilers = @([pscustomobject]@{ Source = $otherClang }, [pscustomobject]@{ Source = $clang })
    $rejected = $false
    try { Get-NotoirWindowsCCompiler -Expected $clang | Out-Null }
    catch { if ($_.Exception.Message -notlike 'Wrong Windows C compiler:*') { throw }; $rejected = $true }
    if (-not $rejected) { throw 'Silently bypassed a shadowing C compiler.' }
    $global:NotoirFixtureCompilers = @()
    $rejected = $false
    try { Get-NotoirWindowsCCompiler | Out-Null } catch { $rejected = $true }
    if (-not $rejected) { throw 'Accepted a missing Clang-CL executable.' }
    foreach ($version in @('22.1.8', '23.1.5')) {
        Assert-NotoirWindowsCCompilerVersion -Description "clang version $version`nTarget: x86_64-pc-windows-msvc`n"
    }
    foreach ($description in @('Microsoft (R) C/C++ Compiler', "clang version 23.1.5`nTarget: x86_64-w64-windows-gnu", "clang version 23.1.5`nTarget: aarch64-pc-windows-msvc")) {
        $rejected = $false
        try { Assert-NotoirWindowsCCompilerVersion -Description $description } catch { $rejected = $true }
        if (-not $rejected) { throw "Accepted an incompatible C compiler: $description" }
    }
    Write-Host 'PASS: C compiler PATH collisions, missing tools and driver/target version differences'

    $previousLinker = $env:NOTOIR_MSVC_LINKER
    $previousCompiler = $env:CC_x86_64_pc_windows_msvc
    try {
        $env:NOTOIR_MSVC_LINKER = $microsoft
        $env:CC_x86_64_pc_windows_msvc = ''
        $global:NotoirFixtureLinkers = @([pscustomobject]@{ Source = $microsoft })
        $rejected = $false
        try { & "$PSScriptRoot/../enable-msvc.ps1" -VerifyOnly }
        catch {
            if ($_.Exception.Message -ne 'Cargo C compiler was not configured before media setup.') { throw }
            $rejected = $true
        }
        if (-not $rejected) { throw 'VerifyOnly accepted an unconfigured Cargo C compiler.' }
        Write-Host 'PASS: final preflight rejects an unconfigured Cargo C compiler'
    } finally {
        $env:NOTOIR_MSVC_LINKER = $previousLinker
        $env:CC_x86_64_pc_windows_msvc = $previousCompiler
    }

    $prefix = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
    try {
        $null = New-Item -ItemType Directory -Path (Join-Path $prefix 'lib') -Force
        foreach ($name in @('avcodec', 'avformat', 'avutil', 'swresample', 'swscale')) {
            [IO.File]::WriteAllText((Join-Path $prefix "lib/$name.lib"), 'import library fixture')
        }
        Assert-NotoirWindowsMediaLibraries -Prefix $prefix
        Write-Host 'PASS: all five canonical import-library paths are accepted'

        $library = Join-Path $prefix 'lib/swscale.lib'
        foreach ($empty in @($false, $true)) {
            if ($empty) { [IO.File]::WriteAllBytes($library, [byte[]]@()) }
            else { Remove-Item -LiteralPath $library }
            $rejected = $false
            try { Assert-NotoirWindowsMediaLibraries -Prefix $prefix }
            catch {
                if ($_.Exception.Message -notlike 'Missing Windows FFmpeg import libraries*swscale*') { throw }
                $rejected = $true
            }
            if (-not $rejected) { throw "Accepted an absent/empty import library (empty=$empty)." }
        }
        Write-Host 'PASS: missing and empty import libraries are rejected before Cargo'
    } finally {
        if (Test-Path -LiteralPath $prefix) { Remove-Item -LiteralPath $prefix -Recurse -Force }
    }
} finally {
    Remove-Item Function:Get-Command
    Remove-Variable NotoirFixtureLinkers, NotoirFixtureCompilers -Scope Global -ErrorAction SilentlyContinue
}
