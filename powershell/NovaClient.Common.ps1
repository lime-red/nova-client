#Requires -Version 5.1
<#
.SYNOPSIS
    Shared implementation for the Nova Client PowerShell reference clients.

.DESCRIPTION
    Everything that is NOT HTTP transport lives here: logging, config loading,
    filename validation, the hub API calls, sync, game maintenance, config
    validation, the daemon loop, and the entry point.

    This file is dot-sourced by NovaClient-WinPS5.ps1 and NovaClient-PS7.ps1
    after each has set up its own transport. It is not runnable on its own.

    ------------------------------------------------------------------------
    THE RULE FOR THIS FILE
    ------------------------------------------------------------------------
    This file must stay compatible with the LOWEST PowerShell version any
    launcher supports - today that is Windows PowerShell 5.1. It is shared
    code, so a 7-only construct here does not fail in CI on Linux; it fails on
    the Windows BBS box, at 2 a.m., mid-league.

    So: no ternary (`? :`), no null-coalescing (`??`, `??=`), no pipeline
    chain operators (`&&`, `||`), no `ConvertFrom-Json -AsHashtable`, no
    `-Parallel`, no `Join-String`/`Get-Error`, no `$PSStyle`.

    tests/NovaClient.Tests.ps1 enforces this mechanically with
    PSScriptAnalyzer's PSUseCompatibleSyntax rule targeting 5.1, so a slip is
    caught by CI rather than by a sysop.

    WHEN THE RULE CAN NO LONGER HOLD - if this file genuinely needs something
    5.1 cannot do - do NOT weaken the rule with version probes scattered
    through the code. Fork it: copy this file to NovaClient.Common-PS7.ps1,
    point NovaClient-PS7.ps1 at the copy, drop the 5.1 target from the
    analyzer test, and note the fork in CHANGELOG.md. Two honest files beat
    one file pretending to be portable.

    ------------------------------------------------------------------------
    CONTRACT WITH THE TRANSPORT
    ------------------------------------------------------------------------
    A launcher must define, before dot-sourcing this file:

      function Invoke-NovaRequest   -Method -Uri [-Headers] [-Body]
                                    [-ContentType] [-InFile] [-OutFile]
                                    [-TimeoutSec] [-Raw]
            Never throws for an HTTP-level failure. Returns an object carrying
            ALL of these properties on every path, including failures -
            Set-StrictMode 2.0 turns a missing one into a crash:

              .Ok         [bool]     2xx only. A 304 is NOT Ok.
              .StatusCode [int]      0 means the request never reached the hub
              .Content    [string]   body as text ('' when -OutFile)
              .Bytes      [byte[]]   body as bytes, only when -Raw was passed
              .Headers    [hashtable] response headers, keys lowercased
              .Detail     [string]   hub error message, unwrapped from {"detail"}
              .Transport  [bool]     connection-level failure, so worth retrying

      function ConvertFrom-NovaJson -Text  ->  PSCustomObject or $null

      $Script:NovaClientVersion          e.g. '0.3.0'
      $Script:UserAgent                  sent on every request
      $Script:RuntimeLabel               shown by -ShowVersion, e.g. 'PowerShell 5.1'
      $Script:OriginalProgressPreference restored on exit

    and must expose the parameters $Config, $Validate, $TestConnection, $Once,
    $Daemon and $ShowVersion, because the entry point at the bottom of this file reads
    them from the caller's scope.

.NOTES
    Dot-sourced, so functions and $Script: variables defined here land in the
    calling script's scope, and the `exit` at the bottom ends the whole script.
#>
# PSScriptAnalyzer: the following are deliberate, not oversights. They are
# repeated from the launchers because suppression attributes are per-file.
#   Write-Host          - this is an interactive console tool whose output IS
#                         the user interface. Write-Output would pollute the
#                         pipeline and break the exit-code contract.
#   ShouldProcess       - -Once and -Daemon are the mode switches; a -WhatIf on
#                         the sync loop would have nothing meaningful to report.
#   PSUseSingularNouns  - Get-NovaLeagues returns a collection, and the plural
#                         reads correctly at every call site.
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingWriteHost', '')]
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseShouldProcessForStateChangingFunctions', '')]
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseSingularNouns', '')]
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSReviewUnusedParameter', '')]
param()

function ConvertFrom-NovaErrorBody {
    <#
        FastAPI returns {"detail": "..."} for raised errors and
        {"detail": [ {...}, ... ]} for 422 request-validation failures.
        Flatten both into one readable line.
    #>
    param([string] $Text, [string] $Fallback = '')

    $parsed = ConvertFrom-NovaJson $Text
    if ($null -eq $parsed) {
        if ([string]::IsNullOrWhiteSpace($Text)) { return $Fallback }
        return $Text.Trim()
    }

    $detail = $null
    if ($parsed.PSObject.Properties.Name -contains 'detail') { $detail = $parsed.detail }
    if ($null -eq $detail) { return $Fallback }

    if ($detail -is [string]) { return $detail }

    # 422: a list of {loc, msg, type} objects.
    $parts = foreach ($item in @($detail)) {
        if ($item -is [string]) {
            $item
        }
        else {
            $loc = ''
            if ($item.PSObject.Properties.Name -contains 'loc') { $loc = ($item.loc -join '.') }
            $msg = ''
            if ($item.PSObject.Properties.Name -contains 'msg') { $msg = $item.msg }
            if ($loc) { "$loc`: $msg" } else { $msg }
        }
    }
    return ($parts -join '; ')
}

function ConvertTo-NovaHeaderTable {
    <#
        Flatten response headers into a plain hashtable keyed by lowercase name,
        so callers can index them the same way on both hosts.

        The two runtimes disagree on the shape: 5.1 gives
        Dictionary[string,string] (and WebHeaderCollection on the exception
        path), 7 gives Dictionary[string,string[]]. Header names are
        case-insensitive per RFC 9110, and the casing the hub sends is not
        guaranteed, so normalise rather than trusting 'ETag' to come back
        spelled that way.
    #>
    param($Headers)

    $table = @{}
    if ($null -eq $Headers) { return $table }

    if ($Headers -is [Net.WebHeaderCollection]) {
        foreach ($name in $Headers.AllKeys) {
            $table[$name.ToLowerInvariant()] = $Headers[$name]
        }
        return $table
    }

    foreach ($entry in $Headers.GetEnumerator()) {
        $value = $entry.Value
        # An array-valued header (7.x) collapses to the comma-separated form
        # the wire uses anyway.
        if ($value -is [array]) { $value = $value -join ', ' }
        $table[$entry.Key.ToLowerInvariant()] = [string]$value
    }
    return $table
}

# ============================================================================
#  Logging
# ============================================================================

$Script:Metrics = $null

function Write-NovaLog {
    <#
        Matches the Python client's line format exactly so log tooling and
        eyeballs treat both implementations the same:
            [2026-08-05 19:30:00] [INFO] message
    #>
    param(
        [ValidateSet('INFO', 'WARN', 'ERROR', 'DEBUG')][string] $Level,
        [string] $Message,
        [string] $League
    )

    if ($Level -eq 'DEBUG' -and $VerbosePreference -ne 'Continue') { return }

    $timestamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $line = "[$timestamp] [$Level] $Message"

    switch ($Level) {
        'ERROR' { Write-Host $line -ForegroundColor Red }
        'WARN'  { Write-Host $line -ForegroundColor Yellow }
        'DEBUG' { Write-Host $line -ForegroundColor DarkGray }
        default { Write-Host $line }
    }

    if ($Level -eq 'ERROR') {
        if ($null -ne $Script:Metrics) {
            $null = $Script:Metrics.errors.Add([ordered]@{
                time    = $timestamp
                message = $Message
                league  = $League
            })
        }
        if ($VerbosePreference -ne 'Continue') {
            Write-Host '  (use -Verbose to see more details)' -ForegroundColor DarkGray
        }
    }
}

function Write-NovaApiResponse {
    param([string] $Text, [string] $Context = '')
    if ($VerbosePreference -ne 'Continue') { return }
    $prefix = if ($Context) { "[API Response: $Context]" } else { '[API Response]' }
    $parsed = ConvertFrom-NovaJson $Text
    if ($null -ne $parsed) {
        Write-Host $prefix -ForegroundColor DarkGray
        Write-Host ($parsed | ConvertTo-Json -Depth 10) -ForegroundColor DarkGray
    }
    else {
        Write-Host "$prefix $Text" -ForegroundColor DarkGray
    }
}

# ============================================================================
#  Configuration
# ============================================================================

function Get-NovaSetting {
    <#
        Safe nested lookup with a default, so a missing optional key is never a
        crash. $Path is dotted, e.g. 'Sync.MaxRetries'.
    #>
    param([hashtable] $Cfg, [string] $Path, $Default = $null)

    $node = $Cfg
    foreach ($part in $Path.Split('.')) {
        if ($node -isnot [hashtable] -or -not $node.ContainsKey($part)) { return $Default }
        $node = $node[$part]
    }
    if ($null -eq $node) { return $Default }
    return $node
}

function Import-NovaConfig {
    param([string] $Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Config file not found: $Path"
    }

    # Import-PowerShellDataFile parses the file as data only - it will not
    # execute code embedded in the config, unlike dot-sourcing a .ps1.
    $cfg = Import-PowerShellDataFile -LiteralPath (Resolve-Path -LiteralPath $Path)

    if ($cfg -isnot [hashtable]) {
        throw "Config file did not evaluate to a hashtable: $Path"
    }

    # Environment variables win over the file. This mirrors the Python client
    # and lets a service unit or Scheduled Task hold the secret instead of a
    # file sitting in the repo checkout.
    if ($env:HUB_CLIENT_ID)     { $cfg.Hub.ClientId     = $env:HUB_CLIENT_ID }
    if ($env:HUB_CLIENT_SECRET) { $cfg.Hub.ClientSecret = $env:HUB_CLIENT_SECRET }

    return $cfg
}

function Get-NovaLeagues {
    <#
        Normalises the Leagues array into objects with everything resolved:
        LeagueId ("555B"), BbsHex ("02"), and the directories.
    #>
    param([hashtable] $Cfg, [switch] $IncludeDisabled)

    $result = @()
    foreach ($league in @(Get-NovaSetting $Cfg 'Leagues' @())) {
        if ($league -isnot [hashtable]) { continue }

        $enabled = $true
        if ($league.ContainsKey('Enabled')) { $enabled = [bool]$league.Enabled }
        if (-not $enabled -and -not $IncludeDisabled) { continue }

        $game = ''
        if ($league.ContainsKey('Game')) { $game = [string]$league.Game }
        $number = ''
        if ($league.ContainsKey('Number')) { $number = [string]$league.Number }

        $bbsIndex = $null
        if ($league.ContainsKey('BbsIndex')) { $bbsIndex = $league.BbsIndex }

        $gameFolder = Get-NovaSetting $league 'GameFolder'
        # IB's -data is its data directory, which is GameFolder
        $defaultArgs = if ($game -ieq 'IB') { '-maint -data {0}' -f $gameFolder } else { 'PLANETARY' }

        $result += [pscustomobject]@{
            Game            = $game.ToUpperInvariant()
            Number          = $number
            Enabled         = $enabled
            BbsIndex        = $bbsIndex
            BbsHex          = if ($bbsIndex -is [int]) { '{0:X2}' -f $bbsIndex } else { $null }
            LeagueId        = if ($game -and $number) { '{0}{1}' -f $number, $game.ToUpperInvariant()[0] } else { $null }
            Key             = '{0}_{1}' -f $game.ToUpperInvariant(), $number
            OutboundDir     = Get-NovaSetting $league 'OutboundDir'
            InboundDir      = Get-NovaSetting $league 'InboundDir'
            GameFolder      = $gameFolder
            GameCommand     = Get-NovaSetting $league 'GameCommand' $game.ToUpperInvariant()
            MaintenanceArgs = Get-NovaSetting $league 'MaintenanceArgs' $defaultArgs
            # $null: Daemon.RunMaintenanceOnDownload applies
            RunMaintenanceOnDownload = Get-NovaSetting $league 'RunMaintenanceOnDownload'
            # $null: Daemon.ReconRequest applies
            ReconRequest    = Get-NovaSetting $league 'ReconRequest'
        }
    }
    return $result
}

