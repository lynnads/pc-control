[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Flow = "flows/my_task.yaml",

    [int]$Monitor = 0,
    [string]$StopKey = "f10",
    [string]$PauseKey = "f9",
    [string]$Window = "",

    [int]$Repeat = 3,
    [double]$Interval = 2.0,
    [switch]$VlmFallback
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location -LiteralPath $ProjectRoot

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName Microsoft.VisualBasic
[System.Windows.Forms.Application]::EnableVisualStyles()

# 隐藏启动本脚本的 cmd 控制台，避免录制/回放时遮挡目标程序
Add-Type -Namespace PcControlGui -Name Native -MemberDefinition @"
[DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();
[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
"@

# ============================= 工具函数 =============================

function Get-PcControlCommand {
    $venvExe = Join-Path $ProjectRoot ".venv\Scripts\pc-control.exe"
    if (Test-Path -LiteralPath $venvExe) { return @{ File = $venvExe; ArgPrefix = @() } }
    $venvPy = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPy) { return @{ File = $venvPy; ArgPrefix = @("-m", "pc_control.agent") } }
    $global = Get-Command "pc-control" -ErrorAction SilentlyContinue
    if ($null -ne $global) { return @{ File = $global.Source; ArgPrefix = @() } }
    return $null
}

function Resolve-FlowPath {
    param([string]$InputFlow)

    $p = ""
    if ($null -ne $InputFlow) { $p = $InputFlow.Trim().Trim('"').Trim("'") }
    if ([string]::IsNullOrWhiteSpace($p)) { $p = "flows/my_task.yaml" }

    $ext = [System.IO.Path]::GetExtension($p).ToLowerInvariant()
    if ($ext -notin @(".yaml", ".yml", ".json")) { $p = "$p.yaml" }

    if (-not [System.IO.Path]::IsPathRooted($p)) {
        $hasSep = $p.Contains("/") -or $p.Contains("\")
        if (-not $hasSep) {
            $rootCandidate = Join-Path $ProjectRoot $p
            if (-not (Test-Path -LiteralPath $rootCandidate)) { $p = "flows/$p" }
        }
        $fullPath = [System.IO.Path]::GetFullPath((Join-Path $ProjectRoot $p))
    } else {
        $fullPath = [System.IO.Path]::GetFullPath($p)
    }

    $parentDir = Split-Path -Parent $fullPath
    if (-not [string]::IsNullOrWhiteSpace($parentDir) -and -not (Test-Path -LiteralPath $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }

    $rootPrefix = $ProjectRoot.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    if ($fullPath.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        $relPath = $fullPath.Substring($rootPrefix.Length).Replace('\', '/')
    } else {
        $relPath = $fullPath.Replace('\', '/')
    }
    return @{ Rel = $relPath; Full = $fullPath }
}

function Get-FlowSummary {
    param([string]$FullPath)
    if (-not (Test-Path -LiteralPath $FullPath)) { return "[未创建]" }
    $item = Get-Item -LiteralPath $FullPath
    $stepCount = 0
    foreach ($line in (Get-Content -LiteralPath $FullPath -Encoding UTF8)) {
        if ($line -match '^\s*-\s*action\s*:') { $stepCount++ }
    }
    return "[已存在 | $stepCount 步 | 更新于 $($item.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))]"
}

function Quote-Arg {
    param([string]$a)
    if ($null -eq $a -or $a -eq "") { return '""' }
    if ($a -match '[\s"]') { return '"' + ($a -replace '"', '\"') + '"' }
    return $a
}

# 以共享读写方式读取被 Python 进程同时写入的文件
function Read-FileShared {
    param([string]$Path)
    if ([string]::IsNullOrEmpty($Path) -or -not (Test-Path -LiteralPath $Path)) { return "" }
    try {
        $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {
            $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
            $txt = $sr.ReadToEnd()
            $sr.Dispose()
        } finally { $fs.Dispose() }
        return $txt
    } catch { return "" }
}

# ============================= 状态 =============================

$script:CurrentFlowRel = ""
$script:CurrentFlowFull = ""
$script:actionButtons = New-Object System.Collections.ArrayList
$script:runningProc = $null
$script:onExitMode = "None"
$script:runningTitle = ""
$script:loopTotal = 0
$script:loopRemaining = 0
$script:loopRound = 0
$script:loopInterval = 0.0
$script:lastTraceDir = ""
$tmpDir = [System.IO.Path]::GetTempPath()
$script:outFile = Join-Path $tmpDir "pc_control_gui_out.txt"
$script:errFile = Join-Path $tmpDir "pc_control_gui_err.txt"

function Set-ActiveFlow {
    param([string]$InputFlow)
    $resolved = Resolve-FlowPath -InputFlow $InputFlow
    $script:CurrentFlowRel = $resolved.Rel
    $script:CurrentFlowFull = $resolved.Full
}

# ============================= 配色 / 字体 =============================

$clrBg = [System.Drawing.Color]::FromArgb(30, 30, 46)
$clrPanel = [System.Drawing.Color]::FromArgb(38, 38, 58)
$clrText = [System.Drawing.Color]::FromArgb(228, 228, 240)
$clrMuted = [System.Drawing.Color]::FromArgb(152, 152, 172)
$clrAccent = [System.Drawing.Color]::FromArgb(99, 102, 241)
$clrGreen = [System.Drawing.Color]::FromArgb(22, 163, 74)
$clrBlue = [System.Drawing.Color]::FromArgb(37, 99, 235)
$clrAmber = [System.Drawing.Color]::FromArgb(202, 112, 6)
$clrRed = [System.Drawing.Color]::FromArgb(190, 38, 38)
$clrGray = [System.Drawing.Color]::FromArgb(71, 85, 105)
$clrOutBg = [System.Drawing.Color]::FromArgb(22, 22, 34)
$clrOutFg = [System.Drawing.Color]::FromArgb(196, 220, 196)

$fontUI = New-Object System.Drawing.Font("Microsoft YaHei UI", 9.5)
$fontBtn = New-Object System.Drawing.Font("Microsoft YaHei UI", 10)
$fontTitle = New-Object System.Drawing.Font("Microsoft YaHei UI", 14, [System.Drawing.FontStyle]::Bold)
$fontMono = New-Object System.Drawing.Font("Consolas", 9.5)

# ============================= 窗体 =============================

$form = New-Object System.Windows.Forms.Form
$form.Text = "pc-control 剧本工作台"
$form.Size = New-Object System.Drawing.Size(980, 720)
$form.MinimumSize = New-Object System.Drawing.Size(860, 580)
$form.StartPosition = "CenterScreen"
$form.BackColor = $clrBg
$form.ForeColor = $clrText
$form.Font = $fontUI

$root = New-Object System.Windows.Forms.TableLayoutPanel
$root.Dock = "Fill"
$root.ColumnCount = 2
$root.RowCount = 3
$root.BackColor = $clrBg
[void]$root.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Absolute, 268)))
[void]$root.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Percent, 100)))
[void]$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 108)))
[void]$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Percent, 100)))
[void]$root.RowStyles.Add((New-Object System.Windows.Forms.RowStyle([System.Windows.Forms.SizeType]::Absolute, 30)))
$form.Controls.Add($root)

