# Start the WSL API with an explicit standard-handle allowlist.
param(
    [ValidateRange(1, 65535)][int]$Port = 18665,
    [ValidateSet('127.0.0.1')][string]$HostAddress = '127.0.0.1',
    [ValidateRange(1, 3600)][int]$StartupTimeoutSec = 600
)

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $PSScriptRoot 'scripts/windows_paths.ps1')
$ServerDir = Join-Path $ScriptDir '_server'
$LogPath = Join-Path $ServerDir 'localocr-api.log'
[void][System.Net.IPAddress]::Parse($HostAddress)

function Get-LocalOcrHealthKind {
    param([AllowNull()]$Health)
    if ($null -eq $Health) { return 'unavailable' }
    $names = @($Health.PSObject.Properties.Name)
    if ($names -contains 'service') {
        if ($Health.service -ne 'localocr') { throw "Port $Port is a non-LocalOCR service." }
        if ($Health.ok -ne $true) { throw "Port $Port is LocalOCR but is not healthy." }
        return 'ready'
    }
    if ($Health.ok -eq $true -and $names -contains 'gpu' -and
        $names -contains 'loaded_engines' -and $names -contains 'loaded_models') { return 'legacy_unknown' }
    throw "Port $Port is a non-LocalOCR service."
}

function Assert-LocalOcrHealthPayload {
    param([AllowNull()]$Health)
    return Get-LocalOcrHealthKind -Health $Health
}

function Get-LocalOcrHealth {
    try {
        $health = Invoke-RestMethod -Uri "http://${HostAddress}:$Port/health" -Method Get -TimeoutSec 5
    } catch { return $null }
    $kind = Get-LocalOcrHealthKind $health
    if ($kind -eq 'legacy_unknown') {
        $health | Add-Member -NotePropertyName readiness_unknown -NotePropertyValue $true -Force
    }
    return $health
}

function Assert-LocalOcrPortBindable {
    $listener = $null
    try {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Parse($HostAddress), $Port)
        $listener.Start()
    } catch {
        throw "Cannot bind ${HostAddress}:$Port before WSL startup; verify the listener and excluded port ranges. $($_.Exception.Message)"
    } finally {
        if ($listener) { $listener.Stop() }
    }
}

