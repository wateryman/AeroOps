# -*- coding: utf-8 -*-
# Runs ON WINDOWS SERVER (PowerShell 5.1+). Streamed over one persistent SSH stdin; prints one JSON line per tick.
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$INTERVAL = 3.0
if ($env:SM_INTERVAL) {
    try { $INTERVAL = [math]::Max(1.0, [double]$env:SM_INTERVAL) } catch {}
}
$SLOW_EVERY = 10.0

$hostName = $env:COMPUTERNAME
$osInit = Get-CimInstance Win32_OperatingSystem
$bootTime = $osInit.LastBootUpTime
$numLogical = [int]((Get-CimInstance Win32_ComputerSystem).NumberOfLogicalProcessors)
if ($numLogical -lt 1) { $numLogical = 1 }
$hasNvidia = [bool](Get-Command nvidia-smi -ErrorAction SilentlyContinue)
$hasDocker = [bool](Get-Command docker -ErrorAction SilentlyContinue)

function To-Num($s) {
    if ($null -eq $s) { return $null }
    $t = "$s".Trim()
    if (-not $t -or $t -match 'N/A|Not Supported|Unknown') { return $null }
    try { return [double]$t } catch { return $null }
}

function Get-NetRaw {
    $m = @{}
    foreach ($n in (Get-CimInstance Win32_PerfRawData_Tcpip_NetworkInterface)) {
        if (-not $n.Name) { continue }
        $m[$n.Name] = @([double]$n.BytesReceivedPersec, [double]$n.BytesSentPersec)
    }
    return $m
}

function Get-DiskRaw {
    $m = @{}
    foreach ($d in (Get-CimInstance Win32_PerfRawData_PerfDisk_PhysicalDisk)) {
        if (-not $d.Name -or $d.Name -eq '_Total') { continue }
        $m[$d.Name] = @([double]$d.DiskReadBytesPersec, [double]$d.DiskWriteBytesPersec)
    }
    return $m
}

function Get-Disks {
    $res = New-Object System.Collections.ArrayList
    foreach ($d in (Get-CimInstance Win32_LogicalDisk -Filter "DriveType=3")) {
        $tot = [int64]$d.Size
        if ($tot -le 0) { continue }
        $free = [int64]$d.FreeSpace
        $used = [math]::Max([int64]0, $tot - $free)
        [void]$res.Add([ordered]@{
            dev   = "$($d.DeviceID)"
            mount = "$($d.DeviceID)\"
            fs    = if ($d.FileSystem) { "$($d.FileSystem)" } else { "NTFS" }
            total = $tot
            used  = $used
            free  = $free
        })
    }
    return ,$res.ToArray()
}

function Get-ProcMeta {
    $m = @{}
    foreach ($p in (Get-CimInstance Win32_Process)) {
        $m[[int]$p.ProcessId] = @{
            ppid = [int]$p.ParentProcessId
            cmd  = if ($p.CommandLine) { "$($p.CommandLine)" } else { "$($p.Name)" }
            name = "$($p.Name)"
        }
    }
    return $m
}