# ============================================================================
#  Filenames
#
#  These rules are security boundaries, not cosmetics. The Python client had
#  path-traversal and file-write vulnerabilities (fixed in c727a9f) that came
#  from trusting a filename returned by the server. Validate at every point
#  where a string becomes part of a path or a URL, even when the caller has
#  already validated it - the redundancy is the point.
# ============================================================================

# \z, not $: in .NET, $ also matches before a trailing newline.
# BRE and FE: 555B0201.001. Immortal Barons: L555-2-<sequence>-1.brp, nodes and
# a 13-digit sequence in base 36; destination 0 is a broadcast, which the hub
# hands to every board. -match ignores case, as the games do.
$Script:IbPacketPattern = '^L(?<league>[0-9]{3})-(?<src>[1-9A-Z][0-9A-Z]?)-[0-9A-Z]{13}-(0|[1-9A-Z][0-9A-Z]?)\.BRP\z'
$Script:PacketPattern   = '^([0-9]{3}[BF][0-9A-Fa-f]{4}\.[0-9]{3}|L[0-9]{3}-[1-9A-Z][0-9A-Z]?-[0-9A-Z]{13}-(0|[1-9A-Z][0-9A-Z]?)\.BRP)\z'
$Script:NodelistPattern = '^(BR|FE|IB)NODES\.[0-9]{3}\z'

# Per game: the nodelist the hub sends, and the file the game reads its
# roster from in its own folder.
$Script:NodelistPrefix = @{ BRE = 'BRNODES'; FE = 'FENODES'; IB = 'IBNODES' }
$Script:NodesFile = @{ BRE = 'brnodes.dat'; FE = 'fenodes.dat'; IB = 'ibnodes.dat' }

# Immortal Barons names a packet once and never again: one already in inbound
# is never replaced, and its sent archive is pruned by age (Sync.ArchiveDays).
# BRE and FE wrap their sequence numbers and reuse names.
$Script:NamesNeverRepeat = @('IB')

function ConvertFrom-NovaBase36 {
    param([string] $Digits)
    $value = 0
    foreach ($c in $Digits.ToUpperInvariant().ToCharArray()) {
        $value = $value * 36 + '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'.IndexOf($c)
    }
    return $value
}

# cmd.exe gives these a meaning of its own: chaining, redirection, variables.
# None belongs in a game command or its arguments, which run as "cmd /c ...".
$Script:UnsafeCommandPattern = '[&|<>^%"\r\n]'

function Get-SafeNovaFilename {
    <#
        Returns the validated filename, or throws. Any path separator at all is
        an outright rejection rather than something to strip - a filename that
        needed stripping was never legitimate.
    #>
    param([string] $Filename)

    if ([string]::IsNullOrEmpty($Filename)) { throw 'Empty filename' }

    $leaf = [IO.Path]::GetFileName($Filename)
    if ($leaf -ne $Filename) {
        throw "Path traversal attempt detected in filename: $Filename"
    }
    if ($leaf -in @('.', '..', '')) {
        throw "Invalid filename: $Filename"
    }
    if ($leaf -match '[\\/:*?"<>|]') {
        throw "Invalid characters in filename: $Filename"
    }
    if ($leaf -notmatch $Script:PacketPattern -and $leaf -notmatch $Script:NodelistPattern) {
        throw "Filename does not match expected format: $Filename"
    }
    return $leaf
}

function Test-NovaPacketFile {
    <#
        Is this local file an outbound packet for this league, from us?

        The source-index check is what stops a shared outbound folder from
        leaking another node's traffic under our credentials - and the hub
        rejects it with 403 anyway, so catching it here saves a round trip.
    #>
    param([string] $Filename, $League)

    if ($League.Game -eq 'IB') {
        $ib = [regex]::Match($Filename, $Script:IbPacketPattern, 'IgnoreCase')
        if (-not $ib.Success -or $ib.Groups['league'].Value -ne $League.Number) { return $false }
        return ($League.BbsIndex -is [int]) -and
            ((ConvertFrom-NovaBase36 $ib.Groups['src'].Value) -eq $League.BbsIndex)
    }

    $gameLetter = $League.Game.Substring(0, 1)
    $pattern = '^{0}{1}([0-9A-F]{{2}})[0-9A-F]{{2}}\.\d{{3}}\z' -f
        [regex]::Escape($League.Number), [regex]::Escape($gameLetter)

    $match = [regex]::Match($Filename, $pattern, 'IgnoreCase')
    if (-not $match.Success) { return $false }

    return $match.Groups[1].Value.ToUpperInvariant() -eq $League.BbsHex
}

# ============================================================================
#  Hub API
# ============================================================================

$Script:Token = $null
$Script:TokenExpiresAt = [datetime]::MinValue

function Get-NovaJwtExpiry {
    <#
        Read 'exp' out of the JWT so we can refresh before the hub rejects us,
        rather than discovering expiry as a failed upload. Falls back to a
        conservative 15 minutes if the token is not a readable JWT.
    #>
    param([string] $Token)

    try {
        $parts = $Token.Split('.')
        if ($parts.Count -lt 2) { return (Get-Date).AddMinutes(15) }
        $payload = $parts[1].Replace('-', '+').Replace('_', '/')
        switch ($payload.Length % 4) {
            2 { $payload += '==' }
            3 { $payload += '=' }
        }
        $json = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($payload))
        $claims = ConvertFrom-NovaJson $json
        if ($null -ne $claims -and $claims.PSObject.Properties.Name -contains 'exp') {
            return ([datetimeoffset]::FromUnixTimeSeconds([long]$claims.exp)).LocalDateTime
        }
    }
    catch {
        # Not a readable JWT. Not fatal - fall through to the conservative
        # default below and let a 401 trigger a refresh if we guessed long.
        Write-NovaLog DEBUG "Could not read token expiry: $($_.Exception.Message)"
    }
    return (Get-Date).AddMinutes(15)
}

function Get-NovaToken {
    <#
        OAuth2 client_credentials. Credentials go in a form-urlencoded body -
        not Basic auth, not JSON.

        Unlike the Python client, the token is cached across sync cycles and
        refreshed a minute before it expires, so a long-running daemon is not
        re-authenticating every cycle.
    #>
    param([hashtable] $Cfg, [switch] $Force)

    if (-not $Force -and $Script:Token -and (Get-Date) -lt $Script:TokenExpiresAt.AddMinutes(-1)) {
        return $Script:Token
    }

    $url = '{0}/service/api/v1/auth/token' -f (Get-NovaSetting $Cfg 'Hub.Url').TrimEnd('/')
    $body = @{
        grant_type    = 'client_credentials'
        client_id     = Get-NovaSetting $Cfg 'Hub.ClientId' ''
        client_secret = Get-NovaSetting $Cfg 'Hub.ClientSecret' ''
    }

    $result = Invoke-NovaRequest -Method 'POST' -Uri $url -Body $body `
        -ContentType 'application/x-www-form-urlencoded' `
        -TimeoutSec (Get-NovaSetting $Cfg 'Sync.TimeoutSeconds' 120)

    if (-not $result.Ok) {
        if ($result.StatusCode -eq 429) {
            Write-NovaLog ERROR "Rate limited by hub on token request: $($result.Detail)"
        }
        else {
            Write-NovaLog ERROR "Token request failed ($($result.StatusCode)): $($result.Detail)"
        }
        Write-NovaApiResponse $result.Content 'token error'
        $Script:Token = $null
        return $null
    }

    $data = ConvertFrom-NovaJson $result.Content
    if ($null -eq $data -or -not $data.access_token) {
        Write-NovaLog ERROR 'Token response did not contain an access_token'
        return $null
    }

    $Script:Token = $data.access_token
    $Script:TokenExpiresAt = Get-NovaJwtExpiry $data.access_token
    Write-NovaLog INFO 'Authenticated Successfully'
    if ($VerbosePreference -eq 'Continue') {
        # Never log the token itself.
        Write-NovaApiResponse (@{
            token_type   = $data.token_type
            access_token = '***masked***'
            expires_at   = $Script:TokenExpiresAt.ToString('s')
        } | ConvertTo-Json) 'token'
    }
    return $Script:Token
}

function Get-NovaAuthHeader {
    param([hashtable] $Cfg)
    $token = Get-NovaToken -Cfg $Cfg
    if (-not $token) { return $null }
    return @{ Authorization = "Bearer $token" }
}

function Invoke-NovaApi {
    <#
        Authenticated request with retry and a single automatic re-auth.

        Retry policy, deliberately different from the Python client: it only
        retried transport exceptions, so a 502 from a restarting hub failed the
        whole packet. Here transport failures, 5xx and 429 are retried; 4xx are
        not, because they are configuration errors (wrong BBS index, not a
        league member) that will fail identically forever.
    #>
    param(
        [hashtable] $Cfg,
        [string] $Method,
        [string] $Uri,
        [string] $InFile,
        [string] $OutFile,
        [string] $ContentType,
        [hashtable] $ExtraHeaders,
        [switch] $Raw
    )

    $maxRetries = [int](Get-NovaSetting $Cfg 'Sync.MaxRetries' 3)
    $retryDelay = [int](Get-NovaSetting $Cfg 'Sync.RetryDelaySeconds' 5)
    $timeout    = [int](Get-NovaSetting $Cfg 'Sync.TimeoutSeconds' 120)
    $reauthed   = $false

    for ($attempt = 1; $attempt -le $maxRetries; $attempt++) {
        $headers = Get-NovaAuthHeader -Cfg $Cfg
        if ($null -eq $headers) {
            return [pscustomobject]@{
                Ok = $false; StatusCode = 0; Content = ''; Bytes = $null
                Headers = @{}; Detail = 'No auth token'; Transport = $true
            }
        }
        if ($ExtraHeaders) {
            foreach ($key in $ExtraHeaders.Keys) { $headers[$key] = $ExtraHeaders[$key] }
        }

        $splat = @{ Method = $Method; Uri = $Uri; Headers = $headers; TimeoutSec = $timeout }
        if ($InFile)      { $splat.InFile      = $InFile }
        if ($OutFile)     { $splat.OutFile     = $OutFile }
        if ($ContentType) { $splat.ContentType = $ContentType }
        if ($Raw)         { $splat.Raw         = $true }

        $result = Invoke-NovaRequest @splat
        if ($result.Ok) { return $result }

        # An expired token looks like any other 401. Re-auth once, then give up.
        if ($result.StatusCode -eq 401 -and -not $reauthed) {
            Write-NovaLog DEBUG 'Token rejected (401), re-authenticating'
            $reauthed = $true
            $null = Get-NovaToken -Cfg $Cfg -Force
            continue
        }

        $retryable = $result.Transport -or $result.StatusCode -ge 500 -or $result.StatusCode -eq 429
        if (-not $retryable -or $attempt -eq $maxRetries) { return $result }

        Write-NovaLog DEBUG "Attempt $attempt/$maxRetries failed ($($result.StatusCode)), retrying in ${retryDelay}s"
        Start-Sleep -Seconds $retryDelay
    }

    return $result
}

