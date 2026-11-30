<#
.SYNOPSIS
  Respaldo local de suplein_erp (BD + filestore) como .zip, usando el endpoint oficial de Odoo.
  Lee admin_passwd en memoria desde config/odoo.conf; nunca lo imprime.
#>
[CmdletBinding()]
param(
    [string]$Database = 'suplein_erp',
    [string]$BaseUrl  = 'http://127.0.0.1:8069'
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem

$root    = Split-Path -Parent $PSScriptRoot
$conf    = Join-Path $root 'config/odoo.conf'
$destDir = Join-Path $root 'backups'
if (-not (Test-Path $conf)) { throw "No existe config/odoo.conf" }
New-Item -ItemType Directory -Force $destDir | Out-Null

$line = Get-Content $conf | Where-Object { $_ -match '^\s*admin_passwd\s*=' } | Select-Object -First 1
if (-not $line) { throw "admin_passwd no encontrado en config/odoo.conf" }
$master = ($line -split '=', 2)[1].Trim()

$stamp = Get-Date -Format 'yyyy-MM-dd_HHmm'
$out   = Join-Path $destDir "${Database}_$stamp.zip"

try {
    Invoke-WebRequest -Uri "$BaseUrl/web/database/backup" -Method Post -UseBasicParsing `
        -Body @{ master_pwd = $master; name = $Database; backup_format = 'zip' } `
        -OutFile $out -TimeoutSec 900 | Out-Null
} catch {
    if (Test-Path $out) { Remove-Item $out -Force }
    throw "Fallo la descarga del respaldo (revisar que Odoo este arriba y la BD exista)."
} finally {
    $master = $null
}

function Fail($msg) { if (Test-Path $out) { Remove-Item $out -Force }; throw $msg }

if (-not (Test-Path $out)) { throw "No se genero el archivo." }
$size = (Get-Item $out).Length
if ($size -lt 50KB) { Fail "Archivo menor a 50 KB ($size bytes): probablemente respuesta de error. Eliminado." }

$fs = [System.IO.File]::OpenRead($out)
try { $b = New-Object byte[] 2; [void]$fs.Read($b, 0, 2) } finally { $fs.Dispose() }
if ($b[0] -ne 0x50 -or $b[1] -ne 0x4B) { Fail "Cabecera no es PK (no es un zip valido). Eliminado." }

$zip = [System.IO.Compression.ZipFile]::OpenRead($out)
try { $names = $zip.Entries | ForEach-Object { $_.FullName } } finally { $zip.Dispose() }
foreach ($need in 'dump.sql', 'manifest.json') {
    if ($names -notcontains $need) { Fail "Falta $need dentro del zip. Eliminado." }
}

"Respaldo OK: $out"
"Tamano: {0:N2} MB" -f ($size / 1MB)
"Contiene: dump.sql OK, manifest.json OK"