# ---- 顶部信息 / 选项 ----
$panelTop = New-Object System.Windows.Forms.Panel
$panelTop.Dock = "Fill"
$panelTop.BackColor = $clrPanel
$panelTop.Margin = New-Object System.Windows.Forms.Padding(0)

$lblTitle = New-Object System.Windows.Forms.Label
$lblTitle.Text = "pc-control 剧本工作台"
$lblTitle.Font = $fontTitle
$lblTitle.ForeColor = $clrAccent
$lblTitle.AutoSize = $true
$lblTitle.Location = New-Object System.Drawing.Point(18, 12)
$panelTop.Controls.Add($lblTitle)

$lblFlow = New-Object System.Windows.Forms.Label
$lblFlow.Text = "当前剧本: -"
$lblFlow.Font = $fontUI
$lblFlow.ForeColor = $clrText
$lblFlow.AutoSize = $true
$lblFlow.Location = New-Object System.Drawing.Point(20, 48)
$panelTop.Controls.Add($lblFlow)

$lblParams = New-Object System.Windows.Forms.Label
$lblParams.Text = "录制: 暂停=$($PauseKey.ToUpper())  结束=$($StopKey.ToUpper())  回放急停=F12"
$lblParams.Font = $fontUI
$lblParams.ForeColor = $clrMuted
$lblParams.AutoSize = $true
$lblParams.Location = New-Object System.Drawing.Point(20, 74)
$panelTop.Controls.Add($lblParams)