function Send-NovaPacket {
    <#
        PUT the raw file bytes. This endpoint is not multipart and takes no form
        fields - league and filename come from the URL, and the hub computes the
        SHA-256 itself.
    #>
    param([hashtable] $Cfg, $League, [IO.FileInfo] $File)

    $safeName = Get-SafeNovaFilename $File.Name   # defense in depth

    # The hub rejects anything over 10 MiB with a 413. Catch it locally so the
    # message names the file instead of arriving as an HTTP error.
    $maxSize = 10MB
    if ($File.Length -gt $maxSize) {
        Write-NovaLog ERROR "$safeName is $([math]::Round($File.Length / 1MB, 1)) MB, over the 10 MB hub limit" $League.Key
        return $false
    }
    if ($File.Length -eq 0) {
        Write-NovaLog ERROR "$safeName is empty; the hub rejects empty packets" $League.Key
        return $false
    }

    $url = '{0}/service/api/v1/leagues/{1}/packets/{2}' -f
        (Get-NovaSetting $Cfg 'Hub.Url').TrimEnd('/'), $League.LeagueId, $safeName

    $result = Invoke-NovaApi -Cfg $Cfg -Method 'PUT' -Uri $url `
        -InFile $File.FullName -ContentType 'application/octet-stream'

    if ($result.Ok) {
        Write-NovaLog INFO "Uploaded $safeName" $League.Key
        Write-NovaApiResponse $result.Content "upload $safeName"
        return $true
    }

    # 403 on upload is always a configuration fault, and worth saying plainly
    # rather than leaving the sysop to decode it from the hub's message.
    if ($result.StatusCode -eq 403) {
        Write-NovaLog ERROR "Hub refused $safeName (403): $($result.Detail)" $League.Key
        Write-NovaLog ERROR "Check that BbsIndex $($League.BbsIndex) is correct for league $($League.LeagueId) and that this client is an active member." $League.Key
    }
    else {
        Write-NovaLog ERROR "Upload of $safeName failed ($($result.StatusCode)): $($result.Detail)" $League.Key
    }
    return $false
}

function Complete-NovaSentFile {
    param([hashtable] $Cfg, [IO.FileInfo] $File)

    $action = Get-NovaSetting $Cfg 'Sync.SentAction' 'delete'

    if ($action -eq 'archive') {
        $archiveDir = Get-NovaSetting $Cfg 'Sync.ArchiveDir' '.\sent'
        if (-not (Test-Path -LiteralPath $archiveDir)) {
            $null = New-Item -ItemType Directory -Path $archiveDir -Force
        }
        try { $safeName = Get-SafeNovaFilename $File.Name }
        catch { Write-NovaLog ERROR "Invalid filename for archive: $($_.Exception.Message)"; return }
        Move-Item -LiteralPath $File.FullName -Destination (Join-Path $archiveDir $safeName) -Force
        Write-NovaLog DEBUG "Archived: $safeName"
    }
    else {
        Remove-Item -LiteralPath $File.FullName -Force
        Write-NovaLog DEBUG "Deleted: $($File.Name)"
    }
}

function Remove-NovaOldArchive {
    <#
        Deletes archived packets of games that never reuse a name, once older
        than Sync.ArchiveDays (default 30; 0 keeps them all). BRE and FE
        overwrite their archive as names come round again; IB's would grow
        forever.
    #>
    param([hashtable] $Cfg)

    if ((Get-NovaSetting $Cfg 'Sync.SentAction' 'delete') -ne 'archive') { return 0 }
    $days = [int](Get-NovaSetting $Cfg 'Sync.ArchiveDays' 30)
    if ($days -le 0) { return 0 }
    $archiveDir = Get-NovaSetting $Cfg 'Sync.ArchiveDir' '.\sent'
    if (-not (Test-Path -LiteralPath $archiveDir -PathType Container)) { return 0 }

    $cutoff = (Get-Date).AddDays(-$days)
    $removed = 0
    foreach ($file in @(Get-ChildItem -LiteralPath $archiveDir -File -ErrorAction SilentlyContinue)) {
        if ($file.Name -notmatch $Script:IbPacketPattern -or $file.LastWriteTime -ge $cutoff) { continue }
        try { Remove-Item -LiteralPath $file.FullName -Force; $removed++ }
        catch { Write-NovaLog WARN "Could not prune $($file.FullName): $($_.Exception.Message)" }
    }
    if ($removed -gt 0) { Write-NovaLog INFO "Pruned $removed archived packet(s) older than $days days" }
    return $removed
}

function Get-NovaPacketList {
    param([hashtable] $Cfg, $League, [switch] $UnreadOnly)

    $url = '{0}/service/api/v1/leagues/{1}/packets' -f
        (Get-NovaSetting $Cfg 'Hub.Url').TrimEnd('/'), $League.LeagueId
    if ($UnreadOnly) { $url += '?unread=true' }

    $result = Invoke-NovaApi -Cfg $Cfg -Method 'GET' -Uri $url
    if (-not $result.Ok) {
        Write-NovaLog ERROR "Listing packets failed ($($result.StatusCode)): $($result.Detail)" $League.Key
        return @()
    }

    Write-NovaApiResponse $result.Content "list $($League.LeagueId)"
    $data = ConvertFrom-NovaJson $result.Content
    if ($null -eq $data -or $null -eq $data.packets) { return @() }
    return @($data.packets)
}

function Receive-NovaPacket {
    <#
        Downloads to <name>.part and only then renames into place. The GET is
        itself the acknowledgement - the hub marks the packet read the moment it
        serves it - so a crash between "server marked it read" and "file landed
        on disk" loses the packet permanently. A half-written file that the game
        then tries to parse is the worse of the two outcomes.

        A game whose packet names never repeat (IB) never has one replaced: the
        same bytes already waiting are the same packet, and different bytes
        under that name are kept and the download refused, rather than renamed
        (.br1) where the game would never read it.

        -DestinationPath overrides where the file lands: IB's roster goes to
        ibnodes.dat in GameFolder. -IfMissing lands it only where there is no
        file yet, since IB rewrites ibnodes.dat itself from the Coordinator's
        signed roster; it is downloaded either way, which marks it delivered.
    #>
    param([hashtable] $Cfg, $League, [string] $Filename, [string] $DestinationDir,
        [string] $DestinationPath, [switch] $IfMissing)

    $safeName = Get-SafeNovaFilename $Filename
    $finalPath = if ($DestinationPath) { $DestinationPath } else { Join-Path $DestinationDir $safeName }
    $partPath = "$finalPath.part"
    $keepExisting = ($League.Game -in $Script:NamesNeverRepeat) -and ($safeName -match $Script:PacketPattern)

    $url = '{0}/service/api/v1/leagues/{1}/packets/{2}' -f
        (Get-NovaSetting $Cfg 'Hub.Url').TrimEnd('/'), $League.LeagueId, $safeName

    if (Test-Path -LiteralPath $partPath) { Remove-Item -LiteralPath $partPath -Force }

    $result = Invoke-NovaApi -Cfg $Cfg -Method 'GET' -Uri $url -OutFile $partPath

    if (-not $result.Ok) {
        if (Test-Path -LiteralPath $partPath) { Remove-Item -LiteralPath $partPath -Force }
        Write-NovaLog ERROR "Download of $safeName failed ($($result.StatusCode)): $($result.Detail)" $League.Key
        return $false
    }

    if ($IfMissing -and (Test-Path -LiteralPath $finalPath)) {
        Remove-Item -LiteralPath $partPath -Force
        Write-NovaLog INFO "${safeName}: the game keeps its own $(Split-Path -Leaf $finalPath); left it as it is" $League.Key
        return $true
    }

    if ($keepExisting -and (Test-Path -LiteralPath $finalPath)) {
        $same = Test-NovaBytesEqual ([IO.File]::ReadAllBytes($partPath)) ([IO.File]::ReadAllBytes($finalPath))
        Remove-Item -LiteralPath $partPath -Force
        if ($same) {
            Write-NovaLog INFO "Downloaded $safeName, already in inbound" $League.Key
            return $true
        }
        Write-NovaLog ERROR "$safeName is already in inbound with different contents; kept that one. The hub keeps its copy" $League.Key
        return $false
    }

    try {
        Move-Item -LiteralPath $partPath -Destination $finalPath -Force
    }
    catch {
        Write-NovaLog ERROR "Could not move $safeName to $finalPath : $($_.Exception.Message)" $League.Key
        return $false
    }

    $size = (Get-Item -LiteralPath $finalPath).Length
    Write-NovaLog INFO "Downloaded $safeName ($size bytes)" $League.Key
    return $true
}

$Script:NodelistEtags = $null

function Get-NovaNodelistStatePath {
    <#
        Sits next to metrics.json, which is already the client's writable state
        location, so no new config key is needed. Deliberately NOT in the game
        folder: BRE scans that directory, and it has no business seeing our
        bookkeeping.
    #>
    param([hashtable] $Cfg)

    $metricsFile = Get-NovaSetting $Cfg 'Sync.MetricsFile' 'metrics.json'
    $dir = Split-Path -Parent $metricsFile
    if (-not $dir) { $dir = '.' }
    return (Join-Path $dir 'nodelist-etags.json')
}

function Get-NovaNodelistEtags {
    <#
        Lazily loaded, and a hashtable rather than the PSCustomObject
        ConvertFrom-Json hands back, because 5.1 has no -AsHashtable.
        Any problem reading it just means we re-download once - never fatal.
    #>
    param([hashtable] $Cfg)

    if ($null -ne $Script:NodelistEtags) { return $Script:NodelistEtags }

    $Script:NodelistEtags = @{}
    $path = Get-NovaNodelistStatePath -Cfg $Cfg
    if (Test-Path -LiteralPath $path) {
        try {
            $parsed = ConvertFrom-NovaJson (Get-Content -LiteralPath $path -Raw)
            if ($null -ne $parsed) {
                foreach ($prop in $parsed.PSObject.Properties) {
                    $Script:NodelistEtags[$prop.Name] = [string]$prop.Value
                }
            }
        }
        catch {
            Write-NovaLog DEBUG "Ignoring unreadable nodelist state $path : $($_.Exception.Message)"
        }
    }
    return $Script:NodelistEtags
}

function Save-NovaNodelistEtag {
    param([hashtable] $Cfg, [string] $Key, [string] $Etag)

    $state = Get-NovaNodelistEtags -Cfg $Cfg
    if ($state[$Key] -eq $Etag) { return }
    $state[$Key] = $Etag

    # Written on every change rather than at exit, so a daemon killed mid-cycle
    # does not lose the tag and re-download on every restart.
    $path = Get-NovaNodelistStatePath -Cfg $Cfg
    try {
        $state | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $path -Encoding UTF8
    }
    catch {
        Write-NovaLog DEBUG "Could not write nodelist state $path : $($_.Exception.Message)"
    }
}

function Test-NovaBytesEqual {
    param([byte[]] $A, [byte[]] $B)

    if ($null -eq $A -or $null -eq $B) { return $false }
    if ($A.Length -ne $B.Length) { return $false }
    for ($i = 0; $i -lt $A.Length; $i++) {
        if ($A[$i] -ne $B[$i]) { return $false }
    }
    return $true
}

function Receive-NovaNodelist {
    <#
        The hub derives the nodelist filename itself from the league, so we ask
        for it by league and write whatever it gives us into the inbound
        directory, where a nodelist the hub sends as a packet lands too, and
        where the game takes it in at its next maintenance. (It used to go in
        the game folder, which the game does not read for packets, and then
        counted as "have one" from then on.) Treat the body as an opaque blob -
        parsing it is the door game's job.

        THIS IS NOT THE NORMAL WAY A NODELIST ARRIVES. The hub stores a changed
        nodelist as an ordinary Packet addressed to each member BBS, so it comes
        down through the same unread-packet flow as everything else - already
        handled by Invoke-NovaLeagueDownload. That is deliberate hub design: a
        nodelist changes once or twice a year, and having every client poll for
        it every couple of minutes to find that out is the wrong shape.

        So by default this only fires when we have no local nodelist at all -
        no brnodes.dat / fenodes.dat in the game folder and none waiting in
        inbound: a brand new node, or one whose game folder was rebuilt, either
        of which would otherwise wait for the next hub-side regeneration. Set
        Sync.NodelistCheck = 'always' to poll anyway, or 'never' to disable it.

        In 'always' mode it is a conditional request: we send back the ETag the
        hub gave us last time and expect a 304. Two things still guard against a
        needless write if that does not happen - a hub too old to answer 304, a
        lost state file, a hub that stops sending ETags:

          1. the bytes are compared with what is already on disk, and
          2. the file is only replaced, and only logged at INFO, on a real
             change.

        That matters more than the 215 bytes saved. Rewriting the file every
        cycle churns a file the door game may have open, and an INFO line every
        cycle saying "Updated nodelist" is exactly the noise that hides the one
        time it genuinely did update.

        Fetched into memory rather than with -OutFile because 5.1 returns no
        response object at all for -OutFile, and the ETag lives in the headers.
        Nodelists are a few KB, so there is nothing to stream.
    #>
    param([hashtable] $Cfg, $League)

    if (-not $League.GameFolder) {
        Write-NovaLog DEBUG "No GameFolder for $($League.Key); skipping nodelist"
        return $false
    }
    if (-not (Test-Path -LiteralPath $League.GameFolder)) {
        Write-NovaLog WARN "GameFolder does not exist, skipping nodelist: $($League.GameFolder)"
        return $false
    }

    $prefix = $Script:NodelistPrefix[$League.Game]
    $safeName = Get-SafeNovaFilename ('{0}.{1}' -f $prefix, $League.Number)

    $url = '{0}/service/api/v1/leagues/{1}/nodelist' -f
        (Get-NovaSetting $Cfg 'Hub.Url').TrimEnd('/'), $League.LeagueId

    if (-not (Test-Path -LiteralPath $League.InboundDir)) {
        $null = New-Item -ItemType Directory -Path $League.InboundDir -Force
    }
    $finalPath = Join-Path $League.InboundDir $safeName
    $partPath = "$finalPath.part"

    # Found case-insensitively: DOS-era files, casing on disk anyone's guess.
    # The game's own nodes file is the nodelist once taken in; one waiting in
    # inbound is a nodelist not taken in yet.
    $gameNodes = $Script:NodesFile[$League.Game]
    $installed = Get-ChildItem -LiteralPath $League.GameFolder -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -ieq $gameNodes } | Select-Object -First 1
    $pending = Get-ChildItem -LiteralPath $League.InboundDir -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -ieq $safeName } | Select-Object -First 1
    if ($pending) { $finalPath = $pending.FullName; $partPath = "$finalPath.part" }
    # IB takes no nodelist from inbound: it reads ibnodes.dat itself, and keeps
    # it current from the Coordinator's signed roster once it has one
    if ($League.Game -eq 'IB') {
        if ($installed) {
            Write-NovaLog DEBUG "Have $gameNodes for $($League.LeagueId); the game keeps it current" $League.Key
            return $false
        }
        $pending = $null
        $finalPath = Join-Path $League.GameFolder $gameNodes
        $partPath = "$finalPath.part"
    }
    $haveFile = [bool]($installed -or $pending)

    $mode = Get-NovaSetting $Cfg 'Sync.NodelistCheck' 'bootstrap'
    switch ($mode) {
        'never' {
            Write-NovaLog DEBUG "Sync.NodelistCheck is 'never'; not fetching $safeName"
            return $false
        }
        'bootstrap' {
            if ($haveFile) {
                Write-NovaLog DEBUG "Have a nodelist for $($League.LeagueId) already; the hub sends changes as packets"
                return $false
            }
            Write-NovaLog INFO "No local $safeName yet; fetching one to start from" $League.Key
        }
        'always' { }
        default {
            Write-NovaLog WARN "Unknown Sync.NodelistCheck '$mode'; treating it as 'bootstrap'"
            if ($haveFile) { return $false }
        }
    }

    if (Test-Path -LiteralPath $partPath) { Remove-Item -LiteralPath $partPath -Force }

    # Only claim to hold a cached copy if we actually still have the file that
    # tag describes. Otherwise a deleted nodelist would never come back.
    $extraHeaders = @{}
    $knownEtag = (Get-NovaNodelistEtags -Cfg $Cfg)[$League.LeagueId]
    if ($knownEtag -and $haveFile) { $extraHeaders['If-None-Match'] = $knownEtag }

    $result = Invoke-NovaApi -Cfg $Cfg -Method 'GET' -Uri $url -Raw -ExtraHeaders $extraHeaders

    if ($result.StatusCode -eq 304) {
        Write-NovaLog DEBUG "Nodelist $safeName unchanged (304)" $League.Key
        return $false
    }

    if (-not $result.Ok) {
        # 404 just means the hub has not generated one yet - not an error.
        if ($result.StatusCode -eq 404) {
            Write-NovaLog DEBUG "No nodelist available yet for $($League.LeagueId)"
        }
        else {
            Write-NovaLog WARN "Nodelist download failed ($($result.StatusCode)): $($result.Detail)"
        }
        return $false
    }

    $bytes = $result.Bytes
    if ($null -eq $bytes -or $bytes.Length -eq 0) {
        Write-NovaLog WARN "Hub returned an empty nodelist for $($League.LeagueId); keeping the existing one"
        return $false
    }

    $newEtag = $result.Headers['etag']

    $unchanged = $false
    foreach ($local in @($pending, $installed)) {
        if ($local -and (Test-NovaBytesEqual $bytes ([IO.File]::ReadAllBytes($local.FullName)))) {
            $unchanged = $true
        }
    }
    if ($unchanged) {
        Write-NovaLog DEBUG "Nodelist $safeName unchanged" $League.Key
        if ($newEtag) { Save-NovaNodelistEtag -Cfg $Cfg -Key $League.LeagueId -Etag $newEtag }
        return $false
    }

    [IO.File]::WriteAllBytes($partPath, $bytes)
    Move-Item -LiteralPath $partPath -Destination $finalPath -Force

    # Saved only after the file is in place, so an interrupted write cannot
    # leave us remembering a tag for content we never stored.
    if ($newEtag) { Save-NovaNodelistEtag -Cfg $Cfg -Key $League.LeagueId -Etag $newEtag }

    Write-NovaLog INFO "Updated nodelist $safeName ($($bytes.Length) bytes)" $League.Key
    return $true
}

# ============================================================================
#  Sync
# ============================================================================

function Receive-NovaCoordinatorKey {
    <#
        Records the League Coordinator's public key for an Immortal Barons
        board that has none. The board refuses the league's signed rules and
        roster until it holds the key, and the game will not take it from a
        packet. The hub, which is the Coordinator, serves it over this
        client's own authenticated connection; it is written as coord.pub in
        GameFolder, exactly as 'immortal-barons -coord-key' writes it.

        An existing coord.pub is never replaced: the key changes only when the
        league changes Coordinator, and that is a sysop's decision. A board
        holding coord.key is the Coordinator and needs nothing.

        Returns $true if the board has a key afterwards.
    #>
    param([hashtable] $Cfg, $League)

    if (-not $League.GameFolder) { return $false }
    foreach ($name in 'coord.pub', 'coord.key') {
        if (Test-Path -LiteralPath (Join-Path $League.GameFolder $name)) { return $true }
    }

    $url = '{0}/service/api/v1/leagues/{1}/coordinator-key' -f
        (Get-NovaSetting $Cfg 'Hub.Url').TrimEnd('/'), $League.LeagueId
    $result = Invoke-NovaApi -Cfg $Cfg -Method 'GET' -Uri $url
    if (-not $result.Ok) {
        if ($result.StatusCode -eq 404) {
            Write-NovaLog WARN "The hub has no Coordinator key for $($League.LeagueId) yet, so the game will refuse the league's rules and roster; asking again next sync" $League.Key
        }
        else {
            Write-NovaLog ERROR "Coordinator key: request failed ($($result.StatusCode)): $($result.Detail)" $League.Key
        }
        return $false
    }

    $data = ConvertFrom-NovaJson $result.Content
    $key = if ($data -and $data.public_key) { ([string]$data.public_key).Trim().ToLowerInvariant() } else { '' }
    if ($key -cnotmatch '^[0-9a-f]{64}$') {
        Write-NovaLog ERROR "Coordinator key: the hub sent something that is not a key" $League.Key
        return $false
    }

    $dest = Join-Path $League.GameFolder 'coord.pub'
    $part = "$dest.part"
    try {
        [IO.File]::WriteAllText($part, "$key`n", [Text.Encoding]::ASCII)
        Move-Item -LiteralPath $part -Destination $dest -Force
    }
    catch {
        Write-NovaLog ERROR "Could not write ${dest}: $($_.Exception.Message)" $League.Key
        if (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force }
        return $false
    }
    Write-NovaLog INFO "Recorded the League Coordinator's key in $dest" $League.Key
    return $true
}

