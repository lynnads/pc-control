[CmdletBinding()]

param(

    [Parameter(Position = 0)]

    [string]$Flow = "flows/my_task.yaml",



    [ValidateSet("Menu", "Record", "Show", "Play", "OneShot", "Loop", "DryRun", "Edit")]

    [string]$Action = "Menu",



    [int]$Monitor = 0,

    [string]$StopKey = "f10",

    [string]$PauseKey = "f9",

    [string]$Window = "",

    [int]$Repeat = 3,

    [double]$Interval = 2.0,

    [switch]$VlmFallback

)



$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Definition

Set-Location -LiteralPath $ProjectRoot



try {

    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8

} catch {

}



function Invoke-PcControl {

    param(

        [string[]]$CliArgs

    )



    $VenvExe = Join-Path $ProjectRoot ".venv\Scripts\pc-control.exe"

    $VenvPy = Join-Path $ProjectRoot ".venv\Scripts\python.exe"



    if (Test-Path -LiteralPath $VenvExe) {

        & $VenvExe @CliArgs

        return [int]$LASTEXITCODE

    }

    if (Test-Path -LiteralPath $VenvPy) {

        & $VenvPy -m pc_control.agent @CliArgs

        return [int]$LASTEXITCODE

    }



    $GlobalCmd = Get-Command "pc-control" -ErrorAction SilentlyContinue

    if ($null -ne $GlobalCmd) {

        & $GlobalCmd.Source @CliArgs

        return [int]$LASTEXITCODE

    }



    Write-Host "[错误] 未找到 .venv\Scripts\pc-control.exe、.venv\Scripts\python.exe 或全局 pc-control 命令。" -ForegroundColor Red

    return 1

}



