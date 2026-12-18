<#
Sets up a Windows x64 PC for lv. Without switches it only checks and prints what is missing.

  .\setup.ps1                              check, change nothing
  .\setup.ps1 -Install -AcceptNILicense    install and set what is missing, then run the self-test
  .\setup.ps1 -SelfTest                    only the self-test

-AcceptNILicense accepts the license agreements of NI's installers for the user: ask them first. It is only needed when
LabVIEW is missing or too old.
-NoWpilib leaves out NI's FRC add-ons, -NoCompactTerminals the LabVIEW preference, -NoSkill the links for the agents.

Windows asks for administrator rights once, for all steps that need them. Steps that are done already are skipped, so it
can be run again at any time. Exit code 0: all there. 1: something is missing or failed. 3: restart Windows, run it again.
#>
[CmdletBinding()]
param(
  [switch]$Install, [switch]$AcceptNILicense, [switch]$NoWpilib, [switch]$NoCompactTerminals, [switch]$NoSkill, [switch]$SelfTest,
  [string]$Admin, [string]$Work   # this script calls itself as administrator with these two
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is many times slower with its progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

# The versions this tool was built and tested with.
$NipmUrl = 'https://download.ni.com/support/nipkg/products/ni-package-manager/installers/NIPackageManager26.8.0.exe'
$NipmVersion = [version]'26.8'
$Feed = 'https://download.ni.com/support/nipkg/products/ni-l/ni-labview-2026/26.3/released'
$FeedName = 'ni-labview-2026-core-en-released'
$Package = 'ni-labview-2026-core-en'
$LabVIEWVersion = [version]'26.3'
$WpilibUrl = 'https://github.com/ni/wpilib-labview/releases/download/v2027.0.0-alpha-8.3/wpilib-labview-win-x64.zip'
$WpilibHash = 'C21D27FB2498BA33F66AFF079D7EC2EA331B4CA1980C3FD457FECDE421295E96'
$WpilibParts = 'wpilib', 'REVlib', 'systemcore-deploy'
# Files that go on top of that release. Six of its systemcore-deploy VIs need LabVIEW 2027. See vendor\README.md.
$Systemcore = Join-Path $PSScriptRoot 'vendor\systemcore-deploy\1'

$Nipkg = Join-Path $env:ProgramFiles 'National Instruments\NI Package Manager\nipkg.exe'
$AddOns = Join-Path $env:ProgramFiles 'NI\LVAddons'
$Lv = Join-Path $PSScriptRoot 'lv.cmd'

# ---- what is there ---------------------------------------------------------------------------------------------------

function Get-NipmVersion {
  if ((Test-Path $Nipkg) -and "$(& $Nipkg --version)" -match '\d+\.\d+') { [version]$Matches[0] }
}

# The newest 64-bit LabVIEW: Path, Version. Nothing when there is none.
function Get-LabVIEW {
  Get-ChildItem 'HKLM:\SOFTWARE\National Instruments\LabVIEW' -ErrorAction SilentlyContinue |
    ForEach-Object { Get-ItemProperty $_.PSPath } |
    Where-Object { $_.PSObject.Properties['Version'] -and $_.Version -match '^\d+\.\d+' -and (Test-Path (Join-Path $_.Path 'LabVIEW.exe')) } |
    Sort-Object { [version]$_.Version } | Select-Object -Last 1 Path, Version
}

# The LabVIEW.exe that other programs get when they ask Windows for LabVIEW. It is the one lv works with.
$Clsid = 'CLSID\{9A872070-0A06-11D1-90B7-00A024CE2744}'
function Get-Registered {
  $key = Get-Item "Registry::HKEY_CLASSES_ROOT\$Clsid\LocalServer32" -ErrorAction SilentlyContinue
  if ($key) { "$($key.GetValue(''))" -replace '\s*/Automation.*$' -replace '"' }
}

function Test-Registered($lab) { (Get-Registered) -eq (Join-Path $lab.Path 'LabVIEW.exe') }

# True when the installed systemcore-deploy has every file of $Systemcore, byte for byte.
function Test-Systemcore {
  foreach ($file in Get-ChildItem $Systemcore -Recurse -File) {
    $there = Join-Path $AddOns "systemcore-deploy\1$($file.FullName.Substring($Systemcore.Length))"
    if (-not (Test-Path $there) -or (Get-FileHash $there).Hash -ne (Get-FileHash $file.FullName).Hash) { return $false }
  }
  $true
}

# The add-ons to install: those that are not there, and systemcore-deploy when it is another version.
function Get-MissingAddOns {
  $WpilibParts | Where-Object { -not (Test-Path (Join-Path $AddOns $_)) -or ($_ -eq 'systemcore-deploy' -and -not (Test-Systemcore)) }
}

# Agents that are used on this PC, by their folder, and the link each one gets to this folder.
function Get-SkillLinks {
  '.claude', '.codex' | ForEach-Object { Join-Path $env:USERPROFILE $_ } | Where-Object { Test-Path $_ } |
    ForEach-Object { Join-Path $_ 'skills\labview' }
}

function Test-SkillLink($link) {
  $item = Get-Item $link -Force -ErrorAction SilentlyContinue
  $item -and $item.LinkType -and (@($item.Target)[0].TrimEnd('\') -eq $PSScriptRoot.TrimEnd('\'))
}

# LabVIEW.ini is read and written as Latin-1, which keeps every byte as it is.
$Latin1 = [Text.Encoding]::GetEncoding(28591)
function Get-Ini($lab) {
  $ini = Join-Path $lab.Path 'LabVIEW.ini'
  if (Test-Path $ini) { [IO.File]::ReadAllText($ini, $Latin1) } else { '' }
}

# Everything that is not as it should be: Step, Text.
function Get-Missing {
  $lab = Get-LabVIEW
  if (-not $lab -or [version]$lab.Version -lt $LabVIEWVersion) {
    $has = if ($lab) { "found $($lab.Version)" } else { 'none found' }
    [pscustomobject]@{ Step = 'labview'; Text = "LabVIEW $LabVIEWVersion 64-bit or newer ($has)" }
  } else {
    if (-not (Test-Registered $lab)) {
      [pscustomobject]@{ Step = 'register'; Text = "$($lab.Path)LabVIEW.exe is not the LabVIEW that Windows starts for other programs: $(Get-Registered)" }
    }
    if (-not $NoCompactTerminals -and (Get-Ini $lab) -notmatch '(?m)^FancyFPTerms=False\r?$') {
      [pscustomobject]@{ Step = 'terminals'; Text = 'compact control terminals (FancyFPTerms=False in LabVIEW.ini)' }
    }
  }
  if (-not $NoWpilib -and ($gone = Get-MissingAddOns)) {
    $names = $gone | ForEach-Object { if (Test-Path (Join-Path $AddOns $_)) { "$_ (another version is there)" } else { $_ } }
    [pscustomobject]@{ Step = 'wpilib'; Text = "FRC add-ons of ni/wpilib-labview: $($names -join ', ')" }
  }
  if (-not $NoSkill) {
    foreach ($link in Get-SkillLinks) {
      if (-not (Test-SkillLink $link)) { [pscustomobject]@{ Step = 'skill'; Text = "skill link $link" } }
    }
  }
}

# ---- the steps that need administrator rights -------------------------------------------------------------------------

# Runs as administrator. The files come from a folder the user can write to, so their origin is checked again here.
function Invoke-AdminSteps {
  $steps = $Admin -split ','
  if ($steps -contains 'nipm') {
    $setup = Join-Path $Work 'NIPackageManager.exe'
    $sign = Get-AuthenticodeSignature $setup
    if ($sign.Status -ne 'Valid' -or $sign.SignerCertificate.Subject -notmatch 'National Instruments|Emerson') { throw "the signature of $setup is not NI's" }
    $p = Start-Process $setup -ArgumentList '--quiet', '--accept-eulas', '--prevent-reboot' -Wait -PassThru
    "NI Package Manager: exit code $($p.ExitCode)"
    if ((Get-NipmVersion) -lt $NipmVersion) { throw 'NI Package Manager was not installed' }
  }
  if ($steps -contains 'labview') {
    $ErrorActionPreference = 'Continue'   # Windows PowerShell takes a line on stderr as an error otherwise; the exit code decides
    if (-not ("$(& $Nipkg feed-list)" -match [regex]::Escape($FeedName))) { & $Nipkg feed-add "--name=$FeedName" $Feed }
    & $Nipkg update
    & $Nipkg install -y --accept-eulas $Package
    $code = $LASTEXITCODE   # -125071: done, and Windows has to restart
    "nipkg install: exit code $code"
    if ($code -and $code -ne -125071) { throw "nipkg could not install LabVIEW ($code)" }
    $ErrorActionPreference = 'Stop'
  }
  if ($steps -contains 'wpilib') {
    # Copied first, so that the bytes that are checked are the bytes that are unpacked.
    $temp = Join-Path $env:SystemRoot "Temp\lv-setup-$([guid]::NewGuid())"
    New-Item -ItemType Directory $temp | Out-Null
    try {
      Copy-Item (Join-Path $Work 'wpilib.zip') $temp
      if ((Get-FileHash (Join-Path $temp 'wpilib.zip') -Algorithm SHA256).Hash -ne $WpilibHash) { throw 'the add-on archive is not the expected one' }
      Expand-Archive (Join-Path $temp 'wpilib.zip') (Join-Path $temp 'x')
      if (-not (Test-Path $AddOns)) { New-Item -ItemType Directory $AddOns | Out-Null }
      Copy-Item $Systemcore (Join-Path $temp 'x\lvaddons\systemcore-deploy') -Recurse -Force
      foreach ($part in Get-MissingAddOns) {
        $there = Join-Path $AddOns $part
        if (Test-Path $there) {
          $old = Join-Path $env:ProgramData "lv-agent\$part $(Get-Date -Format 'yyyy-MM-dd HHmmss')"
          New-Item -ItemType Directory -Force (Split-Path $old) | Out-Null
          Move-Item $there $old
          "the $part that was there is now in $old"
        }
        Copy-Item (Join-Path $temp "x\lvaddons\$part") $AddOns -Recurse
        "add-on $part"
      }
    } finally { Remove-Item $temp -Recurse -Force }
  }
}

if ($Admin) {
  $log = Join-Path $Work 'admin.log'
  try { Invoke-AdminSteps *>&1 | Out-File $log; exit 0 } catch { "FAILED $_" | Out-File $log -Append; exit 1 }
}

# ---- the self-test ----------------------------------------------------------------------------------------------------

# Writes a VI, has LabVIEW run it with a known answer, and leaves the VI and both pictures to look at.
function Invoke-SelfTest {
  $out = Join-Path $env:LOCALAPPDATA 'lv-agent\selftest'
  New-Item -ItemType Directory -Force $out | Out-Null
  $vi = Join-Path $out 'scale.vi'; $panel = Join-Path $out 'panel.png'; $diagram = Join-Path $out 'diagram.png'
  $vi, $panel, $diagram | Where-Object { Test-Path $_ } | Remove-Item
  Write-Host "`nSelf-test in $out"
  & $Lv write (Join-Path $PSScriptRoot 'examples\scale.xml') $vi | Out-Host
  if ($LASTEXITCODE) { throw 'self-test: lv write failed' }
  $got = (& $Lv run $vi 'in=[1,2.5]' --png $panel) -join "`n"
  $code = $LASTEXITCODE
  Write-Host $got
  if ($code -or ($got -replace '\s') -notmatch '"out":\[2(\.0)?,5(\.0)?\]') { throw 'self-test: lv run did not return [2, 5]' }
  & $Lv see $vi --diagram -o $diagram | Out-Host
  if ($LASTEXITCODE -or -not (Test-Path $panel) -or -not (Test-Path $diagram)) { throw 'self-test: a picture is missing' }
  Write-Host "Self-test passed. Look at $diagram and $panel"
}

# ---- main -------------------------------------------------------------------------------------------------------------

if ($env:PROCESSOR_ARCHITECTURE -ne 'AMD64') { throw 'lv needs Windows on x64 and a 64-bit PowerShell' }

# The bundled Python runs, and reads its tables. This needs no LabVIEW.
& $Lv find 'Index Array' | Out-Null
if ($LASTEXITCODE) { throw "$Lv does not run" }
if ($SelfTest) { Invoke-SelfTest; exit 0 }

$missing = @(Get-Missing)
if ($missing) { Write-Host 'Missing:'; $missing | ForEach-Object { Write-Host "  $($_.Text)" } } else { Write-Host 'Everything is set up.' }
if (-not $Install) {
  if ($missing) {
    $accept = if ($missing.Step -contains 'labview') { ' -AcceptNILicense' }
    Write-Host "`nTo set this up: .\setup.ps1 -Install$accept"
    exit 1
  }
  exit 0
}

$steps = @($missing | ForEach-Object { $_.Step } | Select-Object -Unique)
if ($steps -contains 'labview' -and -not $AcceptNILicense) {
  Write-Host "`nNothing changed. Installing LabVIEW accepts NI's license agreements. Ask the user, then add -AcceptNILicense."
  exit 1
}
if (Get-Process LabVIEW -ErrorAction SilentlyContinue) { & "$PSScriptRoot\lv.cmd" quit | Out-Null }  # the one lv keeps open has no window to close
if (($steps | Where-Object { $_ -ne 'skill' }) -and (Get-Process LabVIEW -ErrorAction SilentlyContinue)) {
  Write-Host "`nNothing changed. LabVIEW is open: ask the user to save and close it, then run this again."
  exit 1
}

$adminSteps = @($steps | Where-Object { $_ -in 'labview', 'wpilib' })
if ($adminSteps) {
  $temp = Join-Path $env:TEMP "lv-setup-$([guid]::NewGuid())"
  New-Item -ItemType Directory $temp | Out-Null
  if ($adminSteps -contains 'labview' -and (Get-NipmVersion) -lt $NipmVersion) {
    Write-Host 'Downloading NI Package Manager'
    Invoke-WebRequest $NipmUrl -OutFile (Join-Path $temp 'NIPackageManager.exe') -UseBasicParsing
    $adminSteps = @('nipm') + $adminSteps
  }
  if ($adminSteps -contains 'wpilib') {
    Write-Host 'Downloading the FRC add-ons'
    Invoke-WebRequest $WpilibUrl -OutFile (Join-Path $temp 'wpilib.zip') -UseBasicParsing
  }
  Write-Host "As administrator: $($adminSteps -join ', '). Windows asks the user for permission. LabVIEW can take an hour. Log: $temp\admin.log"
  $p = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden -ArgumentList (
    "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Admin $($adminSteps -join ',') -Work `"$temp`"")
  Get-Content (Join-Path $temp 'admin.log') -Tail 15 -ErrorAction SilentlyContinue | Out-Host
  if ($p.ExitCode) { throw "a step failed, see $temp\admin.log" }
}

$lab = Get-LabVIEW
if ($lab -and -not (Test-Registered $lab)) {
  # Per user, as LabVIEW does it when it starts. This wins over the entry for the whole PC. LabVIEW.exe /RegServer hangs.
  foreach ($name in 'LocalServer32', 'LocalServer') {
    $key = "HKCU:\Software\Classes\$Clsid\$name"
    if (-not (Test-Path $key)) { New-Item -Force $key | Out-Null }
    Set-Item $key "$(Join-Path $lab.Path 'LabVIEW.exe') /Automation"
  }
}
if (-not $NoCompactTerminals -and $lab) {
  $text = Get-Ini $lab
  $new = if ($text -match '(?m)^FancyFPTerms=') { $text -replace '(?m)^FancyFPTerms=[^\r\n]*', 'FancyFPTerms=False' }
         elseif ($text -match '(?m)^\[LabVIEW\]') { $text -replace '(?m)^(\[LabVIEW\][^\r\n]*)', "`$1`r`nFancyFPTerms=False" }
         else { "[LabVIEW]`r`nFancyFPTerms=False`r`n$text" }
  if ($new -ne $text) { [IO.File]::WriteAllText((Join-Path $lab.Path 'LabVIEW.ini'), $new, $Latin1) }
}
if (-not $NoSkill) {
  foreach ($link in Get-SkillLinks) {
    if (Test-SkillLink $link) { continue }
    if (Get-Item $link -Force -ErrorAction SilentlyContinue) {
      Write-Host "Left alone: $link is there already and is something else. Ask the user which one to keep."
      continue
    }
    New-Item -ItemType Directory -Force (Split-Path $link) | Out-Null
    New-Item -ItemType Junction -Path $link -Target $PSScriptRoot | Out-Null
  }
}

if ($steps -contains 'labview') {
  Write-Host @'

LabVIEW is installed. Two things are left that only the user can do:
  1. Restart Windows.
  2. Start LabVIEW once, sign in with an NI account and activate the Community Edition or a license, or start the trial.
     Close the dialogs it shows, then close LabVIEW.
Then run this again: .\setup.ps1 -Install
'@
  exit 3
}
if ($left = @(Get-Missing)) { Write-Host 'Still missing:'; $left | ForEach-Object { Write-Host "  $($_.Text)" }; exit 1 }
Invoke-SelfTest
