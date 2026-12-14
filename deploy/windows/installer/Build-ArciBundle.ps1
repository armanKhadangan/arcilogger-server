<#
.SYNOPSIS
    ARCILOGGER çevrimdışı kurulum paketini oluşturur [builds the offline installation bundle].

.DESCRIPTION
    Runs on a Windows machine WITH internet access (the admin PC or a CI runner), never on
    the ARCILOGGER server. Needs: uv, Node.js 22 with npm 11.21 or newer, Windows tar.exe; optional
    git (commit id in the manifest) and Inno Setup 6 (single setup .exe).

      1. Downloads the third-party components listed in components.json and checks their SHA-256
         (and Caddy's vendor SHA-512); a mismatch stops the build. A component without a verified
         checksum is refused unless -ComponentSha256 gives one checked on the vendor's site.
         Their licence texts (tag-pinned, licence_sha256 in components.json) go into licenses\
         and are installed next to the programs. TimescaleDB (optional, partly under the
         Timescale License) is only added with -IncludeTimescaleDB.
      2. Builds the ARCILOGGER wheels (uv build) and downloads every dependency wheel pinned in
         uv.lock for Windows x64 / CPython 3.12, hash-checked, with the Python that is shipped.
      3. Builds the web interface (npm ci, npm run build; that build fails if it would contain a
         source map or the developer UI kit, web/vite.config.ts).
         Then every third-party wheel of wheels\deps and every npm package the web interface is
         built from (not a development dependency) goes into THIRD-PARTY-NOTICES.txt with its
         version, licence and licence texts, copied into licenses\python\ and licenses\npm\
         (tools\release\third_party_notices.py, run by the shipped Python); the build stops when
         the wheels differ from uv.lock or a package declares no licence and ships no text.
      4. Assembles dist\ARCILOGGER-<version>\ with bundle-manifest.json (every file with SHA-256)
         and SHA256SUMS, and prints the bundle fingerprint (SHA-256 of SHA256SUMS): compare it on
         the server before installing.
      5. Compiles installer\ARCILOGGER.iss with ISCC.exe when Inno Setup is available.

    Nothing downloaded here is committed to the repository.

.PARAMETER ComponentSha256
    Checksums the operator verified on a vendor site for components whose sha256 is null in
    components.json, e.g. @{ postgresql = '<64 hex>' }. Recorded in the manifest as operator-supplied.

.PARAMETER ComponentUrl
    Download URL for components without one in components.json, e.g. @{ postgresql = 'https://...' }.

.PARAMETER PinComponent
    Bundled components whose vendor publishes no checksum and whose sha256 is still null in
    components.json (postgresql_binaries, 0.4.0 P1): downloaded once from their url, their
    SHA-256 computed, printed ("PIN <name> <sha256> <url>") and written to
    pinned-components.json next to the bundle, to be recorded in components.json. Without it such
    a component (required = false) is left out and setup uses an operator-installed PostgreSQL.

.PARAMETER IncludeTimescaleDB
    Also put the TimescaleDB Windows build into operator-installers\. Off by default: its -tsl
    library is under the Timescale License (not OSI-approved), see docs/adr/0007.

.PARAMETER RequireInno
    Stop when Inno Setup's ISCC.exe is not found instead of building the folder bundle only (the
    release job of .github/workflows/installer.yml, which must publish the setup .exe).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\installer\Build-ArciBundle.ps1
.EXAMPLE
    .\Build-ArciBundle.ps1 -SkipOperatorInstallers -NoInno