function Invoke-NovaLeagueUpload {
    param([hashtable] $Cfg, $League)

    if (-not (Test-Path -LiteralPath $League.OutboundDir)) {
        Write-NovaLog WARN "Outbound directory not found: $($League.OutboundDir)"
        return 0
    }

    $uploaded = 0
    $candidates = Get-ChildItem -LiteralPath $League.OutboundDir -File -ErrorAction SilentlyContinue
    foreach ($file in $candidates) {
        if (-not (Test-NovaPacketFile -Filename $file.Name -League $League)) {
            if ($League.Game -eq 'IB' -and $file.Extension -ieq '.brp') {
                # The game names a packet without node numbers until it has a
                # roster, and the hub refuses those; say so, or it sits here.
                Write-NovaLog WARN ("Not sending {0}: it is not named as a packet from BBS #{1} of league {2}. A name without node numbers means the game has no ibnodes.dat yet." -f
                    $file.Name, $League.BbsIndex, $League.Number) $League.Key
            }
            continue
        }

        if (Send-NovaPacket -Cfg $Cfg -League $League -File $file) {
            # Only once the hub has confirmed receipt do we let go of the file.
            # A failed upload leaves it in place to be retried next cycle -
            # that is the whole retry mechanism, there is no sent-ledger.
            Complete-NovaSentFile -Cfg $Cfg -File $file
            $uploaded++
        }
        else {
            $Script:Metrics.leagues[$League.Key].errors++
        }
    }
    if ($uploaded -gt 0 -and $League.Game -in $Script:NamesNeverRepeat) {
        $null = Remove-NovaOldArchive -Cfg $Cfg
    }
    return $uploaded
}

