# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
# claude-t.ps1: Claude Code through Trioditis, for this one process only. Same arguments as `claude`.
# Windows PowerShell 5.1 and PowerShell 7 (Windows, macOS, Linux); from cmd, use claude-t.cmd beside it.
#
# Your claude.ai login stays the credential: Trioditis passes it to Anthropic untouched and only counts
# tokens (`trioditis usage --plan`). If Trioditis isn't answering, Claude Code starts direct, unmetered,
# and says so (or, if ANTHROPIC_BASE_URL names another host, starts with that and says so). Nothing outside this process changes; plain `claude` is never routed.
#
#   TRIODITIS_URL      the router (default http://127.0.0.1:8787)
#   TRIODITIS_API_KEY  the router key, if the router has one: sent as X-Trioditis-Key, never as Authorization
$ErrorActionPreference = 'Stop'

$url = if ($env:TRIODITIS_URL) { $env:TRIODITIS_URL } else { 'http://127.0.0.1:8787' }
$url = $url.TrimEnd('/')

# The login token travels to this URL with every request: this machine or https only, and no user@host form.
if ($url.Contains('@')) {
    [Console]::Error.WriteLine("claude-t: TRIODITIS_URL has an @ in it. Give the router's address without a user or password.")
    exit 2
}
if ($url -notmatch '^(https://.+|http://(127\.0\.0\.1|localhost|\[::1\])(:[0-9]+)?)$') {
    [Console]::Error.WriteLine("claude-t: TRIODITIS_URL is $url. Plain http is only for this machine (127.0.0.1, localhost, [::1]): use https, or unset it.")
    exit 2
}

# ANTHROPIC_CUSTOM_HEADERS without its X-Trioditis-Key lines (any case); your other header lines are kept.
function Get-HeadersWithoutRouterKey {
    if (-not $env:ANTHROPIC_CUSTOM_HEADERS) { return '' }
    $kept = @($env:ANTHROPIC_CUSTOM_HEADERS -split "`r?`n" | Where-Object { $_ -notmatch '^\s*x-trioditis-key\s*:' })
    return ($kept -join "`n").TrimEnd("`r", "`n")
}

function Test-Gate([string]$base) {
    # HttpClient with no proxy: a system proxy must not see the health check, as in claude-t's curl.
    Add-Type -AssemblyName System.Net.Http
    $handler = New-Object System.Net.Http.HttpClientHandler
    $handler.UseProxy = $false
    $handler.AllowAutoRedirect = $false
    $client = New-Object System.Net.Http.HttpClient($handler)
    # 5 s, not 2: on 24 Nov a Windows CI runner once started Claude Code direct, most likely because a cold
    # PowerShell's first call took over 2 s. A router that is down refuses at once, so this costs nothing then.
    $client.Timeout = [TimeSpan]::FromSeconds(5)
    try {
        $r = $client.GetAsync("$base/health").GetAwaiter().GetResult()
        if (-not $r.IsSuccessStatusCode) { return $false }
        $body = $r.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        return ($body -replace '\s', '').Contains('"anthropic_gate":true')
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

if (Test-Gate $url) {
    $env:ANTHROPIC_BASE_URL = $url
    # Claude Code 2.1.296 (not 2.1.322, .325 or .330) turns tool search off for any base URL that isn't
    # Anthropic's and sends every tool in full: 289 tools, about 375k tokens a turn, on 21 Nov 2026. The
    # gate passes the tool_reference blocks through, so tool search can stay on. A value you set is kept.
    if (-not $env:ENABLE_TOOL_SEARCH) { $env:ENABLE_TOOL_SEARCH = 'true' }
    if ($env:TRIODITIS_API_KEY) {
        # Replace a key line already there (a claude-t started inside a claude-t session inherits one):
        # with two, the router reads the first, which may be an old key.
        $line = "X-Trioditis-Key: $($env:TRIODITIS_API_KEY)"
        $headers = Get-HeadersWithoutRouterKey
        $env:ANTHROPIC_CUSTOM_HEADERS = if ($headers) { "$headers`n$line" } else { $line }
    }
} else {
    # A claude-t started inside a claude-t session inherits both: drop the base URL if it is this router, and
    # always drop the router key, which must never go to Anthropic or another host.
    if ($env:ANTHROPIC_BASE_URL -and $env:ANTHROPIC_BASE_URL.TrimEnd('/') -eq $url) {
        Remove-Item Env:ANTHROPIC_BASE_URL
    }
    $headers = Get-HeadersWithoutRouterKey
    if ($headers) { $env:ANTHROPIC_CUSTOM_HEADERS = $headers } elseif (Test-Path Env:ANTHROPIC_CUSTOM_HEADERS) { Remove-Item Env:ANTHROPIC_CUSTOM_HEADERS }
    $why = "no Trioditis with the Anthropic gate at $url (down, or older than the gate)"
    if ($env:ANTHROPIC_BASE_URL) {
        [Console]::Error.WriteLine("claude-t: $why; starting Claude Code with the ANTHROPIC_BASE_URL already set in your environment, not metered by Trioditis. Unset it to go direct to Anthropic.")
    } else {
        [Console]::Error.WriteLine("claude-t: $why; starting Claude Code direct, not metered.")
    }
}

& claude @args
exit $LASTEXITCODE
