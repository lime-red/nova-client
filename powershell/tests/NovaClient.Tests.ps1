#Requires -Modules Pester
<#
    Integration tests for the PowerShell Nova Client.

    These run the real script as a child process against the Python mock hub in
    python/tests/mock_server.py - the same mock the Python client's own tests
    use, so both implementations are held to one definition of the API.

    Run:
        Invoke-Pester -Path powershell/tests

    A target is only included if its interpreter is present, so on Linux only
    NovaClient-PS7.ps1 is exercised - that is what CI covers. Run this on the
    Windows BBS box to cover NovaClient-WinPS5.ps1 as well.
#>

# --- Discovery scope ---------------------------------------------------------
# Pester evaluates `Describe -ForEach` during discovery, which happens BEFORE
# any BeforeAll runs. The target list therefore has to be built out here; if it
# is built inside BeforeAll the -ForEach sees $null and every case runs once
# with an empty $_.
$RepoRoot = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$PsDir    = Join-Path $RepoRoot 'powershell'

# A target is only included if its interpreter actually exists here, rather
# than being included and skipped: Pester's -Skip is awkward to drive from a
# -ForEach item, and an absent shell is not a skipped test, it is a target that
# does not apply to this machine. Windows PowerShell 5.1 exists only on Windows.
$Targets = @()
if (Get-Command pwsh -ErrorAction SilentlyContinue) {
    $Targets += @{
        Name   = 'PS7'
        Shell  = 'pwsh'
        Script = Join-Path $PsDir 'NovaClient-PS7.ps1'
    }
}
if (Get-Command powershell.exe -ErrorAction SilentlyContinue) {
    $Targets += @{
        Name   = 'WinPS5'
        Shell  = 'powershell.exe'
        Script = Join-Path $PsDir 'NovaClient-WinPS5.ps1'
    }
}
if ($Targets.Count -eq 0) { throw 'No PowerShell interpreter found to test against.' }

BeforeAll {
    $Script:RepoRoot   = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
    $Script:PsDir      = Join-Path $Script:RepoRoot 'powershell'
    # The seeded wrapper around python/tests/mock_server.py: same mock, plus
    # an inbound packet and a nodelist already waiting for us.
    $Script:MockServer = Join-Path $Script:PsDir 'tests/seeded_hub.py'
    $Script:ExpectedPacket = Join-Path $Script:PsDir 'tests/expected_packet.bin'
    # A free port, not 8000: a dev box often has a real hub there, which then
    # answers /health and fails every test with a 405 on /__test__/reset.
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $Script:HubPort = $listener.LocalEndpoint.Port
    $listener.Stop()
    $Script:HubUrl     = "http://127.0.0.1:$Script:HubPort"

    function Start-MockHub {
        [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseShouldProcessForStateChangingFunctions', '')]
        [CmdletBinding()] param()

        # Prefer a virtualenv interpreter: the mock hub needs fastapi and
        # uvicorn, which the system python almost certainly does not have.
        $candidates = @(
            (Join-Path $Script:RepoRoot '.venv/bin/python')
            (Join-Path $Script:RepoRoot 'python/.venv/bin/python')
            (Join-Path $Script:RepoRoot '.venv/Scripts/python.exe')
            (Join-Path $Script:RepoRoot 'python/.venv/Scripts/python.exe')
        )
        $python = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
        if (-not $python) {
            $python = if (Get-Command python3 -ErrorAction SilentlyContinue) { 'python3' } else { 'python' }
        }

        # A directory of this run's own, so two runs never share a log
        $Script:MockLogDir = Join-Path ([IO.Path]::GetTempPath()) ("nova-mockhub-" + [guid]::NewGuid().ToString('N'))
        $null = New-Item -ItemType Directory -Path $Script:MockLogDir -Force
        $proc = Start-Process -FilePath $python -ArgumentList @($Script:MockServer, $Script:HubPort) `
            -PassThru -RedirectStandardOutput (Join-Path $Script:MockLogDir 'mockhub.out') `
            -RedirectStandardError (Join-Path $Script:MockLogDir 'mockhub.err')

        # Wait for it to answer, rather than sleeping a fixed amount and hoping.
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $deadline) {
            try {
                $null = Invoke-RestMethod -Uri "$Script:HubUrl/health" -TimeoutSec 2
                return $proc
            }
            catch { Start-Sleep -Milliseconds 250 }
        }
        $hint = Get-Content (Join-Path $Script:MockLogDir 'mockhub.err') -Raw -ErrorAction SilentlyContinue
        throw "Mock hub did not become ready within 30s (using '$python').`n$hint"
    }

    function New-TestWorkspace {
        [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseShouldProcessForStateChangingFunctions', '')]
        [CmdletBinding()]
        <#
            Builds a throwaway tree with outbound/inbound/game dirs, a nodes.dat
            that agrees with the config, and a config.psd1 pointing at all of it.
        #>
        param([int] $BbsIndex = 2, [string] $BbsName = 'Test BBS')

        $root = Join-Path ([IO.Path]::GetTempPath()) ("nova-test-" + [guid]::NewGuid().ToString('N'))
        $outbound = Join-Path $root 'outbound'
        $inbound  = Join-Path $root 'inbound'
        $game     = Join-Path $root 'game'
        $archive  = Join-Path $root 'sent'
        foreach ($dir in @($root, $outbound, $inbound, $game, $archive)) {
            $null = New-Item -ItemType Directory -Path $dir -Force
        }

        # 6 lines per entry then a blank line: index, name, fido, city, state, country.
        # The hub's own entry leads with "1 HOST ..." routing info, exactly as a
        # real nodelist does - the fixture used to omit it, which is why the
        # parser could drop that line unnoticed.
        @(
            '1 HOST 2 3 4', 'Nova Hub', '135:1/1', 'Brisbane', 'QLD', 'AUS', ''
            "$BbsIndex", $BbsName, '1:2/3', 'Somewhere', 'Somestate', 'Somewhere', ''
        ) | Set-Content -LiteralPath (Join-Path $game 'BRNODES.DAT')

        $configPath = Join-Path $root 'config.psd1'
        @"
@{
    Hub = @{
        Url          = '$Script:HubUrl'
        ClientId     = 'test_client'
        ClientSecret = 'test_secret'
    }
    Bbs  = @{ Name = '$BbsName' }
    Sync = @{
        SentAction        = 'archive'
        ArchiveDir        = '$($archive.Replace('\','\\'))'
        MaxRetries        = 2
        RetryDelaySeconds = 1
        TimeoutSeconds    = 15
        MetricsFile       = '$((Join-Path $root 'metrics.json').Replace('\','\\'))'
    }
    Daemon = @{
        SyncIntervalSeconds        = 5
        MaintenanceIntervalSeconds = 3600
        MaintenanceTimeoutSeconds  = 30
        RunMaintenanceOnDownload   = `$false
    }
    Leagues = @(
        @{
            Game        = 'BRE'
            Number      = '555'
            Enabled     = `$true
            BbsIndex    = $BbsIndex
            OutboundDir = '$($outbound.Replace('\','\\'))'
            InboundDir  = '$($inbound.Replace('\','\\'))'
            GameFolder  = '$($game.Replace('\','\\'))'
        }
    )
}
"@ | Set-Content -LiteralPath $configPath -Encoding UTF8

        return [pscustomobject]@{
            Root = $root; Config = $configPath; Outbound = $outbound
            Inbound = $inbound; Game = $game; Archive = $archive
            Metrics = Join-Path $root 'metrics.json'
        }
    }

    function Set-NodelistCheck {
        <#
            The default is 'bootstrap', which fetches a nodelist only when there
            is none locally - so the caching tests have to opt into 'always' to
            have anything to cache.
        #>
        [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseShouldProcessForStateChangingFunctions', '')]
        [CmdletBinding()]
        param([string] $ConfigPath, [string] $Mode)

        (Get-Content -LiteralPath $ConfigPath -Raw).Replace(
            'MetricsFile       =', "NodelistCheck     = '$Mode'`n        MetricsFile       =") |
            Set-Content -LiteralPath $ConfigPath
    }

    function Invoke-Client {
        param($Target, [string] $ConfigPath, [string[]] $ClientArgs)
        $all = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $Target.Script,
                 '-Config', $ConfigPath) + $ClientArgs
        $output = & $Target.Shell @all 2>&1
        return [pscustomobject]@{
            ExitCode = $LASTEXITCODE
            Output   = ($output | Out-String)
        }
    }

    $Script:MockProc = Start-MockHub
}