function Invoke-NovaLeagueDownload {
    param([hashtable] $Cfg, $League)

    # @() keeps an empty result an empty array - PowerShell unrolls a bare
    # @() return into $null, and .Count on $null is a terminating error.
    $packets = @(Get-NovaPacketList -Cfg $Cfg -League $League -UnreadOnly)
    if ($packets.Count -eq 0) {
        Write-NovaLog DEBUG "No inbound packets for $($League.LeagueId)"
        return 0
    }

    if (-not (Test-Path -LiteralPath $League.InboundDir)) {
        $null = New-Item -ItemType Directory -Path $League.InboundDir -Force
    }

    $downloaded = 0
    foreach ($packet in $packets) {
        # The server controls this string; validate before it touches a path.
        try { $safeName = Get-SafeNovaFilename $packet.filename }
        catch {
            Write-NovaLog ERROR "Rejected filename from hub: $($_.Exception.Message)" $League.Key
            $Script:Metrics.leagues[$League.Key].errors++
            continue
        }

        # IB reads packets only (*.brp); its roster is ibnodes.dat in its data
        # directory, GameFolder, and it will not exchange packets without one.
        $destination = $null
        if ($League.Game -eq 'IB' -and $safeName -match $Script:NodelistPattern) {
            if (-not $League.GameFolder) {
                Write-NovaLog ERROR "Not downloading ${safeName}: GameFolder is not set, and ibnodes.dat belongs there" $League.Key
                $Script:Metrics.leagues[$League.Key].errors++
                continue
            }
            $destination = Join-Path $League.GameFolder $Script:NodesFile['IB']
        }

        if (Receive-NovaPacket -Cfg $Cfg -League $League -Filename $safeName -DestinationDir $League.InboundDir -DestinationPath $destination -IfMissing:([bool]$destination)) {
            $downloaded++
        }
        else {
            $Script:Metrics.leagues[$League.Key].errors++
        }
    }
    return $downloaded
}

function Invoke-NovaSync {
    <#
        One full sync pass over every enabled league.
        Returns an object with Uploaded / Downloaded / Errors, and Arrived:
        the keys of the leagues it downloaded packets for.

        -UploadOnly sends outbound packets and downloads nothing: the pass
        after maintenance has written replies, which must not trigger another.
    #>
    param([hashtable] $Cfg, [switch] $UploadOnly)

    $Script:Metrics = [ordered]@{
        start_time       = (Get-Date).ToString('o')
        end_time         = $null
        leagues          = @{}
        total_uploaded   = 0
        total_downloaded = 0
        errors           = [Collections.ArrayList]::new()
        success          = $true
    }

    # No -Force. The token is good for 24 hours, so re-authenticating every
    # cycle just to say "Authenticated Successfully" again is pointless chatter and a
    # pointless round trip - and Invoke-NovaApi already re-auths once on a 401,
    # which is the case that actually matters.
    if ($null -eq (Get-NovaToken -Cfg $Cfg)) {
        Write-NovaLog ERROR 'Authentication failed; no leagues will be synced'
        return Complete-NovaRun -Cfg $Cfg
    }

    if (@(Get-NovaLeagues -Cfg $Cfg).Count -eq 0) {
        Write-NovaLog INFO 'No leagues configured; nothing to sync'
        return Complete-NovaRun -Cfg $Cfg
    }

    foreach ($league in (Get-NovaLeagues -Cfg $Cfg)) {
        $Script:Metrics.leagues[$league.Key] = [ordered]@{
            game_type     = $league.Game
            league_number = $league.Number
            uploaded      = 0
            downloaded    = 0
            errors        = 0
        }

        Write-NovaLog INFO "--- $($league.Game) league $($league.Number) (BBS #$($league.BbsIndex)) ---"

        if ($league.Game -eq 'IB' -and -not $UploadOnly) {
            $null = Receive-NovaCoordinatorKey -Cfg $Cfg -League $league
        }

        # Upload first, always. Flushing our own outbound traffic before pulling
        # new inbound work means a slow download never delays our own replies.
        $up = Invoke-NovaLeagueUpload -Cfg $Cfg -League $league
        $Script:Metrics.leagues[$league.Key].uploaded = $up
        $Script:Metrics.total_uploaded += $up

        if ($UploadOnly) { continue }

        $down = Invoke-NovaLeagueDownload -Cfg $Cfg -League $league
        $Script:Metrics.leagues[$league.Key].downloaded = $down
        $Script:Metrics.total_downloaded += $down

        # Not fetched on a schedule. The hub queues a changed nodelist as an
        # ordinary packet, so the download above already collected it - see
        # Receive-NovaNodelist for why this call is normally a no-op.
        $null = Receive-NovaNodelist -Cfg $Cfg -League $league
    }

    return Complete-NovaRun -Cfg $Cfg
}

function Complete-NovaRun {
    param([hashtable] $Cfg)

    $Script:Metrics.end_time = (Get-Date).ToString('o')
    $Script:Metrics.success = ($Script:Metrics.errors.Count -eq 0)
    if ($null -ne $Script:Unprocessed) {
        $total = 0
        foreach ($names in $Script:Unprocessed.Values) { $total += @($names).Count }
        $Script:Metrics.unprocessed = $Script:Unprocessed
        $Script:Metrics.total_unprocessed = $total
    }

    $metricsFile = Get-NovaSetting $Cfg 'Sync.MetricsFile' 'metrics.json'
    try {
        $Script:Metrics | ConvertTo-Json -Depth 10 |
            Set-Content -LiteralPath $metricsFile -Encoding UTF8
    }
    catch {
        Write-NovaLog WARN "Could not write metrics to $metricsFile : $($_.Exception.Message)"
    }

    Write-NovaLog INFO '=== Run Summary ==='
    Write-NovaLog INFO "Total Uploaded: $($Script:Metrics.total_uploaded)"
    Write-NovaLog INFO "Total Downloaded: $($Script:Metrics.total_downloaded)"
    Write-NovaLog INFO "Total Errors: $($Script:Metrics.errors.Count)"

    return [pscustomobject]@{
        Uploaded   = $Script:Metrics.total_uploaded
        Downloaded = $Script:Metrics.total_downloaded
        Errors     = $Script:Metrics.errors.Count
        # The leagues this pass downloaded packets for, by key (BRE_555)
        Arrived    = @($Script:Metrics.leagues.Keys | Where-Object { $Script:Metrics.leagues[$_].downloaded -gt 0 })
    }
}

# ============================================================================
#  Game maintenance
# ============================================================================

function Invoke-NovaGameMaintenance {
    <#
        Runs e.g. "BRE PLANETARY" in the game folder.

        Do not "improve" this by adding -NoNewWindow or -RedirectStandardOutput.
        BRE and FE are 16-bit-era DOS console programs and need a real console;
        the Python client burned three commits discovering that CREATE_NO_WINDOW
        and redirected stdio both produce WinError 87 (00bf36a, d5382a7, 6f7ef28).
        Launching through cmd.exe with its own console is what actually works.
        The console flash is expected, not a bug to suppress.

        The game must run with the game folder as its working directory; it
        cannot be invoked by full path.

        -Arguments runs the game with those instead of MaintenanceArgs (the
        daemon's recon request: "REQUEST"); -What is what the log calls the run.
    #>
    param($League, [int] $TimeoutSeconds = 300, [string] $Arguments, [string] $What = 'maintenance')

    if (-not $League.GameFolder) {
        Write-NovaLog WARN "No GameFolder configured for $($League.Key); skipping $What"
        return $false
    }
    if (-not (Test-Path -LiteralPath $League.GameFolder)) {
        Write-NovaLog ERROR "GameFolder does not exist: $($League.GameFolder)" $League.Key
        return $false
    }

    $gameArgs = if ($PSBoundParameters.ContainsKey('Arguments')) { $Arguments } else { $League.MaintenanceArgs }
    $command = '{0} {1}' -f $League.GameCommand, $gameArgs
    if ($command -match $Script:UnsafeCommandPattern) {
        Write-NovaLog ERROR "Not running '$command': it holds a character cmd.exe would act on" $League.Key
        return $false
    }
    # "Maintenance complete", "Recon request failed": the old wording, kept
    $label = $What.Substring(0, 1).ToUpperInvariant() + $What.Substring(1)
    Write-NovaLog INFO "Running ${What}: $command (in $($League.GameFolder))" $League.Key

    $process = $null
    try {
        $process = Start-Process -FilePath $env:ComSpec `
            -ArgumentList '/c', $command `
            -WorkingDirectory $League.GameFolder `
            -PassThru
    }
    catch {
        Write-NovaLog ERROR "Could not start $command : $($_.Exception.Message)" $League.Key
        return $false
    }

    if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
        Write-NovaLog ERROR "$label timed out after ${TimeoutSeconds}s; killing process tree" $League.Key
        # /T is the important part: cmd.exe is the child, the game is the
        # grandchild, and killing only the direct child leaves the game running
        # and holding its data files open.
        & taskkill.exe /T /F /PID $process.Id 2>&1 | Out-Null
        return $false
    }

    $process.Refresh()
    $exitCode = $process.ExitCode
    if ($exitCode -eq 0) {
        Write-NovaLog INFO "$label complete: $command" $League.Key
        return $true
    }

    Write-NovaLog ERROR "$label failed: $command exited $exitCode" $League.Key
    return $false
}

# What the last maintenance of each league left in its inbound (#15), for
# metrics.json. $null until maintenance has run: a -Once sync runs none, and
# a packet it has just downloaded is not "unprocessed", so the keys are left
# out rather than written as 0.
$Script:Unprocessed = $null

function Get-NovaUnprocessedPacket {
    <#
        Packets and nodelists in inbound, by name. Straight after maintenance
        the game should have taken in everything here, so whatever is left it
        skipped: a game that cannot see its inbound folder (a non-8.3 path,
        say), or a packet it will not read.
    #>
    param([string] $InboundDir)

    if (-not $InboundDir -or -not (Test-Path -LiteralPath $InboundDir -PathType Container)) {
        return @()
    }
    return @(Get-ChildItem -LiteralPath $InboundDir -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match $Script:PacketPattern -or $_.Name -match $Script:NodelistPattern } |
            ForEach-Object { $_.Name } | Sort-Object)
}

function Test-NovaMaintenanceOnDownload {
    <#
        Whether packets arriving run this league's maintenance at once: the
        league's own RunMaintenanceOnDownload, else Daemon's. Immortal Barons
        sends packets on every run, so a league of it that answers each
        download keeps a packet going round with the hub every sync.
    #>
    param([hashtable] $Cfg, $League)

    if ($null -ne $League.RunMaintenanceOnDownload) { return [bool]$League.RunMaintenanceOnDownload }
    return [bool](Get-NovaSetting $Cfg 'Daemon.RunMaintenanceOnDownload' $true)
}

# The games a recon request applies to. BRE and FE answer "<game> REQUEST" by
# queueing a Recon Request to every board, with this board's own Recon Update
# and Config Update; it writes nothing itself, and the next PLANETARY sends it.
# Without it a board's recon reaches the others only at a reset or FE's 4-day
# Time Check (hub #273). Immortal Barons has no such command.
$Script:ReconRequestGames = @('BRE', 'FE')

function Test-NovaReconRequest {
    <#
        Whether the daemon asks every board for a recon in this league: a
        maintained BRE or FE league, by its own ReconRequest, else Daemon's
        (on by default).
    #>
    param([hashtable] $Cfg, $League)

    if (-not $League.GameFolder -or $Script:ReconRequestGames -notcontains $League.Game) { return $false }
    if ($null -ne $League.ReconRequest) { return [bool]$League.ReconRequest }
    return [bool](Get-NovaSetting $Cfg 'Daemon.ReconRequest' $true)
}

function Invoke-NovaReconRequest {
    <#
        Runs "<game> REQUEST" in each league that sends a recon request.
        Returns Ran and Failed counts, as Invoke-NovaAllMaintenance does.
    #>
    param([hashtable] $Cfg)

    $timeout = [int](Get-NovaSetting $Cfg 'Daemon.MaintenanceTimeoutSeconds' 300)
    $requestArgs = [string](Get-NovaSetting $Cfg 'Daemon.ReconRequestArgs' 'REQUEST')
    $ran = 0
    $failed = 0
    foreach ($league in (Get-NovaLeagues -Cfg $Cfg)) {
        if (-not (Test-NovaReconRequest -Cfg $Cfg -League $league)) { continue }
        if (Invoke-NovaGameMaintenance -League $league -TimeoutSeconds $timeout `
                -Arguments $requestArgs -What 'recon request') { $ran++ }
        else { $failed++ }
    }
    return [pscustomobject]@{ Ran = $ran; Failed = $failed }
}