#>
[CmdletBinding()]
param(
    # Default: the repository this script is in (set below - Windows PowerShell 5.1 leaves
    # $PSScriptRoot empty while it evaluates parameter defaults of "powershell -File" scripts).
    [string]$RepoRoot,
    [string]$OutputRoot,
    [string]$CacheDir,
    [hashtable]$ComponentSha256 = @{},
    [hashtable]$ComponentUrl = @{},
    [string[]]$PinComponent = @(),
    [switch]$SkipOperatorInstallers,
    [switch]$IncludeTimescaleDB,
    [switch]$NoInno,
    [switch]$RequireInno,
    [string]$IsccPath,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module (Join-Path $PSScriptRoot 'ArciInstall.psm1') -Force
Initialize-ArciModulePath
if (-not $RepoRoot) { $RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..')).Path }
if ($NoInno -and $RequireInno) { throw '-NoInno ve -RequireInno birlikte kullanılamaz [use only one].' }

if (-not (Test-ArciWindows)) {
    throw 'Paket Windows üzerinde oluşturulur [build on Windows]: bağımlılık seçimi hedef Python ile yapılır.'
}
# Windows PowerShell 5.1 does not offer TLS 1.2 by default on every system.
[System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls12

if (-not $OutputRoot) { $OutputRoot = Join-Path $RepoRoot 'dist' }
if (-not $CacheDir) { $CacheDir = Join-Path $OutputRoot 'cache' }
$Windows = Join-Path $RepoRoot 'deploy\windows'
$ComponentsFile = Join-Path $PSScriptRoot 'components.json'

function Assert-Tool([string]$Name, [string]$Hint) {
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) { throw ("{0} bulunamadı [not found]. {1}" -f $Name, $Hint) }
}

function Get-ProductVersion {
    $init = [System.IO.File]::ReadAllText((Join-Path $RepoRoot 'core\src\arcilogger_core\__init__.py'))
    $match = [regex]::Match($init, '(?m)^__version__\s*=\s*"(?<v>[^"]+)"')
    if (-not $match.Success) { throw '__version__ okunamadı [not found].' }
    $match.Groups['v'].Value
}

function Get-ProductReleaseDate {
    <#
    RELEASE_DATE of core\src\arcilogger_core\__init__.py, bumped with __version__ at each release:
    the line RELEASE_DATE: Final = "YYYY-MM-DD", read with
    (?m)^RELEASE_DATE: Final = "(?<d>\d{4}-\d{2}-\d{2})" (Get-ArciProductReleaseDate); missing:
    the build stops. It goes into bundle-manifest.json as release_date, the day a licence's
    maintenance must cover; built_at (this machine's clock) stays informational, so rebuilding a
    version later never changes which licences cover it.
    #>
    $init = [System.IO.File]::ReadAllText((Join-Path $RepoRoot 'core\src\arcilogger_core\__init__.py'))
    Get-ArciProductReleaseDate -InitText $init
}

function Save-ArciDownload([string]$Url, [string]$OutFile) {
    <#
    One download, tried again on a passing failure: GitHub's release downloads answer
    "504 Gateway Time-out" now and then (two release builds of 0.4.0 stopped on it). A server
    error (5xx, 408, 429), a timeout or a dropped connection is tried again after 10, 30 and 90
    seconds; any other answer (404, 403 ...) stops at once. The callers check the file's SHA-256
    as before, so a retry never lets another file in.
    #>
    $waits = @(10, 30, 90)
    for ($attempt = 0; ; $attempt++) {
        $previous = $ProgressPreference
        $ProgressPreference = 'SilentlyContinue'   # the progress bar makes Invoke-WebRequest very slow in 5.1
        try {
            Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing
            return
        }
        catch {
            # Windows PowerShell 5.1 throws a WebException, PowerShell 7 an HttpResponseException;
            # both carry the answer, if there was one, in Response (StrictMode: looked up).
            $status = $null
            $response = $_.Exception.PSObject.Properties['Response']
            if ($null -ne $response -and $null -ne $response.Value) { $status = [int]$response.Value.StatusCode }
            $passing = ($null -eq $status) -or ($status -ge 500) -or ($status -eq 408) -or ($status -eq 429)
            if (-not $passing -or $attempt -ge $waits.Count) { throw }
            if (Test-Path -LiteralPath $OutFile) { Remove-Item -LiteralPath $OutFile -Force }
            Write-ArciInfo ("yeniden denenecek, {0} s sonra [retrying in {0} s]: {1} ({2})" -f $waits[$attempt], $Url, $_.Exception.Message)
            Start-Sleep -Seconds $waits[$attempt]
        }
        finally { $ProgressPreference = $previous }
    }
}

function Get-VerifiedComponent($Component) {
    <# Download (or reuse from the cache) and verify one component; returns the local file. #>
    $resolved = Resolve-ArciComponentSource -Component $Component -UrlOverride $ComponentUrl -Sha256Override $ComponentSha256
    $name = $resolved.Name
    $url = $resolved.Url
    $sha256 = $resolved.Sha256
    $source = $resolved.Source
    $fileName = $resolved.FileName
    $target = Join-Path $CacheDir $fileName
    if ((Test-Path -LiteralPath $target) -and (Get-ArciFileSha256 -Path $target) -eq $sha256) {
        Write-ArciInfo ("önbellekten [cached]: {0}" -f $fileName)
    }
    else {
        $partial = $target + '.part'
        Write-ArciInfo ("indiriliyor [downloading]: {0}" -f $url)
        Save-ArciDownload -Url $url -OutFile $partial
        $actual = Get-ArciFileSha256 -Path $partial
        if ($actual -ne $sha256) {
            Remove-Item -LiteralPath $partial -Force
            throw ("{0}: SHA-256 UYUŞMUYOR [MISMATCH] beklenen [expected] {1}, gelen [actual] {2}. Dosya kullanılmadı." -f $name, $sha256, $actual)
        }
        Move-Item -LiteralPath $partial -Destination $target -Force
    }
    if ($Component.PSObject.Properties.Name -contains 'vendor_sha512' -and $Component.vendor_sha512) {
        $sha512 = (Get-FileHash -LiteralPath $target -Algorithm SHA512).Hash.ToLowerInvariant()
        if ($sha512 -ne $Component.vendor_sha512) { throw ("{0}: üreticinin SHA-512 değeri tutmuyor [vendor SHA-512 mismatch]" -f $name) }
    }
    [pscustomobject]@{ Name = $name; File = $target; FileName = $fileName; Sha256 = $sha256; Source = $source; Url = $url }
}

function Get-PinnedComponent($Component) {
    <#
    The first download of a bundled component without a recorded checksum (-PinComponent): its
    SHA-256 is computed from this download, printed and kept for pinned-components.json. Only its
    https url from components.json is used; nothing else of the run changes it.
    #>
    $name = [string]$Component.name
    $url = [string]$Component.url
    if ($url -notmatch '^https://') { throw ("{0}: yalnızca https [https only]: {1}" -f $name, $url) }
    $fileName = [string]$Component.file
    if (-not $fileName) { throw ("{0}: components.json'da file yok [no file name]" -f $name) }
    $target = Join-Path $CacheDir $fileName
    $partial = $target + '.part'
    Write-ArciInfo ("indiriliyor, ilk kez sabitlenecek [downloading, to be pinned]: {0}" -f $url)
    Save-ArciDownload -Url $url -OutFile $partial
    Move-Item -LiteralPath $partial -Destination $target -Force
    $sha256 = Get-ArciFileSha256 -Path $target
    $script:Pinned[$name] = [ordered]@{ sha256 = $sha256; url = $url; file = $fileName; size = (Get-Item -LiteralPath $target).Length; pinned_on = (Get-Date).ToUniversalTime().ToString('yyyy-MM-dd') }
    Write-Host ('PIN {0} {1} {2}' -f $name, $sha256, $url)
    $source = ('pinned on its first download by this build (-PinComponent, {0}); record it in components.json' -f $script:Pinned[$name].pinned_on)
    [pscustomobject]@{ Name = $name; File = $target; FileName = $fileName; Sha256 = $sha256; Source = $source; Url = $url }
}

function New-PostgresServerZip($Component, $Result) {
    <#
    The PostgreSQL server of the EDB binaries archive (0.4.0 P1): every path of the component's
    layout must be in it (contract S1; the build fails naming the first missing one), and only
    the folders in keep (bin, lib, share) are packed into
    thirdparty\postgresql_binaries\postgresql-<version>-windows-x64-server.zip. pgAdmin 4,
    StackBuilder, the documentation and the headers stay out.
    #>
    $unpacked = Join-Path $work 'postgresql-binaries'
    if (Test-Path -LiteralPath $unpacked) { Remove-Item -LiteralPath $unpacked -Recurse -Force }
    [void](New-Item -ItemType Directory -Path $unpacked -Force)
    Invoke-ArciExe -FilePath $tar -ArgumentList @('-xf', $Result.File, '-C', $unpacked)
    foreach ($path in @($Component.layout)) {
        $full = Join-Path $unpacked ([string]$path).Replace('/', '\')
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) {
            throw ("{0}: arşivde yok [missing in the archive]: {1} (sözleşme S1)" -f $Component.name, $path)
        }
    }
    $fileName = 'postgresql-{0}-windows-x64-server.zip' -f $Component.version
    $packed = Join-Path $work $fileName
    if (Test-Path -LiteralPath $packed) { Remove-Item -LiteralPath $packed -Force }
    $keep = @($Component.keep | ForEach-Object { ([string]$_).Replace('\', '/') })
    Invoke-ArciExe -FilePath $tar -ArgumentList (@('-a', '-c', '-f', $packed, '-C', $unpacked) + $keep)
    $sha256 = Get-ArciFileSha256 -Path $packed
    $source = ('{0}; packed from the vendor archive {1} (SHA-256 {2}), folders {3}' -f $Result.Source, $Result.FileName, $Result.Sha256, ($keep -join ', '))
    [pscustomobject]@{ Name = $Result.Name; File = $packed; FileName = $fileName; Sha256 = $sha256; Source = $source; Url = $Result.Url }
}

function Get-VerifiedLicence($Component) {
    <#
    The licence text of a component that goes into the bundle, downloaded from its tag-pinned
    licence_url and checked against licence_sha256. Bundled programs must have one: MIT and
    Apache-2.0 require the licence text to travel with every copy.
    #>
    $name = [string]$Component.name
    $hasSum = $Component.PSObject.Properties.Name -contains 'licence_sha256' -and $Component.licence_sha256
    if (-not $hasSum) {
        if ($Component.role -eq 'bundled') { throw ("{0}: licence_sha256 yok [no verified licence text]" -f $name) }
        return $null
    }
    $url = [string]$Component.licence_url
    if ($url -notmatch '^https://') { throw ("{0}: lisans adresi https değil [licence URL must be https]: {1}" -f $name, $url) }
    $fileName = '{0}-{1}' -f $name, [System.IO.Path]::GetFileName(([System.Uri]$url).AbsolutePath)
    if ([System.IO.Path]::GetExtension($fileName) -eq '') { $fileName += '.txt' }
    $target = Join-Path $CacheDir ('licence-' + $fileName)
    if (-not ((Test-Path -LiteralPath $target) -and (Get-ArciFileSha256 -Path $target) -eq $Component.licence_sha256)) {
        $partial = $target + '.part'
        Save-ArciDownload -Url $url -OutFile $partial
        $actual = Get-ArciFileSha256 -Path $partial
        if ($actual -ne $Component.licence_sha256) {
            Remove-Item -LiteralPath $partial -Force
            throw ("{0}: lisans metni SHA-256 UYUŞMUYOR [licence text MISMATCH] beklenen {1}, gelen {2}" -f $name, $Component.licence_sha256, $actual)
        }
        Move-Item -LiteralPath $partial -Destination $target -Force
    }
    [pscustomobject]@{ File = $target; FileName = $fileName }
}

function Copy-Tree([string]$Source, [string]$Destination, [string]$Filter = '*') {
    [void](New-Item -ItemType Directory -Path $Destination -Force)
    Get-ChildItem -LiteralPath $Source -Filter $Filter -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $Destination $_.Name) -Force
    }
}

# --- prerequisites ------------------------------------------------------------------------------------

Write-ArciStep 'Ön koşullar [prerequisites]'
Assert-Tool 'uv' 'https://docs.astral.sh/uv/ adresindeki Windows kurulumunu izleyin.'
Assert-Tool 'npm' 'Node.js 22 kurun; ardından: npm install --global npm@11.21.0'
$tar = Join-Path $env:SystemRoot 'System32\tar.exe'
if (-not (Test-Path -LiteralPath $tar)) { throw ("tar.exe yok [missing]: {0}" -f $tar) }
$npmVersion = [version]((& npm --version).Trim())
if ($npmVersion -lt [version]'11.21.0') { throw ("npm {0} çok eski; npm install --global npm@11.21.0 [npm 11.21+ required, see ADR-0004]" -f $npmVersion) }
$uvVersion = (& uv --version).Trim()
$nodeVersion = (& node --version).Trim()

$version = Get-ProductVersion
$releaseDate = Get-ProductReleaseDate
$stage = Join-Path $OutputRoot ("ARCILOGGER-{0}" -f $version)
$work = Join-Path $OutputRoot ("work-{0}" -f $version)
Write-ArciInfo ("Sürüm [version] {0}, yayın tarihi [release date] {1} -> {2}" -f $version, $releaseDate, $stage)
foreach ($folder in @($stage, $work)) {
    if (Test-Path -LiteralPath $folder) {
        if (-not $Force -and $folder -eq $stage) { throw ("{0} zaten var; -Force ile yeniden oluşturun [exists, use -Force]." -f $folder) }
        Remove-Item -LiteralPath $folder -Recurse -Force
    }
    [void](New-Item -ItemType Directory -Path $folder -Force)
}
[void](New-Item -ItemType Directory -Path $CacheDir -Force)

# --- third-party components -----------------------------------------------------------------------------

Write-ArciStep 'Üçüncü taraf bileşenler [third-party components]'
$catalog = [System.IO.File]::ReadAllText($ComponentsFile, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
$manifestComponents = New-Object System.Collections.Generic.List[object]
$skipped = New-Object System.Collections.Generic.List[string]
$verified = @{}
$licences = @{}
$script:Pinned = [ordered]@{}
[void](New-Item -ItemType Directory -Path (Join-Path $stage 'licenses') -Force)
foreach ($component in $catalog.components) {
    if ($component.name -eq 'timescaledb' -and -not $IncludeTimescaleDB) {
        $skipped.Add('timescaledb: -IncludeTimescaleDB verilmedi (lisans kararı bekleniyor) [not included, licence decision pending]')
        continue
    }
    if ($component.role -eq 'operator') {
        if ($SkipOperatorInstallers) { $skipped.Add(("{0}: -SkipOperatorInstallers" -f $component.name)); continue }
        $hasUrl = $component.url -or $ComponentUrl.ContainsKey($component.name)
        $hasSum = $component.sha256 -or $ComponentSha256.ContainsKey($component.name)
        if (-not $hasUrl -or -not $hasSum) {
            $skipped.Add(("{0}: doğrulanmış indirme yok, operatör kurar [no verified download, operator installs it]" -f $component.name))
            continue
        }
    }
    # A bundled component the vendor publishes no checksum for is pinned on its first download
    # (-PinComponent); until then an optional one is left out (0.4.0 P1).
    $pin = $false
    if ($component.role -eq 'bundled' -and -not $component.sha256 -and -not $ComponentSha256.ContainsKey($component.name)) {
        if ($PinComponent -contains $component.name) { $pin = $true }
        elseif (-not $component.required) {
            $skipped.Add(("{0}: SHA-256 henüz sabitlenmedi, paket bu bileşen olmadan [not pinned yet, bundle without it]; -PinComponent {0}" -f $component.name))
            continue
        }
    }
    $result = $(if ($pin) { Get-PinnedComponent $component } else { Get-VerifiedComponent $component })
    if ($component.name -eq 'postgresql_binaries') { $result = New-PostgresServerZip $component $result }
    $verified[$component.name] = $result
    $folder = if ($component.role -eq 'bundled') { 'thirdparty' } else { 'operator-installers' }
    $relative = '{0}/{1}/{2}' -f $folder, $component.name, $result.FileName
    $destination = Join-Path $stage ($relative.Replace('/', '\'))
    [void](New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force)
    Copy-Item -LiteralPath $result.File -Destination $destination -Force
    $licence = Get-VerifiedLicence $component
    $licencePath = $null
    if ($licence) {
        $licencePath = 'licenses/' + $licence.FileName
        Copy-Item -LiteralPath $licence.File -Destination (Join-Path $stage ($licencePath.Replace('/', '\'))) -Force
        $licences[$component.name] = $licencePath
    }
    $manifestComponents.Add([pscustomobject]@{
            name          = $component.name
            version       = $component.version
            role          = $component.role
            licence       = $component.licence
            url           = $result.Url
            sha256        = $result.Sha256
            sha256_source = $result.Source
            path          = $relative
            licence_file  = $licencePath
        })
    Write-ArciInfo ("{0} {1}: {2}" -f $component.name, $component.version, $result.Sha256)
}
foreach ($required in @('python', 'winsw', 'caddy')) {
    if (-not $verified.ContainsKey($required)) { throw ("Gerekli bileşen eksik [required component missing]: {0}" -f $required) }
}
foreach ($line in $skipped) { Write-ArciWarn $line }
if ($script:Pinned.Count -gt 0) {
    $pinFile = Join-Path $OutputRoot 'pinned-components.json'
    Write-ArciUtf8File -Path $pinFile -Text ($script:Pinned | ConvertTo-Json -Depth 3)
    Write-ArciWarn ("İlk indirmede sabitlenen bileşenler [pinned on first download]: {0} -> components.json" -f $pinFile)
}

# --- Python wheels -------------------------------------------------------------------------------------------

Write-ArciStep 'Python paketleri [wheels]'
Invoke-ArciExe -FilePath $tar -ArgumentList @('-xzf', $verified['python'].File, '-C', $work)
$buildPython = Join-Path $work 'python\python.exe'
$pythonVersion = (Invoke-ArciProcess -FilePath $buildPython -ArgumentList @('-I', '-c', 'import platform; print(platform.python_version())')).StdOut.Trim()
if ($pythonVersion -notmatch '^3\.12\.') { throw ("Python 3.12 bekleniyordu [expected]: {0}" -f $pythonVersion) }

$wheels = Join-Path $stage 'wheels'
$appWheels = Join-Path $wheels 'arcilogger'
$depWheels = Join-Path $wheels 'deps'
$requirements = Join-Path $wheels 'requirements.txt'
[void](New-Item -ItemType Directory -Path $appWheels -Force)
[void](New-Item -ItemType Directory -Path $depWheels -Force)
Push-Location $RepoRoot
try {
    Invoke-ArciExe -FilePath 'uv' -ArgumentList @('build', '--all-packages', '--wheel', '--out-dir', $appWheels)
    # The licence test helpers (arcilogger_core/license/testing.py with its status override,
    # arcilogger_db/pytest_plugin.py) never ship: the wheels' exclude rules keep them out, and
    # the built files are checked here so that a changed build rule cannot ship them.
    $shipped = Get-ArciWheelTestHelpers -WheelDirectory $appWheels
    if ($shipped.Count -gt 0) { throw ('Test yardımcıları paketlenmemeli [test helpers must not be in the bundle wheels]: ' + ($shipped -join '; ')) }
    # Exactly the versions and hashes of uv.lock, without the workspace packages and dev tools.
    Invoke-ArciExe -FilePath 'uv' -ArgumentList @('export', '--frozen', '--no-dev', '--all-packages', '--no-emit-workspace', '--no-header', '--quiet', '--format', 'requirements-txt', '--output-file', $requirements)
}
finally { Pop-Location }
# Run by the shipped Windows Python, so environment markers are evaluated for the server.
Invoke-ArciExe -FilePath $buildPython -ArgumentList @(
    '-I', '-m', 'pip', '--isolated', '--no-input', '--disable-pip-version-check', 'download',
    '--only-binary=:all:', '--platform', 'win_amd64', '--python-version', '3.12', '--implementation', 'cp', '--abi', 'cp312',
    '--require-hashes', '--no-deps', '--dest', $depWheels, '-r', $requirements)

# --- web interface -------------------------------------------------------------------------------------------

Write-ArciStep 'Web arayüzü [web interface]'
Push-Location (Join-Path $RepoRoot 'web')
try {
    Invoke-ArciExe -FilePath 'npm' -ArgumentList @('ci')
    Invoke-ArciExe -FilePath 'npm' -ArgumentList @('run', 'build')
}
finally { Pop-Location }
$webDist = Join-Path $RepoRoot 'web\dist'
if (-not (Test-Path -LiteralPath (Join-Path $webDist 'index.html'))) { throw 'web\dist\index.html yok [missing].' }
Copy-Item -LiteralPath $webDist -Destination (Join-Path $stage 'web') -Recurse -Force

# --- third-party packages: licences ------------------------------------------------------------------------

Write-ArciStep 'Üçüncü taraf paketlerin lisansları [third-party package licences]'
# Every wheel of wheels\deps (ARCILOGGER's own wheels are in wheels\arcilogger) and every npm package
# of web\package-lock.json that is not a development dependency, with its version, its licence and
# the licence texts it ships, copied into licenses\python\ and licenses\npm\. Standard library
# only, run by the shipped Python. It stops the build when the wheels differ from uv.lock's runtime
# closure or a package declares no licence and ships no licence text; a package without a licence
# text is listed and reported, never left out.
$packageNotices = Join-Path $work 'package-notices.txt'
Invoke-ArciExe -FilePath $buildPython -ArgumentList @(
    '-I', (Join-Path $RepoRoot 'tools\release\third_party_notices.py'),
    '--wheels', $depWheels, '--uv-lock', (Join-Path $RepoRoot 'uv.lock'),
    '--npm-lock', (Join-Path $RepoRoot 'web\package-lock.json'), '--node-modules', (Join-Path $RepoRoot 'web\node_modules'),
    '--licenses', (Join-Path $stage 'licenses'), '--output', $packageNotices)

# --- scripts, definitions, documents -------------------------------------------------------------------------

Write-ArciStep 'Betikler ve tanımlar [scripts and definitions]'
Copy-Tree (Join-Path $Windows 'installer') (Join-Path $stage 'installer') '*.ps*1'
Copy-Item -LiteralPath $ComponentsFile -Destination (Join-Path $stage 'components.json') -Force
Copy-Tree (Join-Path $Windows 'scripts') (Join-Path $stage 'scripts') '*.ps1'
Copy-Tree (Join-Path $Windows 'tasks') (Join-Path $stage 'tasks') '*.xml'
# The logon task of the read-only status window (\ARCILOGGER\Desktop\, Register-ArciTasks.ps1).
Copy-Tree (Join-Path $Windows 'desktop') (Join-Path $stage 'desktop') '*.xml'
# Its icons, and the program's for the shortcuts and Setup (tools/icons/build-icons.mjs).
Copy-Tree (Join-Path $Windows 'desktop\icons') (Join-Path $stage 'desktop\icons') '*.ico'
Copy-Tree (Join-Path $Windows 'services') (Join-Path $stage 'services') '*.xml'
Copy-Tree (Join-Path $Windows 'caddy') (Join-Path $stage 'caddy') 'Caddyfile'
# Root certificates shipped with the product (TÜRKTRUST's H7), as the provider publishes them.
Copy-Tree (Join-Path $Windows 'roots') (Join-Path $stage 'roots') '*.crt'
[void](New-Item -ItemType Directory -Path (Join-Path $stage 'config') -Force)
Copy-Item -LiteralPath (Join-Path $Windows 'arcilogger.example.toml') -Destination (Join-Path $stage 'config\arcilogger.example.toml') -Force
# Every Markdown document of docs\ with its subfolders (adr\, legal\): the operator documents link
# to each other (and to the ADRs and legal drafts), so the bundle carries the whole set and every
# link works offline (tests/test_docs_consistency.py).
$docsSource = (Resolve-Path -LiteralPath (Join-Path $RepoRoot 'docs')).ProviderPath.TrimEnd('\')
$docsStage = Join-Path $stage 'docs'
[void](New-Item -ItemType Directory -Path $docsStage -Force)
Get-ChildItem -LiteralPath $docsSource -Recurse -File -Filter '*.md' | Sort-Object FullName | ForEach-Object {
    $target = Join-Path $docsStage $_.FullName.Substring($docsSource.Length + 1)
    [void](New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force)
    Copy-Item -LiteralPath $_.FullName -Destination $target -Force
}
foreach ($doc in @('KURULUM.md', 'INSTALL.md', 'ILK-ADIMLAR.md', 'FIRST-STEPS.md', 'DEVICE-SETUP.md', 'kamusm.md', 'DENETCI-KILAVUZU.md', 'LISANS.md', 'LICENSING.md', 'ISLETIM.md', 'OPERATIONS.md')) {
    if (-not (Test-Path -LiteralPath (Join-Path $docsStage $doc))) { throw ("docs\{0} yok [missing]." -f $doc) }
}

$notices = New-Object System.Text.StringBuilder
[void]$notices.AppendLine('ARCILOGGER - third-party components / üçüncü taraf bileşenler')
[void]$notices.AppendLine('')
foreach ($component in $catalog.components) {
    [void]$notices.AppendLine(("{0} {1} ({2})" -f $component.name, $component.version, $component.role))
    [void]$notices.AppendLine(("  licence: {0}" -f $component.licence))
    [void]$notices.AppendLine(("  licence text: {0}" -f $component.licence_url))
    if ($licences.ContainsKey($component.name)) {
        [void]$notices.AppendLine(("  licence file in this bundle / installed: {0}" -f $licences[$component.name]))
    }
    [void]$notices.AppendLine(("  source: {0}" -f $component.download_page))
    [void]$notices.AppendLine('')
}
# The Python and npm packages (third_party_notices.py above).
[void]$notices.Append([System.IO.File]::ReadAllText($packageNotices, [System.Text.Encoding]::UTF8))
Write-ArciUtf8File -Path (Join-Path $stage 'THIRD-PARTY-NOTICES.txt') -Text $notices.ToString().Replace("`r`n", "`n")

$readme = @(
    "ARCILOGGER $version - çevrimdışı kurulum paketi / offline installation bundle",
    '',
    'TR: Paketi sunucuya kopyalayın ve yönetici PowerShell penceresinde çalıştırın:',
    '    powershell -ExecutionPolicy Bypass -File .\installer\Install-Arcilogger.ps1 -DryRun',
    '    powershell -ExecutionPolicy Bypass -File .\installer\Install-Arcilogger.ps1',
    '    Ayrıntılar: docs\KURULUM.md',
    'EN: Copy the bundle to the server and run the same commands as Administrator; see docs\INSTALL.md.',
    '',
    'Paket parmak izi / bundle fingerprint = SHA-256 of SHA256SUMS (printed by the build).'
) -join "`n"
Write-ArciUtf8File -Path (Join-Path $stage 'README.txt') -Text ($readme + "`n")

# --- manifest and checksums --------------------------------------------------------------------------------

Write-ArciStep 'Bildirim ve özetler [manifest and checksums]'
$gitCommit = $null
$gitDirty = $null
if (Get-Command git -ErrorAction SilentlyContinue) {
    $commit = Invoke-ArciProcess -FilePath 'git' -ArgumentList @('-C', $RepoRoot, 'rev-parse', 'HEAD') -AllowFailure
    if ($commit.ExitCode -eq 0) { $gitCommit = $commit.StdOut.Trim() }
    $status = Invoke-ArciProcess -FilePath 'git' -ArgumentList @('-C', $RepoRoot, 'status', '--porcelain') -AllowFailure
    if ($status.ExitCode -eq 0) { $gitDirty = [bool]$status.StdOut.Trim() }
}
$stageRoot = (Resolve-Path -LiteralPath $stage).ProviderPath.TrimEnd('\')
function Get-StageFiles {
    Get-ChildItem -LiteralPath $stageRoot -Recurse -File | Sort-Object FullName | ForEach-Object {
        $relative = $_.FullName.Substring($stageRoot.Length + 1).Replace('\', '/')
        [pscustomobject]@{ path = $relative; sha256 = (Get-ArciFileSha256 -Path $_.FullName); size = $_.Length }
    }
}
$files = @(Get-StageFiles | Where-Object { $_.path -ne 'bundle-manifest.json' -and $_.path -ne 'SHA256SUMS' })
$manifest = [pscustomobject]@{
    product      = 'ARCILOGGER'
    version      = $version
    # The licence's maintenance must cover this day (the installer's preflight "license").
    release_date = $releaseDate
    built_at     = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
    git_commit   = $gitCommit
    git_dirty    = $gitDirty
    builder      = [pscustomobject]@{ uv = $uvVersion; node = $nodeVersion; npm = $npmVersion.ToString(); powershell = $PSVersionTable.PSVersion.ToString() }
    python       = [pscustomobject]@{ version = $pythonVersion; platform = 'win_amd64'; abi = 'cp312' }
    components   = $manifestComponents.ToArray()
    skipped      = $skipped.ToArray()
    files        = $files
}
Write-ArciUtf8File -Path (Join-Path $stage 'bundle-manifest.json') -Text (($manifest | ConvertTo-Json -Depth 6).Replace("`r`n", "`n") + "`n")
$sums = @(Get-StageFiles | Where-Object { $_.path -ne 'SHA256SUMS' } | Sort-Object path | ForEach-Object { '{0}  {1}' -f $_.sha256, $_.path })
Write-ArciUtf8File -Path (Join-Path $stage 'SHA256SUMS') -Text (($sums -join "`n") + "`n")
$check = Test-ArciBundle -BundleRoot $stage
if (-not $check.Ok) { throw ('Paket kendi denetiminden geçmedi [bundle self-check failed]: ' + ($check.Errors -join '; ')) }
$fingerprintFile = Join-Path $OutputRoot ("ARCILOGGER-{0}.fingerprint.txt" -f $version)
Write-ArciUtf8File -Path $fingerprintFile -Text ("{0}  ARCILOGGER-{1}/SHA256SUMS`n" -f $check.Fingerprint, $version)
Remove-Item -LiteralPath $work -Recurse -Force

# --- Inno Setup -----------------------------------------------------------------------------------------------

$setupExe = $null
if (-not $NoInno) {
    $candidates = @($IsccPath, (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'), (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')) | Where-Object { $_ }
    $iscc = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if ($iscc) {
        Write-ArciStep ("Inno Setup: {0}" -f $iscc)
        Invoke-ArciExe -FilePath $iscc -ArgumentList @(("/DBundleDir=" + $stageRoot), ("/DAppVersion=" + $version), ("/O" + $OutputRoot), (Join-Path $PSScriptRoot 'ARCILOGGER.iss'))
        $setupExe = Join-Path $OutputRoot ("ARCILOGGER-Setup-{0}.exe" -f $version)
        if ($RequireInno -and -not (Test-Path -LiteralPath $setupExe)) { throw ("Kurulum dosyası oluşmadı [setup .exe missing]: {0}" -f $setupExe) }
    }
    elseif ($RequireInno) {
        throw ('ISCC.exe bulunamadı [Inno Setup not found] (-RequireInno): {0}' -f ($candidates -join ', '))
    }
    else {
        Write-ArciWarn 'ISCC.exe bulunamadı; yalnızca klasör paketi oluşturuldu [Inno Setup not found, folder bundle only].'
    }
}

Write-Host ''
Write-Host ("ARCILOGGER {0} paketi hazır [bundle ready]: {1}" -f $version, $stage) -ForegroundColor Green
Write-Host ("  Yayın tarihi [release date]: {0}" -f $releaseDate)
Write-Host ("  Dosya [files]: {0}" -f $check.Files)
Write-Host ("  Paket parmak izi [bundle fingerprint] (SHA-256 of SHA256SUMS): {0}" -f $check.Fingerprint)
Write-Host '  Sunucuda kurulumdan önce aynı değeri görmelisiniz [the installer prints the same value].'
if ($setupExe -and (Test-Path -LiteralPath $setupExe)) {
    Write-Host ("  Kurulum dosyası [setup]: {0}" -f $setupExe)
    Write-Host ("  SHA-256: {0}" -f (Get-ArciFileSha256 -Path $setupExe))
}
