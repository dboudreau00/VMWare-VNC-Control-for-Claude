# vmlab bootstrap. Runs once, elevated, at the first logon (FirstLogonCommands in the
# answer file mkvm.py writes), from the payload CD next to it. Settings come from
# vmlab.json on the same CD. Progress goes to C:\vmlab\bootstrap.log and to COM1,
# which VMware writes to serial.log on the host, so the host can wait on
# "VMLAB BOOTSTRAP DONE" with vmserial.py instead of guessing a delay.
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$config = Get-Content -Raw -Path (Join-Path $root "vmlab.json") | ConvertFrom-Json
New-Item -ItemType Directory -Force -Path "C:\vmlab" | Out-Null
$log = "C:\vmlab\bootstrap.log"
$serial = $null
try {
    $serial = New-Object System.IO.Ports.SerialPort "COM1", 115200, "None", 8, "One"
    $serial.Open()
} catch { $serial = $null }

function Say([string]$text) {
    $line = "[vmlab {0:HH:mm:ss}] {1}" -f (Get-Date), $text
    Add-Content -Path $log -Value $line
    if ($serial) { try { $serial.WriteLine($line) } catch { } }
}

$os = Get-CimInstance Win32_OperatingSystem
Say "bootstrap start on $env:COMPUTERNAME, $($os.Caption) build $([Environment]::OSVersion.Version.Build)"

if ($config.uac_off) {
    # Guest operations log on non-interactively; with UAC on, a local administrator
    # gets a filtered token there and admin-only commands fail.
    reg add "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System" /v EnableLUA /t REG_DWORD /d 0 /f | Out-Null
    Say "UAC off from the next boot: guest operations get a full administrator token"
}
powercfg /change standby-timeout-ac 0
powercfg /change monitor-timeout-ac 0
powercfg /hibernate off
Say "sleep, display timeout and hibernation off"

if ($config.crash_dumps) {
    # A bugcheck stays on screen (readable over VNC) and leaves a kernel dump.
    reg add "HKLM\SYSTEM\CurrentControlSet\Control\CrashControl" /v AutoReboot /t REG_DWORD /d 0 /f | Out-Null
    reg add "HKLM\SYSTEM\CurrentControlSet\Control\CrashControl" /v CrashDumpEnabled /t REG_DWORD /d 2 /f | Out-Null
    Say "bugchecks stay on screen and write a kernel memory dump"
}

if ($config.test_signing) {
    bcdedit /set testsigning on | Out-Null
    Say ("boot options: " + (((bcdedit /enum "{current}") | Select-String "testsigning") -join " "))
}

$drives = Get-PSDrive -PSProvider FileSystem | ForEach-Object Root
# The VMware Tools CD, not the Windows CD: both have a setup.exe at the root.
$tools = $drives | Where-Object { Test-Path (Join-Path $_ "VMwareToolsUpgrader.exe") } | Select-Object -First 1
if ($tools) {
    $installer = @("setup64.exe", "setup.exe") | ForEach-Object { Join-Path $tools $_ } |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    Say "installing VMware Tools from $tools"
    $setup = Start-Process -FilePath $installer -ArgumentList '/S /v"/qn REBOOT=R"' -Wait -PassThru
    Say "VMware Tools setup exit $($setup.ExitCode)"
} else {
    Say "no VMware Tools CD attached; guest operations will not work until Tools are installed"
}

if ($config.extra) {
    $extra = Join-Path $root $config.extra
    Say "running $($config.extra)"
    try {
        & $extra *>> $log
        Say "$($config.extra) finished (exit $LASTEXITCODE)"
    } catch {
        Say "$($config.extra) failed: $($_.Exception.Message)"
    }
}

Say "VMLAB BOOTSTRAP DONE, rebooting"
if ($serial) { $serial.Close() }
shutdown /r /t 5
