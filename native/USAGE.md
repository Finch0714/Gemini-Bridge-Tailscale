# Windows Native Messaging host

Load the extension in Chrome or Edge, then copy its 32-character ID from `chrome://extensions` or `edge://extensions`. In Windows PowerShell 5.1, run the following as the same Windows user who runs the browser. Replace the placeholder with the loaded extension’s ID.

```powershell
# Run from the Gemini-Bridge-Tailscale project root.
$ExtensionId = '<loaded-extension-id>'
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome -WhatIf
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome
```

Use `-Browser Edge` for Edge or `-Browser Helium` for Helium. For the same ID in multiple browsers, pass the browser names as an array. If the IDs differ, run the script once per browser with its own ID. Registration builds `native\host.exe`, writes one manifest per selected browser, and sets the corresponding current-user registry key to its manifest path. Keep the project and its `.venv` at the registered location.

## Check registration and live status

```powershell
$Key = 'HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.gemini_tailscale.mcp'
# For Edge, use HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\com.gemini_tailscale.mcp
# For Helium, use HKCU:\Software\Chromium\NativeMessagingHosts\com.gemini_tailscale.mcp
$Manifest = (Get-Item -LiteralPath $Key).GetValue('')
Get-Content -LiteralPath $Manifest
```

The manifest should list the loaded extension’s `chrome-extension://<id>/` origin and the absolute path to `host.exe`. Open the extension popup and select “刷新状态” to query the host. With the existing configuration, the popup should show that the file service and Funnel are active, the root is `C:\GeminiFiles`, and writing is enabled.

## Supported actions

| Request | Behavior |
| --- | --- |
| `{ action: 'status' }` | Inspect the listener on `127.0.0.1:18765` and the current Tailscale configuration. |
| `{ action: 'start', root: 'C:\\GeminiFiles', write: true }` | Start with the given local folder and write mode, or adopt the verified running MCP if the explicitly supplied settings match. For a fresh start, provide an existing shared directory. Write access defaults to off. |
| `{ action: 'stop' }` | Stop the verified MCP process. Turn off Funnel separately if you also want to remove public forwarding. |
| `{ action: 'copy_url' }` | Copy the verified running server’s URL to the Windows clipboard using its existing endpoint key. The browser receives a confirmation only. |
| `{ action: 'funnel_on' }` | Enable the background HTTPS Funnel on port `443` for `http://127.0.0.1:18765`. The running MCP must be configured for this device’s Tailscale hostname. |
| `{ action: 'funnel_off' }` | Disable the matching background Funnel. This also works after the MCP has stopped, provided the port is free. |

The host adopts the project’s running server without a restart. To change the active root or write mode, stop it and then start it with explicit settings. The server reuses its existing endpoint key across restarts.

If Tailscale requires authorization, first check the current configuration in PowerShell. If the host reported an unrelated or foreground configuration, review it before running any change. For the initial enable, run the final command interactively and complete the Tailscale authorization or elevation prompt if shown. Then run the extension’s `status` request again.

```powershell
$Tailscale = (Get-Command tailscale.exe -CommandType Application -ErrorAction SilentlyContinue).Source
if (-not $Tailscale) { $Tailscale = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe' }
& $Tailscale serve status --json
& $Tailscale funnel status --json
& $Tailscale funnel --bg --https=443 http://127.0.0.1:18765
```