function Get-Gpus($procMeta) {
    $res = New-Object System.Collections.ArrayList
    if (-not $hasNvidia) { return ,$res.ToArray() }
    $q = 'index,uuid,name,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,power.draw,power.limit,fan.speed,clocks.gr,clocks.max.gr'
    $lines = & nvidia-smi --query-gpu=$q --format=csv,noheader,nounits 2>$null
    $byUuid = @{}
    foreach ($ln in $lines) {
        if (-not $ln) { continue }
        $p = $ln -split ',' | ForEach-Object { $_.Trim() }
        if ($p.Count -lt 13 -or $p[0] -notmatch '^\d+$') { continue }
        $g = [ordered]@{
            index      = [int]$p[0]
            uuid       = $p[1]
            name       = $p[2]
            util       = To-Num $p[3]
            memUtil    = To-Num $p[4]
            memUsed    = To-Num $p[5]
            memTotal   = To-Num $p[6]
            temp       = To-Num $p[7]
            power      = To-Num $p[8]
            powerLimit = To-Num $p[9]
            fan        = To-Num $p[10]
            clock      = To-Num $p[11]
            clockMax   = To-Num $p[12]
            offline    = $false
            error      = $null
            procs      = New-Object System.Collections.ArrayList
        }
        [void]$res.Add($g)
        if ($g.uuid) { $byUuid[$g.uuid] = $g }
    }
    if ($res.Count -gt 0) {
        $appLines = & nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory --format=csv,noheader,nounits 2>$null
        $winGuiNoise = '^(dwm|explorer|searchhost|startmenuexperiencehost|shellexperiencehost|textinputhost|applicationframehost|shellhost|crossdeviceresume|phoneexperiencehost|systemsettings|svchost|system|lockapp|gamebar|runtimebroker)(\.exe)?$'
        foreach ($ln in $appLines) {
            if (-not $ln) { continue }
            $p = $ln -split ',' | ForEach-Object { $_.Trim() }
            if ($p.Count -lt 3 -or -not $byUuid.ContainsKey($p[1])) { continue }
            if ($p[0] -notmatch '^\d+$') { continue }
            $gpid = [int]$p[0]
            if ($gpid -le 4) { continue }
            $pname = if ($procMeta.ContainsKey($gpid)) { $procMeta[$gpid].name } else { "" }
            if ($pname -and ($pname -match $winGuiNoise)) { continue }
            $cmd = if ($procMeta.ContainsKey($gpid)) { $procMeta[$gpid].cmd } else { $pname }
            if ($cmd.Length -gt 300) { $cmd = $cmd.Substring(0, 300) }
            [void]$byUuid[$p[1]].procs.Add([ordered]@{
                pid  = $gpid
                mem  = To-Num $p[2]
                user = $env:USERNAME
                cmd  = $cmd
                cwd  = ""
            })
        }
        foreach ($g in $res) {
            $g.procs = [object[]]$g.procs.ToArray()
        }
    }
    return ,$res.ToArray()
}

function Get-DockerList {
    $res = New-Object System.Collections.ArrayList
    if (-not $hasDocker) { return ,$res.ToArray() }
    $lines = & docker ps -a --format '{{json .}}' 2>$null
    foreach ($ln in $lines) {
        if (-not $ln) { continue }
        try {
            $j = $ln | ConvertFrom-Json
            $st = "$($j.Status)"
            [void]$res.Add([ordered]@{
                id      = "$($j.ID)"
                name    = "$($j.Names)"
                image   = "$($j.Image)"
                status  = $st
                running = $st.StartsWith("Up")
                ports   = "$($j.Ports)"
                scope   = "default"
            })
        } catch {}
    }
    return ,$res.ToArray()
}

$prevNet = Get-NetRaw
$prevDisk = Get-DiskRaw
$prevProcCpu = @{}
foreach ($p in (Get-Process)) {
    try { $prevProcCpu[$p.Id] = $p.TotalProcessorTime.TotalSeconds } catch {}
}
$prevT = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
$cpuEma = @{}
$load1 = 0.0; $load5 = 0.0; $load15 = 0.0
$lastSlow = 0.0
$procMeta = Get-ProcMeta
$cachedDisks = Get-Disks
$cachedDocker = Get-DockerList

Start-Sleep -Milliseconds 300

