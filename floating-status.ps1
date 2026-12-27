# Compatible with existing shortcuts. Selection always follows the foreground chat.
param([string]$ThreadId = '')
$ErrorActionPreference = 'Stop'
$mutex = [Threading.Mutex]::new($false, 'Local\CodexTokenFloatingStatus')
try { if (-not $mutex.WaitOne(0)) { exit 0 } } catch [Threading.AbandonedMutexException] { }
$runtime = Join-Path $PSScriptRoot 'runtime'
New-Item -ItemType Directory -Path $runtime -Force | Out-Null
$server = Start-Process -FilePath (Join-Path $PSHOME 'pwsh.exe') -ArgumentList @('-NoProfile','-WindowStyle','Hidden','-File',('"'+(Join-Path $PSScriptRoot 'start-panel.ps1')+'"')) -WindowStyle Hidden -PassThru
$server.WaitForExit()
$serverExitCode = $server.ExitCode
$server.Dispose()
if ($serverExitCode -ne 0) { throw '本地数据服务启动失败，请查看 runtime/server-error.log。' }

Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class TokenFloatNative {
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] private static extern bool SetWindowPos(IntPtr h, IntPtr z,int x,int y,int w,int t,uint f);
    [DllImport("user32.dll")] private static extern IntPtr GetDC(IntPtr h);
    [DllImport("user32.dll")] private static extern int ReleaseDC(IntPtr h, IntPtr dc);
    [DllImport("gdi32.dll")] private static extern uint GetPixel(IntPtr dc,int x,int y);

    // Both UI Automation and the overlay use physical pixels, even on mixed-DPI desktops.
    public static void Place(IntPtr h, int x, int y, int w, int height) {
        IntPtr old = SetThreadDpiAwarenessContext(new IntPtr(-4));
        try { SetWindowPos(h, IntPtr.Zero, x, y, w, height, 0x0014); }
        finally { SetThreadDpiAwarenessContext(old); }
    }
    public static bool DarkAt(int x, int y) {
        IntPtr dc = GetDC(IntPtr.Zero);
        try {
            uint rgb = GetPixel(dc, x, y);
            return (rgb & 255) + 2*((rgb>>8)&255) + ((rgb>>16)&255) < 512;
        } finally { ReleaseDC(IntPtr.Zero, dc); }
    }
}
'@
[void][TokenFloatNative]::SetThreadDpiAwarenessContext([IntPtr](-4))
Add-Type -AssemblyName PresentationFramework
# This process only draws a short transparent text strip. Avoid a separate D3D device.
Add-Type -AssemblyName PresentationCore
[System.Windows.Media.RenderOptions]::ProcessRenderMode = [System.Windows.Interop.RenderMode]::SoftwareOnly
[xml]$xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation" xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
 Title="Codex 会话用量细条" WindowStyle="None" ResizeMode="NoResize" ShowInTaskbar="False" ShowActivated="False"
 AllowsTransparency="True" Background="Transparent" Width="250" Height="28" FontSize="14"
 FontFamily="Segoe UI Variable Text, Segoe UI" TextOptions.TextFormattingMode="Display" UseLayoutRounding="True">
 <Window.Resources>
  <Style TargetType="Path">
   <Setter Property="StrokeThickness" Value="1.45"/>
   <Setter Property="StrokeStartLineCap" Value="Round"/><Setter Property="StrokeEndLineCap" Value="Round"/>
   <Setter Property="StrokeLineJoin" Value="Round"/><Setter Property="VerticalAlignment" Value="Center"/>
   <Setter Property="Width" Value="16"/><Setter Property="Height" Value="16"/><Setter Property="Margin" Value="0,0,4,0"/>
  </Style>
  <Style TargetType="TextBlock">
   <Setter Property="VerticalAlignment" Value="Center"/><Setter Property="Typography.NumeralAlignment" Value="Tabular"/>
  </Style>
 </Window.Resources>
 <Viewbox Stretch="Uniform" StretchDirection="DownOnly" HorizontalAlignment="Center" VerticalAlignment="Center">
  <StackPanel x:Name="Row" Orientation="Horizontal" Background="Transparent">
   <StackPanel x:Name="SpeedGroup" Orientation="Horizontal" Background="Transparent">
    <Path x:Name="Gauge" Data="M2.4,12.5 A6.5,6.5 0 1 1 13.6,12.5 M8,9 L11.3,5.6 M7.4,9 A0.6,0.6 0 1 0 8.6,9 A0.6,0.6 0 1 0 7.4,9"/>
    <TextBlock x:Name="Speed"/>
    <TextBlock x:Name="Unit" Margin="3,0,0,0" Text="t/s" FontSize="12"/>
   </StackPanel>
   <StackPanel x:Name="RoundGroup" Orientation="Horizontal" Margin="16,0,0,0" Background="Transparent"
     ToolTip="本轮费用 · 尚无新用量时显示最近一轮">
    <Path x:Name="Clock" Data="M1.5,2.6 V6 H4.9 M1.7,5.9 A6.3,6.3 0 1 1 1.9,10.5 M8,4.5 V8 L10.6,9.6"/>
    <Path x:Name="NewChat" Visibility="Collapsed" Data="M8,2 H4 A2,2 0 0 0 2,4 V12 A2,2 0 0 0 4,14 H12 A2,2 0 0 0 14,12 V8 M6,10 L6.5,7.5 L12,2 A1.42,1.42 0 0 1 14,4 L8.5,9.5 Z"/>
    <TextBlock x:Name="RoundCost"/>
   </StackPanel>
   <StackPanel x:Name="TotalGroup" Orientation="Horizontal" Margin="16,0,0,0" Background="Transparent">
    <Path x:Name="Coins" Data="M2,4 A6,2.4 0 1 0 14,4 A6,2.4 0 1 0 2,4 M2,4 V8 C2,11.2 14,11.2 14,8 V4 M2,8 V12 C2,15.2 14,15.2 14,12 V8"/>
    <TextBlock x:Name="TotalCost"/>
   </StackPanel>
  </StackPanel>
 </Viewbox>
