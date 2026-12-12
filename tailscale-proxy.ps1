[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Funnel', 'Serve')]
    [string]$Mode,

    [ValidateRange(1, 65535)]
    [int]$Port = 8765
)

$ErrorActionPreference = 'Stop'
$Tailscale = Get-Command tailscale.exe -CommandType Application -ErrorAction SilentlyContinue
if ($Tailscale) {
    $Executable = $Tailscale.Source
} else {
    $Executable = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        throw 'Tailscale CLI was not found.'
    }
}

# Run in the foreground. No endpoint credential is passed to Tailscale.
& $Executable $Mode.ToLowerInvariant() '--https=443' "http://127.0.0.1:$Port"
exit $LASTEXITCODE