$lblMon = New-Object System.Windows.Forms.Label
$lblMon.Text = "显示器"
$lblMon.ForeColor = $clrMuted
$lblMon.AutoSize = $true
$lblMon.Location = New-Object System.Drawing.Point(430, 76)
$panelTop.Controls.Add($lblMon)

$numMonitor = New-Object System.Windows.Forms.NumericUpDown
$numMonitor.Minimum = 0; $numMonitor.Maximum = 9; $numMonitor.Value = [Math]::Max(0, [Math]::Min(9, $Monitor))
$numMonitor.Location = New-Object System.Drawing.Point(482, 72)
$numMonitor.Size = New-Object System.Drawing.Size(46, 25)
$panelTop.Controls.Add($numMonitor)

$lblRep = New-Object System.Windows.Forms.Label
$lblRep.Text = "循环次数"
$lblRep.ForeColor = $clrMuted
$lblRep.AutoSize = $true
$lblRep.Location = New-Object System.Drawing.Point(548, 76)
$panelTop.Controls.Add($lblRep)

$numRepeat = New-Object System.Windows.Forms.NumericUpDown
$numRepeat.Minimum = 1; $numRepeat.Maximum = 999; $numRepeat.Value = [Math]::Max(1, [Math]::Min(999, $Repeat))
$numRepeat.Location = New-Object System.Drawing.Point(612, 72)
$numRepeat.Size = New-Object System.Drawing.Size(54, 25)
$panelTop.Controls.Add($numRepeat)

$lblInt = New-Object System.Windows.Forms.Label
$lblInt.Text = "间隔(秒)"
$lblInt.ForeColor = $clrMuted
$lblInt.AutoSize = $true
$lblInt.Location = New-Object System.Drawing.Point(686, 76)
$panelTop.Controls.Add($lblInt)

$numInterval = New-Object System.Windows.Forms.NumericUpDown
$numInterval.Minimum = 0; $numInterval.Maximum = 600; $numInterval.DecimalPlaces = 1; $numInterval.Increment = 0.5
$numInterval.Value = [decimal]([Math]::Max(0, [Math]::Min(600, $Interval)))
$numInterval.Location = New-Object System.Drawing.Point(748, 72)
$numInterval.Size = New-Object System.Drawing.Size(60, 25)
$panelTop.Controls.Add($numInterval)

$chkVlm = New-Object System.Windows.Forms.CheckBox
$chkVlm.Text = "VLM 兜底"
$chkVlm.ForeColor = $clrMuted
$chkVlm.AutoSize = $true
$chkVlm.Checked = [bool]$VlmFallback
$chkVlm.Location = New-Object System.Drawing.Point(824, 75)
$panelTop.Controls.Add($chkVlm)

$root.Controls.Add($panelTop, 0, 0)
$root.SetColumnSpan($panelTop, 2)

# ---- 左侧按钮 ----
$panelLeft = New-Object System.Windows.Forms.Panel
$panelLeft.Dock = "Fill"
$panelLeft.BackColor = $clrBg
$panelLeft.Padding = New-Object System.Windows.Forms.Padding(12, 12, 6, 6)
$panelLeft.Margin = New-Object System.Windows.Forms.Padding(0)

$flowButtons = New-Object System.Windows.Forms.FlowLayoutPanel
$flowButtons.Dock = "Fill"
$flowButtons.FlowDirection = "TopDown"
$flowButtons.WrapContents = $false
$flowButtons.AutoScroll = $true
$flowButtons.BackColor = $clrBg
$panelLeft.Controls.Add($flowButtons)

$root.Controls.Add($panelLeft, 0, 1)

function New-ActionButton {
    param([string]$Text, [System.Drawing.Color]$Back)
    $b = New-Object System.Windows.Forms.Button
    $b.Text = $Text
    $b.Width = 236
    $b.Height = 40
    $b.FlatStyle = "Flat"
    $b.FlatAppearance.BorderSize = 0
    $b.BackColor = $Back
    $b.ForeColor = [System.Drawing.Color]::White
    $b.Font = $fontBtn
    $b.Cursor = "Hand"
    $b.Margin = New-Object System.Windows.Forms.Padding(0, 0, 0, 8)
    [void]$script:actionButtons.Add($b)
    return $b
}