while ($true) {
    $t0 = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
    $now = $t0
    $dt = [math]::Max($now - $prevT, 0.2)

    # CPU total & per-core
    $cpuTotal = 0.0
    $coreMap = @{}
    foreach ($c in (Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor)) {
        if ($c.Name -eq '_Total') {
            $cpuTotal = [math]::Round([double]$c.PercentProcessorTime, 1)
        } elseif ($c.Name -match '^\d+$') {
            $coreMap[[int]$c.Name] = [math]::Round([double]$c.PercentProcessorTime, 1)
        } elseif ($c.Name -match '^(\d+),(\d+)$') {
            $coreMap[([int]$Matches[1] * 1000 + [int]$Matches[2])] = [math]::Round([double]$c.PercentProcessorTime, 1)
        }
    }
    $coresArr = New-Object System.Collections.ArrayList
    foreach ($k in ($coreMap.Keys | Sort-Object)) {
        [void]$coresArr.Add($coreMap[$k])
    }

    # Smoothed load equivalent
    $instLoad = ($cpuTotal / 100.0) * $numLogical
    if ($load1 -eq 0.0 -and $load5 -eq 0.0) {
        $load1 = $instLoad; $load5 = $instLoad; $load15 = $instLoad
    } else {
        $a1 = 1.0 - [math]::Exp(-$dt / 60.0)
        $a5 = 1.0 - [math]::Exp(-$dt / 300.0)
        $a15 = 1.0 - [math]::Exp(-$dt / 900.0)
        $load1 = $load1 + $a1 * ($instLoad - $load1)
        $load5 = $load5 + $a5 * ($instLoad - $load5)
        $load15 = $load15 + $a15 * ($instLoad - $load15)
    }

    # Memory
    $os = Get-CimInstance Win32_OperatingSystem
    $memTotal = [int64]$os.TotalVisibleMemorySize * 1024
    $memAvail = [int64]$os.FreePhysicalMemory * 1024
    $memUsed = [math]::Max([int64]0, $memTotal - $memAvail)
    $swapTot = [math]::Max([int64]0, ([int64]$os.TotalVirtualMemorySize - [int64]$os.TotalVisibleMemorySize) * 1024)
    $swapFree = [math]::Max([int64]0, ([int64]$os.FreeVirtualMemory - [int64]$os.FreePhysicalMemory) * 1024)
    $memPerf = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory | Select-Object -First 1
    $cachedBytes = 0
    if ($memPerf) {
        $cachedBytes = [int64]$memPerf.StandbyCacheNormalPriorityBytes + [int64]$memPerf.StandbyCacheReserveBytes + [int64]$memPerf.ModifiedPageListBytes
    }

    # Network
    $curNet = Get-NetRaw
    $netArr = New-Object System.Collections.ArrayList
    foreach ($k in $curNet.Keys) {
        if ($prevNet.ContainsKey($k)) {
            $rx = [math]::Max(0.0, ($curNet[$k][0] - $prevNet[$k][0]) / $dt)
            $tx = [math]::Max(0.0, ($curNet[$k][1] - $prevNet[$k][1]) / $dt)
            [void]$netArr.Add([ordered]@{
                iface   = $k
                rx      = [math]::Round($rx, 1)
                tx      = [math]::Round($tx, 1)
                rxTotal = [int64]$curNet[$k][0]
                txTotal = [int64]$curNet[$k][1]
            })
        }
    }

    # Disk IO
    $curDisk = Get-DiskRaw
    $dioArr = New-Object System.Collections.ArrayList
    foreach ($k in $curDisk.Keys) {
        if ($prevDisk.ContainsKey($k)) {
            $rd = [math]::Max(0.0, ($curDisk[$k][0] - $prevDisk[$k][0]) / $dt)
            $wr = [math]::Max(0.0, ($curDisk[$k][1] - $prevDisk[$k][1]) / $dt)
            [void]$dioArr.Add([ordered]@{
                dev   = $k
                read  = [math]::Round($rd, 1)
                write = [math]::Round($wr, 1)
            })
        }
    }

    # Slow refresh (process metadata, disks, docker)
    if (($now - $lastSlow) -ge $SLOW_EVERY) {
        $procMeta = Get-ProcMeta
        $cachedDisks = Get-Disks
        $cachedDocker = Get-DockerList
        $lastSlow = $now
    }

    # GPUs
    $gpuList = Get-Gpus $procMeta
    $gpuPids = @{}
    foreach ($g in $gpuList) {
        foreach ($gp in $g.procs) { $gpuPids[[int]$gp.pid] = $true }
    }

    # Processes
    $allProcs = Get-Process
    $curProcCpu = @{}
    $newEma = @{}
    $procRows = New-Object System.Collections.ArrayList
    foreach ($p in $allProcs) {
        $procId = [int]$p.Id
        if ($procId -le 4) { continue }
        $cpuSec = $null
        try { $cpuSec = $p.TotalProcessorTime.TotalSeconds } catch {}
        $cpuPct = 0.0
        if ($null -ne $cpuSec) {
            $curProcCpu[$procId] = $cpuSec
            if ($prevProcCpu.ContainsKey($procId)) {
                $cpuPct = [math]::Max(0.0, 100.0 * ($cpuSec - $prevProcCpu[$procId]) / $dt)
            }
        }
        $prevE = $cpuEma[$procId]
        $ema = if ($null -ne $prevE) { 0.35 * $cpuPct + 0.65 * $prevE } else { $cpuPct }
        $newEma[$procId] = $ema
        $rss = [int64]$p.WorkingSet64
        $stEpoch = 0
        try { $stEpoch = [int64]([DateTimeOffset]$p.StartTime).ToUnixTimeSeconds() } catch {}
        [void]$procRows.Add([pscustomobject]@{
            pid   = $procId
            cpu   = $cpuPct
            ema   = $ema
            rss   = $rss
            name  = "$($p.ProcessName)"
            start = $stEpoch
        })
    }
    $cpuEma = $newEma
    $nproc = $procRows.Count

    $chosen = @{}
    foreach ($r in ($procRows | Sort-Object -Property @{Expression={ [math]::Max($_.cpu, $_.ema) }; Descending=$true} | Select-Object -First 35)) {
        if ([math]::Max($r.cpu, $r.ema) -gt 0.2) { $chosen[$r.pid] = $r }
    }
    foreach ($r in ($procRows | Sort-Object -Property rss -Descending | Select-Object -First 35)) {
        $chosen[$r.pid] = $r
    }
    foreach ($r in $procRows) {
        if ($gpuPids.ContainsKey($r.pid)) { $chosen[$r.pid] = $r }
    }

    $plist = New-Object System.Collections.ArrayList
    foreach ($r in $chosen.Values) {
        $meta = $procMeta[$r.pid]
        $ppid = if ($meta) { [int]$meta.ppid } else { 0 }
        $cmd = if ($meta -and $meta.cmd) { $meta.cmd } else { $r.name }
        if ($cmd.Length -gt 400) { $cmd = $cmd.Substring(0, 400) }
        [void]$plist.Add([ordered]@{
            pid     = $r.pid
            ppid    = $ppid
            rootPid = $r.pid
            cpu     = [math]::Round($r.cpu, 1)
            cpuAvg  = [math]::Round($r.ema, 1)
            rss     = $r.rss
            name    = $r.name
            state   = "R"
            user    = $env:USERNAME
            cmd     = $cmd
            cwd     = ""
            start   = $r.start
        })
    }

    $upSec = [math]::Round(((Get-Date) - $bootTime).TotalSeconds, 1)
    $osLabel = if ($osInit.Caption -match 'Windows 11') { 'Windows 11' } elseif ($osInit.Caption -match 'Windows 10') { 'Windows 10' } else { 'Windows' }
    $usersArr = @([ordered]@{ user = $env:USERNAME; tty = "win-ssh"; from = $osLabel; idle = "" })

    $snap = [ordered]@{
        ts         = [math]::Round($now, 3)
        host       = $hostName
        uptime     = $upSec
        load       = @([math]::Round($load1, 2), [math]::Round($load5, 2), [math]::Round($load15, 2))
        cpu        = [ordered]@{ total = $cpuTotal; cores = [object[]]$coresArr.ToArray() }
        mem        = [ordered]@{ total = $memTotal; available = $memAvail; used = $memUsed; cached = $cachedBytes; swapTotal = $swapTot; swapFree = $swapFree }
        net        = [object[]]$netArr.ToArray()
        diskio     = [object[]]$dioArr.ToArray()
        disks      = [object[]]$cachedDisks
        gpus       = [object[]]$gpuList
        procs      = [object[]]$plist.ToArray()
        selfPid    = $PID
        procCount  = $nproc
        docker     = [object[]]$cachedDocker
        tmux       = @()
        users      = [object[]]$usersArr
        tasks      = @()
        mySessions = [ordered]@{ tmux = @(); ide = @() }
    }

    $json = $snap | ConvertTo-Json -Compress -Depth 6
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()

    $prevNet = $curNet
    $prevDisk = $curDisk
    $prevProcCpu = $curProcCpu
    $prevT = $now

    $elapsed = ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0) - $t0
    $sleepMs = [int]([math]::Max(200, ($INTERVAL - $elapsed) * 1000))
    Start-Sleep -Milliseconds $sleepMs
}