function Invoke-NovaAllMaintenance {
    <#
        Returns Ran and Failed counts. Failures used to go uncounted, so a
        daemon whose game never ran still reported no errors.

        -Only runs just the leagues with those keys (BRE_555).

        Afterwards, warns about anything left in each league's inbound. Only
        leagues that ran are judged, and nothing downloads during maintenance,
        so everything there was there before it. A league that did not run
        keeps what its last run left.
    #>
    param([hashtable] $Cfg, [string[]] $Only)

    $timeout = [int](Get-NovaSetting $Cfg 'Daemon.MaintenanceTimeoutSeconds' 300)
    $ran = 0
    $failed = 0
    $unprocessed = [ordered]@{}
    if ($Script:Unprocessed) {
        foreach ($key in $Script:Unprocessed.Keys) { $unprocessed[$key] = $Script:Unprocessed[$key] }
    }
    foreach ($league in (Get-NovaLeagues -Cfg $Cfg)) {
        if (-not $league.GameFolder) { continue }
        if ($PSBoundParameters.ContainsKey('Only') -and $Only -notcontains $league.Key) { continue }
        if (Invoke-NovaGameMaintenance -League $league -TimeoutSeconds $timeout) { $ran++ }
        else { $failed++ }

        $names = @(Get-NovaUnprocessedPacket -InboundDir $league.InboundDir)
        $unprocessed[$league.Key] = $names
        if ($names.Count -gt 0) {
            Write-NovaLog WARN ("{0}: {1} file(s) still in inbound after maintenance: {2}" -f
                $league.Key, $names.Count, ($names -join ', '))
        }
    }
    $Script:Unprocessed = $unprocessed
    return [pscustomobject]@{ Ran = $ran; Failed = $failed }
}

# ============================================================================
#  Validation
# ============================================================================

function Test-NovaConfig {
    <#
        Collects every problem and reports them together, rather than stopping
        at the first. A sysop setting this up for the first time should get one
        complete list, not six runs.
    #>
    param([hashtable] $Cfg)

    $problems = [Collections.ArrayList]::new()
    $warnings = [Collections.ArrayList]::new()

    if (-not (Get-NovaSetting $Cfg 'Hub.Url'))       { $null = $problems.Add('Hub.Url is not set') }
    if (-not (Get-NovaSetting $Cfg 'Hub.ClientId'))  { $null = $problems.Add('Hub.ClientId is not set (or $env:HUB_CLIENT_ID)') }
    if (-not (Get-NovaSetting $Cfg 'Hub.ClientSecret')) { $null = $problems.Add('Hub.ClientSecret is not set (or $env:HUB_CLIENT_SECRET)') }

    $bbsName = Get-NovaSetting $Cfg 'Bbs.Name'
    if (-not $bbsName) { $null = $problems.Add('Bbs.Name is not set') }

    $archiveDays = Get-NovaSetting $Cfg 'Sync.ArchiveDays' 30
    if ($archiveDays -isnot [int] -or $archiveDays -lt 0) {
        $null = $problems.Add("Sync.ArchiveDays must be a whole number of days (0 keeps all), got '$archiveDays'")
    }

    $onDownload = Get-NovaSetting $Cfg 'Daemon.RunMaintenanceOnDownload' $true
    if ($onDownload -isnot [bool]) {
        $null = $problems.Add("Daemon.RunMaintenanceOnDownload must be `$true or `$false (got $onDownload)")
    }
    $reconRequest = Get-NovaSetting $Cfg 'Daemon.ReconRequest' $true
    if ($reconRequest -isnot [bool]) {
        $null = $problems.Add("Daemon.ReconRequest must be `$true or `$false (got $reconRequest)")
    }
    $reconInterval = Get-NovaSetting $Cfg 'Daemon.ReconRequestIntervalMinutes' 1440
    if ($reconInterval -isnot [int] -or $reconInterval -lt 1) {
        $null = $problems.Add("Daemon.ReconRequestIntervalMinutes must be a whole number of minutes (1 or more), got '$reconInterval'")
    }
    $reconArgs = Get-NovaSetting $Cfg 'Daemon.ReconRequestArgs' 'REQUEST'
    if ($reconArgs -isnot [string] -or -not $reconArgs.Trim()) {
        $null = $problems.Add("Daemon.ReconRequestArgs must be a command line, got '$reconArgs'")
    }
    elseif ($reconArgs -match $Script:UnsafeCommandPattern) {
        $null = $problems.Add("Daemon.ReconRequestArgs holds a character cmd.exe would act on (& | < > ^ % `" or a line break): $reconArgs")
    }

    $leagues = @(Get-NovaLeagues -Cfg $Cfg)
    if ($leagues.Count -eq 0) { $null = $warnings.Add('No enabled leagues configured') }

    # Every directory must be used by exactly one league. Two leagues sharing an
    # inbound folder is the classic copy-paste config error, and it silently
    # cross-delivers packets between games.
    $dirUsage = @{}

    foreach ($league in $leagues) {
        $label = $league.Key

        if (-not $league.Game -or $league.Game -notin @('BRE', 'FE', 'IB')) {
            $null = $problems.Add("${label}: Game must be 'BRE', 'FE' or 'IB'")
        }
        if ($league.Game -eq 'IB' -and $league.GameFolder -and
            -not (Test-Path -LiteralPath $league.GameCommand -PathType Leaf) -and
            -not (Get-Command $league.GameCommand -CommandType Application -ErrorAction SilentlyContinue)) {
            $null = $problems.Add("${label}: GameCommand is not a program this machine can run: $($league.GameCommand)")
        }
        if ($league.Number -notmatch '^\d{3}$') {
            $null = $problems.Add("${label}: Number must be exactly 3 digits (e.g. '015')")
        }
        foreach ($setting in @(
                @{ Name = 'GameCommand'; Value = $league.GameCommand },
                @{ Name = 'MaintenanceArgs'; Value = $league.MaintenanceArgs })) {
            if ([string]$setting.Value -match $Script:UnsafeCommandPattern) {
                $null = $problems.Add("${label}: $($setting.Name) holds a character cmd.exe would act on (& | < > ^ % `" or a line break): $($setting.Value)")
            }
        }
        if ($null -ne $league.ReconRequest -and $league.ReconRequest -isnot [bool]) {
            $null = $problems.Add("${label}: ReconRequest must be `$true or `$false (got $($league.ReconRequest))")
        }
        if ($null -ne $league.RunMaintenanceOnDownload -and $league.RunMaintenanceOnDownload -isnot [bool]) {
            $null = $problems.Add("${label}: RunMaintenanceOnDownload must be `$true or `$false (got $($league.RunMaintenanceOnDownload))")
        }
        if ($league.BbsIndex -isnot [int]) {
            $null = $problems.Add("${label}: BbsIndex is required and must be a number")
        }
        elseif ($league.BbsIndex -lt 1 -or $league.BbsIndex -gt 255) {
            $null = $problems.Add("${label}: BbsIndex must be between 1 and 255 (got $($league.BbsIndex))")
        }

        foreach ($pair in @(
                @{ Name = 'OutboundDir'; Value = $league.OutboundDir; Required = $true },
                @{ Name = 'InboundDir';  Value = $league.InboundDir;  Required = $true },
                @{ Name = 'GameFolder';  Value = $league.GameFolder;  Required = $false })) {

            if (-not $pair.Value) {
                if ($pair.Required) { $null = $problems.Add("${label}: $($pair.Name) is required") }
                continue
            }
            # Checked before existence, deliberately: a UNC GameFolder is wrong
            # whether or not the share happens to be reachable right now, and
            # "does not exist" would send you off diagnosing the wrong thing.
            #
            # BRE and FE are DOS programs, and DOS has no concept of UNC, so a
            # \\server\share path cannot be their working directory. PowerShell
            # handles it happily and then the game fails on its own file opens,
            # which is a miserable failure to chase. Map a drive letter, or keep
            # the game local.
            if ($pair.Value -match '^\\\\') {
                # Immortal Barons is a native program and can use one
                if ($pair.Name -eq 'GameFolder' -and $league.Game -eq 'IB') { }
                elseif ($pair.Name -eq 'GameFolder') {
                    $null = $problems.Add("${label}: GameFolder must not be a UNC path - the DOS game cannot use one. Map a drive letter instead: $($pair.Value)")
                }
                else {
                    $null = $warnings.Add("${label}: $($pair.Name) is a UNC path. The client can read it, but the game cannot, so make sure nothing hands this path to BRE/FE: $($pair.Value)")
                }
                continue
            }

            if (-not (Test-Path -LiteralPath $pair.Value -PathType Container)) {
                $null = $problems.Add("${label}: $($pair.Name) does not exist: $($pair.Value)")
                continue
            }

            $resolved = (Resolve-Path -LiteralPath $pair.Value).Path.ToLowerInvariant()
            if (-not $dirUsage.ContainsKey($resolved)) { $dirUsage[$resolved] = @() }
            $dirUsage[$resolved] += "${label}.$($pair.Name)"
        }

        if ($league.GameFolder -and (Test-Path -LiteralPath $league.GameFolder)) {
            if ($league.Game -eq 'IB' -and -not (Get-ChildItem -LiteralPath $league.GameFolder -File -ErrorAction SilentlyContinue |
                        Where-Object { $_.Name -ieq 'coord.pub' -or $_.Name -ieq 'coord.key' })) {
                $null = $warnings.Add("${label}: no coord.pub in $($league.GameFolder), so the game refuses the league's rules and roster (the client records the Coordinator's key from the hub on its next sync)")
            }
            Test-NovaNodesFile -League $league -BbsName $bbsName -Problems $problems -Warnings $warnings
        }
        else {
            $null = $warnings.Add("${label}: no GameFolder, so -Daemon cannot run maintenance for this league")
        }
    }

    foreach ($dir in $dirUsage.Keys) {
        if ($dirUsage[$dir].Count -gt 1) {
            $null = $problems.Add("Directory used by more than one league entry: $dir  <- $($dirUsage[$dir] -join ', ')")
        }
    }

    return [pscustomobject]@{ Problems = $problems; Warnings = $warnings }
}