</Window>
'@
$script:window = [Windows.Markup.XamlReader]::Load([Xml.XmlNodeReader]::new($xaml))
$script:parts = @{}
foreach ($part in 'Row','SpeedGroup','Gauge','Speed','Unit','Clock','NewChat','RoundGroup','RoundCost','Coins','TotalGroup','TotalCost') {
    $parts[$part] = $window.FindName($part)
}
$script:interop = [Windows.Interop.WindowInteropHelper]::new($window)
$script:handle = $interop.EnsureHandle()
$script:ownerHandle = [IntPtr]::Zero
$script:lastForeground = [IntPtr]::Zero
$script:anchor = $null
$script:displayed = $null
$script:pending = $null
$script:locateJob = $null
$script:locator = [powershell]::Create()
# Keep UI Automation on one background thread across position checks.
$script:locator.Runspace.ThreadOptions = [System.Management.Automation.Runspaces.PSThreadOptions]::ReuseThread
$script:clock = [Diagnostics.Stopwatch]::StartNew()
$script:nextLocate = $script:nextRequest = 0
$script:locatorCode = @'
param([long]$owner)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$ae = [System.Windows.Automation.AutomationElement]
$ct = [System.Windows.Automation.ControlType]
$desc = [System.Windows.Automation.TreeScope]::Descendants
$walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
function OfType($type) { [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $type) }
$old = [TokenFloatNative]::SetThreadDpiAwarenessContext([IntPtr](-4))
try {
    $root = $ae::FromHandle([IntPtr]$owner)
    $doc = $root.FindFirst($desc,(OfType $ct::Document))
    if (-not $doc) { return }
    $title = $doc.Current.Name
    if (-not $title) { return }
    # An embedded browser may have a separate Document and its own text controls.
    $editCondition = OfType $ct::Edit
    $edit = $doc.FindFirst($desc,$editCondition)
    if (-not $edit) { return }
    $body = $walker.GetParent($edit)
    if ($edit.Current.ClassName -notlike 'ProseMirror*' -or $body.Current.ClassName -notlike 'ComposerLayoutBody-*' -or $edit.Current.IsOffscreen) {
        $body = $null
        foreach ($candidate in $doc.FindAll($desc,$editCondition)) {
            if ($candidate.Current.ClassName -notlike 'ProseMirror*' -or $candidate.Current.IsOffscreen) { continue }
            $parent = $walker.GetParent($candidate)
            if ($parent.Current.ClassName -like 'ComposerLayoutBody-*') { $body = $parent; break }
        }
        if (-not $body) { return }
    }
    $condition = [System.Windows.Automation.OrCondition]::new((OfType $ct::Button),(OfType $ct::Image))
    $items = $body.FindAll($desc,$condition)
    $permission = $null
    foreach ($item in $items) {
        if ($item.Current.Name -match '^(更改权限|修改权限|完全访问|Change permissions|Full access|Permissions)$') {
            $permission = $item.Current.BoundingRectangle
            break
        }
    }
    if (-not $permission -or $permission.IsEmpty -or $permission.Height -lt 12) { return }
    $scale = $permission.Height / 28.0
    $center = $permission.Y + $permission.Height / 2
    # Stop at the first occupied control, including the context ring before the model.
    $right = [double]::PositiveInfinity
    foreach ($item in $items) {
        $r = $item.Current.BoundingRectangle
        if ($r.IsEmpty -or $r.Left -lt ($permission.Right - 1) -or $r.Top -gt $center -or $r.Bottom -lt $center) { continue }
        $right = [Math]::Min($right, $r.Left)
    }
    $gap = $right - $permission.Right
    if ([double]::IsInfinity($gap) -or $gap -lt 144*$scale -or $doc.Current.Name -cne $title) { return }
    $width = [Math]::Min(310*$scale, $gap - 12*$scale)
    [pscustomobject]@{
        Owner = $owner; Title = $title; Width = [int]$width; Height = [int]$permission.Height
        X = [int]($permission.Right + ($gap - $width)/2); Y = [int]$permission.Top
        Narrow = $width -lt 224*$scale
        Dark = [TokenFloatNative]::DarkAt([int]($permission.Right + 2*$scale),[int]$center)
    }
} finally {
    [void][TokenFloatNative]::SetThreadDpiAwarenessContext($old)
}
'@