function Start-LocalOcrServerProcess {
    # WSL needs valid std handles, but must not inherit any caller pipe. A
    # allowlist gives it only NUL and a dedicated log, never the client's pipes.
    param([Parameter(Mandatory = $true)][string]$RuntimeScript)
    if (-not ('LocalOcrDetachedProcess' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
public static class LocalOcrDetachedProcess {
    [StructLayout(LayoutKind.Sequential)] struct Security { public int size; public IntPtr descriptor; public int inherit; }
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] struct Startup {
        public int size; public string reserved,desktop,title;
        public int x,y,cx,cy,xChars,yChars,fill,flags;
        public short show,reservedSize; public IntPtr reservedData,input,output,error;
    }
    [StructLayout(LayoutKind.Sequential)] struct ExtendedStartup { public Startup startup; public IntPtr attributes; }
    [StructLayout(LayoutKind.Sequential)] struct ProcessInfo { public IntPtr process,thread; public int pid,tid; }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CreateFileW(string path,uint access,uint share,ref Security security,uint creation,uint flags,IntPtr template);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool InitializeProcThreadAttributeList(IntPtr list,int count,int flags,ref IntPtr size);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool UpdateProcThreadAttribute(IntPtr list,uint flags,IntPtr attribute,IntPtr value,IntPtr size,IntPtr previous,IntPtr returned);
    [DllImport("kernel32.dll")] static extern void DeleteProcThreadAttributeList(IntPtr list);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateProcessW(string app,StringBuilder command,IntPtr pa,IntPtr ta,bool inherit,uint flags,IntPtr env,string cwd,ref ExtendedStartup startup,out ProcessInfo process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    static string Quote(string value) {
        if(value.Length > 0 && value.IndexOfAny(new char[] {' ', '\t', '\r', '\n', '"'}) < 0) return value;
        var result = new StringBuilder("\""); int backslashes=0;
        foreach(char c in value) {
            if(c=='\\') { backslashes++; continue; }
            result.Append('\\', c=='"' ? backslashes*2+1 : backslashes).Append(c); backslashes=0;
        }
        return result.Append('\\',backslashes*2).Append('"').ToString();
    }
    public static int Start(string app,string[] args,string cwd,string logPath) {
        var security=new Security(); security.size=Marshal.SizeOf(security); security.inherit=1;
        IntPtr nul=CreateFileW("NUL",0xC0000000,3,ref security,3,0,IntPtr.Zero);
        if(nul==new IntPtr(-1)) throw new Win32Exception(Marshal.GetLastWin32Error());
        IntPtr log=CreateFileW(logPath,4,3,ref security,4,0,IntPtr.Zero);
        if(log==new IntPtr(-1)) { CloseHandle(nul); throw new Win32Exception(Marshal.GetLastWin32Error()); }
        IntPtr attributes=IntPtr.Zero, handles=IntPtr.Zero; bool initialized=false;
        try {
            IntPtr size=IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero,1,0,ref size);
            attributes=Marshal.AllocHGlobal(size);
            if(!InitializeProcThreadAttributeList(attributes,1,0,ref size)) throw new Win32Exception(Marshal.GetLastWin32Error());
            initialized=true;
            handles=Marshal.AllocHGlobal(IntPtr.Size*2); Marshal.WriteIntPtr(handles,nul); Marshal.WriteIntPtr(handles,IntPtr.Size,log);
            if(!UpdateProcThreadAttribute(attributes,0,new IntPtr(0x00020002),handles,new IntPtr(IntPtr.Size*2),IntPtr.Zero,IntPtr.Zero))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            var startup=new ExtendedStartup(); startup.startup.size=Marshal.SizeOf(startup);
            startup.startup.flags=0x100; startup.startup.input=nul; startup.startup.output=log; startup.startup.error=log;
            startup.attributes=attributes;
            var command=new StringBuilder(Quote(app)); foreach(var arg in args) command.Append(' ').Append(Quote(arg));
            ProcessInfo process;
            if(!CreateProcessW(app,command,IntPtr.Zero,IntPtr.Zero,true,0x08080000,IntPtr.Zero,cwd,ref startup,out process))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            CloseHandle(process.thread); CloseHandle(process.process); return process.pid;
        } finally {
            if(initialized) DeleteProcThreadAttributeList(attributes);
            if(attributes!=IntPtr.Zero) Marshal.FreeHGlobal(attributes);
            if(handles!=IntPtr.Zero) Marshal.FreeHGlobal(handles);
            CloseHandle(nul);
            CloseHandle(log);
        }
    }
}
'@
    }
    $nativeWsl = Join-Path $env:WINDIR 'System32\wsl.exe'
    return [LocalOcrDetachedProcess]::Start($nativeWsl,@('-d','Ubuntu','-e','bash',$RuntimeScript,'-m','localocr.server','--host',$HostAddress,'--port',[string]$Port),$ScriptDir,$LogPath)
}

# The launcher wsl.exe lives as long as the API process. If it exits before
# /health answers, this launch is dead: report it instead of polling until the
# startup deadline. Wsl/Service/E_UNEXPECTED has been seen to clear on the next
# launch, so a dead launch is retried a few times within the same deadline.
$LaunchAttempts = 3

function Get-LocalOcrLauncher {
    param([int]$ProcessId)
    try { $process = [System.Diagnostics.Process]::GetProcessById($ProcessId) } catch { return $null }
    try { [void]$process.Handle } catch { } # keep the exit code readable after exit
    return $process
}

function Test-LocalOcrLauncherExited {
    param([AllowNull()][System.Diagnostics.Process]$Launcher)
    if ($null -eq $Launcher) { return $true }
    try { return $Launcher.HasExited } catch { return $false }
}

