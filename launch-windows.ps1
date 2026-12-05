param(
    [switch]$Quake
)

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$QuotaPy = Join-Path $ScriptDir "quotahud.py"

$Wt = Get-Command wt.exe -ErrorAction SilentlyContinue
if ($Wt) {
    $WindowTarget = if ($Quake) { "_quake" } else { "new" }
    $ArgString = "-w $WindowTarget --focus --size 86,54 --title `"QuotaHUD`" python `"$QuotaPy`" --tui"
    Start-Process -FilePath $Wt.Source -ArgumentList $ArgString
} else {
    & python $QuotaPy --tui
}
