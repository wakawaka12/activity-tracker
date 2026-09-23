# 重新打包 ActivityTracker.exe
# 用法:  pwsh -File "D:\状态\build_exe.ps1"
#
# 两个关键点（踩过的坑）:
#   1. PyInstaller 装在 _build\libs，不污染 conda 环境，所以要设 PYTHONPATH
#   2. conda 的 Library\bin 必须进 PATH，否则 PyInstaller 找不到 _ctypes.pyd
#      依赖的 ffi.dll，打出来的 exe 会在 import ctypes 时直接崩溃

$py     = "D:\anaconda\envs\test\python.exe"
$work   = "D:\状态"
$envDir = "D:\anaconda\envs\test"
$log    = "$work\_build\build.log"

$env:PYTHONPATH = "$work\_build\libs"
$env:PATH       = "$envDir\Library\bin;$envDir\DLLs;$env:PATH"

Write-Host "== 生成图标 ==" -ForegroundColor Cyan
& $py "$work\_build\make_icon.py"

Write-Host "== 打包 (日志: $log) ==" -ForegroundColor Cyan
# PyInstaller 把 INFO 写到 stderr，PowerShell 会当成错误，所以统一重定向到日志
& $py -m PyInstaller --noconfirm --onefile --windowed `
    --name "ActivityTracker" `
    --icon "$work\_build\icon.ico" `
    --distpath "$work\dist" `
    --workpath "$work\_build\work" `
    --specpath "$work\_build" `
    --add-binary "$envDir\Library\bin\ffi.dll;." `
    --exclude-module PIL --exclude-module numpy --exclude-module matplotlib `
    --exclude-module scipy --exclude-module pandas `
    "$work\activity_tracker_gui.py" *> $log

$out = "$work\dist\ActivityTracker.exe"
if (Test-Path $out) {
    $mb = [math]::Round((Get-Item $out).Length / 1MB, 2)
    Write-Host "构建完成: $out ($mb MB)" -ForegroundColor Green
    Copy-Item $out ([Environment]::GetFolderPath("Desktop") + "\ActivityTracker.exe") -Force
    Write-Host "已更新桌面程序" -ForegroundColor Green
} else {
    Write-Host "构建失败，最后 20 行日志:" -ForegroundColor Red
    Get-Content $log -Tail 20
    exit 1
}