function Add-LocalOcrLaunchMarker {
    # The API log has no timestamps; one line per launch dates what follows.
    # Returns the log offset where this launch's own output begins.
    param([int]$Attempt)
    $line = "[start_server] $([DateTimeOffset]::Now.ToString('yyyy-MM-dd HH:mm:ss zzz')) launch attempt $Attempt for ${HostAddress}:$Port`n"
    $bytes = [System.Text.UTF8Encoding]::new($false).GetBytes($line)
    try {
        $stream = [System.IO.FileStream]::new($LogPath, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write,
            [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete)
        try { $stream.Write($bytes, 0, $bytes.Length); return $stream.Position } finally { $stream.Dispose() }
    } catch {
        if (Test-Path -LiteralPath $LogPath) { return (Get-Item -LiteralPath $LogPath).Length }
        return 0
    }
}

function Read-LocalOcrLaunchOutput {
    param([long]$Offset)
    try {
        $stream = [System.IO.FileStream]::new($LogPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete)
        try {
            $count = [int][Math]::Min([Math]::Max(0, $stream.Length - $Offset), 65536)
            if ($count -eq 0) { return '(no output)' }
            [void]$stream.Seek($stream.Length - $count, [System.IO.SeekOrigin]::Begin)
            $buffer = [byte[]]::new($count)
            $read = $stream.Read($buffer, 0, $count)
        } finally { $stream.Dispose() }
        $zeros = 0
        for ($i = 0; $i -lt $read; $i++) { if ($buffer[$i] -eq 0) { $zeros++ } }
        # wsl.exe writes its own errors as UTF-16LE; Linux output is UTF-8.
        $encoding = if ($zeros * 4 -gt $read) { [System.Text.Encoding]::Unicode } else { [System.Text.Encoding]::UTF8 }
        $text = (($encoding.GetString($buffer, 0, $read) -replace "`0", '') -replace '\s+', ' ').Trim()
        if ($text.Length -gt 800) { $text = '...' + $text.Substring($text.Length - 800) }
        return $text
    } catch {
        return "(launcher output unreadable: $($_.Exception.Message))"
    }
}

$mutex = [System.Threading.Mutex]::new($false, "Local\LocalOCR-API-$Port")
$hasMutex = $false
try {
    $health = Get-LocalOcrHealth
    if ($health) {
        if ($health.readiness_unknown) { Write-Warning 'Legacy LocalOCR API: readiness_unknown; update the API before work.' }
        Write-Host '[LocalOCR] API already running.'
        return
    }
    try { $hasMutex = $mutex.WaitOne([TimeSpan]::FromSeconds($StartupTimeoutSec)) }
    catch [System.Threading.AbandonedMutexException] { $hasMutex = $true }
    if (-not $hasMutex) { throw 'LocalOCR startup lock timed out.' }
    $health = Get-LocalOcrHealth
    if ($health) { Write-Host '[LocalOCR] API already running.'; return }
    Assert-LocalOcrPortBindable
    New-Item -ItemType Directory -Force -Path $ServerDir | Out-Null
    $deadline = [DateTimeOffset]::UtcNow.AddSeconds($StartupTimeoutSec)
    $runtimeScript = (ConvertTo-LocalOcrWslPath -Path $PSScriptRoot) + '/scripts/run_in_wsl.sh'
    $failures = @()
    for ($attempt = 1; ; $attempt++) {
        $offset = Add-LocalOcrLaunchMarker -Attempt $attempt
        $launcherPid = Start-LocalOcrServerProcess -RuntimeScript $runtimeScript
        $launcher = Get-LocalOcrLauncher -ProcessId $launcherPid
        Write-Host "LocalOCR WSL launcher started: $launcherPid"
        do {
            Start-Sleep -Seconds 1
            $health = Get-LocalOcrHealth
            if ($health) { Write-Host '[LocalOCR] API ready; GPU probing happens under the first work lease.'; return }
            $exited = Test-LocalOcrLauncherExited -Launcher $launcher
        } while (-not $exited -and [DateTimeOffset]::UtcNow -lt $deadline)
        if (-not $exited) {
            if (Test-Path -LiteralPath $LogPath) { Get-Content -LiteralPath $LogPath -Tail 30 | Write-Warning }
            $earlier = if ($failures.Count) { ' Earlier launches: ' + ($failures -join ' | ') } else { '' }
            throw "LocalOCR API startup timed out; inspect its existing Linux PID before retrying.$earlier"
        }
        $exitCode = if ($null -ne $launcher) { try { $launcher.ExitCode } catch { 'unknown' } } else { 'unknown' }
        $failures += "attempt ${attempt} exit=${exitCode}: $(Read-LocalOcrLaunchOutput -Offset $offset)"
        $pause = 5 * $attempt
        if ($attempt -ge $LaunchAttempts -or [DateTimeOffset]::UtcNow.AddSeconds($pause + 5) -ge $deadline) {
            throw "LocalOCR WSL launcher exited before the API answered ($attempt launches): $($failures -join ' | ')"
        }
        Write-Host "[LocalOCR] WSL launcher exited before the API answered (attempt $attempt, exit $exitCode); retrying in $pause s."
        Start-Sleep -Seconds $pause
        $health = Get-LocalOcrHealth
        if ($health) { Write-Host '[LocalOCR] API already running.'; return }
    }
} finally {
    if ($hasMutex) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
