# Install Sniffdog on Windows (PowerShell 5.1 or 7):
#
#   irm https://sniffdog.dev/install.ps1 | iex
#
# Downloads the compiled build for this machine from the latest release, checks the release's
# signature and the build's SHA-256, and installs it with uv (https://docs.astral.sh/uv/), which also
# brings Python 3.11 if you don't have it. Run it again to update. Set $env:SNIFFDOG_VERSION = "v0.2.0"
# to pin a release.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$Repo = "sniffdog-dev/SniffDog"
$Version = if ($env:SNIFFDOG_VERSION) { $env:SNIFFDOG_VERSION } else { "latest" }

# The public key every release's SHA256SUMS is signed with (RSA-3072, SHA-256), as the modulus and
# exponent: Windows PowerShell 5.1 (.NET Framework) can't read a PEM key. The checksums come from the
# same place as the build, so this key is the only thing that makes them trustworthy.
$ReleaseKeyModulus = "wxwQTh2o8UN/lVZo1w0+5aGAKjxtjAXmEM3QQLHdOYjz1fZGmtTgatyl2p93skZhcil60QToJIKD99clo3QTYq0eEaJQCwEMp29OXOe1v3mPfjqJ1E3MEBj5X8jR5+aaGvZNnwQeesedfGozG015dNk94JJQumZ/5Eat628VGDx97pzqE58hDcddAWCnRx3E6nXrAmoQIkl70bc3tfEVLtEnafnRd+Y1yvZiv7V8lPYrXVj8rIOH7iVe8apqXInBWrhwfZTjpmJ/zCn/GJ1J5cIEWw6hxbDe4BTKAm9xWtEqp7lmJ1OrELjr1gD7k/kmYJVLEhW0CB4Astms/UdsX2hN0levwOE+m29BiSd4WtT83DhVNgvK0MHGO4mUFKuec9CxiWdNOFoy3IbkaK8XSMXKLdiK7e2LqlAMQGmOy64DaNGnpPSLieqqt5R8HcxUF50+Rqa6gbQlezWlSz/ACyj18LEq6nXbpSW2Njb1w/iwW/gFuvHCWb0CE3h+oMwz"
$ReleaseKeyExponent = "AQAB"

function Fail($msg) { Write-Host "sniffdog install: $msg" -ForegroundColor Red; throw $msg }

# True when $signature is a valid RSA PKCS#1 v1.5 SHA-256 signature of $data under the given key.
function Test-ReleaseSignature([byte[]]$data, [byte[]]$signature, [string]$modulus, [string]$exponent) {
    try {
        $key = New-Object System.Security.Cryptography.RSAParameters
        $key.Modulus = [Convert]::FromBase64String($modulus)
        $key.Exponent = [Convert]::FromBase64String($exponent)
        $rsa = New-Object System.Security.Cryptography.RSACryptoServiceProvider
        try { $rsa.ImportParameters($key); return [bool]$rsa.VerifyData($data, "SHA256", $signature) }
        finally { $rsa.Dispose() }
    } catch { return $false }
}

$arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }  # the first: a 32-bit PowerShell
if ($arch -ne "AMD64") { Fail "only 64-bit Intel/AMD Windows is supported for now (this machine: $arch)" }