$handler = [Net.Http.HttpClientHandler]::new()
$handler.UseProxy = $false
$script:client = [Net.Http.HttpClient]::new($handler)
$client.Timeout = [TimeSpan]::FromSeconds(5)
$script:menu = [Windows.Controls.ContextMenu]::new()
$details = [Windows.Controls.MenuItem]::new()
$details.Header = '查看当前会话详情'
$details.Add_Click({
    if ($script:displayed.id) { Start-Process ('http://127.0.0.1:8767/?mode=details&thread='+$script:displayed.id) }
})
$close = [Windows.Controls.MenuItem]::new()
$close.Header = '关闭状态栏'
$close.Add_Click({ $script:window.Close() })
[void]$menu.Items.Add($details)
[void]$menu.Items.Add($close)
$parts.Row.ContextMenu = $menu

function Format-Cost($amount) {
    if ($null -eq $amount) { return '…' }
    return '$' + ([double]$amount).ToString('F2',[Globalization.CultureInfo]::InvariantCulture)
}

function Show-Readings($data, $box) {
    $fg = if ($box.Dark) { '#F1F1F1' } else { '#202020' }
    $muted = if ($box.Dark) { '#ABABAB' } else { '#707070' }
    $alert = if ($box.Dark) { '#FF7676' } else { '#D1242F' }
    $amber = if ($box.Dark) { '#FACC4D' } else { '#AA7000' }
    $green = if ($box.Dark) { '#52D898' } else { '#10804E' }
    $parts.Row.SetValue([Windows.Documents.TextElement]::ForegroundProperty, [Windows.Media.BrushConverter]::new().ConvertFromString($fg))
    $parts.Coins.Stroke = $muted
    $speedColor = switch ($data.speed_level) {
        'fast'     { $green }
        'low'      { $amber }
        'critical' { $alert }
        default    { if ($data.held) { $muted } else { $fg } }
    }
    $parts.Speed.Foreground = $speedColor
    $parts.Gauge.Stroke = $parts.Unit.Foreground = if ($data.speed_level -eq 'normal') { $muted } else { $speedColor }
    $newChat = $data.context_hint -in 'handoff','long'
    $parts.Clock.Visibility = if ($newChat) { 'Collapsed' } else { 'Visible' }
    $parts.NewChat.Visibility = if ($newChat) { 'Visible' } else { 'Collapsed' }
    $parts.Clock.Stroke = if ($data.context_hint -eq 'watch') { $amber } else { $muted }
    $parts.NewChat.Stroke = if ($data.context_hint -eq 'long') { $alert } else { $amber }
    $parts.Speed.Text = if ($null -eq $data.rate) { '…' } else {
        $fmt = if ($data.rate -lt 1) { 'F2' } else { 'F1' }
        ([double]$data.rate).ToString($fmt,[Globalization.CultureInfo]::InvariantCulture)
    }
    $parts.RoundCost.Text = Format-Cost $data.cost_usd
    $parts.TotalCost.Text = Format-Cost $data.total_usd
    if ($data.partial -and $null -ne $data.total_usd) { $parts.TotalCost.Text += '*' }
    $gap = if ($box.Narrow) { 8 } else { 16 }
    $parts.RoundGroup.Margin = $parts.TotalGroup.Margin = [Windows.Thickness]::new($gap,0,0,0)
    $parts.Unit.Visibility = if ($box.Narrow) { 'Collapsed' } else { 'Visible' }
    $tip = if ($null -eq $data.rate) { '等待首次采样' } else {
        $stamp = [DateTimeOffset]::FromUnixTimeSeconds([long][Math]::Floor($data.rate_at)).LocalDateTime.ToString('HH:mm:ss')
        if ($data.held) { "上次采样 $stamp" } else { "输出速度 $stamp" }
    }
    if ($data.speed_level -eq 'critical') { $tip += ' · 连续两次低于 5 t/s' }
    $tip += "`n≥20 绿 · 10–20 常规 · <10 黄 · 连续两次 <5 红"
    $parts.SpeedGroup.ToolTip = $tip
    $lines = @('本轮或最近一轮 · 标准 API 参考费用')
    if ($null -ne $data.context_ratio) { $lines += ('窗口占用 {0:P1}' -f $data.context_ratio) }
    if ($null -ne $data.request_input) { $lines += ('最近一次输入 {0:N0} token（含缓存）' -f $data.request_input) }
    switch ($data.context_hint) {
        'watch'   { $lines += '建议先保存阶段结论，便于后续交接' }
        'handoff' { $lines += '接近窗口或长输入门槛。继续同一任务可压缩，换任务建议新建空白会话' }
        'long'    { $lines += '最近输入超过 272,000，已按 API 长上下文价估算。可压缩或摘要后换会话' }
    }
    $parts.RoundGroup.ToolTip = $lines -join "`n"
    $parts.TotalGroup.ToolTip = $box.Title + $(if ($data.partial) { ' · 累计仅含已定价模型' } else { ' · 累计 API 参考金额' })
}

