# Run on a clean, offline Windows 11 x64 test VM with the release signing chain trusted.
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$PreviousInstaller,
    [Parameter(Mandatory)] [string]$Installer,
    [Parameter(Mandatory)] [ValidatePattern('^\d+\.\d+\.\d+$')] [string]$Version,
    [Parameter(Mandatory)] [string]$Publisher,
    [Parameter(Mandatory)] [string]$ModelSource,
    [Parameter(Mandatory)] [string]$SpeechFixture,
    [Parameter(Mandatory)] [string]$ExpectedTranscript,
    [string]$IntermediateInstaller
)

$ErrorActionPreference = 'Stop'
if (-not ('JaroFixture.InstallerNative' -as [type])) {
    Add-Type -Namespace JaroFixture -Name InstallerNative -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode, ExactSpelling = true)]
public static extern uint GetLongPathNameW(string path, System.Text.StringBuilder buffer, uint capacity);

[System.Runtime.InteropServices.DllImport("shell32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode, ExactSpelling = true)]
private static extern IntPtr CommandLineToArgvW(string command, out int count);

[System.Runtime.InteropServices.DllImport("kernel32.dll", ExactSpelling = true)]
private static extern IntPtr LocalFree(IntPtr memory);

public static bool UsesWebViewProfile(string command, string profile) {
    if (String.IsNullOrEmpty(command)) return false;
    int count;
    IntPtr args = CommandLineToArgvW(command, out count);
    if (args == IntPtr.Zero) return false;
    try {
        const string prefix = "--user-data-dir=";
        for (int index = 1; index < count; index++) {
            string arg = System.Runtime.InteropServices.Marshal.PtrToStringUni(
                System.Runtime.InteropServices.Marshal.ReadIntPtr(args, index * IntPtr.Size));
            if (!arg.StartsWith(prefix, StringComparison.Ordinal)) continue;
            var buffer = new System.Text.StringBuilder(32768);
            uint length = GetLongPathNameW(arg.Substring(prefix.Length), buffer, (uint)buffer.Capacity);
            if (length == 0 || length >= buffer.Capacity) return false;
            var actual = buffer.ToString().TrimEnd('\\');
            return String.Equals(actual, profile, StringComparison.OrdinalIgnoreCase) ||
                   String.Equals(actual, System.IO.Path.Combine(profile, "EBWebView"), StringComparison.OrdinalIgnoreCase);
        }
        return false;
    } finally { LocalFree(args); }
}
'@
}

$previousPath = (Resolve-Path -LiteralPath $PreviousInstaller).Path
$installerPath = (Resolve-Path -LiteralPath $Installer).Path
$modelSourcePath = (Resolve-Path -LiteralPath $ModelSource).Path
$speechPath = (Resolve-Path -LiteralPath $SpeechFixture).Path
$expectedWords = ($ExpectedTranscript -replace '[^\p{L}\p{N}]+', ' ').Trim()
$app = Join-Path $env:LOCALAPPDATA 'Programs\Jaro'
$library = Join-Path $env:LOCALAPPDATA 'Jaro'
$launcher = Join-Path $app 'bin\Jaro.exe'
$pointer = Join-Path $app 'current-version'
$installedAppsEntry = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{630E71AE-1043-4DEE-B63A-3F337F1DBA4D}_is1'
$updateLock = Join-Path $app '.update-lock'
$installLock = Join-Path $library '.installer-lock'
$trial = Join-Path $app 'windows-startup-trial'
$bin = Join-Path $app 'bin'
$cli = Join-Path $bin 'jardctl.exe'
$model = Join-Path $library 'model\model.safetensors'
$webViewProfile = Join-Path $library '.webview2'
$profileMarker = Join-Path $webViewProfile 'jaro-upgrade-test-profile.txt'
$profileToken = [Guid]::NewGuid().ToString('N')
$dictationPreferences = @{
    'dictation.languages' = @('es')
    'dictation.placement' = 'bottom'
    'dictation.retention' = 30
    'dictation.soundVolume' = 27
}
$logs = Join-Path ([IO.Path]::GetTempPath()) ("jaro-setup-" + [Guid]::NewGuid())

function Assert-Check([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw "$Message. Logs are in $logs." }
}

function Assert-Signed([string]$Path) {
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    Assert-Check ($signature.Status -eq 'Valid' -and
        $signature.SignerCertificate.Subject -ceq $Publisher -and
        $null -ne $signature.TimeStamperCertificate) "Expected a trusted, timestamped signature from $Publisher on $Path"
}

function Assert-SignedInstallation([string]$InstalledVersion) {
    Assert-Signed $launcher
    Assert-Signed $cli
    $payloadBin = Join-Path $app "versions\$InstalledVersion\bin"
    Assert-Check (Test-Path -LiteralPath (Join-Path $payloadBin 'jaro.exe') -PathType Leaf) 'Expected the desktop workspace executable'
    foreach ($binary in Get-ChildItem -LiteralPath $payloadBin -Filter '*.exe' -File) {
        Assert-Signed $binary.FullName
    }
    $uninstallers = @(Get-ChildItem -LiteralPath (Join-Path $app 'uninstall') -Filter 'unins*.exe' -File)
    Assert-Check ($uninstallers.Count -eq 1) 'Expected one uninstaller'
    Assert-Signed $uninstallers[0].FullName
    return $uninstallers[0].FullName
}

function Invoke-Setup([string]$Path, [string]$Step) {
    $log = Join-Path $logs "$Step.log"
    $process = Start-Process -FilePath $Path -ArgumentList @(
        '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', ('/LOG="' + $log + '"')
    ) -Wait -PassThru
    return $process.ExitCode
}

function Read-UserPath {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment')
    if ($key) {
        try { return $key.GetValue('Path', $null, 'DoNotExpandEnvironmentNames') }
        finally { $key.Dispose() }
    }
}

function Assert-Installed([string]$ExpectedVersion) {
    Assert-Check ((Test-Path -LiteralPath $launcher) -and
        (Test-Path -LiteralPath $pointer) -and
        (Get-Content -LiteralPath $pointer -Raw).Trim() -eq $ExpectedVersion) "Expected Jaro $ExpectedVersion to be installed"
    $manifest = Get-Content -LiteralPath (Join-Path $app "versions\$ExpectedVersion\portable-release.json") -Raw | ConvertFrom-Json
    Assert-Check ($manifest.kind -eq 'windows' -and $manifest.version -eq $ExpectedVersion) 'Installed payload metadata differs from the active version'
    $listed = Get-ItemProperty -LiteralPath $installedAppsEntry -Name DisplayVersion
    Assert-Check ($listed.DisplayVersion -ceq $ExpectedVersion) 'Installed Apps shows a different Jaro version'
}

function Install-TestModel {
    $previousLibrary = $env:RUMBLE_DATA_DIR
    $previousModel = $env:JARD_MODEL_DIR
    try {
        $env:RUMBLE_DATA_DIR = $library
        $env:JARD_MODEL_DIR = $null
        $installed = & $cli model install --from $modelSourcePath --json
        Assert-Check ($LASTEXITCODE -eq 0 -and ($installed | ConvertFrom-Json).ready -eq $true -and
            (Test-Path -LiteralPath $model -PathType Leaf)) 'The previous Jaro could not verify and install Rumble2 Flash from the local model source'
    } finally {
        $env:RUMBLE_DATA_DIR = $previousLibrary
        $env:JARD_MODEL_DIR = $previousModel
    }
}

function Set-TestPreferences {
    $path = Join-Path $logs 'preferences.json'
    [IO.File]::WriteAllText($path, ($dictationPreferences | ConvertTo-Json -Compress), [Text.Encoding]::ASCII)
    $previousLibrary = $env:RUMBLE_DATA_DIR
    try {
        $env:RUMBLE_DATA_DIR = $library
        $null = & $cli settings apply $path --json
        Assert-Check ($LASTEXITCODE -eq 0) 'The installed CLI could not save the fixture settings'
    } finally {
        $env:RUMBLE_DATA_DIR = $previousLibrary
    }
}

function Assert-WorkspacePreferences([string]$Step) {
    $settings = & $cli settings get dictation. --json
    Assert-Check ($LASTEXITCODE -eq 0) "$Step workspace could not read the saved dictation settings"
    $settings = $settings | ConvertFrom-Json
    foreach ($key in $dictationPreferences.Keys) {
        $actual = ConvertTo-Json -InputObject ($settings.$key) -Compress
        $expected = ConvertTo-Json -InputObject ($dictationPreferences[$key]) -Compress
        Assert-Check ($actual -ceq $expected) "$Step workspace changed $key"
    }
    Assert-Check (Test-Path -LiteralPath $webViewProfile -PathType Container) "$Step workspace did not create its WebView2 profile"
    $resolved = Get-LongPath $webViewProfile
    $runningProfile = @(Get-CimInstance Win32_Process -Filter "Name = 'msedgewebview2.exe'" |
        Where-Object { [JaroFixture.InstallerNative]::UsesWebViewProfile($_.CommandLine, $resolved) })
    Assert-Check ($runningProfile.Count -gt 0) "$Step workspace did not use the saved library's WebView2 profile"
    if (-not $script:profileInitialized) {
        [IO.File]::WriteAllText($profileMarker, $profileToken, [Text.Encoding]::ASCII)
        $script:profileInitialized = $true
    }
    Assert-Check ((Test-Path -LiteralPath $profileMarker -PathType Leaf) -and
        [IO.File]::ReadAllText($profileMarker) -ceq $profileToken) "$Step workspace lost its original WebView2 profile marker"
}

function Assert-WorkspaceSpeech([string]$Step) {
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    do {
        $status = & $cli status --json
        $connected = $LASTEXITCODE -eq 0 -and ($status | ConvertFrom-Json).engine -in @('loading', 'ready')
        if (-not $connected) { Start-Sleep -Milliseconds 500 }
    } until ($connected -or [DateTime]::UtcNow -ge $deadline)
    Assert-Check $connected "$Step workspace speech engine failed to start"
    $result = & $cli transcribe $speechPath --language en --json
    Assert-Check ($LASTEXITCODE -eq 0) "$Step workspace could not transcribe the offline speech fixture"
    $transcript = ($result | ConvertFrom-Json).text
    $actualWords = ([string]$transcript -replace '[^\p{L}\p{N}]+', ' ').Trim()
    Assert-Check ($actualWords -ieq $expectedWords) "$Step workspace returned an unexpected transcript '$transcript'"
    $status = & $cli status --json
    Assert-Check ($LASTEXITCODE -eq 0 -and ($status | ConvertFrom-Json).engine -eq 'ready') "$Step workspace speech engine did not stay ready"
    Assert-WorkspacePreferences $Step
}

function New-TestLibrary([string]$InstalledVersion) {
    $script = Join-Path $logs 'seed-library.py'
    $fixture = @'
import json
from pathlib import Path
import sys
from time import time
import wave

from personal_notes import NoteEdit, save
from portable_dictation_history import PortableDictationHistory
from session_store import SessionStore

root = Path(sys.argv[1])
store = SessionStore(root)
source = root / "upgrade-input.wav"
with wave.open(str(source), "wb") as audio:
    audio.setparams((1, 2, 16000, 0, "NONE", ""))
    audio.writeframes(b"\x01\x02" * 16000)
key, stored = store.create(source, "Windows upgrade fixture", "audio/wav",
                           {"recording": True, "diarization": False}, 1)
store.append(key, {"text": "Send the agenda.", "language": "English", "words": [],
                   "segments": [{"speaker": 1, "start": 0, "end": 1, "text": "Send the agenda."}]}, 1)
store.finish(key)
with store.connection() as db:
    db.execute("UPDATE overviews SET status='ready' WHERE id=?", (key,))
    save(db, key, NoteEdit(revision=0, document={"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "Keep this Windows upgrade note."}]}]}))
history = PortableDictationHistory(root)
history.initialize()
history.save_vocabulary([], [{"term": "Agendaforge", "soundsLike": ["the agenda"]}])
history.record({"id": "upgrade-dictation", "time": time(), "app": "Editor",
                "text": "Keep this Windows upgrade dictation.", "seconds": 1, "inferenceMs": 100, "totalMs": 150})
print(json.dumps({"id": key, "audio": str(stored)}))
'@
    [IO.File]::WriteAllText($script, $fixture, [Text.UTF8Encoding]::new($false))
    $python = Join-Path $app "versions\$InstalledVersion\python\python.exe"
    $result = & $python -B -X utf8 $script $library
    Assert-Check ($LASTEXITCODE -eq 0) 'The installed engine could not seed a recording and dictation history'
    $result | ConvertFrom-Json
}

function Assert-TestLibrary($Recording, [string]$AudioHash, [string]$ModelHash) {
    $previousLibrary = $env:RUMBLE_DATA_DIR
    try {
        $env:RUMBLE_DATA_DIR = $library
        $session = & $cli sessions show $Recording.id --json
        Assert-Check ($LASTEXITCODE -eq 0) 'The installed CLI could not read the existing session'
        $session = $session | ConvertFrom-Json
        Assert-Check ($session.title -eq 'Windows upgrade fixture' -and
            $session.notes.personalNotes -eq 'Keep this Windows upgrade note.' -and
            $session.turns[0].text -eq 'Send the agenda.') 'The saved session, My Notes, or transcript changed'
        $hits = & $cli sessions search Agendaforge --session $Recording.id --json
        Assert-Check ($LASTEXITCODE -eq 0) 'The installed CLI could not search the existing session'
        $hits = @($hits | ConvertFrom-Json)
        Assert-Check ($hits.Count -eq 1 -and $hits[0].snippet -ceq 'Send **the** **agenda**.') 'Saved vocabulary aliases were lost'
        $history = & $cli --json history --query 'Windows upgrade dictation'
        Assert-Check ($LASTEXITCODE -eq 0 -and ($history | ConvertFrom-Json).entries[0].id -eq 'upgrade-dictation') 'Saved dictation history was lost'
    } finally {
        $env:RUMBLE_DATA_DIR = $previousLibrary
    }
    Assert-Check ((Get-FileHash -LiteralPath $Recording.audio).Hash -eq $AudioHash -and
        (Get-FileHash -LiteralPath $model).Hash -eq $ModelHash) 'The saved recording audio or model file changed'
}

function Assert-UninstallBlocked([string]$Step, [string]$Message) {
    Assert-Check ((Invoke-Setup $uninstaller $Step) -ne 0) "Uninstall should have been refused"
    Assert-Check (Select-String -LiteralPath (Join-Path $logs "$Step.log") -SimpleMatch -Quiet -Pattern $Message) "Expected guidance for $Step"
    Assert-Installed $Version
}

function Get-LongPath([string]$Path) {
    $expanded = [Text.StringBuilder]::new(32768)
    $length = [JaroFixture.InstallerNative]::GetLongPathNameW($Path, $expanded, $expanded.Capacity)
    if ($length -eq 0 -or $length -ge $expanded.Capacity) {
        throw "Could not expand the test directory: $Path"
    }
    return $expanded.ToString()
}

function New-UpdateStage {
    $path = Join-Path ([IO.Path]::GetTempPath()) ('jaro-update-' + [Guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $path
    Get-LongPath $path
}

function Write-UpdateIntent([string]$Stage, [string]$Source, [string]$TargetVersion, [switch]$RejectChecksum) {
    Copy-Item -LiteralPath $Source -Destination (Join-Path $Stage 'installer.exe')
    $digest = (Get-FileHash -LiteralPath $Source -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($RejectChecksum) {
        # Exercise rejection without modifying either signed installer.
        $firstDigit = if ($digest[0] -eq '0') { '1' } else { '0' }
        $digest = $firstDigit + $digest.Substring(1)
    }
    $handoff = @{ version = $TargetVersion; digest = $digest } | ConvertTo-Json -Compress
    [IO.File]::WriteAllText((Join-Path $Stage 'restart.json'), $handoff, [Text.Encoding]::ASCII)
}

function Invoke-SignedUpgrade([string]$PreviousVersion, [string]$Source, [string]$TargetVersion,
                              [switch]$RejectChecksum, [switch]$KeepWorkspaceOpen) {
    $payload = Join-Path $app "versions\$PreviousVersion"
    $python = Join-Path $payload 'python\python.exe'
    $workerScript = Join-Path $payload 'engine\portable_update.py'
    $stage = New-UpdateStage
    Write-UpdateIntent $stage $Source $TargetVersion -RejectChecksum:$RejectChecksum
    $step = if ($RejectChecksum) { 'reject-checksum' } else { 'upgrade' }
    $expectedVersion = if ($RejectChecksum) { $PreviousVersion } else { $TargetVersion }

    $previousLibrary = $env:RUMBLE_DATA_DIR
    $previousModel = $env:JARD_MODEL_DIR
    try {
        $env:RUMBLE_DATA_DIR = $library
        $env:JARD_MODEL_DIR = $null
        $started = & $cli start --json
        Assert-Check ($LASTEXITCODE -eq 0 -and ($started | ConvertFrom-Json).status -eq 'running') 'The previous WebView2 workspace did not connect'
        $running = @(Get-Process -Name 'Jaro' -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $launcher })
        Assert-Check ($running.Count -eq 1) 'Expected exactly one running stable Jaro launcher'
        Assert-WorkspaceSpeech 'Previous'

        $worker = Start-Process -FilePath $python -ArgumentList @(
            '-B', '-X', 'utf8', ('"' + $workerScript + '"'), ('"' + $stage + '"'), $running[0].Id.ToString()
        ) -RedirectStandardOutput (Join-Path $logs "$step-stdout.log") `
            -RedirectStandardError (Join-Path $logs "$step-stderr.log") -PassThru
        $null = & $cli quit --json
        Assert-Check ($LASTEXITCODE -eq 0) 'The previous workspace refused to quit'
        Assert-Check ($worker.WaitForExit(450000) -and $worker.ExitCode -eq 0) 'The installed update worker failed or timed out'
        Assert-Installed $expectedVersion
        $newPayload = Join-Path $app "versions\$TargetVersion"
        if ($RejectChecksum) {
            Assert-Check (-not (Test-Path -LiteralPath $newPayload)) 'The worker staged a payload after rejecting its checksum'
        } else {
            Assert-Check (Test-Path -LiteralPath (Join-Path $newPayload 'portable-startup-v1')) 'The new payload does not require a workspace startup receipt'
            if ($KeepWorkspaceOpen) {
                Assert-Check (Test-Path -LiteralPath (Join-Path $newPayload 'windows-owned-startup-v1')) 'The intermediate installer needs startup process ownership'
            }
        }
        Assert-Check (-not (Test-Path -LiteralPath $trial) -and
            -not (Test-Path -LiteralPath $stage)) 'The update did not retire its startup trial and staging files'
        $reopened = @(Get-Process -Name 'Jaro' -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $launcher })
        Assert-Check ($reopened.Count -eq 1 -and $reopened[0].Id -ne $running[0].Id) 'The update worker did not reopen exactly one workspace'
        Assert-WorkspaceSpeech $step
        if (-not $KeepWorkspaceOpen) {
            $null = & $cli quit --json
            Assert-Check ($LASTEXITCODE -eq 0 -and $reopened[0].WaitForExit(30000)) 'The reopened workspace did not quit cleanly'
        }
    } finally {
        $env:RUMBLE_DATA_DIR = $previousLibrary
        $env:JARD_MODEL_DIR = $previousModel
    }
}

function Get-UpdateStages {
    Get-ChildItem -LiteralPath ([IO.Path]::GetTempPath()) -Directory -Filter 'jaro-update-*' |
        Select-Object -ExpandProperty FullName
}

function Invoke-ChainedUpgrade([string]$Stage) {
    $previousLibrary = $env:RUMBLE_DATA_DIR
    try {
        $env:RUMBLE_DATA_DIR = $library
        $running = @(Get-Process -Name 'Jaro' -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $launcher })
        Assert-Check ($running.Count -eq 1) 'Expected the workspace started by the first update worker'
        # Seed the handoff in the live app's own staging directory. Its launcher
        # must start a worker that survives the startup job closing on quit.
        Write-UpdateIntent $Stage $installerPath $Version
        $null = & $cli quit --json
        Assert-Check ($LASTEXITCODE -eq 0 -and $running[0].WaitForExit(30000)) 'The intermediate workspace did not quit cleanly'
        $deadline = [DateTime]::UtcNow.AddSeconds(450)
        while ((Test-Path -LiteralPath $Stage) -and [DateTime]::UtcNow -lt $deadline) {
            Start-Sleep -Milliseconds 500
        }
        Assert-Check (-not (Test-Path -LiteralPath $trial) -and
            -not (Test-Path -LiteralPath $Stage)) 'The chained update left its startup trial or staging files'
        Assert-Installed $Version
        Assert-WorkspaceSpeech 'Chained update'
        $reopened = @(Get-Process -Name 'Jaro' -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $launcher })
        Assert-Check ($reopened.Count -eq 1 -and $reopened[0].Id -ne $running[0].Id) 'The chained update did not reopen exactly one workspace'
        $null = & $cli quit --json
        Assert-Check ($LASTEXITCODE -eq 0 -and $reopened[0].WaitForExit(30000)) 'The final workspace did not quit cleanly'
    } finally {
        $env:RUMBLE_DATA_DIR = $previousLibrary
    }
}

$system = Get-CimInstance Win32_OperatingSystem
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
Assert-Check ($system.ProductType -eq 1 -and [int]$system.BuildNumber -ge 22000 -and
    $cpu.Architecture -eq 9 -and [Environment]::Is64BitProcess) 'Use a 64-bit PowerShell session on Windows 11 x64'
Assert-Check (-not (Test-Path -LiteralPath $app) -and
    -not (Test-Path -LiteralPath $library)) 'Use a clean Windows test profile without an existing Jaro installation or library'
Assert-Check (-not $env:WEBVIEW2_USER_DATA_FOLDER) 'Remove the WebView2 profile override to test the default library profile'
Assert-Check ((Test-Path -LiteralPath $modelSourcePath -PathType Container) -and
    (Test-Path -LiteralPath $speechPath -PathType Leaf) -and $expectedWords.Length -gt 0) 'Provide a pinned model directory, an English speech file, and its expected transcript'
Assert-Check ([IO.Path]::GetFileName($installerPath) -eq "Jaro-Setup-$Version-windows-x64.exe") 'Expected the Windows x64 release installer'
$previousName = [IO.Path]::GetFileName($previousPath)
Assert-Check ($previousName -match '^Jaro-Setup-(\d+\.\d+\.\d+)-windows-x64\.exe$') 'Expected the previous Windows x64 installer'
$previousVersion = $Matches[1]
Assert-Check ([version]$previousVersion -lt [version]$Version) 'The previous installer must have a lower version'
Assert-Signed $previousPath
Assert-Signed $installerPath
$upgradePath = $installerPath
$upgradeVersion = $Version
$rollbackVersion = $previousVersion
if ($IntermediateInstaller) {
    $upgradePath = (Resolve-Path -LiteralPath $IntermediateInstaller).Path
    Assert-Check ([IO.Path]::GetFileName($upgradePath) -match '^Jaro-Setup-(\d+\.\d+\.\d+)-windows-x64\.exe$') 'Expected a Windows x64 intermediate installer'
    $upgradeVersion = $Matches[1]
    Assert-Check ([version]$previousVersion -lt [version]$upgradeVersion -and
        [version]$upgradeVersion -lt [version]$Version) 'The intermediate version must be between the previous and final versions'
    Assert-Signed $upgradePath
    $rollbackVersion = $upgradeVersion
}
$null = New-Item -ItemType Directory -Path $logs, $library
$originalPath = [string](Read-UserPath)
Assert-Check ((Invoke-Setup $previousPath 'install-previous') -eq 0) 'Previous version install failed'
Assert-Installed $previousVersion
$null = Assert-SignedInstallation $previousVersion
Install-TestModel
$modelHash = (Get-FileHash -LiteralPath $model).Hash
$recording = New-TestLibrary $previousVersion
Set-TestPreferences
$audioHash = (Get-FileHash -LiteralPath $recording.audio).Hash
Assert-TestLibrary $recording $audioHash $modelHash
Invoke-SignedUpgrade $previousVersion $upgradePath $upgradeVersion -RejectChecksum
Assert-TestLibrary $recording $audioHash $modelHash
if ($IntermediateInstaller) {
    $oldStages = @(Get-UpdateStages)
    Invoke-SignedUpgrade $previousVersion $upgradePath $upgradeVersion -KeepWorkspaceOpen
    $newStages = @(Get-UpdateStages | Where-Object { $_ -notin $oldStages })
    Assert-Check ($newStages.Count -eq 1) 'Expected one staging directory owned by the running intermediate workspace'
    $null = Assert-SignedInstallation $upgradeVersion
    Assert-TestLibrary $recording $audioHash $modelHash
    Invoke-ChainedUpgrade $newStages[0]
    Write-Output "Verified a second restart from the running Jaro $upgradeVersion workspace to $Version."
} else {
    Invoke-SignedUpgrade $previousVersion $upgradePath $upgradeVersion
}
$uninstaller = Assert-SignedInstallation $Version
$listedName = Get-ItemPropertyValue -LiteralPath $installedAppsEntry -Name DisplayName
Assert-Check ($listedName -ceq 'Jaro') 'Expected Jaro in Installed Apps'
Assert-TestLibrary $recording $audioHash $modelHash
Assert-Check (((Read-UserPath) -split ';') -contains $bin) 'Setup did not add Jaro to the user PATH'

$stage = New-UpdateStage
$digest = 'a' * 64
[IO.File]::WriteAllText((Join-Path $stage 'installer.exe'), 'Discard this test payload')
[IO.File]::WriteAllText((Join-Path $stage 'restart.json'), '{"test":true}')
$record = @($rollbackVersion, $Version, $digest, $stage, '') -join [char]10
[IO.File]::WriteAllText($trial, $record, [Text.UTF8Encoding]::new($false))
$previousLibrary = $env:RUMBLE_DATA_DIR
try {
    $env:RUMBLE_DATA_DIR = $library
    $held = [IO.File]::Open($trial, 'Open', 'Read', 'ReadWrite')
    try {
        $null = & $cli sessions list --json
        Assert-Check ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $trial)) 'A locked trial marker prevented CLI startup'
    } finally { $held.Dispose() }
    $null = & $cli sessions list --json
    Assert-Check ($LASTEXITCODE -eq 0) 'The installed CLI could not recover an interrupted update'
    Assert-Installed $rollbackVersion

    $null = New-Item -ItemType Directory -Path $stage
    [IO.File]::WriteAllText((Join-Path $stage 'startup.ready'), "ready`n", [Text.Encoding]::ASCII)
    $record = @($rollbackVersion, $Version, $digest, $stage, '') -join [char]10
    [IO.File]::WriteAllText($trial, $record, [Text.UTF8Encoding]::new($false))
    Remove-Item -LiteralPath $pointer
    $null = & $cli sessions list --json
    Assert-Check ($LASTEXITCODE -eq 0) 'The installed CLI could not restore the confirmed version after losing the version pointer'
} finally {
    $env:RUMBLE_DATA_DIR = $previousLibrary
}
Assert-Installed $Version
Assert-Check (-not (Test-Path -LiteralPath $trial) -and
    -not (Test-Path -LiteralPath $stage)) 'Recovery left the staging files behind'

$held = [IO.File]::Open($updateLock, 'OpenOrCreate', 'ReadWrite', 'None')
try { Assert-UninstallBlocked 'update-running' 'Try uninstalling again after the update finishes' }
finally { $held.Dispose() }

$held = [IO.File]::Open($installLock, 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
try { Assert-UninstallBlocked 'app-running' 'Quit Jaro in the system tray' }
finally { $held.Dispose() }
Assert-Check (-not (Test-Path -LiteralPath $updateLock)) 'A refused uninstall left its update lock behind'

Assert-Check ((Invoke-Setup $uninstaller 'uninstall') -eq 0) 'Uninstall failed'
Assert-Check (-not (Test-Path -LiteralPath $app)) 'Uninstall left the application directory behind'
Assert-Check (-not (Test-Path -LiteralPath $installedAppsEntry)) 'Uninstall left the Installed Apps entry behind'
Assert-Check ([string](Read-UserPath) -ceq $originalPath) 'Uninstall did not restore the original user PATH'
Assert-Check ((Invoke-Setup $installerPath 'reinstall') -eq 0) 'Reinstall failed'
Assert-Installed $Version
$null = Assert-SignedInstallation $Version
Assert-TestLibrary $recording $audioHash $modelHash
$previousLibrary = $env:RUMBLE_DATA_DIR
$previousModel = $env:JARD_MODEL_DIR
try {
    $env:RUMBLE_DATA_DIR = $library
    $env:JARD_MODEL_DIR = $null
    $started = & $cli start --json
    Assert-Check ($LASTEXITCODE -eq 0 -and ($started | ConvertFrom-Json).status -eq 'running') 'The reinstalled WebView2 workspace did not connect'
    try { Assert-WorkspaceSpeech 'Reinstalled' }
    finally {
        $null = & $cli quit --json
        Assert-Check ($LASTEXITCODE -eq 0) 'The reinstalled workspace did not quit cleanly'
    }
} finally {
    $env:RUMBLE_DATA_DIR = $previousLibrary
    $env:JARD_MODEL_DIR = $previousModel
}
Write-Output "Verified install, checksum rejection and recovery, signed restart and upgrade from Jaro $previousVersion to $Version, offline speech, saved settings and WebView2 profile, interrupted update recovery, uninstall guards, and reinstall. Logs are in $logs."