$btnRecord = New-ActionButton "录制新剧本" $clrGreen
$btnShow = New-ActionButton "查看当前剧本" $clrBlue
$btnPlay = New-ActionButton "回放当前剧本" $clrAccent
$btnOneShot = New-ActionButton "一条龙 (录→看→回放)" $clrAccent
$btnLoop = New-ActionButton "循环回放 N 次" $clrAccent
$btnDryRun = New-ActionButton "Dry-run 预演排错" $clrAmber
$btnEdit = New-ActionButton "记事本编辑当前剧本" $clrGray
$btnSwitch = New-ActionButton "切换 / 新建剧本" $clrGray
$btnTraces = New-ActionButton "打开 traces 目录" $clrGray
$btnAbort = New-ActionButton "中止当前任务" $clrRed
$btnExit = New-ActionButton "退出" $clrGray

$flowButtons.Controls.AddRange(@(
    $btnRecord, $btnShow, $btnPlay, $btnOneShot, $btnLoop,
    $btnDryRun, $btnEdit, $btnSwitch, $btnTraces, $btnAbort, $btnExit
))
$btnAbort.Enabled = $false

# ---- 右侧输出 ----
$textBox = New-Object System.Windows.Forms.TextBox
$textBox.Dock = "Fill"
$textBox.Multiline = $true
$textBox.ReadOnly = $true
$textBox.WordWrap = $false
$textBox.ScrollBars = "Vertical"
$textBox.BackColor = $clrOutBg
$textBox.ForeColor = $clrOutFg
$textBox.Font = $fontMono
$textBox.BorderStyle = "FixedSingle"
$textBox.Margin = New-Object System.Windows.Forms.Padding(6, 12, 12, 6)
$textBox.Text = "就绪。点击左侧按钮开始操作。`r`n"
$root.Controls.Add($textBox, 1, 1)

# ---- 底部状态 ----
$panelStatus = New-Object System.Windows.Forms.Panel
$panelStatus.Dock = "Fill"
$panelStatus.BackColor = $clrPanel
$panelStatus.Margin = New-Object System.Windows.Forms.Padding(0)

$lblStatus = New-Object System.Windows.Forms.Label
$lblStatus.Text = "就绪"
$lblStatus.ForeColor = $clrMuted
$lblStatus.AutoSize = $true
$lblStatus.Location = New-Object System.Drawing.Point(14, 6)
$panelStatus.Controls.Add($lblStatus)

$root.Controls.Add($panelStatus, 0, 2)
$root.SetColumnSpan($panelStatus, 2)

# ============================= 界面逻辑 =============================

function Set-Status {
    param([string]$Text)
    $lblStatus.Text = $Text
}

function Set-Output {
    param([string]$Text)
    if ($null -eq $Text) { $Text = "" }
    if ($textBox.Text -ne $Text) {
        $textBox.Text = $Text
        $textBox.SelectionStart = $textBox.TextLength
        $textBox.ScrollToCaret()
    }
}

function Set-Busy {
    param([bool]$Busy)
    foreach ($b in $script:actionButtons) { $b.Enabled = -not $Busy }
    $btnAbort.Enabled = $Busy
    $btnExit.Enabled = $true
}

function Update-FlowLabels {
    $summary = Get-FlowSummary -FullPath $script:CurrentFlowFull
    $lblFlow.Text = "当前剧本: $($script:CurrentFlowRel)    $summary"
}

function Get-PlayArgs {
    param([string]$Rel)
    $a = @("play", $Rel, "--monitor", "$([int]$numMonitor.Value)")
    if ($chkVlm.Checked) { $a += "--vlm-fallback" }
    return $a
}

function Show-FlowContent {
    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {
        Set-Output "[提示] 剧本文件不存在: $($script:CurrentFlowRel)"
        return
    }
    $lines = @(Get-Content -LiteralPath $script:CurrentFlowFull -Encoding UTF8)
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.AppendLine("剧本内容: $($script:CurrentFlowRel)  ($($lines.Count) 行)")
    [void]$sb.AppendLine(("=" * 72))
    for ($i = 0; $i -lt $lines.Count; $i++) {
        [void]$sb.AppendLine(("{0,3}: {1}" -f ($i + 1), $lines[$i]))
    }
    Set-Output $sb.ToString()
}