function Hide-Readings {
    if ($script:window.IsVisible) { $script:window.Hide() }
    $script:displayed = $null
    $script:signature = ''
    $script:nextRequest = 0
}

function Update-Strip {
    $now = $script:clock.ElapsedMilliseconds
    $fg = [TokenFloatNative]::GetForegroundWindow()
    if ($fg -eq $script:handle -or $script:menu.IsOpen) { $fg = $script:ownerHandle }
    if ($fg -ne $script:lastForeground) {
        $script:lastForeground = $fg
        $script:ownerHandle = [IntPtr]::Zero
        $script:anchor = $null
        $script:nextLocate = 0
        Hide-Readings
        [uint32]$appId = 0
        [void][TokenFloatNative]::GetWindowThreadProcessId($fg,[ref]$appId)
        $app = Get-Process -Id $appId -ErrorAction SilentlyContinue
        try { $isCodex = $app.ProcessName -in 'ChatGPT','Codex' }
        finally { if ($app) { $app.Dispose() } }
        $script:timer.Interval = if ($isCodex) { $script:activeInterval } else { $script:idleInterval }
        if ($isCodex) {
            $script:ownerHandle = $fg
            $script:interop.Owner = $fg
        }
    }
    if ($script:ownerHandle -eq [IntPtr]::Zero -or [TokenFloatNative]::IsIconic($fg)) {
        if ($script:window.IsVisible) { Hide-Readings }
        return
    }

    # Avoid blocking rendering on UI Automation. Discard replies for an old chat.
    if ($script:locateJob -and $script:locateJob.IsCompleted) {
        try { $box = $script:locator.EndInvoke($script:locateJob) | Select-Object -First 1 }
        catch { $box = $null }
        $script:locateJob = $null
        if ($box.Owner -ne $script:ownerHandle.ToInt64()) { $box = $null }
        if (-not $box -or $box.Title -cne $script:anchor.Title) { Hide-Readings }
        $script:anchor = $box
        $script:anchorAt = $now
    }
    if (-not $script:locateJob -and $now -ge $script:nextLocate) {
        $script:locator.Commands.Clear()
        $script:locator.Streams.Error.Clear()
        [void]$script:locator.AddScript($script:locatorCode,$true).AddArgument($script:ownerHandle.ToInt64())
        $script:locateJob = $script:locator.BeginInvoke()
        $script:nextLocate = $now + 500
    }
    $box = $script:anchor
    if (-not $box -or $now - $script:anchorAt -gt 1500) {
        if ($script:window.IsVisible) { Hide-Readings }
        return
    }
    if ($script:pending -and $script:pending.IsCompleted) {
        try {
            $reply = $script:pending.GetAwaiter().GetResult()
            if ($script:requestedTitle -ceq $box.Title) {
                $data = $reply | ConvertFrom-Json
                if (-not $data.id) {
                    Hide-Readings
                    $script:nextRequest = $now + 600
                } else {
                    $script:displayed = $data
                    $script:lastReply = $reply
                }
            }
        } catch {
            Hide-Readings
            $script:nextRequest = $now + 800
        }
        $script:pending = $null
    }
    if (-not $script:pending -and $now -ge $script:nextRequest) {
        $script:requestedTitle = $box.Title
        $script:pending = $script:client.GetStringAsync('http://127.0.0.1:8767/api/status?title='+[uri]::EscapeDataString($box.Title))
        $script:nextRequest = $now + 200
    }
    if (-not $script:displayed) { return }
    $signature = "$($box.X),$($box.Y),$($box.Width),$($box.Height),$($box.Dark),$($box.Narrow),$script:lastReply"
    if ($signature -ne $script:signature -or -not $script:window.IsVisible) {
        Show-Readings $script:displayed $box
        if (-not $script:window.IsVisible) {
            [TokenFloatNative]::Place($script:handle,$box.X,$box.Y,$box.Width,$box.Height)
            $script:window.Show()
        }
        [TokenFloatNative]::Place($script:handle,$box.X,$box.Y,$box.Width,$box.Height)
        $script:signature = $signature
    }
}

$timer = [Windows.Threading.DispatcherTimer]::new()
$script:activeInterval = [TimeSpan]::FromMilliseconds(50)
$script:idleInterval = [TimeSpan]::FromMilliseconds(250)
$timer.Interval = $script:activeInterval
$timer.Add_Tick({
    try { Update-Strip }
    catch {
        Hide-Readings
        if (-not $script:reportedError) {
            $_.Exception.Message + ' ' + $_.ScriptStackTrace | Set-Content (Join-Path $runtime 'floating-error.log')
            $script:reportedError = $true
        }
    }
})
$window.Add_Closed({
    $timer.Stop()
    $script:locator.Stop()
    $script:locator.Dispose()
    $script:client.Dispose()
    $mutex.ReleaseMutex()
    $mutex.Dispose()
    [Windows.Threading.Dispatcher]::CurrentDispatcher.InvokeShutdown()
})
$PID | Set-Content (Join-Path $runtime 'floating-status.pid')
$timer.Start()
[Windows.Threading.Dispatcher]::Run()
