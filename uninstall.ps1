<#
Uninstalls the Cascadia PLM FreeCAD workbench (removes the junction or copied
folder under FreeCAD's user Mod directory). Config/logs/credentials stay.
#>
param([string]$ModDir = "")
$ErrorActionPreference = 'Stop'

if (-not $ModDir) {
    $fc = Get-ChildItem "$env:ProgramFiles\FreeCAD*\bin\FreeCADCmd.exe" -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending | Select-Object -First 1
    if ($fc) {
        try {
            $out = & $fc.FullName -c "import FreeCAD,os; print('MODDIR=' + os.path.join(FreeCAD.getUserAppDataDir(), 'Mod'))" 2>$null
            $line = ($out | Where-Object { $_ -like 'MODDIR=*' } | Select-Object -First 1)
            if ($line) { $ModDir = $line.Substring(7).Trim() }
        } catch { }
    }
    if (-not $ModDir) { $ModDir = Join-Path $env:APPDATA 'FreeCAD\Mod' }
}

$Target = Join-Path $ModDir 'Cascadia'
if (-not (Test-Path $Target)) { Write-Host "Not installed: $Target"; exit 0 }

if (Get-Process -Name 'FreeCAD' -ErrorAction SilentlyContinue) {
    Write-Warning "FreeCAD is running - close it first to avoid file locks."
}

$item = Get-Item $Target -Force
if ($item.LinkType -eq 'Junction') { $item.Delete() } else { Remove-Item -Path $Target -Recurse -Force }
Write-Host "Removed $Target"
