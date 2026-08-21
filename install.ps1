<#
Cascadia PLM for FreeCAD - installer.

Default (dev): creates a directory junction from FreeCAD's user Mod folder
    %APPDATA%\FreeCAD\<version>\Mod\Cascadia     (FreeCAD 1.1: v1-1)
to
    <repo>\Cascadia\
so edits in this repo are live after a FreeCAD restart (or workbench reload).

-Production: copies the folder instead (no junction).
-ModDir:     override the FreeCAD Mod folder explicitly.

Usage:
    pwsh -File install.ps1
    pwsh -File install.ps1 -Force
    pwsh -File install.ps1 -Production
    pwsh -File install.ps1 -ModDir "$env:APPDATA\FreeCAD\Mod"
#>
param(
    [switch]$Production,
    [switch]$Force,
    [string]$ModDir = ""
)

$ErrorActionPreference = 'Stop'
$SrcDir = Join-Path $PSScriptRoot 'Cascadia'
if (-not (Test-Path $SrcDir)) { Write-Error "Source folder not found: $SrcDir"; exit 1 }

function Find-FreeCADCmd {
    $candidates = @()
    $candidates += Get-ChildItem "$env:ProgramFiles\FreeCAD*\bin\FreeCADCmd.exe" -ErrorAction SilentlyContinue
    $candidates += Get-ChildItem "$env:LOCALAPPDATA\Programs\FreeCAD*\bin\FreeCADCmd.exe" -ErrorAction SilentlyContinue
    if ($candidates.Count -gt 0) { return ($candidates | Sort-Object FullName -Descending | Select-Object -First 1).FullName }
    $cmd = Get-Command FreeCADCmd -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

if (-not $ModDir) {
    # Ask FreeCAD itself where its user Mod folder is (versioned since 1.0).
    $fc = Find-FreeCADCmd
    if ($fc) {
        try {
            $out = & $fc -c "import FreeCAD,os; print('MODDIR=' + os.path.join(FreeCAD.getUserAppDataDir(), 'Mod'))" 2>$null
            $line = ($out | Where-Object { $_ -like 'MODDIR=*' } | Select-Object -First 1)
            if ($line) { $ModDir = $line.Substring(7).Trim() }
        } catch { }
    }
    if (-not $ModDir) {
        $ModDir = Join-Path $env:APPDATA 'FreeCAD\Mod'
        Write-Warning "FreeCADCmd not found - assuming $ModDir"
    }
}

$Target = Join-Path $ModDir 'Cascadia'
if (-not (Test-Path $ModDir)) { New-Item -ItemType Directory -Path $ModDir -Force | Out-Null }

if (Test-Path $Target) {
    if (-not $Force) {
        $resp = Read-Host "Already installed at $Target. Overwrite? [y/N]"
        if ($resp -ne 'y' -and $resp -ne 'Y') { Write-Host "Aborted."; exit 0 }
    }
    $item = Get-Item $Target -Force
    if ($item.LinkType -eq 'Junction') { $item.Delete() } else { Remove-Item -Path $Target -Recurse -Force }
}

if ($Production) {
    Write-Host "Copying $SrcDir -> $Target (production mode)"
    New-Item -ItemType Directory -Path $Target | Out-Null
    Get-ChildItem -Path $SrcDir -Force | Where-Object { $_.Name -notin @('__pycache__', '.pytest_cache') } |
        ForEach-Object { Copy-Item -Path $_.FullName -Destination $Target -Recurse -Force }
    Get-ChildItem -Path $Target -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
} else {
    Write-Host "Creating directory junction $Target -> $SrcDir (dev mode)"
    New-Item -ItemType Junction -Path $Target -Target $SrcDir | Out-Null
}

Write-Host ""
Write-Host "Install complete. Start FreeCAD and pick the 'Cascadia PLM' workbench."
Write-Host "Logs: $env:APPDATA\Cascadia\FreeCAD\Logs   Config: $env:APPDATA\Cascadia\FreeCAD\config.json"