function New-FlowTemplate {
    $stem = [System.IO.Path]::GetFileNameWithoutExtension($script:CurrentFlowFull)
    $template = "name: $stem`ndefault_timeout: 3.0`nstep_delay: 0.4`nvlm_fallback: false`nsteps:`n- action: wait`n  seconds: 0.5`n"
    $parent = Split-Path -Parent $script:CurrentFlowFull
    if (-not [string]::IsNullOrWhiteSpace($parent) -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    [System.IO.File]::WriteAllText($script:CurrentFlowFull, $template, (New-Object System.Text.UTF8Encoding($true)))
}

function Switch-FlowDialog {
    $flowsDir = Join-Path $ProjectRoot "flows"
    if (-not (Test-Path -LiteralPath $flowsDir)) { New-Item -ItemType Directory -Path $flowsDir -Force | Out-Null }
    $cands = @(
        Get-ChildItem -LiteralPath $flowsDir -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Extension.ToLowerInvariant() -in @(".yaml", ".yml", ".json") } |
            Sort-Object LastWriteTime -Descending
    )
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.AppendLine("输入序号切换已有剧本，或直接输入新剧本名称：")
    [void]$sb.AppendLine("")
    if ($cands.Count -eq 0) {
        [void]$sb.AppendLine("  (flows 目录为空，可直接输入新名称创建)")
    } else {
        for ($i = 0; $i -lt $cands.Count; $i++) {
            [void]$sb.AppendLine("  [{0}] {1}" -f ($i + 1), $cands[$i].Name)
        }
    }
    $choice = [Microsoft.VisualBasic.Interaction]::InputBox($sb.ToString(), "切换 / 新建剧本", "")
    if ([string]::IsNullOrWhiteSpace($choice)) { return }
    $t = $choice.Trim()
    $idx = 0
    if ([int]::TryParse($t, [ref]$idx) -and $idx -ge 1 -and $idx -le $cands.Count) {
        Set-ActiveFlow -InputFlow ("flows/" + $cands[$idx - 1].Name)
    } else {
        Set-ActiveFlow -InputFlow $t
    }
    Update-FlowLabels
    Set-Status "已切换剧本: $($script:CurrentFlowRel)"
}

# ============================= 进程执行 =============================

$script:guiTimer = New-Object System.Windows.Forms.Timer
$script:guiTimer.Interval = 150
$script:delayTimer = New-Object System.Windows.Forms.Timer

function Start-PcTask {
    param(
        [string[]]$CliArgs,
        [string]$Title,
        [bool]$Minimize = $false,
        [string]$Mode = "None"
    )
    if ($null -ne $script:runningProc) {
        [void][System.Windows.Forms.MessageBox]::Show("已有任务正在运行，请等待其结束或点击『中止当前任务』。", "提示")
        return
    }
    $cmd = Get-PcControlCommand
    if ($null -eq $cmd) {
        Set-Output "[错误] 未找到 pc-control 入口（.venv\Scripts\pc-control.exe / python.exe / 全局命令）。"
        return
    }

    Remove-Item -LiteralPath $script:outFile -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $script:errFile -Force -ErrorAction SilentlyContinue
    Set-Output ""

    $env:PYTHONUTF8 = "1"
    $env:PYTHONIOENCODING = "utf-8"

    $all = @($cmd.ArgPrefix) + $CliArgs
    $argStr = ($all | ForEach-Object { Quote-Arg $_ }) -join ' '

    try {
        $script:runningProc = Start-Process -FilePath $cmd.File -ArgumentList $argStr `
            -WorkingDirectory $ProjectRoot `
            -RedirectStandardOutput $script:outFile `
            -RedirectStandardError $script:errFile `
            -WindowStyle Hidden -PassThru
    } catch {
        $script:runningProc = $null
        Set-Output "[错误] 启动失败：$($_.Exception.Message)"
        Set-Status "启动失败"
        return
    }

    $script:onExitMode = $Mode
    $script:runningTitle = $Title
    Set-Busy $true
    Set-Status "运行中：$Title"
    if ($Minimize) { $form.WindowState = [System.Windows.Forms.FormWindowState]::Minimized }
    $script:guiTimer.Start()
}