function Test-NovaNodesFile {
    <#
        Cross-checks the game's own nodes.dat against the config. Catches the
        two classic misconfigurations: pointing at the wrong BBS index, and the
        BBS name in the config having drifted from the one in nodes.dat.

        The file is found case-insensitively because these are DOS-era files
        and the casing on disk is anyone's guess.
    #>
    param($League, [string] $BbsName, $Problems, $Warnings)

    $label = $League.Key
    $expected = $Script:NodesFile[$League.Game]
    if (-not $expected) { return }

    $nodesFile = Get-ChildItem -LiteralPath $League.GameFolder -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -ieq $expected } | Select-Object -First 1

    if (-not $nodesFile) {
        $null = $Warnings.Add("${label}: $expected not found in $($League.GameFolder)")
        return
    }

    # Six lines per entry - index, name, FidoNet address, city, state, country -
    # then blank lines up to the next. Read as fixed records, as nova-hub's and
    # the Python client's nodes_parser.py do: city, state and country may each
    # be blank, so a blank line does not by itself end an entry.
    $lines = @(Get-Content -LiteralPath $nodesFile.FullName -ErrorAction SilentlyContinue)
    $entries = @{}
    $hosts = @{}
    $routed = @{}
    $i = 0
    while ($i -lt $lines.Count) {
        if ([string]::IsNullOrWhiteSpace($lines[$i])) { $i++; continue }
        $lineNumber = $i + 1
        $indexLine = $lines[$i].Trim()
        $name = if ($i + 1 -lt $lines.Count) { $lines[$i + 1].Trim() } else { '' }
        $i += 6
        # ibnodes.dat's optional seventh line, a board's signing key. Only a
        # key: a file with no blank line between entries has the next index there.
        if ($i -lt $lines.Count -and $lines[$i].Trim() -match '^[0-9A-F]{64}\z') { $i++ }

        # The index line may carry routing info: "1 HOST 2 3 4", which is how
        # the hub's own entry is written. Take the first token as the index.
        $tokens = @($indexLine -split '\s+')
        $index = 0
        if (-not [int]::TryParse($tokens[0], [ref]$index)) {
            # A warning, not a problem: a problem stops the sync that would
            # fetch a corrected nodelist.
            $null = $Warnings.Add("${label}: line ${lineNumber} of $($nodesFile.Name) should start with a BBS index: '$indexLine'")
            continue
        }
        if ($entries.ContainsKey($index)) {
            $null = $Problems.Add("${label}: duplicate BBS index $index in $($nodesFile.Name)")
            continue
        }
        $entries[$index] = $name
        if ($tokens.Count -ge 3 -and $tokens[1] -ieq 'HOST') {
            $hosts[$index] = $true
            foreach ($token in $tokens[2..($tokens.Count - 1)]) {
                $target = 0
                if ([int]::TryParse($token, [ref]$target)) { $routed[$target] = $true }
            }
        }
    }

    # "1 HOST 2 3" sends traffic for 2 and 3 through 1, the hub. A node outside
    # every HOST line is sent to directly, past the hub (nova-client #19).
    $direct = @($entries.Keys | Where-Object { -not $hosts.ContainsKey($_) -and -not $routed.ContainsKey($_) } |
        Sort-Object)
    # Immortal Barons' roster has no HOST lines: the client hands everything
    # to the hub regardless.
    if ($direct.Count -gt 0 -and $League.Game -ne 'IB') {
        $null = $Warnings.Add("${label}: no HOST line in $($nodesFile.Name) routes for $($direct -join ', '), so the game sends to them directly rather than through the hub")
    }

    if (-not $entries.ContainsKey([int]$League.BbsIndex)) {
        $null = $Problems.Add("${label}: BbsIndex $($League.BbsIndex) has no entry in $($nodesFile.Name)")
        return
    }

    $nameInFile = $entries[[int]$League.BbsIndex]
    # A warning, not a problem (nova-client #125): the game goes by index and
    # address, and a problem stops the sync that would fetch a corrected file.
    if ($BbsName -and $nameInFile -and ($nameInFile.Trim() -ine $BbsName.Trim())) {
        $null = $Warnings.Add("${label}: Bbs.Name '$BbsName' does not match '$nameInFile' at index $($League.BbsIndex) in $($nodesFile.Name). Either the config's name is out of date, or index $($League.BbsIndex) is another board's")
    }
}

function Test-NovaConnection {
    <#
        Signs in to the hub, then compares the config's leagues with what the
        hub has for this BBS (GET /me). Syncs nothing. Returns 0 when the
        credentials work and nothing in the config would make the hub refuse a
        packet, 1 when something would, 2 when the hub settings are missing.
        The Python client's --test-connection prints the same report.
    #>
    param([hashtable] $Cfg)

    $hub = [string](Get-NovaSetting $Cfg 'Hub.Url' '')
    $clientId = [string](Get-NovaSetting $Cfg 'Hub.ClientId' '')
    $secret = [string](Get-NovaSetting $Cfg 'Hub.ClientSecret' '')
    if (-not $hub -or -not $clientId -or -not $secret) {
        Write-NovaLog ERROR 'Hub.Url, Hub.ClientId and Hub.ClientSecret must all be set'
        return 2
    }
    $hub = $hub.TrimEnd('/')

    Write-Host "Testing the connection to $hub as $clientId"
    Write-Host ''

    $body = @{ grant_type = 'client_credentials'; client_id = $clientId; client_secret = $secret }
    $result = Invoke-NovaRequest -Method 'POST' -Uri "$hub/service/api/v1/auth/token" -Body $body `
        -ContentType 'application/x-www-form-urlencoded' -TimeoutSec 30

    if ($result.Transport -or $result.StatusCode -eq 0) {
        Write-Host "FAILED   Could not reach the hub: $($result.Detail)" -ForegroundColor Red
        Write-Host '         Check Hub.Url, and that this machine can reach it.'
        return 1
    }
    $data = $null
    if ($result.Ok) { $data = ConvertFrom-NovaJson $result.Content }
    if ($null -eq $data -or -not $data.access_token) {
        $hint = switch ($result.StatusCode) {
            401 { 'The client ID or secret is wrong, or the BBS is disabled on the hub. If they came from a claim link, copy them again; otherwise ask the hub admin.' }
            429 { 'Too many failed attempts from this address. Wait a few minutes and try again.' }
            404 { 'Nothing answered at that address. Check Hub.Url points at a Nova Hub.' }
            default { 'Check Hub.Url points at a Nova Hub.' }
        }
        Write-Host "FAILED   The hub did not authenticate this BBS (HTTP $($result.StatusCode))." -ForegroundColor Red
        Write-Host "         $hint"
        return 1
    }

    Write-Host 'Authenticated Successfully' -ForegroundColor Green

    $me = Invoke-NovaRequest -Method 'GET' -Uri "$hub/service/api/v1/me" -TimeoutSec 30 `
        -Headers @{ Authorization = "Bearer $($data.access_token)" }
    if ($me.StatusCode -eq 404) {
        Write-Host ''
        Write-Host 'This hub does not report league memberships (it is older than this'
        Write-Host 'client), so your leagues could not be checked against it.'
        return 0
    }
    $account = $null
    if ($me.Ok) { $account = ConvertFrom-NovaJson $me.Content }
    if ($null -eq $account) {
        Write-Host "FAILED   The hub would not report this BBS's leagues (HTTP $($me.StatusCode))." -ForegroundColor Red
        return 1
    }
    return Compare-NovaLeagues -Cfg $Cfg -Account $account
}

function Compare-NovaLeagues {
    <# Prints how the config's leagues line up with the hub's; returns 1 on any problem. #>
    param([hashtable] $Cfg, $Account)

    $problems = 0
    Write-Host "The hub knows this BBS as $($Account.bbs_name) ($($Account.client_id))"

    # -ne on strings ignores case. A name that differs is only a label (#127).
    $configuredName = [string](Get-NovaSetting $Cfg 'Bbs.Name' '')
    if ($configuredName.Trim() -ne ([string]$Account.bbs_name).Trim()) {
        Write-Host ''
        Write-Host "WARNING  Bbs.Name is '$configuredName', but the hub has '$($Account.bbs_name)'." -ForegroundColor Yellow
        Write-Host "         It's only a label: BRE and FE route by BBS index and FidoNet address, so"
        Write-Host '         packets still go where they should if the index is right. Check each'
        Write-Host "         league's BbsIndex against the hub's below. (Immortal Barons compares"
        Write-Host "         the hub's roster with the BoardID in the game's own bbs.cfg instead.)"
    }
    Write-Host ''

    $onHub = @{}
    foreach ($league in @($Account.leagues)) { $onHub[[string]$league.league_id] = $league }
    $local = @{}
    $anyEnabled = $false
    foreach ($league in @(Get-NovaLeagues -Cfg $Cfg -IncludeDisabled)) {
        if (-not $league.LeagueId) { continue }
        $local[$league.LeagueId] = $league
        if ($league.Enabled) { $anyEnabled = $true }
    }

    if ($onHub.Count -eq 0 -and -not $anyEnabled) {
        Write-Host 'No leagues yet, on the hub or in this config. The connection works;'
        Write-Host 'the hub admin will add your BBS to a league and tell you its BBS index.'
        return 0
    }

    $ids = @(@($onHub.Keys) + @($local.Keys) | Sort-Object -Unique)
    foreach ($id in $ids) {
        $hubLeague = $onHub[$id]
        $mine = $local[$id]
        if ($hubLeague -and -not $mine) {
            Write-Host "WARNING  $id  The hub has this BBS in $id as #$($hubLeague.bbs_index), but it is not in the config." -ForegroundColor Yellow
        }
        elseif ($hubLeague -and -not $mine.Enabled) {
            Write-Host "NOTE     $id  The hub has this BBS as #$($hubLeague.bbs_index); the league is disabled in the config."
        }
        elseif ($hubLeague -and "$($mine.BbsIndex)" -ne "$($hubLeague.bbs_index)") {
            $problems++
            Write-Host "ERROR    $id  The config has BbsIndex = $($mine.BbsIndex), but the hub has this BBS as #$($hubLeague.bbs_index)." -ForegroundColor Red
            Write-Host '                The hub will refuse packets sent as the wrong index.'
        }
        elseif ($hubLeague) {
            Write-Host "OK       $id  BBS #$($hubLeague.bbs_index)" -ForegroundColor Green
        }
        elseif ($mine.Enabled) {
            $problems++
            Write-Host "ERROR    $id  The league is enabled in the config, but the hub does not have this BBS in $id." -ForegroundColor Red
            Write-Host '                The hub will refuse its packets. Ask the hub admin, or disable it.'
        }
    }

    Write-Host ''
    if ($problems -gt 0) {
        $plural = if ($problems -eq 1) { '' } else { 's' }
        Write-Host "Connection test found $problems problem$plural." -ForegroundColor Red
        return 1
    }
    Write-Host 'Connection test passed.' -ForegroundColor Green
    return 0
}

function Show-NovaValidation {
    param($Result)

    foreach ($warning in $Result.Warnings) { Write-NovaLog WARN $warning }

    if ($Result.Problems.Count -eq 0) {
        Write-NovaLog INFO 'Configuration is valid'
        return $true
    }

    Write-NovaLog ERROR "Configuration has $($Result.Problems.Count) problem(s):"
    foreach ($problem in $Result.Problems) { Write-Host "  - $problem" -ForegroundColor Red }
    return $false
}

# ============================================================================
#  Daemon
# ============================================================================

$Script:ShutdownRequested = $false

function Register-NovaShutdownHandler {
    try {
        # NB: do not name these $sender / $eventArgs. Both are PowerShell
        # automatic variables in an event context, and assigning to an
        # automatic variable is exactly what silently broke the old
        # run_nova_cycle.ps1 (it used $matches, which -match overwrites).
        $handler = [ConsoleCancelEventHandler] {
            param($cancelSource, $cancelArgs)
            $cancelArgs.Cancel = $true         # don't let .NET kill us mid-write
            $Script:ShutdownRequested = $true
            Write-Host ''
            Write-Host 'Shutdown requested, finishing current cycle...' -ForegroundColor Yellow
        }
        [Console]::add_CancelKeyPress($handler)
    }
    catch {
        # No console (e.g. running as a Scheduled Task) - nothing to hook.
        Write-NovaLog DEBUG 'No console available for Ctrl+C handling'
    }
}

function Wait-NovaInterval {
    <#
        Sleeps in one-second slices so a Ctrl+C is noticed immediately rather
        than at the end of a two-minute nap.
    #>
    param([int] $Seconds)
    for ($i = 0; $i -lt $Seconds; $i++) {
        if ($Script:ShutdownRequested) { return }
        Start-Sleep -Seconds 1
    }
}

