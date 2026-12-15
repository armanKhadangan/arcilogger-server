<#
.SYNOPSIS
    ARCILOGGER klasör izinleri ve kasa denetimi [NTFS rights for the service accounts, vault auditing].

.DESCRIPTION
    Gives every ARCILOGGER account only the rights it needs (docs/adr/0007-windows-installer.md):

      Folder                              Rights
      ---------------------------------   ------------------------------------------------------------
      <data>\spool                        ArciCollector read + write, no delete (cannot delete or rename
                                          raw files); ArciIngest read; ArciApi read (raw lines,
                                          5651 report and sealing calendar of days not sealed yet);
                                          LOCAL SERVICE (scheduled tasks) modify: sealing removes closed days
      <data>\spool\_audit                 protected: ArciApi read + write, no delete (audit log of the
                                          day); LOCAL SERVICE modify (sealing); ArciIngest read;
                                          nothing for the collector
      <data>\vault                        LOCAL SERVICE modify (seal, retention); ArciApi, ArciWorker,
                                          ArciIngest read; auditing (SACL) of every write/delete/permission change
      <data>\state                        collector, ingest, worker, tasks modify (status, alerts);
                                          ArciApi read; ArciAdmin read (which configuration each service
                                          loaded); neither reaches the protected folders below
      <data>\state\seal, \replica,        protected: LOCAL SERVICE modify (only the evidence jobs write
        \verify, \clock                   them); ArciApi, ArciWorker read (ArciIngest also state\seal)
      <data>\state\crl                    protected: LOCAL SERVICE modify (the CrlFetch task stores the
                                          revocation lists as evidence); ArciApi, ArciWorker read;
                                          nothing for the collector or ingest. Owner: Administrators,
                                          of the folder and of everything below it, and the items
                                          below keep the inherited entries only (a service may have
                                          created them before the upgrade); OWNER RIGHTS read
                                          permissions (no owner can change them)
      <data>\state\renewal                protected: LOCAL SERVICE modify (the Renew task's renewal.json
                                          and renewal.lock); ArciApi, ArciWorker read; nothing for the
                                          collector or ingest (they could silence the re-stamping alerts
                                          or hold the lock); owner, items below and OWNER RIGHTS as
                                          for state\crl
      <data>\state\requests               protected: ArciAdmin read, create and write (signed task
                                          requests, ADR-0014; it deletes only its own); LOCAL SERVICE
                                          modify (the tasks take, answer and delete them); nothing for
                                          the collector, ingest, ArciApi or ArciWorker
      <data>\exports                      ArciApi, ArciWorker modify
      <data>\exports\reports              LOCAL SERVICE read (the Renew task re-stamps the tokens of the
                                          stored reports); ArciApi, ArciWorker keep the modify of exports
      <data>\logs                         every ARCILOGGER account modify
      <data>\backups, \backups\db         administrators only (the installer's dumps before upgrades)
      <data>\backups\scheduled            protected: LOCAL SERVICE modify (the Backup task writes and
                                          prunes the scheduled dumps, ADR-0009); no ARCILOGGER
                                          service may read them
      C:\ProgramData\ARCILOGGER           services and tasks read (config, Kamu SM roots, Zamane jar)
      ...\secret.key                      ArciIngest, ArciApi, ArciWorker, LOCAL SERVICE read - not the collector
      ...\caddy                           ArciWeb modify (Caddy's internal CA), nobody else
      ...\web-tls                         ArciWeb read (the organisation's own web certificate and
                                          key, [web]), nobody else; files copied in inherit it
      C:\Program Files\ARCILOGGER         everyone of the above read

    SYSTEM and Administrators keep full control everywhere. Users get nothing on the data and
    configuration folders. Accounts are written as SIDs (NT SERVICE\<name> is computed from the
    service name), so the script works before the services exist and on a Turkish Windows.

    Sealed files keep the deny entries that arcilogger_core.immutability puts on them (ADR-0003):
    only the explicit entries of the folders listed above are replaced; Windows recomputes the
    inherited entries of the files below them. Below state\crl and state\renewal alone, every
    item also loses its explicit entries and gets Administrators as its owner (contract W5-E-9).
    A link there (a reparse point such as a junction, or a hard link) stops the script before
    any entry is written: both folders and everything below them are checked first, since the
    entries of state reach a folder below that is not protected yet (contract W5-E-11), and
    each again before it is changed. An item whose entries leave Administrators out is taken
    over all the same; one that still cannot be (a policy that took the take-ownership privilege
    away) stops it with an error naming the item (takeown /A /R /F <folder> takes it over by
    hand). File contents are never touched.

    Run again at any time (idempotent), e.g. after restoring the server.

.PARAMETER PlanOnly
    Print the planned rights (and write them as JSON to -PlanPath) without changing anything.

.PARAMETER DataRoot
    Default: the data root the installer recorded in <ProgramDataDir>\data-root.txt (D:\ARCILOGGER,
    or C:\ARCILOGGER on a computer without a data disk), as the installer resolves it
    (Resolve-ArciDataRoot): ArciAdmin can write arcilogger.toml, so a data_dir that differs from
    the record, or an unusable record, stops the script before any change. Without a record (an
    installation from before the browser administration) data_dir of arcilogger.toml.

.EXAMPLE
    .\Set-ArciVaultAcl.ps1
.EXAMPLE
    .\Set-ArciVaultAcl.ps1 -DataRoot E:\ARCILOGGER -PlanOnly
#>
[CmdletBinding()]
param(
    [string]$DataRoot,
    [string]$ProgramDataDir = $(if ($env:ProgramData) { Join-Path $env:ProgramData 'ARCILOGGER' } else { 'C:\ProgramData\ARCILOGGER' }),
    [string]$InstallDir = $(if ($env:ProgramFiles) { Join-Path $env:ProgramFiles 'ARCILOGGER' } else { 'C:\Program Files\ARCILOGGER' }),
    [switch]$SkipAudit,
    [switch]$PlanOnly,
    [string]$PlanPath
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
Import-Module (Join-Path (Split-Path -Parent $PSScriptRoot) 'installer\ArciInstall.psm1') -Force
Initialize-ArciModulePath

if (-not $DataRoot) {
    $configPath = Join-Path $ProgramDataDir 'arcilogger.toml'
    $record = Read-ArciDataRootRecord -Path (Join-Path $ProgramDataDir 'data-root.txt')
    $configured = Get-ArciConfiguredDataDir -ConfigPath $configPath
    $adminInstalled = Test-Path -LiteralPath (Join-Path $ProgramDataDir 'admin') -PathType Container
    $resolved = Resolve-ArciDataRoot -Record $record -Configured $configured -AdminInstalled:$adminInstalled
    if ($resolved.Problem) { throw $resolved.Problem }
    $DataRoot = $resolved.Path
    if (-not $DataRoot) { throw ("-DataRoot verin: {0} içinde data_dir yok [give -DataRoot: no data_dir in the configuration]" -f $configPath) }
}

$plan = Get-ArciAclPlan -DataRoot $DataRoot -ProgramDataDir $ProgramDataDir -InstallDir $InstallDir

if ($PlanPath) {
    $document = [pscustomobject]@{
        data_root        = $DataRoot
        program_data_dir = $ProgramDataDir
        install_dir      = $InstallDir
        audit_policy     = (-not $SkipAudit)
        entries          = $plan
    }
    Write-ArciUtf8File -Path $PlanPath -Text ($document | ConvertTo-Json -Depth 6)
}

foreach ($entry in $plan) {
    $protect = if ($entry.Protect) { 'kalıtım kapalı [inheritance off]' } else { 'kalıtım açık [inherits]' }
    Write-ArciStep ("{0}  ({1})" -f $entry.Path, $protect)
    foreach ($ace in $entry.Aces) {
        $scope = if (-not $ace.Inherit) { ' (yalnızca bu klasör) [this folder only]' }
        elseif ($ace.FoldersOnly) { ' (bu klasör ve alt klasörler, dosyalar değil) [this folder and sub-folders, not files]' }
        else { '' }
        Write-ArciInfo ("{0,-28} {1}{2}" -f $ace.Who, $ace.Rights, $scope)
    }
    if ($entry.Audit) { Write-ArciInfo 'Denetim: yazma/silme/izin değişikliği [audit: write/delete/permission change]' }
    if ($entry.ResetOwner) { Write-ArciInfo 'Sahip: Yöneticiler grubu, içindekiler yalnızca kalıtılan izinlerle [owner: Administrators, the items below keep inherited entries only]' }
}

if ($PlanOnly) {
    Write-ArciInfo 'Yalnızca plan; değişiklik yapılmadı [plan only, nothing changed].'
    exit 0
}

if (-not (Test-ArciWindows)) { throw 'Bu betik yalnızca Windows üzerinde çalışır [Windows only].' }
if (-not (Test-ArciAdministrator)) { throw 'Yönetici olarak çalıştırın [run as Administrator].' }

# Links first, before any entry is written (contract W5-E-11): state, written before state\crl
# and state\renewal, passes its inheritable entries on to either folder while it is not
# protected yet, and through a hard link in it to the file it names elsewhere.
# Set-ArciAclEntry -ResetOwner checks each folder again just before it changes it.
foreach ($entry in @($plan | Where-Object { $_.ResetOwner })) {
    if (Test-Path -LiteralPath $entry.Path) {
        Confirm-ArciNoLink -Item (Get-Item -LiteralPath $entry.Path -Force) -Folder $entry.Path -Below
    }
}

foreach ($entry in $plan) {
    if (-not (Test-Path -LiteralPath $entry.Path)) {
        if ($entry.Kind -eq 'File') {
            Write-ArciWarn ("Dosya yok, atlandı [file missing, skipped]: {0}" -f $entry.Path)
            continue
        }
        [void](New-Item -ItemType Directory -Path $entry.Path -Force)
    }
    # Only state\crl and state\renewal carry ResetOwner (Get-ArciAclPlan).
    Set-ArciAclEntry -Entry $entry -ResetOwner:$entry.ResetOwner
}

if (-not $SkipAudit) {
    $vault = Join-Path $DataRoot 'vault'
    Set-ArciVaultAudit -VaultPath $vault
    # "File System" audit subcategory, addressed by GUID because its name is localised.
    $fileSystemSubcategory = '/subcategory:{0CCE921D-69AE-11D9-BED3-505054503030}'
    & auditpol.exe /set $fileSystemSubcategory /success:enable /failure:enable | Out-Null
    if ($LASTEXITCODE -ne 0) {
        # The same command by hand works on every edition; Windows 11 Home has no Local Security
        # Policy (secpol.msc), and a domain Group Policy can override a local audit setting.
        Write-ArciWarn ('auditpol başarısız (çıkış kodu {0}) [auditpol failed]: "Dosya Sistemi" denetimini yönetici PowerShell''inde açın [enable File System auditing in an elevated PowerShell]: auditpol /set /subcategory:"{1}" /success:enable /failure:enable ; denetim [check]: auditpol /get /subcategory:"{1}". Yerel Güvenlik İlkesi (secpol.msc) Windows Home''da yoktur; bir etki alanı Grup İlkesi bu ayarı geçersiz kılabilir [no secpol.msc on Home; a domain Group Policy can override it].' -f $LASTEXITCODE, '{0CCE921D-69AE-11D9-BED3-505054503030}')
    }
    else {
        & auditpol.exe /get $fileSystemSubcategory
    }
}

Write-ArciStep 'İzinler uygulandı [rights applied].'