$Releases = if ($env:SNIFFDOG_RELEASES_API) { $env:SNIFFDOG_RELEASES_API } else { "https://api.github.com/repos/$Repo/releases" }  # override: tests only
$api = if ($Version -eq "latest") { "$Releases/latest" } else { "$Releases/tags/$Version" }
# GitHub answers its API 60 times an hour for one address, and a whole office shares one. The pages of a release say the same:
# which one is the latest, what belongs to it, and when it was put there.
function Get-ReleaseFromPages {
    $site = if ($env:SNIFFDOG_RELEASES_SITE) { $env:SNIFFDOG_RELEASES_SITE } else { "https://github.com/$Repo/releases" }  # override: tests only
    $tag = $Version
    if ($tag -eq "latest") {
        $page = Invoke-WebRequest -Uri "$site/latest" -Method Head -UseBasicParsing
        $at = if ($page.BaseResponse.ResponseUri) { $page.BaseResponse.ResponseUri } else { $page.BaseResponse.RequestMessage.RequestUri }
        $tag = ([string]$at -split "/")[-1]
    }
    if ($tag -notmatch '^v[0-9]') { throw "no release" }
    $sums = Invoke-WebRequest -Uri "$site/download/$tag/SHA256SUMS" -UseBasicParsing
    $text = if ($sums.Content -is [byte[]]) { [System.Text.Encoding]::UTF8.GetString($sums.Content) } else { [string]$sums.Content }
    $names = @(($text -split "`n") | ForEach-Object { ($_.Trim() -split "\s+")[1] } | Where-Object { $_ }) + @("SHA256SUMS", "SHA256SUMS.sig")
    $when = [string]($sums.Headers["Last-Modified"] | Select-Object -First 1)
    [pscustomobject]@{
        published_at = if ($when) { [datetimeoffset]::Parse($when, [cultureinfo]::InvariantCulture).UtcDateTime.ToString("o") } else { "" }
        assets = @($names | ForEach-Object { [pscustomobject]@{ name = $_; browser_download_url = "$site/download/$tag/$_" } })
    }
}
try { $release = Invoke-RestMethod -Uri $api -Headers @{ "User-Agent" = "sniffdog-installer" } }
catch {
    try { $release = Get-ReleaseFromPages }
    catch {
        $which = if ($Version -eq "latest") { "the latest release" } else { "release $Version" }
        Fail "couldn't read $which from GitHub. Either there is none, or this machine can't reach github.com"
    }
}

$wheelAsset = $release.assets | Where-Object { $_.name -match '^sniffdog-[0-9A-Za-z.+]+-cp311-cp311-win_amd64\.whl$' } | Select-Object -First 1
$sumsAsset = $release.assets | Where-Object { $_.name -eq "SHA256SUMS" } | Select-Object -First 1
$sigAsset = $release.assets | Where-Object { $_.name -eq "SHA256SUMS.sig" } | Select-Object -First 1
if (-not $wheelAsset) { Fail "no Windows build in release $Version yet" }
if (-not $sumsAsset) { Fail "release $Version has no SHA256SUMS" }
if (-not $sigAsset) { Fail "release $Version has no SHA256SUMS.sig, so it can't be verified; not installing" }