function Start-NovaDaemon {
    param([hashtable] $Cfg)

    $syncInterval = [int](Get-NovaSetting $Cfg 'Daemon.SyncIntervalSeconds' 120)
    $maintInterval = [int](Get-NovaSetting $Cfg 'Daemon.MaintenanceIntervalSeconds' 600)
    $maintOnDownload = [bool](Get-NovaSetting $Cfg 'Daemon.RunMaintenanceOnDownload' $true)
    $leagues = @(Get-NovaLeagues -Cfg $Cfg)
    # The leagues that run maintenance at all, and of them those that run it
    # as soon as their packets arrive
    $maintained = @($leagues | Where-Object { $_.GameFolder } | ForEach-Object { $_.Key })
    $onDownload = @($leagues | Where-Object {
            $_.GameFolder -and (Test-NovaMaintenanceOnDownload -Cfg $Cfg -League $_) } |
            ForEach-Object { $_.Key })
    # The BRE and FE leagues that ask every board for a recon, and how often
    $requesting = @($leagues | Where-Object { Test-NovaReconRequest -Cfg $Cfg -League $_ } |
            ForEach-Object { $_.Key })
    $requestInterval = [int](Get-NovaSetting $Cfg 'Daemon.ReconRequestIntervalMinutes' 1440)

    # The version and hub are already on the startup banner in Invoke-NovaMain.
    Write-NovaLog INFO 'Daemon mode'
    Write-NovaLog INFO "Sync every ${syncInterval}s, maintenance every ${maintInterval}s"
    Write-NovaLog INFO "Run maintenance on download: $maintOnDownload"
    foreach ($league in $leagues) {
        if ($null -ne $league.RunMaintenanceOnDownload) {
            Write-NovaLog INFO "  $($league.Key): $([bool]$league.RunMaintenanceOnDownload)"
        }
    }
    if ($requesting.Count -gt 0) {
        Write-NovaLog INFO "Recon request every ${requestInterval} min: $($requesting -join ', ')"
    }
    Write-NovaLog INFO 'Press Ctrl+C to stop'

    Register-NovaShutdownHandler

    $stats = [ordered]@{
        start_time         = Get-Date
        sync_count         = 0
        maintenance_count  = 0
        packets_uploaded   = 0
        packets_downloaded = 0
        errors             = 0
    }

    $lastSync = [datetime]::MinValue
    $lastMaintenance = [datetime]::MinValue
    $lastRequest = [datetime]::MinValue

    while (-not $Script:ShutdownRequested) {
        try {
            $now = Get-Date

            if (($now - $lastSync).TotalSeconds -ge $syncInterval) {
                $result = Invoke-NovaSync -Cfg $Cfg
                $lastSync = Get-Date
                $stats.sync_count++
                $stats.packets_uploaded += $result.Uploaded
                $stats.packets_downloaded += $result.Downloaded
                $stats.errors += $result.Errors

                # Only the leagues packets arrived for, of those that want
                # it. On a board that also plays IB a broadcast arrives nearly
                # every sync, and running every league each time ran BRE and
                # FE hundreds of times a day for nothing (#64).
                $due = @($result.Arrived | Where-Object { $onDownload -contains $_ })
                if ($result.Downloaded -gt 0 -and $due.Count -eq 0) {
                    Write-NovaLog INFO "$($result.Downloaded) packet(s) arrived; maintenance waits for its schedule"
                }
                elseif ($result.Downloaded -gt 0) {
                    Write-NovaLog INFO "$($result.Downloaded) packet(s) arrived; running maintenance now for $($due -join ', ')"
                    $maint = Invoke-NovaAllMaintenance -Cfg $Cfg -Only $due
                    $stats.maintenance_count += $maint.Ran
                    $stats.errors += $maint.Failed
                    # Reset the scheduled clock too, so we don't immediately run
                    # a second time for the same batch of packets - but only if
                    # every league ran: one left out would otherwise wait as
                    # long as packets keep arriving.
                    if (@($maintained | Where-Object { $due -notcontains $_ }).Count -eq 0) {
                        $lastMaintenance = Get-Date
                    }

                    # Send the replies maintenance just wrote now, rather than
                    # a sync interval from now.
                    $replies = Invoke-NovaSync -Cfg $Cfg -UploadOnly
                    $stats.packets_uploaded += $replies.Uploaded
                    $stats.errors += $replies.Errors
                }
            }
            # Never run maintenance before the first sync has happened - on a
            # cold start there is nothing to process yet.
            elseif ($lastSync -ne [datetime]::MinValue -and
                    ($now - $lastMaintenance).TotalSeconds -ge $maintInterval) {
                $maint = Invoke-NovaAllMaintenance -Cfg $Cfg
                $stats.maintenance_count += $maint.Ran
                $stats.errors += $maint.Failed
                $lastMaintenance = Get-Date
            }

            # The first request goes after the first maintenance, then one per
            # interval. The next maintenance sends what it queued, so it need
            # not line up with the maintenance schedule.
            if ($requesting.Count -gt 0 -and $lastMaintenance -ne [datetime]::MinValue -and
                    ((Get-Date) - $lastRequest).TotalMinutes -ge $requestInterval) {
                $req = Invoke-NovaReconRequest -Cfg $Cfg
                $stats.errors += $req.Failed
                # Also after a failure: retrying every 10 s would not help.
                $lastRequest = Get-Date
            }

            if ($Script:ShutdownRequested) { break }

            # Wake for whichever is due first, but check in at least every 10s.
            # Recomputing from actual elapsed time rather than trusting the
            # timer means a laptop resuming from sleep doesn't skip a cycle.
            $syncWait = $syncInterval - ((Get-Date) - $lastSync).TotalSeconds

            $maintWait = [double]::MaxValue
            if ($lastSync -ne [datetime]::MinValue) {
                $maintWait = $maintInterval - ((Get-Date) - $lastMaintenance).TotalSeconds
            }

            # Clamped with comparisons rather than [Math]::Min/Max on purpose.
            # Until maintenance has run once, $lastMaintenance is DateTime.MinValue
            # and $maintWait is about -6.4e10 - correct, meaning "long overdue" -
            # but [Math]::Max(1, $x) resolves to the Int32 overload from the
            # literal 1 and throws converting a number that size. Everything here
            # stays [double] until the single cast at the end.
            $wait = $syncWait
            if ($maintWait -lt $wait) { $wait = $maintWait }
            if ($wait -gt 10) { $wait = 10 }
            if ($wait -lt 1)  { $wait = 1 }
            Wait-NovaInterval -Seconds ([int]$wait)
        }
        catch {
            # A daemon that dies on a transient error is worse than useless -
            # it stops delivering packets and nobody notices until the league
            # complains. Log, count it, and carry on.
            Write-NovaLog ERROR "Daemon cycle error: $($_.Exception.Message)"
            if ($VerbosePreference -eq 'Continue') { Write-Host $_.ScriptStackTrace -ForegroundColor DarkGray }
            $stats.errors++
            Start-Sleep -Seconds 5
        }
    }

    $uptime = (Get-Date) - $stats.start_time
    Write-NovaLog INFO '=== Daemon stopped ==='
    Write-NovaLog INFO ("Uptime: {0:dd\.hh\:mm\:ss}" -f $uptime)
    Write-NovaLog INFO "Syncs: $($stats.sync_count)  Maintenance runs: $($stats.maintenance_count)"
    Write-NovaLog INFO "Uploaded: $($stats.packets_uploaded)  Downloaded: $($stats.packets_downloaded)  Errors: $($stats.errors)"

    return $(if ($stats.errors -gt 0) { 1 } else { 0 })
}

# ============================================================================
#  Entry point
# ============================================================================

function Invoke-NovaMain {
    if ($ShowVersion) {
        Write-Host "nova-client ($Script:RuntimeLabel) $Script:NovaClientVersion"
        return 0
    }

    try {
        $cfg = Import-NovaConfig -Path $Config
    }
    catch {
        Write-NovaLog ERROR $_.Exception.Message
        return 2
    }

    # Before validation: proving the credentials must not wait on directories
    # and nodes files that may not be set up yet.
    if ($TestConnection) { return Test-NovaConnection -Cfg $cfg }

    $validation = Test-NovaConfig -Cfg $cfg
    if ($Validate) {
        return $(if (Show-NovaValidation $validation) { 0 } else { 2 })
    }

    # Directories that don't exist and credentials that aren't set are worth
    # failing on before we touch the network, the same way the Python client
    # validates at construction time.
    if ($validation.Problems.Count -gt 0) {
        $null = Show-NovaValidation $validation
        Write-NovaLog ERROR 'Refusing to run with an invalid configuration (use -Validate for detail)'
        return 2
    }
    foreach ($warning in $validation.Warnings) { Write-NovaLog WARN $warning }

    # Printed once per process, not once per sync. It used to live in
    # Invoke-NovaSync, so a daemon reintroduced itself every couple of minutes
    # and the log read like a series of restarts.
    Write-NovaLog INFO "Nova Hub Client $Script:NovaClientVersion starting"
    Write-NovaLog INFO "BBS: $(Get-NovaSetting $cfg 'Bbs.Name' '(unnamed)')"
    Write-NovaLog INFO "Hub: $(Get-NovaSetting $cfg 'Hub.Url')"

    # One instance per config file. Two daemons against one config will both
    # claim the same packets and both try to run the game in the same folder.
    #
    # SHA256, not MD5: .NET Framework refuses MD5 outright on a Windows host with
    # FIPS mode on, and this ran before anything else.
    $configKey = (Resolve-Path -LiteralPath $Config).Path.ToLowerInvariant()
    $hash = [BitConverter]::ToString(
        [Security.Cryptography.SHA256]::Create().ComputeHash(
            [Text.Encoding]::UTF8.GetBytes($configKey))).Replace('-', '').Substring(0, 32)
    $mutex = $null
    $acquired = $false
    try {
        try { $mutex = New-Object System.Threading.Mutex($false, "Global\NovaClient-$hash") }
        catch [UnauthorizedAccessException] {
            # The mutex exists, so a client holds it, and its default security
            # shuts this account out: the scheduled task, running as SYSTEM,
            # while a sysop runs -Once. Falling back to Local\ here, as this
            # used to, let the two run side by side.
            Write-NovaLog ERROR "Another Nova Client is already running with this config, under another account (the scheduled task?): $Config"
            return 3
        }
        catch { $mutex = New-Object System.Threading.Mutex($false, "Local\NovaClient-$hash") }

        try { $acquired = $mutex.WaitOne(0) }
        catch [Threading.AbandonedMutexException] { $acquired = $true }

        if (-not $acquired) {
            Write-NovaLog ERROR "Another Nova Client is already running with this config: $Config"
            return 3
        }

        if ($Daemon) { return Start-NovaDaemon -Cfg $cfg }

        $result = Invoke-NovaSync -Cfg $cfg
        return $(if ($result.Errors -gt 0) { 1 } else { 0 })
    }
    finally {
        if ($mutex) {
            if ($acquired) { $mutex.ReleaseMutex() }
            $mutex.Dispose()
        }
        $ProgressPreference = $Script:OriginalProgressPreference
    }
}

function Invoke-NovaEntryPoint {
    <#
        Returns the process exit code; it must NOT call `exit` itself.

        This file is dot-sourced, and `exit` in a dot-sourced script ends only
        that script's own invocation - control returns to the launcher, which
        then falls off its end and exits 0. Every non-zero exit code was
        silently flattened to success until this was hoisted into a function
        that returns instead. The launcher does the exiting.
    #>
    if (@($Validate, $TestConnection, $Once, $Daemon | Where-Object { $_ }).Count -gt 1) {
        Write-NovaLog ERROR 'Specify only one of -Validate, -TestConnection, -Once or -Daemon'
        return 2
    }

    try {
        return Invoke-NovaMain
    }
    catch {
        Write-NovaLog ERROR "Unhandled error: $($_.Exception.Message)"
        Write-Host $_.ScriptStackTrace -ForegroundColor DarkGray
        return 1
    }
}