function Start-LoopRound {
    if ($script:loopRemaining -le 0) {
        Set-Status "全部循环回放完成"
        return
    }
    $script:loopRound = $script:loopTotal - $script:loopRemaining + 1
    Set-Status "循环回放 第 $($script:loopRound) / $($script:loopTotal) 轮"
    Start-PcTask -CliArgs (Get-PlayArgs $script:CurrentFlowRel) `
        -Title "循环回放 第 $($script:loopRound)/$($script:loopTotal) 轮" -Minimize $true -Mode "Loop"
}

function Invoke-OnExit {
    param([string]$Mode, [int]$Code)
    switch ($Mode) {
        "OneShot" {
            if ($Code -ne 0) { Set-Status "录制异常（退出码 $Code），已跳过回放"; return }
            Show-FlowContent
            $r = [System.Windows.Forms.MessageBox]::Show("是否立即回放刚录制的剧本？", "一条龙", "YesNo", "Question")
            if ($r -eq [System.Windows.Forms.DialogResult]::Yes) {
                Start-PcTask -CliArgs (Get-PlayArgs $script:CurrentFlowRel) -Title "回放剧本" -Minimize $true
            }
        }
        "Loop" {
            if ($Code -eq 0) {
                $script:loopRemaining--
                if ($script:loopRemaining -gt 0) {
                    if ($script:loopInterval -gt 0) {
                        $script:delayTimer.Interval = [int]([Math]::Max(100, $script:loopInterval * 1000))
                        $script:delayTimer.Start()
                    } else {
                        Start-LoopRound
                    }
                } else {
                    Set-Status "全部 $($script:loopTotal) 轮循环回放完成"
                }
            } else {
                Set-Status "第 $($script:loopRound) 轮失败（退出码 $Code），已停止循环"
            }
        }
        "DryRun" {
            $traceFull = Join-Path $ProjectRoot $script:lastTraceDir
            if (Test-Path -LiteralPath $traceFull) {
                $r = [System.Windows.Forms.MessageBox]::Show("Dry-run 完成，是否打开标注图目录？", "Dry-run", "YesNo", "Question")
                if ($r -eq [System.Windows.Forms.DialogResult]::Yes) {
                    Start-Process explorer.exe -ArgumentList $traceFull
                }
            }
        }
    }
}

$script:guiTimer.Add_Tick({
    $outTxt = Read-FileShared $script:outFile
    $errTxt = Read-FileShared $script:errFile
    $combined = $outTxt
    if (-not [string]::IsNullOrWhiteSpace($errTxt)) {
        $combined = ($combined.TrimEnd() + "`r`n`r`n[stderr]`r`n" + $errTxt)
    }
    Set-Output $combined

    if ($null -ne $script:runningProc -and $script:runningProc.HasExited) {
        $script:guiTimer.Stop()
        Start-Sleep -Milliseconds 120
        $o = Read-FileShared $script:outFile
        $e = Read-FileShared $script:errFile
        $c = $o
        if (-not [string]::IsNullOrWhiteSpace($e)) {
            $c = ($c.TrimEnd() + "`r`n`r`n[stderr]`r`n" + $e)
        }
        Set-Output $c

        $code = $script:runningProc.ExitCode
        $mode = $script:onExitMode
        $title = $script:runningTitle
        $script:runningProc = $null
        $script:onExitMode = "None"

        if ($form.WindowState -eq [System.Windows.Forms.FormWindowState]::Minimized) {
            $form.WindowState = [System.Windows.Forms.FormWindowState]::Normal
            $form.Activate()
        }
        Set-Busy $false
        Set-Status "$title 结束（退出码 $code）"
        Update-FlowLabels
        Invoke-OnExit -Mode $mode -Code $code
    }
})

$script:delayTimer.Add_Tick({
    $script:delayTimer.Stop()
    Start-LoopRound
})

# ============================= 事件绑定 =============================

$btnRecord.Add_Click({
    if ((Test-Path -LiteralPath $script:CurrentFlowFull)) {
        $r = [System.Windows.Forms.MessageBox]::Show(
            "目标剧本 [$($script:CurrentFlowRel)] 已存在，是否覆盖重新录制？", "确认覆盖", "YesNo", "Question")
        if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { return }
    }
    $args = @("record", $script:CurrentFlowRel, "--monitor", "$([int]$numMonitor.Value)", "--pause-key", $PauseKey, "--stop-key", $StopKey, "--ignore-window", $form.Text)
    Start-PcTask -CliArgs $args -Title "录制剧本" -Minimize $true
})

$btnShow.Add_Click({ Show-FlowContent })

$btnPlay.Add_Click({
    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {
        Set-Output "[提示] 剧本文件不存在: $($script:CurrentFlowRel)"; return
    }
    Start-PcTask -CliArgs (Get-PlayArgs $script:CurrentFlowRel) -Title "回放剧本" -Minimize $true
})

$btnOneShot.Add_Click({
    if ((Test-Path -LiteralPath $script:CurrentFlowFull)) {
        $r = [System.Windows.Forms.MessageBox]::Show(
            "目标剧本 [$($script:CurrentFlowRel)] 已存在，是否覆盖重新录制？", "确认覆盖", "YesNo", "Question")
        if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { return }
    }
    $args = @("record", $script:CurrentFlowRel, "--monitor", "$([int]$numMonitor.Value)", "--pause-key", $PauseKey, "--stop-key", $StopKey, "--ignore-window", $form.Text)
    Start-PcTask -CliArgs $args -Title "录制剧本" -Minimize $true -Mode "OneShot"
})

$btnLoop.Add_Click({
    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {
        Set-Output "[提示] 剧本文件不存在: $($script:CurrentFlowRel)"; return
    }
    $script:loopTotal = [int]$numRepeat.Value
    $script:loopRemaining = $script:loopTotal
    $script:loopInterval = [double]$numInterval.Value
    $script:loopRound = 0
    Start-LoopRound
})

$btnDryRun.Add_Click({
    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {
        Set-Output "[提示] 剧本文件不存在: $($script:CurrentFlowRel)"; return
    }
    $stem = [System.IO.Path]::GetFileNameWithoutExtension($script:CurrentFlowFull)
    $script:lastTraceDir = "traces/${stem}_dryrun"
    $args = @("play", $script:CurrentFlowRel, "--dry-run", "--monitor", "$([int]$numMonitor.Value)", "--trace-dir", $script:lastTraceDir)
    if ($chkVlm.Checked) { $args += "--vlm-fallback" }
    Start-PcTask -CliArgs $args -Title "Dry-run 预演" -Minimize $true -Mode "DryRun"
})

$btnEdit.Add_Click({
    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {
        $r = [System.Windows.Forms.MessageBox]::Show(
            "剧本 [$($script:CurrentFlowRel)] 尚不存在，是否先创建基础 YAML 模板？", "编辑剧本", "YesNo", "Question")
        if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { return }
        New-FlowTemplate
        Update-FlowLabels
    }
    Start-Process notepad.exe -ArgumentList $script:CurrentFlowFull
    Set-Status "已在记事本中打开: $($script:CurrentFlowRel)"
})

$btnSwitch.Add_Click({ Switch-FlowDialog })

$btnTraces.Add_Click({
    $traceDir = Join-Path $ProjectRoot "traces"
    if (Test-Path -LiteralPath $traceDir) {
        Start-Process explorer.exe -ArgumentList $traceDir
    } else {
        Set-Status "traces 目录尚不存在（先跑一次 Dry-run 即可生成）"
    }
})

$btnAbort.Add_Click({
    if ($null -ne $script:runningProc -and -not $script:runningProc.HasExited) {
        try { Stop-Process -Id $script:runningProc.Id -Force } catch { }
        Set-Status "已请求中止当前任务…"
    }
})

$btnExit.Add_Click({ $form.Close() })

$form.Add_FormClosing({
    if ($null -ne $script:runningProc -and -not $script:runningProc.HasExited) {
        try { Stop-Process -Id $script:runningProc.Id -Force } catch { }
    }
})

$form.Add_Shown({
    $h = [PcControlGui.Native]::GetConsoleWindow()
    if ($h -ne [IntPtr]::Zero) { [void][PcControlGui.Native]::ShowWindow($h, 0) }
    $form.Activate()
})

# ============================= 启动 =============================

try {
    Set-ActiveFlow -InputFlow $Flow
    Update-FlowLabels
    [void]$form.ShowDialog()
} catch {
    [void][System.Windows.Forms.MessageBox]::Show("启动失败：$($_.Exception.Message)", "启动错误", "OK", "Error")
}