function Resolve-FlowPath {

    param(

        [string]$InputFlow

    )



    $p = ""

    if ($null -ne $InputFlow) {

        $p = $InputFlow.Trim().Trim('"').Trim("'")

    }

    if ([string]::IsNullOrWhiteSpace($p)) {

        $p = "flows/my_task.yaml"

    }



    $ext = [System.IO.Path]::GetExtension($p).ToLowerInvariant()

    if ($ext -notin @(".yaml", ".yml", ".json")) {

        $p = "$p.yaml"

    }



    if (-not [System.IO.Path]::IsPathRooted($p)) {

        $hasSep = $p.Contains("/") -or $p.Contains("\")

        if (-not $hasSep) {

            $rootCandidate = Join-Path $ProjectRoot $p

            if (-not (Test-Path -LiteralPath $rootCandidate)) {

                $p = "flows/$p"

            }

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



    return @{

        Rel  = $relPath

        Full = $fullPath

    }

}



function Set-ActiveFlow {

    param(

        [string]$InputFlow

    )

    $resolved = Resolve-FlowPath -InputFlow $InputFlow

    $script:CurrentFlowRel = $resolved.Rel

    $script:CurrentFlowFull = $resolved.Full

}



function Get-FlowSummary {

    param(

        [string]$FullPath

    )



    if (-not (Test-Path -LiteralPath $FullPath)) {

        return "[未创建]"

    }



    $item = Get-Item -LiteralPath $FullPath

    $lines = @(Get-Content -LiteralPath $FullPath -Encoding UTF8)

    $stepCount = 0

    foreach ($line in $lines) {

        if ($line -match '^\s*-\s*action\s*:') {

            $stepCount++

        }

    }

    $timeStr = $item.LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss")

    return "[已存在 | $stepCount 步 | 更新于 $timeStr]"

}



function Invoke-FlowRecord {

    param(

        [bool]$IsInteractive = $true,

        [bool]$ConfirmOverwrite = $true

    )



    if ((Test-Path -LiteralPath $script:CurrentFlowFull) -and $IsInteractive -and $ConfirmOverwrite) {

        $ans = Read-Host "目标剧本 [$script:CurrentFlowRel] 已存在，是否覆盖重新录制？(Y/n)"

        if ($null -eq $ans) {

            return -1

        }

        $ansTrim = $ans.Trim().ToLowerInvariant()

        if ($ansTrim -in @("n", "no")) {

            Write-Host "已取消录制。" -ForegroundColor Yellow

            return -1

        }

    }



    Write-Host ""

    Write-Host ">>> 准备录制剧本: $script:CurrentFlowRel" -ForegroundColor Cyan

    Write-Host "    监控屏幕: Monitor $Monitor (0=全桌面双屏)" -ForegroundColor Gray

    Write-Host "    热键提示: 按 $($PauseKey.ToUpper()) 暂停/继续 | 按 $($StopKey.ToUpper()) 停止并导出 YAML" -ForegroundColor Gray

    if (-not [string]::IsNullOrWhiteSpace($Window)) {

        Write-Host "    限定窗口: $Window" -ForegroundColor Gray

    }

    Write-Host ""



    $cliArgs = @("record", $script:CurrentFlowRel, "--monitor", "$Monitor", "--pause-key", $PauseKey, "--stop-key", $StopKey)

    if (-not [string]::IsNullOrWhiteSpace($Window)) {

        $cliArgs += @("--window", $Window)

    }



    $code = Invoke-PcControl -CliArgs $cliArgs

    if ($code -eq 0) {

        Write-Host "[完成] 录制已保存到 $script:CurrentFlowRel" -ForegroundColor Green

    } else {

        Write-Host "[退出] 录制进程退出码: $code" -ForegroundColor Yellow

    }

    return $code

}



function Invoke-FlowShow {

    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {

        Write-Host "[提示] 剧本文件不存在: $script:CurrentFlowRel" -ForegroundColor Yellow

        return 1

    }



    $lines = @(Get-Content -LiteralPath $script:CurrentFlowFull -Encoding UTF8)

    $stepCount = 0

    foreach ($line in $lines) {

        if ($line -match '^\s*-\s*action\s*:') {

            $stepCount++

        }

    }



    Write-Host ""

    Write-Host ("=" * 64) -ForegroundColor DarkCyan

    Write-Host " 剧本内容: $script:CurrentFlowRel ($stepCount 步 / $($lines.Count) 行)" -ForegroundColor Cyan

    Write-Host ("=" * 64) -ForegroundColor DarkCyan



    $lineNo = 1

    foreach ($line in $lines) {

        Write-Host ("{0,3}: {1}" -f $lineNo, $line)

        $lineNo++

    }



    Write-Host ("=" * 64) -ForegroundColor DarkCyan

    return 0

}



function Invoke-FlowPlay {

    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {

        Write-Host "[提示] 剧本文件不存在: $script:CurrentFlowRel" -ForegroundColor Yellow

        return 1

    }



    Write-Host ""

    Write-Host ">>> 开始回放剧本: $script:CurrentFlowRel" -ForegroundColor Cyan

    Write-Host "    安全提示: 回放途中随时按 F12 或将鼠标甩至屏幕左上角 (0,0) 可紧急停止。" -ForegroundColor Gray

    Write-Host ""



    $cliArgs = @("play", $script:CurrentFlowRel, "--monitor", "$Monitor")

    if (-not [string]::IsNullOrWhiteSpace($Window)) {

        $cliArgs += @("--window", $Window)

    }

    if ($VlmFallback) {

        $cliArgs += "--vlm-fallback"

    }



    $code = Invoke-PcControl -CliArgs $cliArgs

    if ($code -eq 0) {

        Write-Host "[完成] 剧本回放成功: $script:CurrentFlowRel" -ForegroundColor Green

    } elseif ($code -eq 130) {

        Write-Host "[急停] 回放已被用户紧急停止 (exit=130)。" -ForegroundColor Yellow

    } else {

        Write-Host "[失败] 回放异常退出，退出码: $code" -ForegroundColor Red

    }

    return $code

}



function Invoke-FlowOneShot {

    param(

        [bool]$IsInteractive = $true

    )



    $recCode = Invoke-FlowRecord -IsInteractive $IsInteractive -ConfirmOverwrite $IsInteractive

    if ($recCode -ne 0) {

        return $recCode

    }

    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {

        Write-Host "[提示] 未检测到生成的剧本文件: $script:CurrentFlowRel" -ForegroundColor Yellow

        return 1

    }



    [void](Invoke-FlowShow)



    if ($IsInteractive) {

        $ans = Read-Host "是否立即回放刚录制的剧本？(Y/n)"

        if ($null -eq $ans) {

            return 0

        }

        $ansTrim = $ans.Trim().ToLowerInvariant()

        if ($ansTrim -in @("n", "no")) {

            Write-Host "已跳过回放。" -ForegroundColor Yellow

            return 0

        }

    }



    return (Invoke-FlowPlay)

}



function Invoke-FlowLoop {

    param(

        [bool]$IsInteractive = $true

    )



    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {

        Write-Host "[提示] 剧本文件不存在: $script:CurrentFlowRel" -ForegroundColor Yellow

        return 1

    }



    $rounds = $Repeat

    $waitSec = $Interval



    if ($IsInteractive) {

        $inRounds = Read-Host "请输入循环回放次数 (直接回车默认 $Repeat 次)"

        if ($null -eq $inRounds) {

            return 0

        }

        if (-not [string]::IsNullOrWhiteSpace($inRounds)) {

            $parsedRounds = 0

            if ([int]::TryParse($inRounds.Trim(), [ref]$parsedRounds) -and $parsedRounds -gt 0) {

                $rounds = $parsedRounds

            } else {

                Write-Host "[提示] 输入无效，将使用默认次数: $Repeat" -ForegroundColor Yellow

            }

        }



        $inWait = Read-Host "请输入每轮间隔秒数 (直接回车默认 $Interval 秒)"

        if ($null -eq $inWait) {

            return 0

        }

        if (-not [string]::IsNullOrWhiteSpace($inWait)) {

            $parsedWait = 0.0

            if ([double]::TryParse($inWait.Trim(), [ref]$parsedWait) -and $parsedWait -ge 0) {

                $waitSec = $parsedWait

            } else {

                Write-Host "[提示] 输入无效，将使用默认间隔: $Interval 秒" -ForegroundColor Yellow

            }

        }

    }



    if ($rounds -lt 1) {

        $rounds = 1

    }



    for ($i = 1; $i -le $rounds; $i++) {

        Write-Host ""

        Write-Host "=== [循环回放 第 $i / $rounds 轮] ===" -ForegroundColor Magenta

        $code = Invoke-FlowPlay

        if ($code -ne 0) {

            Write-Host "[中止] 第 $i 轮退出码为 $code，已安全停止后续循环。" -ForegroundColor Yellow

            return $code

        }

        if ($i -lt $rounds -and $waitSec -gt 0) {

            Write-Host "等待 $waitSec 秒后开始下一轮..." -ForegroundColor Gray

            Start-Sleep -Milliseconds ([int]($waitSec * 1000))

        }

    }



    Write-Host "[完成] 全部 $rounds 轮循环回放已完成。" -ForegroundColor Green

    return 0

}



function Invoke-FlowDryRun {

    param(

        [bool]$IsInteractive = $true

    )



    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {

        Write-Host "[提示] 剧本文件不存在: $script:CurrentFlowRel" -ForegroundColor Yellow

        return 1

    }



    $stem = [System.IO.Path]::GetFileNameWithoutExtension($script:CurrentFlowFull)

    $traceDir = "traces/$($stem)_dryrun"



    Write-Host ""

    Write-Host ">>> 开始 Dry-run 预演排错: $script:CurrentFlowRel" -ForegroundColor Cyan

    Write-Host "    调试输出目录: $traceDir" -ForegroundColor Gray

    Write-Host ""



    $cliArgs = @("play", $script:CurrentFlowRel, "--dry-run", "--monitor", "$Monitor", "--trace-dir", $traceDir)

    if (-not [string]::IsNullOrWhiteSpace($Window)) {

        $cliArgs += @("--window", $Window)

    }

    if ($VlmFallback) {

        $cliArgs += "--vlm-fallback"

    }



    $code = Invoke-PcControl -CliArgs $cliArgs

    $traceFull = Join-Path $ProjectRoot $traceDir

    if (Test-Path -LiteralPath $traceFull) {

        Write-Host "[产物] 预演标注图目录: $traceFull" -ForegroundColor Green

        if ($IsInteractive) {

            $openAns = Read-Host "是否打开预演标注图文件夹？(y/N)"

            if ($null -ne $openAns -and $openAns.Trim().ToLowerInvariant() -in @("y", "yes")) {

                Start-Process explorer.exe -ArgumentList $traceFull

            }

        }

    }

    return $code

}



function Invoke-FlowEdit {

    param(

        [bool]$IsInteractive = $true

    )



    if (-not (Test-Path -LiteralPath $script:CurrentFlowFull)) {

        if (-not $IsInteractive) {

            Write-Host "[提示] 剧本文件不存在: $script:CurrentFlowRel" -ForegroundColor Yellow

            return 1

        }

        $ans = Read-Host "剧本 [$script:CurrentFlowRel] 尚不存在，是否先创建基础 YAML 模板？(Y/n)"

        if ($null -eq $ans) {

            return 0

        }

        if ($ans.Trim().ToLowerInvariant() -in @("n", "no")) {

            return 0

        }



        $stem = [System.IO.Path]::GetFileNameWithoutExtension($script:CurrentFlowFull)

        $template = @"

name: $stem

default_timeout: 3.0

step_delay: 0.4

vlm_fallback: false

steps:

- action: wait

  seconds: 0.5

"@

        $utf8Bom = New-Object System.Text.UTF8Encoding($true)

        [System.IO.File]::WriteAllText($script:CurrentFlowFull, $template, $utf8Bom)

        Write-Host "[已创建] 基础模板: $script:CurrentFlowRel" -ForegroundColor Green

    }



    Start-Process notepad.exe -ArgumentList $script:CurrentFlowFull

    Write-Host "[已打开] 已在记事本中打开: $script:CurrentFlowRel" -ForegroundColor Green

    return 0

}



function Select-FlowInteractive {

    $flowsDir = Join-Path $ProjectRoot "flows"

    if (-not (Test-Path -LiteralPath $flowsDir)) {

        New-Item -ItemType Directory -Path $flowsDir -Force | Out-Null

    }



    $candidates = @(

        Get-ChildItem -LiteralPath $flowsDir -File -ErrorAction SilentlyContinue |

            Where-Object { $_.Extension.ToLowerInvariant() -in @(".yaml", ".yml", ".json") } |

            Sort-Object LastWriteTime -Descending

    )



    Write-Host ""

    Write-Host "--- 可用剧本列表 (flows/) ---" -ForegroundColor Cyan

    if ($candidates.Count -eq 0) {

        Write-Host "  (目录为空，可直接输入新剧本名称创建)" -ForegroundColor Gray

    } else {

        for ($i = 0; $i -lt $candidates.Count; $i++) {

            $item = $candidates[$i]

            $isCur = [string]::Equals($item.FullName, $script:CurrentFlowFull, [System.StringComparison]::OrdinalIgnoreCase)

            $mark = "*"

            if (-not $isCur) {

                $mark = " "

            }

            $summary = Get-FlowSummary -FullPath $item.FullName

            Write-Host ("  [{0}] {1} flows/{2}  {3}" -f ($i + 1), $mark, $item.Name, $summary)

        }

    }

    Write-Host ""



    $choice = Read-Host "输入序号切换已有剧本，或直接输入新剧本名称 (直接回车取消)"

    if ($null -eq $choice -or [string]::IsNullOrWhiteSpace($choice)) {

        return

    }



    $trimmed = $choice.Trim()

    $idx = 0

    if ([int]::TryParse($trimmed, [ref]$idx) -and $idx -ge 1 -and $idx -le $candidates.Count) {

        Set-ActiveFlow -InputFlow ("flows/" + $candidates[$idx - 1].Name)

    } else {

        Set-ActiveFlow -InputFlow $trimmed

    }

    Write-Host "[已切换] 当前剧本: $script:CurrentFlowRel" -ForegroundColor Green

}



Set-ActiveFlow -InputFlow $Flow



if ($Action -ne "Menu") {

    $exitCode = 0

    switch ($Action) {

        "Record"  { $exitCode = Invoke-FlowRecord -IsInteractive $false -ConfirmOverwrite $false }

        "Show"    { $exitCode = Invoke-FlowShow }

        "Play"    { $exitCode = Invoke-FlowPlay }

        "OneShot" { $exitCode = Invoke-FlowOneShot -IsInteractive $false }

        "Loop"    { $exitCode = Invoke-FlowLoop -IsInteractive $false }

        "DryRun"  { $exitCode = Invoke-FlowDryRun -IsInteractive $false }

        "Edit"    { $exitCode = Invoke-FlowEdit -IsInteractive $false }

    }

    exit $exitCode

}



while ($true) {

    $summary = Get-FlowSummary -FullPath $script:CurrentFlowFull

    Write-Host ""

    Write-Host "================================================================" -ForegroundColor DarkCyan

    Write-Host "  pc-control 剧本工作台" -ForegroundColor Cyan

    Write-Host "  项目目录: $ProjectRoot" -ForegroundColor Gray

    Write-Host "  当前剧本: $script:CurrentFlowRel  $summary" -ForegroundColor White

    Write-Host "  录制参数: 暂停=$($PauseKey.ToUpper()) | 结束=$($StopKey.ToUpper()) | 屏幕=Monitor $Monitor | 回放急停=F12" -ForegroundColor Gray

    Write-Host "================================================================" -ForegroundColor DarkCyan

    Write-Host "  [1] 录制新剧本 (pc-control record)"

    Write-Host "  [2] 查看当前剧本 (UTF-8 无乱码带行号)"

    Write-Host "  [3] 回放当前剧本 (单次执行)"

    Write-Host "  [4] 录制 -> 查看 -> 确认后回放 (一条龙)"

    Write-Host "  [5] 循环回放 N 次 (可设次数与间隔)"

    Write-Host "  [6] Dry-run 预演排错 (不真点击，生成 traces 标注图)"

    Write-Host "  [7] 用记事本编辑当前剧本"

    Write-Host "  [8] 切换 / 新建剧本 (浏览 flows 目录)"

    Write-Host "  [0] 退出 (或输入 Q)"

    Write-Host ""



    $sel = Read-Host "请选择操作编号 [0-8]"

    if ($null -eq $sel) {

        exit 0

    }



    $key = $sel.Trim().ToLowerInvariant()

    switch ($key) {

        "1" { [void](Invoke-FlowRecord -IsInteractive $true -ConfirmOverwrite $true) }

        "2" { [void](Invoke-FlowShow) }

        "3" { [void](Invoke-FlowPlay) }

        "4" { [void](Invoke-FlowOneShot -IsInteractive $true) }

        "5" { [void](Invoke-FlowLoop -IsInteractive $true) }

        "6" { [void](Invoke-FlowDryRun -IsInteractive $true) }

        "7" { [void](Invoke-FlowEdit -IsInteractive $true) }

        "8" { Select-FlowInteractive }

        "0" { Write-Host "已退出。"; exit 0 }

        "q" { Write-Host "已退出。"; exit 0 }

        "exit" { Write-Host "已退出。"; exit 0 }

        default { Write-Host "[提示] 无效选项 '$sel'，请输入 0-8。" -ForegroundColor Yellow }

    }

}