# A different key is accepted only when the installer is already pointed at a test server.
$keyModulus = $ReleaseKeyModulus
if ($env:SNIFFDOG_RELEASES_API -and $env:SNIFFDOG_RELEASE_PUBKEY_MODULUS) { $keyModulus = $env:SNIFFDOG_RELEASE_PUBKEY_MODULUS }  # override: tests only

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("sniffdog-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    $wheel = Join-Path $tmp $wheelAsset.name
    Write-Host "Downloading $($wheelAsset.name)"
    Invoke-WebRequest -Uri $wheelAsset.browser_download_url -OutFile $wheel -UseBasicParsing
    $sumsFile = Join-Path $tmp "SHA256SUMS"
    $sigFile = Join-Path $tmp "SHA256SUMS.sig"
    Invoke-WebRequest -Uri $sumsAsset.browser_download_url -OutFile $sumsFile -UseBasicParsing
    Invoke-WebRequest -Uri $sigAsset.browser_download_url -OutFile $sigFile -UseBasicParsing

    # The checksums are only trusted once they verify against the release key.
    $sumsBytes = [System.IO.File]::ReadAllBytes($sumsFile)
    if (-not (Test-ReleaseSignature $sumsBytes ([System.IO.File]::ReadAllBytes($sigFile)) $keyModulus $ReleaseKeyExponent)) {
        Fail "signature check failed for release $Version; not installing"
    }
    Write-Host "Signature OK"
    $sums = [System.Text.Encoding]::UTF8.GetString($sumsBytes)

    $line = ($sums -split "`n") | Where-Object { $_ -match (" " + [regex]::Escape($wheelAsset.name) + "\s*$") } | Select-Object -First 1
    $expected = if ($line) { ($line -split " ")[0].Trim().ToLower() } else { "" }
    $actual = (Get-FileHash -Algorithm SHA256 -Path $wheel).Hash.ToLower()
    if (-not $expected -or $expected -ne $actual) { Fail "checksum mismatch for $($wheelAsset.name); not installing" }
    Write-Host "Checksum OK"

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host "Installing uv (Python package manager)"
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression | Out-Null
        $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { Fail "uv was installed but isn't on PATH; open a new terminal and run this again" }
    }

    # Windows can't replace a program that is running, and would leave half of each version behind
    $bin = (uv tool dir --bin).Trim()
    $own = Join-Path (uv tool dir).Trim() "sniffdog"
    $open = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and ($_.Path -like "$own\*" -or $_.Path -like "$bin\sniffdog*.exe") })
    if ($open.Count) {
        Fail "Sniffdog is running on this computer, so it can't be replaced now. Close Claude Code, Cursor and every terminal that has it open, then run this again. Nothing was changed"
    }

    Write-Host "Installing Sniffdog (a minute or two: it brings its own Python packages)"
    # The packages as they were on the day of the release, which are the ones it was tested with. Compiled now, so that the
    # first start is not the slow one.
    function Install-Wheel([string[]]$more) {
        $ErrorActionPreference = "Continue"  # PowerShell 5.1 would end the script at the first line uv writes to stderr
        uv tool install --quiet --force --python 3.11 --compile-bytecode @more $wheel 2>&1 | ForEach-Object { "$_" }
    }
    $LASTEXITCODE = 1
    if ($release.published_at) {
        $day = ([datetime]$release.published_at).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        Install-Wheel @("--exclude-newer", $day) | Out-Null
    }
    if ($LASTEXITCODE -ne 0) {
        # a company's package mirror may not know the dates, and its proxy signs with a certificate that only this machine knows
        $env:UV_NATIVE_TLS = "true"; $env:UV_SYSTEM_CERTS = "true"
        Install-Wheel @() | Write-Host
        if ($LASTEXITCODE -ne 0) { Fail "uv couldn't install the wheel" }
    }

    # one from pip or pipx that comes first in the PATH would be started instead of this one
    $first = Get-Command sniffdog -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($first -and (Split-Path $first.Source) -ne $bin) {
        Write-Host "Careful: another Sniffdog comes first in your PATH, $($first.Source). Remove it (pip uninstall sniffdog, or pipx uninstall sniffdog), or that one is started."
    }
    if (-not (($env:Path -split ";") -contains $bin)) {
        uv tool update-shell | Out-Null
        if ($LASTEXITCODE -eq 0) { Write-Host "Added $bin to your PATH; open a new terminal to use it." }
        else { Write-Host "Put $bin into your PATH to start it by its name." }
        $env:Path = "$bin;$env:Path"
    }
    $installed = ([string](& (Join-Path $bin 'sniffdog.exe') --version | Select-Object -Last 1) -replace '^sniffdog ', '').Trim()
    # Sniffdog Team (the paid add-on) is per version: update it too when this machine had it or is logged in to a team
    $sdHome = if ($env:SNIFFDOG_HOME) { $env:SNIFFDOG_HOME } else { Join-Path $HOME '.sniffdog' }
    if ((Test-Path (Join-Path $sdHome 'addons')) -or (Test-Path (Join-Path $sdHome 'credentials.json'))) {
        Write-Host "Updating Sniffdog Team"
        & (Join-Path $bin 'sniffdog.exe') team install
        if ($LASTEXITCODE -ne 0) { Write-Host "Sniffdog Team was not updated: run  sniffdog team install" }
    }
    # count the install (version, OS and processor only); skipped in CI, or with SNIFFDOG_TELEMETRY=off or DO_NOT_TRACK=1
    $counted = $false
    if ($env:SNIFFDOG_TELEMETRY -ne 'off' -and -not $env:DO_NOT_TRACK -and -not ($env:CI -or $env:GITHUB_ACTIONS -or $env:TF_BUILD)) {
        $counted = $true
        try {
            $report = @{ source = 'installer'; version = $installed; os = 'windows'; arch = 'amd64'; events = @(@{ name = 'installer' }) } | ConvertTo-Json -Compress -Depth 4
            Invoke-RestMethod -Method Post -Uri 'https://api.sniffdog.dev/v1/events' -ContentType 'application/json' -Body $report -TimeoutSec 3 | Out-Null
        } catch { }
    }
    Write-Host ""
    Write-Host "Sniffdog is installed: sniffdog $installed"
    Write-Host "Next: run  sniffdog"
    Write-Host "  The first look at your cluster needs no API key."
    Write-Host "  sniffdog doctor shows what is connected."
    Write-Host "In Claude Code:"
    Write-Host "  /plugin marketplace add sniffdog-dev/sniffdog_plugin"
    Write-Host "  /plugin install sniffdog@sniffdog"
    if ($counted) { Write-Host "This install was counted: version, system and processor, nothing else. SNIFFDOG_TELEMETRY=off prevents that." }
}
finally {
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
}
