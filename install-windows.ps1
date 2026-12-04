param(
    [switch]$SkipClaudeHook,
    [switch]$Quake
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$QuotaPy = Join-Path $ScriptDir "quotahud.py"
$HookPy = Join-Path $ScriptDir "claude_statusline_hook.py"

# 1. Create a direct Windows Terminal borderless shortcut on Desktop (no console flash).
$Desktop = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $Desktop "QuotaHUD.lnk"
$Wt = Get-Command wt.exe -ErrorAction SilentlyContinue
if (-not $Wt) {
    throw "wt.exe (Windows Terminal) was not found on PATH."
}

$WindowTarget = if ($Quake) { "_quake" } else { "new" }
$WtArguments = "-w $WindowTarget --focus --size 86,50 --title `"QuotaHUD`" python `"$QuotaPy`" --tui"

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $Wt.Source
$Shortcut.Arguments = $WtArguments
$Shortcut.WorkingDirectory = $ScriptDir
$Shortcut.Description = "QuotaHUD - Multi-CLI AI 5h/7d Quota Pacing HUD"
$Shortcut.Save()
Write-Host "Created Desktop shortcut: $ShortcutPath"

# 2. Wire official Claude Code statusLine hook into ~/.claude/settings.json.
if (-not $SkipClaudeHook) {
    $ClaudeSettings = Join-Path $env:USERPROFILE ".claude\settings.json"
    $HookPosix = $HookPy -replace '\\', '/'
    python -c @"
import json, os, pathlib, tempfile

settings_path = pathlib.Path(r'''$ClaudeSettings''')
settings_path.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(settings_path.read_text(encoding='utf-8')) if settings_path.exists() else {}
if not isinstance(data, dict):
    raise SystemExit('~/.claude/settings.json is not a JSON object')

data['statusLine'] = {
    'type': 'command',
    'command': 'python "$HookPosix"',
    'padding': 0,
}

fd, tmp = tempfile.mkstemp(prefix='claude_settings_', suffix='.tmp', dir=str(settings_path.parent))
try:
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write('\n')
    os.replace(tmp, settings_path)
except Exception:
    os.unlink(tmp)
    raise
print(f'Updated Claude statusLine in {settings_path}')
"@
}