AfterAll {
    if ($Script:MockProc -and -not $Script:MockProc.HasExited) {
        Stop-Process -Id $Script:MockProc.Id -Force -ErrorAction SilentlyContinue
    }
    if ($Script:MockLogDir) {
        Remove-Item -LiteralPath $Script:MockLogDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Describe 'Static analysis' {
    It 'both scripts parse without syntax errors' {
        foreach ($name in @('NovaClient-WinPS5.ps1', 'NovaClient-PS7.ps1',
                            'NovaClient.Common.ps1', 'Install-NovaClientTask.ps1')) {
            $path = Join-Path $Script:PsDir $name
            $errors = $null
            $null = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$null, [ref]$errors)
            $errors | Should -BeNullOrEmpty -Because "$name should parse cleanly"
        }
    }

    It 'both launchers dot-source the shared implementation' {
        # The shared code used to be duplicated in both files and kept in sync
        # by a diff test. Now there is one copy; this asserts it stays wired up,
        # and that neither launcher has quietly grown its own logic again.
        foreach ($name in @('NovaClient-WinPS5.ps1', 'NovaClient-PS7.ps1')) {
            $path = Join-Path $Script:PsDir $name
            $text = Get-Content -LiteralPath $path -Raw
            $text | Should -Match '\.\s+\$commonPath' -Because "$name should dot-source the common file"

            # A launcher is a transport plus a few lines of wiring. If one grows
            # past this, shared logic has probably leaked back into it.
            (Get-Content -LiteralPath $path).Count |
                Should -BeLessThan 300 -Because "$name should hold transport only"
        }
    }

    It 'the shared implementation stays compatible with Windows PowerShell 5.1' {
        # NovaClient.Common.ps1 runs under both hosts, and CI runs on Linux
        # where only pwsh exists - so a 7-only construct would sail through
        # every other test here and fail on the Windows BBS box instead.
        # PSUseCompatibleSyntax parses against the 5.1 grammar to catch it.
        if (-not (Get-Module -ListAvailable PSScriptAnalyzer)) {
            Set-ItResult -Skipped -Because 'PSScriptAnalyzer is not installed'
            return
        }

        $settings = @{
            IncludeRules = @('PSUseCompatibleSyntax')
            Rules        = @{
                PSUseCompatibleSyntax = @{
                    Enable         = $true
                    TargetVersions = @('5.1', '7.0')
                }
            }
        }
        $found = Invoke-ScriptAnalyzer `
            -Path (Join-Path $Script:PsDir 'NovaClient.Common.ps1') -Settings $settings

        # Read the rule text if this fails: it names the construct and the line.
        # Either rewrite it in 5.1-compatible form, or fork the file - see the
        # rule documented at the top of NovaClient.Common.ps1.
        $found | Should -BeNullOrEmpty -Because (
            'shared code must run on 5.1: ' + (($found | ForEach-Object {
                "line $($_.Line): $($_.Message)" }) -join '; '))
    }

    It 'the config example is valid PowerShell data' {
        $example = Join-Path $Script:PsDir 'config.psd1.example'
        $cfg = Import-PowerShellDataFile -LiteralPath $example
        $cfg.Hub | Should -Not -BeNullOrEmpty
        $cfg.Leagues | Should -Not -BeNullOrEmpty
        $cfg.Leagues[0].BbsIndex | Should -BeOfType [int]
    }
}

Describe 'Nova Client <_.Name>' -ForEach $Targets {

    BeforeEach {
        $Script:Ws = New-TestWorkspace
        # Downloading marks a packet read hub-side, so every test starts from a
        # freshly seeded hub rather than inheriting the previous test's leftovers.
        $null = Invoke-RestMethod -Method Post -Uri "$Script:HubUrl/__test__/reset" -TimeoutSec 5
    }

    AfterEach {
        if ($Script:Ws -and (Test-Path $Script:Ws.Root)) {
            Remove-Item -LiteralPath $Script:Ws.Root -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    Context 'validation' {
        It 'accepts a good config' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Configuration is valid'
        }

        It 'reports a missing directory rather than crashing' {
            (Get-Content $Script:Ws.Config -Raw).Replace(
                $Script:Ws.Inbound.Replace('\', '\\'), 'Z:\does\not\exist') |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'InboundDir does not exist'
        }

        It 'rejects a BbsIndex outside 1-255' {
            (Get-Content $Script:Ws.Config -Raw).Replace('BbsIndex    = 2', 'BbsIndex    = 999') |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'between 1 and 255'
        }

        It 'warns, without failing, about a Bbs.Name that disagrees with nodes.dat (#125)' {
            (Get-Content $Script:Ws.Config -Raw).Replace("Name = 'Test BBS'", "Name = 'Wrong Name'") |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'does not match'
        }

        It 'catches two leagues sharing a directory' {
            $extra = @"
        @{
            Game = 'FE'; Number = '555'; Enabled = `$true; BbsIndex = 2
            OutboundDir = '$($Script:Ws.Outbound.Replace('\','\\'))'
            InboundDir  = '$($Script:Ws.Inbound.Replace('\','\\'))'
        }
"@
            (Get-Content $Script:Ws.Config -Raw).Replace('    )', "$extra`n    )") |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'more than one league'
        }

        It 'reads a nodes.dat whose index line carries HOST routing' {
            # "1 HOST 2 3 4" is how the hub's own entry is written, so it is in
            # every real nodelist. Parsing the whole line as an integer fails,
            # and this parser then skipped the entry *silently* - so the only
            # symptom was a node quietly missing from the table.
            #
            # OUR index sits behind the HOST line here on purpose. With it on
            # someone else's entry the old code still passed, because nothing
            # afterwards asked about that node - which is exactly why this went
            # unnoticed on a real box.
            $nodes = Join-Path $Script:Ws.Game 'BRNODES.DAT'
            @(
                '1', 'Nova Hub', '135:1/1', 'Brisbane', 'QLD', 'AUS', ''
                '2 HOST 3 4', 'Test BBS', '1:2/3', 'Somewhere', 'Somestate', 'Somewhere', ''
            ) | Set-Content -LiteralPath $nodes

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Not -Match 'no entry in'
        }

        It 'still catches a duplicate index behind a HOST line' {
            # Taking the first token must not turn into ignoring the line.
            $nodes = Join-Path $Script:Ws.Game 'BRNODES.DAT'
            @(
                '2 HOST 3 4', 'Impostor', '135:1/1', 'Brisbane', 'QLD', 'AUS', ''
                '2', 'Test BBS', '1:2/3', 'Somewhere', 'Somestate', 'Somewhere', ''
            ) | Set-Content -LiteralPath $nodes

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'duplicate BBS index 2'
        }

        It 'rejects a game command cmd.exe would act on' {
            (Get-Content $Script:Ws.Config -Raw).Replace(
                "GameFolder  =", "MaintenanceArgs = 'PLANETARY & del *.*'`n            GameFolder  =") |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'MaintenanceArgs holds a character cmd.exe would act on'
        }

        It 'reads an entry whose city is blank as one entry' {
            # Six fixed lines, as the hub and the Python client read them: a
            # blank city does not end the entry, and the index that follows
            # is still the next entry's.
            @(
                '1 HOST 2 3', 'Nova Hub', '135:1/1', '', '', '', ''
                '2', 'Test BBS', '1:2/3', '', '3', 'AUS', ''
                '3', 'Other BBS', '1:2/4', 'X', 'Y', 'Z', ''
            ) | Set-Content -LiteralPath (Join-Path $Script:Ws.Game 'BRNODES.DAT')
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 0 -Because $r.Output
            $r.Output | Should -Not -Match 'duplicate BBS index'
            $r.Output | Should -Not -Match 'routes for'
        }

        It 'warns about a node no HOST line routes through the hub' {
            @(
                '1', 'Nova Hub', '135:1/1', 'Brisbane', 'QLD', 'AUS', ''
                '2', 'Test BBS', '1:2/3', 'X', 'Y', 'Z', ''
            ) | Set-Content -LiteralPath (Join-Path $Script:Ws.Game 'BRNODES.DAT')
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'no HOST line in BRNODES.DAT routes for 1, 2'
        }

        It 'warns, rather than refuses, on an index line that is not a number' {
            @(
                '1 HOST 2', 'Nova Hub', '135:1/1', 'Brisbane', 'QLD', 'AUS', ''
                '2', 'Test BBS', '1:2/3', 'X', 'Y', 'Z', ''
                'two', 'Garbled', '1:2/5', 'X', 'Y', 'Z', ''
            ) | Set-Content -LiteralPath (Join-Path $Script:Ws.Game 'BRNODES.DAT')
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match "should start with a BBS index: 'two'"
        }

        It 'rejects a UNC GameFolder, which the DOS game cannot use' {
            (Get-Content $Script:Ws.Config -Raw) -replace
                "GameFolder  = '[^']*'", "GameFolder  = '\\\\fileserver\\bbs\\BRE_555'" |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'must not be a UNC path'
            # Not "does not exist" - the point is that the path is wrong in kind,
            # which holds whether or not the share is reachable from here.
            $r.Output | Should -Not -Match 'GameFolder does not exist'
        }
    }

    Context 'connection test' {
        It 'signs in and agrees with the hub' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-TestConnection')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Authenticated Successfully'
            $r.Output | Should -Match 'OK\s+555B\s+BBS #2'
            $r.Output | Should -Match 'Connection test passed'
        }

        It 'reports a BbsIndex the hub does not have' {
            (Get-Content $Script:Ws.Config -Raw).Replace('BbsIndex    = 2', 'BbsIndex    = 3') |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-TestConnection')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'BbsIndex = 3, but the hub has this BBS as #2'
        }

        It 'says when the secret is wrong' {
            (Get-Content $Script:Ws.Config -Raw).Replace("'test_secret'", "'nope'") |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-TestConnection')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Not -Match 'Authenticated Successfully'
            $r.Output | Should -Match 'client ID or secret is wrong'
        }

        It 'skips the league check against a hub without GET /me' {
            $null = Invoke-RestMethod -Method Post -Uri "$Script:HubUrl/__test__/old-hub" -TimeoutSec 5
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-TestConnection')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'could not be checked'
        }

        It 'will not combine with another mode' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-TestConnection', '-Once')
            $r.ExitCode | Should -Be 2
        }
    }

    Context 'a BBS in no league yet' {
        BeforeEach {
            # What the claim page hands out before the BBS joins a league.
            $text = (Get-Content $Script:Ws.Config -Raw).Replace("'test_client'", "'bare_client'")
            $text = $text.Replace("'test_secret'", "'bare_secret'").Replace("'Test BBS'", "'Bare BBS'")
            $text = $text.Substring(0, $text.IndexOf('Leagues = @(')) + "Leagues = @()`n}`n"
            Set-Content -LiteralPath $Script:Ws.Config -Value $text
        }

        It 'passes validation with a warning' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'No enabled leagues configured'
        }

        It 'proves the credentials with -TestConnection' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-TestConnection')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Authenticated Successfully'
            $r.Output | Should -Match 'No leagues yet, on the hub or in this config'
        }

        It 'signs in and stops on a sync' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Authenticated Successfully'
            $r.Output | Should -Match 'No leagues configured; nothing to sync'
        }
    }

    Context 'sync' {
        It 'authenticates and completes a run with nothing to do' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Authenticated Successfully'
            $r.Output | Should -Match 'Run Summary'
        }

        It 'writes metrics.json in the same shape as the Python client' {
            $null = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            Test-Path $Script:Ws.Metrics | Should -BeTrue
            $m = Get-Content $Script:Ws.Metrics -Raw | ConvertFrom-Json
            $m.PSObject.Properties.Name | Should -Contain 'total_uploaded'
            $m.PSObject.Properties.Name | Should -Contain 'total_downloaded'
            $m.PSObject.Properties.Name | Should -Contain 'success'
            $m.PSObject.Properties.Name | Should -Contain 'errors'
            $m.PSObject.Properties.Name | Should -Contain 'leagues'
            # -Once runs no maintenance, so it cannot say what the game skipped
            $m.PSObject.Properties.Name | Should -Not -Contain 'total_unprocessed'
        }

        It 'uploads an outbound packet and archives it' {
            # 555 B, source 02 (us), dest 01, sequence 001
            $packet = Join-Path $Script:Ws.Outbound '555B0201.001'
            [IO.File]::WriteAllBytes($packet, [byte[]](1..64))

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Uploaded 555B0201\.001'

            Test-Path $packet | Should -BeFalse -Because 'a confirmed packet is moved out of outbound'
            Test-Path (Join-Path $Script:Ws.Archive '555B0201.001') | Should -BeTrue
        }

        It 'ignores a packet whose source index is not ours' {
            # source 09 is some other BBS - uploading it would earn a 403
            $foreign = Join-Path $Script:Ws.Outbound '555B0901.001'
            [IO.File]::WriteAllBytes($foreign, [byte[]](1..64))

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Not -Match '555B0901'
            Test-Path $foreign | Should -BeTrue -Because 'it is not ours to send or delete'
        }

        It 'ignores files that are not packets at all' {
            Set-Content -LiteralPath (Join-Path $Script:Ws.Outbound 'readme.txt') -Value 'hello'
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            Test-Path (Join-Path $Script:Ws.Outbound 'readme.txt') | Should -BeTrue
        }

        It 'downloads an inbound packet byte-for-byte, atomically' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Downloaded 555B0102\.007'

            $landed = Join-Path $Script:Ws.Inbound '555B0102.007'
            Test-Path $landed | Should -BeTrue

            $got = [IO.File]::ReadAllBytes($landed)
            $want = [IO.File]::ReadAllBytes($Script:ExpectedPacket)
            $got.Length | Should -Be $want.Length
            (Compare-Object $got $want -SyncWindow 0) | Should -BeNullOrEmpty

            # A .part left behind means the rename-into-place failed, and the
            # game could otherwise have seen a half-written packet.
            @(Get-ChildItem $Script:Ws.Inbound -Filter '*.part').Count | Should -Be 0
        }

        It 'puts a first nodelist in inbound, where the game takes packets in' {
            # Where a nodelist the hub sends as a packet lands. It used to go
            # in the game folder, which the game does not read for packets.
            Remove-Item -LiteralPath (Join-Path $Script:Ws.Game 'BRNODES.DAT')
            $null = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            Test-Path (Join-Path $Script:Ws.Inbound 'BRNODES.555') | Should -BeTrue
            Test-Path (Join-Path $Script:Ws.Game 'BRNODES.555') | Should -BeFalse
        }

        It 'stops asking for the nodelist once it has one' {
            # The default. The hub queues a changed nodelist as an ordinary
            # packet, so polling for it every sync is waste - a nodelist changes
            # once or twice a year. The first run has nothing locally and must
            # bootstrap; the second, with one waiting in inbound, must not ask.
            Remove-Item -LiteralPath (Join-Path $Script:Ws.Game 'BRNODES.DAT')
            $first = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config `
                -ClientArgs @('-Once', '-Verbose')
            $first.Output | Should -Match 'No local BRNODES\.555 yet'

            $second = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config `
                -ClientArgs @('-Once', '-Verbose')
            $second.Output | Should -Match 'Have a nodelist for 555B already'
            # -Verbose echoes every request, so this proves no call was made
            # rather than merely that no file was written.
            $second.Output | Should -Not -Match 'leagues/555B/nodelist'
        }

        It 'does not ask for a nodelist when the game has its nodes file' {
            # Once the game has taken a nodelist in, the inbound copy is gone
            # but brnodes.dat holds it. Asking again would bootstrap forever.
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once', '-Verbose')
            $r.Output | Should -Match 'Have a nodelist for 555B already'
            $r.Output | Should -Not -Match 'leagues/555B/nodelist'
        }

        It 'does not re-download an unchanged nodelist' {
            Set-NodelistCheck -ConfigPath $Script:Ws.Config -Mode 'always'
            $nodelist = Join-Path $Script:Ws.Inbound 'BRNODES.555'

            $first = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $first.Output | Should -Match 'Updated nodelist BRNODES\.555'
            $stamp = (Get-Item -LiteralPath $nodelist).LastWriteTimeUtc

            # The ETag is remembered next to metrics.json, not in the game
            # folder - the door game scans that directory.
            $state = Join-Path $Script:Ws.Root 'nodelist-etags.json'
            Test-Path -LiteralPath $state | Should -BeTrue

            Start-Sleep -Milliseconds 1100   # so a rewrite would move the mtime

            $second = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config `
                -ClientArgs @('-Once', '-Verbose')
            $second.ExitCode | Should -Be 0
            $second.Output | Should -Not -Match 'Updated nodelist'
            # Specifically the 304, not the byte-compare fallback - otherwise
            # this test would still pass with conditional requests broken.
            $second.Output | Should -Match 'unchanged \(304\)'

            # The file must be left completely alone, not rewritten identically.
            (Get-Item -LiteralPath $nodelist).LastWriteTimeUtc | Should -Be $stamp
        }

        It 'picks up a nodelist that has actually changed' {
            Set-NodelistCheck -ConfigPath $Script:Ws.Config -Mode 'always'
            $nodelist = Join-Path $Script:Ws.Inbound 'BRNODES.555'
            $null = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')

            $token = (Invoke-RestMethod -Method Post -Uri "$Script:HubUrl/service/api/v1/auth/token" `
                -Body @{ grant_type = 'client_credentials'
                         client_id = 'test_client'; client_secret = 'test_secret' }).access_token
            $null = Invoke-RestMethod -Method Post -Uri "$Script:HubUrl/__test__/nodelist/555B" `
                -Headers @{ Authorization = "Bearer $token" } `
                -ContentType 'application/octet-stream' `
                -Body ([Text.Encoding]::ASCII.GetBytes("2`nTest BBS`n1:2/3`n`n`n`n`n9`nNew Node`n"))

            $second = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $second.Output | Should -Match 'Updated nodelist BRNODES\.555'
            (Get-Content -LiteralPath $nodelist -Raw) | Should -Match 'New Node'
        }

        It 'still avoids a needless write if the hub sends no ETag' {
            # Belt and braces for an older hub, or a lost state file: identical
            # bytes must not churn a file the door game may have open.
            Set-NodelistCheck -ConfigPath $Script:Ws.Config -Mode 'always'
            $nodelist = Join-Path $Script:Ws.Inbound 'BRNODES.555'
            $null = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            Remove-Item -LiteralPath (Join-Path $Script:Ws.Root 'nodelist-etags.json') -Force
            $stamp = (Get-Item -LiteralPath $nodelist).LastWriteTimeUtc

            Start-Sleep -Milliseconds 1100
            $second = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config `
                -ClientArgs @('-Once', '-Verbose')
            $second.Output | Should -Not -Match 'Updated nodelist'
            # With no stored ETag there is nothing to send, so the hub returns
            # 200 and the byte-compare is what saves the write.
            $second.Output | Should -Not -Match '\(304\)'
            (Get-Item -LiteralPath $nodelist).LastWriteTimeUtc | Should -Be $stamp
        }

        It 'stops seeing a packet as unread once downloaded' {
            $first = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $first.Output | Should -Match 'Total Downloaded: 1'

            # The GET is the acknowledgement - there is no separate ack call -
            # so a second run must find nothing.
            $second = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $second.ExitCode | Should -Be 0
            $second.Output | Should -Match 'Total Downloaded: 0'
        }

        It 'refuses to upload a packet claiming a source BBS that is not ours' {
            # The client filters these out locally, but the hub enforces it too.
            # Confirm the hub's answer is 403 so the client's handling of that
            # status is exercised against reality, not an assumption.
            $token = (Invoke-RestMethod -Method Post -Uri "$Script:HubUrl/service/api/v1/auth/token" `
                -Body @{ grant_type = 'client_credentials'
                         client_id = 'test_client'; client_secret = 'test_secret' }).access_token

            $resp = Invoke-WebRequest -Method Put `
                -Uri "$Script:HubUrl/service/api/v1/leagues/555B/packets/555B0902.001" `
                -Headers @{ Authorization = "Bearer $token" } `
                -Body ([byte[]](32..96)) -ContentType 'application/octet-stream' `
                -SkipHttpErrorCheck

            [int]$resp.StatusCode | Should -Be 403
        }
    }

    Context 'Immortal Barons' {
        BeforeEach {
            # The same workspace as an IB league: board 2 of 555I, whose roster
            # (ibnodes.dat) the hub supplies, and a GameCommand that exists.
            $gameCommand = (Get-Command pwsh, powershell.exe -CommandType Application -ErrorAction SilentlyContinue |
                    Select-Object -First 1).Source
            (Get-Content $Script:Ws.Config -Raw).
                Replace("Game        = 'BRE'", "Game        = 'IB'").
                Replace("ClientId     = 'test_client'", "ClientId     = 'ib_client'").
                Replace("ClientSecret = 'test_secret'", "ClientSecret = 'ib_secret'").
                Replace("GameFolder  =", "GameCommand = '$gameCommand'`n            GameFolder  =") |
                Set-Content $Script:Ws.Config
            Remove-Item -LiteralPath (Join-Path $Script:Ws.Game 'BRNODES.DAT')
            $Script:IbPacket = 'L555-3-0000000000005-2.BRP'
        }

        It 'downloads a packet into inbound and installs the roster as ibnodes.dat' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            Test-Path (Join-Path $Script:Ws.Inbound $Script:IbPacket) | Should -BeTrue
            $roster = Join-Path $Script:Ws.Game 'ibnodes.dat'
            Test-Path $roster | Should -BeTrue
            (Get-Content $roster -Raw) | Should -Match 'Nova Hub'
            Test-Path (Join-Path $Script:Ws.Inbound 'IBNODES.555') | Should -BeFalse -Because 'IB reads only *.brp from inbound'
        }

        It 'leaves the game''s own ibnodes.dat alone' {
            $roster = Join-Path $Script:Ws.Game 'ibnodes.dat'
            $kept = "1`r`nKept Hub`r`n-`r`n-`r`n-`r`n-`r`n2`r`nTest BBS`r`n-`r`n-`r`n-`r`n-`r`n"
            Set-Content -LiteralPath $roster -Value $kept -NoNewline

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            Get-Content $roster -Raw | Should -Be $kept -Because 'IB keeps it current itself'
            Test-Path (Join-Path $Script:Ws.Inbound $Script:IbPacket) | Should -BeTrue
        }

        It 'records the Coordinator''s key as coord.pub, as -coord-key does' {
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            $pub = Join-Path $Script:Ws.Game 'coord.pub'
            [IO.File]::ReadAllText($pub) | Should -BeExactly (('c0' * 32) + "`n")
        }

        It 'leaves a recorded Coordinator key alone' {
            $pub = Join-Path $Script:Ws.Game 'coord.pub'
            [IO.File]::WriteAllText($pub, ('ab' * 32) + "`n")
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            [IO.File]::ReadAllText($pub) | Should -BeExactly (('ab' * 32) + "`n")
        }

        It 'says why it leaves a packet named without node numbers' {
            $stray = Join-Path $Script:Ws.Outbound 'L555-ABCDEFGHIJKLMNOP.brp'
            [IO.File]::WriteAllBytes($stray, [byte[]](1..16))

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.Output | Should -Match 'no ibnodes\.dat yet'
            Test-Path $stray | Should -BeTrue
        }

        It 'uploads its own packets, a broadcast too, and leaves other boards'' alone' {
            $ours = Join-Path $Script:Ws.Outbound 'L555-2-0000000000001-0.brp'
            $theirs = Join-Path $Script:Ws.Outbound 'L555-3-0000000000001-0.brp'
            [IO.File]::WriteAllBytes($ours, [byte[]](1..16))
            [IO.File]::WriteAllBytes($theirs, [byte[]](1..16))

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            Test-Path $ours | Should -BeFalse
            Test-Path (Join-Path $Script:Ws.Archive 'L555-2-0000000000001-0.brp') | Should -BeTrue
            Test-Path $theirs | Should -BeTrue -Because 'it is not ours to send'
        }

        It 'never replaces a packet already waiting in inbound' {
            $waiting = Join-Path $Script:Ws.Inbound $Script:IbPacket
            Set-Content -LiteralPath $waiting -Value 'what was here' -NoNewline

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.Output | Should -Match 'different contents; kept that one'
            Get-Content $waiting -Raw | Should -Be 'what was here'
            @(Get-ChildItem $Script:Ws.Inbound).Count | Should -Be 1 -Because 'nothing is renamed beside it'
        }

        It 'prunes archived packets older than ArchiveDays' {
            $old = Join-Path $Script:Ws.Archive 'L555-2-0000000000001-1.brp'
            $bre = Join-Path $Script:Ws.Archive '555B0201.001'
            foreach ($file in @($old, $bre)) {
                Set-Content -LiteralPath $file -Value 'x'
                (Get-Item $file).LastWriteTime = (Get-Date).AddDays(-31)
            }
            [IO.File]::WriteAllBytes((Join-Path $Script:Ws.Outbound 'L555-2-0000000000002-1.brp'), [byte[]](1..16))

            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 0
            Test-Path $old | Should -BeFalse
            Test-Path $bre | Should -BeTrue -Because 'BRE overwrites its own archive'
            Test-Path (Join-Path $Script:Ws.Archive 'L555-2-0000000000002-1.brp') | Should -BeTrue
        }

        It 'validates an IB league with its roster, without a HOST warning' {
            $null = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Configuration is valid'
            $r.Output | Should -Not -Match 'HOST'
        }
    }

    Context 'safety' {
        It 'refuses to start a second instance against the same config' {
            # Hoist out of $_ before the Start-Job: $_ does not survive into a
            # new runspace, and reading it inside -ArgumentList is easy to get
            # subtly wrong.
            $jobShell = $_.Shell
            $jobScript = $_.Script
            $jobConfig = $Script:Ws.Config

            $job = Start-Job -ScriptBlock {
                & $using:jobShell -NoProfile -ExecutionPolicy Bypass `
                    -File $using:jobScript -Config $using:jobConfig -Daemon
            }

            try {
                Start-Sleep -Seconds 3
                $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Once')
                $r.ExitCode | Should -Be 3
                $r.Output | Should -Match 'already running'
            }
            finally {
                Stop-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
        }

        It 'runs daemon cycles without raising an error' {
            # The single-instance test above also starts a daemon, but only ever
            # inspects the *second* process - so the first one was free to throw
            # on every cycle unnoticed, which is exactly what it did: the wait
            # calculation blew up on the first pass, before maintenance had ever
            # run. The daemon's own catch swallowed it and packets still moved,
            # so nothing else noticed either. Watch the output, not just an exit
            # code.
            $jobShell = $_.Shell
            $jobScript = $_.Script
            $jobConfig = $Script:Ws.Config

            $job = Start-Job -ScriptBlock {
                & $using:jobShell -NoProfile -ExecutionPolicy Bypass `
                    -File $using:jobScript -Config $using:jobConfig -Daemon -Verbose
            }

            try {
                # SyncIntervalSeconds is 5 in the test config, so this covers the
                # first cycle, the wait, and at least one more.
                Start-Sleep -Seconds 12
                $output = (Receive-Job $job) | Out-String

                $output | Should -Not -Match 'Daemon cycle error'
                $output | Should -Not -Match 'Unhandled error'
                # Prove it actually looped rather than dying quietly.
                $cycles = ([regex]::Matches($output, 'Run Summary')).Count
                $cycles | Should -BeGreaterThan 1 -Because 'the daemon should complete repeated cycles'

                # The startup banner belongs to the process, not the cycle. It
                # was inside the sync pass, so a daemon reintroduced itself every
                # couple of minutes and the log read like a series of restarts.
                ([regex]::Matches($output, 'Nova Hub Client .* starting')).Count |
                    Should -Be 1 -Because 'the banner should print once per process'

                # The token is good for 24 hours. Invoke-NovaSync used to pass
                # -Force, so every cycle re-authenticated - the cache existed but
                # nothing ever hit it.
                ([regex]::Matches($output, 'Authenticated Successfully')).Count |
                    Should -Be 1 -Because 'the token should be cached across cycles'
            }
            finally {
                Stop-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
        }

        It 'counts a failed maintenance run and still sends replies after it' {
            # The mock hub holds a packet for us, so the first sync downloads
            # it and triggers maintenance. There is no cmd.exe here, so the
            # maintenance fails: that must be logged, and the upload pass that
            # follows maintenance must still run.
            (Get-Content $Script:Ws.Config -Raw).Replace(
                'RunMaintenanceOnDownload   = $false', 'RunMaintenanceOnDownload   = $true') |
                Set-Content $Script:Ws.Config
            $jobShell = $_.Shell
            $jobScript = $_.Script
            $jobConfig = $Script:Ws.Config
            $job = Start-Job -ScriptBlock {
                & $using:jobShell -NoProfile -ExecutionPolicy Bypass `
                    -File $using:jobScript -Config $using:jobConfig -Daemon -Verbose
            }
            try {
                Start-Sleep -Seconds 8
                $output = (Receive-Job $job) | Out-String
                $output | Should -Match 'running maintenance now'
                $output | Should -Match 'Could not start|Maintenance failed'
                $output | Should -Not -Match 'Daemon cycle error'
                # The sync, then the upload pass straight after maintenance
                ([regex]::Matches($output, 'Run Summary')).Count | Should -BeGreaterThan 1
            }
            finally {
                Stop-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
        }

        It 'names a packet maintenance left in inbound, and counts it in metrics.json' {
            # As above, maintenance cannot run the game here, so the packet the
            # sync downloaded is still in inbound when it finishes (#15).
            (Get-Content $Script:Ws.Config -Raw).Replace(
                'RunMaintenanceOnDownload   = $false', 'RunMaintenanceOnDownload   = $true') |
                Set-Content $Script:Ws.Config
            Set-Content -LiteralPath (Join-Path $Script:Ws.Inbound 'readme.txt') -Value 'not a packet'
            $jobShell = $_.Shell
            $jobScript = $_.Script
            $jobConfig = $Script:Ws.Config
            $job = Start-Job -ScriptBlock {
                & $using:jobShell -NoProfile -ExecutionPolicy Bypass `
                    -File $using:jobScript -Config $using:jobConfig -Daemon
            }
            try {
                Start-Sleep -Seconds 8
                $output = (Receive-Job $job) | Out-String
            }
            finally {
                Stop-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
            $output | Should -Match '\[WARN\] BRE_555: 1 file\(s\) still in inbound after maintenance: 555B0102\.007'
            # The upload pass straight after maintenance writes it out
            $m = Get-Content $Script:Ws.Metrics -Raw | ConvertFrom-Json
            $m.total_unprocessed | Should -Be 1
            @($m.unprocessed.BRE_555) | Should -Be @('555B0102.007')
        }

        It 'leaves a league that does not run on download to its schedule' {
            # Daemon says run on download; the league overrides it
            (Get-Content $Script:Ws.Config -Raw).Replace(
                'RunMaintenanceOnDownload   = $false', 'RunMaintenanceOnDownload   = $true').Replace(
                "GameFolder  = '", "RunMaintenanceOnDownload = `$false`n            GameFolder  = '") |
                Set-Content $Script:Ws.Config
            $jobShell = $_.Shell
            $jobScript = $_.Script
            $jobConfig = $Script:Ws.Config
            $job = Start-Job -ScriptBlock {
                & $using:jobShell -NoProfile -ExecutionPolicy Bypass `
                    -File $using:jobScript -Config $using:jobConfig -Daemon
            }
            try {
                Start-Sleep -Seconds 8
                $output = (Receive-Job $job) | Out-String
            }
            finally {
                Stop-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
            $output | Should -Match 'BRE_555: False'
            $output | Should -Match 'maintenance waits for its schedule'
            $output | Should -Not -Match 'running maintenance now'
        }

        It 'runs maintenance only for the league packets arrived for (#64)' {
            # A second league with a game of its own and nothing waiting: the
            # hub holds a packet for BRE 555 only. Each league used to run as
            # soon as any league downloaded anything.
            # Its own folders: validation refuses any two leagues sharing one
            $other = Join-Path $Script:Ws.Root 'game556'
            $otherIn = Join-Path $Script:Ws.Root 'inbound556'
            $otherOut = Join-Path $Script:Ws.Root 'outbound556'
            foreach ($dir in @($other, $otherIn, $otherOut)) {
                $null = New-Item -ItemType Directory -Path $dir -Force
            }
            Copy-Item (Join-Path $Script:Ws.Game 'BRNODES.DAT') $other
            $second = @"
        @{
            Game        = 'BRE'
            Number      = '556'
            Enabled     = `$true
            BbsIndex    = 2
            OutboundDir = '$($otherOut.Replace('\','\\'))'
            InboundDir  = '$($otherIn.Replace('\','\\'))'
            GameFolder  = '$($other.Replace('\','\\'))'
        }
    )
}
"@
            $text = (Get-Content $Script:Ws.Config -Raw).Replace(
                'RunMaintenanceOnDownload   = $false', 'RunMaintenanceOnDownload   = $true')
            $text = $text.Substring(0, $text.LastIndexOf('    )')) + $second
            $text | Set-Content $Script:Ws.Config
            $jobShell = $_.Shell
            $jobScript = $_.Script
            $jobConfig = $Script:Ws.Config
            $job = Start-Job -ScriptBlock {
                & $using:jobShell -NoProfile -ExecutionPolicy Bypass `
                    -File $using:jobScript -Config $using:jobConfig -Daemon
            }
            try {
                Start-Sleep -Seconds 8
                $output = (Receive-Job $job) | Out-String
            }
            finally {
                Stop-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
            $output | Should -Not -Match 'invalid configuration'
            $output | Should -Match 'running maintenance now for BRE_555\r?\n'
            $output | Should -Not -Match 'BRE_556: \d+ file\(s\) still in inbound'
        }

        It 'sends a recon request after the first maintenance (#76, hub #273)' {
            $jobShell = $_.Shell
            $jobScript = $_.Script
            $jobConfig = $Script:Ws.Config
            $job = Start-Job -ScriptBlock {
                & $using:jobShell -NoProfile -ExecutionPolicy Bypass `
                    -File $using:jobScript -Config $using:jobConfig -Daemon
            }
            try {
                Start-Sleep -Seconds 8
                $output = (Receive-Job $job) | Out-String
            }
            finally {
                Stop-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
            $output | Should -Match 'Recon request every 1440 min: BRE_555'
            $output | Should -Match 'Running recon request: BRE REQUEST'
            # Once: the next is a day away
            ([regex]::Matches($output, 'Running recon request')).Count | Should -Be 1
            $output | Should -Not -Match 'Daemon cycle error'
        }

        It 'sends no recon request when the league turns it off' {
            (Get-Content $Script:Ws.Config -Raw).Replace(
                "GameFolder  = '", "ReconRequest = `$false`n            GameFolder  = '") |
                Set-Content $Script:Ws.Config
            $jobShell = $_.Shell
            $jobScript = $_.Script
            $jobConfig = $Script:Ws.Config
            $job = Start-Job -ScriptBlock {
                & $using:jobShell -NoProfile -ExecutionPolicy Bypass `
                    -File $using:jobScript -Config $using:jobConfig -Daemon
            }
            try {
                Start-Sleep -Seconds 8
                $output = (Receive-Job $job) | Out-String
            }
            finally {
                Stop-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
            }
            $output | Should -Match 'Running maintenance: BRE PLANETARY'
            $output | Should -Not -Match 'recon request'
        }

        It 'refuses recon request settings of the wrong kind' {
            (Get-Content $Script:Ws.Config -Raw).Replace(
                'RunMaintenanceOnDownload   = $false',
                "RunMaintenanceOnDownload   = `$false`n        ReconRequest = 'yes'`n        ReconRequestIntervalMinutes = 0`n        ReconRequestArgs = 'REQUEST & del *'").Replace(
                "GameFolder  = '", "ReconRequest = 1`n            GameFolder  = '") |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'Daemon.ReconRequest must be'
            $r.Output | Should -Match 'Daemon.ReconRequestIntervalMinutes must be'
            $r.Output | Should -Match 'Daemon.ReconRequestArgs holds'
            $r.Output | Should -Match 'BRE_555: ReconRequest must be'
        }

        It 'refuses a RunMaintenanceOnDownload that is not $true or $false' {
            (Get-Content $Script:Ws.Config -Raw).Replace(
                "GameFolder  = '", "RunMaintenanceOnDownload = 'no'`n            GameFolder  = '") |
                Set-Content $Script:Ws.Config
            $r = Invoke-Client -Target $_ -ConfigPath $Script:Ws.Config -ClientArgs @('-Validate')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'RunMaintenanceOnDownload must be'
        }

        It 'exits 2 when the config file does not exist' {
            $r = Invoke-Client -Target $_ -ConfigPath (Join-Path $Script:Ws.Root 'nope.psd1') -ClientArgs @('-Once')
            $r.ExitCode | Should -Be 2
            $r.Output | Should -Match 'not found'
        }
    }
}
