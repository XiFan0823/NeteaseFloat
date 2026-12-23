@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "PSModulePath=%SystemRoot%\System32\WindowsPowerShell\v1.0\Modules"
set "NFPS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%NFPS%" (
    echo 缺少 Windows PowerShell。请检查系统组件后重试。
    exit /b 1
)
echo [1/4] 核对安装目录和 Windows x64 环境。首次运行需要联网下载并校验依赖。
"%NFPS%" -NoLogo -NoProfile -NonInteractive -Command ^
 "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; try {" ^
 "$cpu=if($env:PROCESSOR_ARCHITEW6432){$env:PROCESSOR_ARCHITEW6432}else{$env:PROCESSOR_ARCHITECTURE};" ^
 "if(-not [Environment]::Is64BitOperatingSystem -or $cpu -ne 'AMD64'){throw '本发行包适用于 Windows x64，请核对系统架构。'};" ^
 "$here=(Get-Location).Path; if($here.Length -gt 100){throw '安装路径过长。请将整个程序文件夹移到不超过 100 个字符的短路径。'};" ^
 "$probe=Join-Path $here ('.write-test-'+[guid]::NewGuid().ToString('N'));" ^
 "try{[IO.File]::WriteAllBytes($probe,[byte[]]@()); [IO.File]::Delete($probe)}catch{throw '当前目录不可写。请完整解压到自己的本地文件夹，例如 文档\NeteaseFloat。'};" ^
 "if(Test-Path -LiteralPath 'SHA256SUMS.txt'){" ^
 "$list=Get-Content -LiteralPath 'SHA256SUMS.txt' -Encoding UTF8; if(-not $list){throw '文件清单为空，请重新解压发行包。'};" ^
 "foreach($line in $list){if($line -notmatch '^([a-f0-9]{64})  (.+)$'){throw '文件清单格式错误，请重新解压发行包。'}; $hash=$Matches[1]; $name=$Matches[2]; $file=[IO.Path]::GetFullPath((Join-Path $here $name));" ^
 "if(-not $file.StartsWith($here+'\') -or -not [IO.File]::Exists($file) -or (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $hash){throw ('发行包文件缺失或校验失败，请重新完整解压。文件名 '+$name)}}};" ^
 "$target=Join-Path $here '.runtime'; if(-not (Test-Path -LiteralPath $target)){" ^
 "$id=[guid]::NewGuid().ToString('N'); $tmp=Join-Path $here ('.setup-'+$id); $pkg=$tmp+'.nupkg';" ^
 "try{[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;" ^
 "foreach($n in 1..3){try{Write-Host ('  正在下载 Python 3.13.17，尝试 '+$n+'/3');" ^
 "Invoke-WebRequest -UseBasicParsing -Uri 'https://api.nuget.org/v3-flatcontainer/python/3.13.17/python.3.13.17.nupkg' -TimeoutSec 180 -OutFile $pkg;" ^
 "if((Get-FileHash -LiteralPath $pkg -Algorithm SHA256).Hash -ne 'dce409744b088f94c6e37ba41f8100c384c27e029e843237364c602d30d475e5'){throw 'Python 校验值不匹配'}; break" ^
 "}catch{if($n -eq 3){throw ('Python 下载或校验失败，请检查网络能否访问 api.nuget.org、磁盘空间和系统时间，随后重试。'+$_.Exception.Message)}; Start-Sleep -Seconds (2*$n)}};" ^
 "Add-Type -AssemblyName System.IO.Compression.FileSystem; [IO.Compression.ZipFile]::ExtractToDirectory($pkg,$tmp); [IO.Directory]::Move($tmp,$target)" ^
 "}finally{if(Test-Path -LiteralPath $pkg){Remove-Item -LiteralPath $pkg -Force}}};" ^
 "foreach($bin in 'python.exe','pythonw.exe','python313.dll'){ $path=Join-Path $target ('tools\'+$bin);" ^
 "if(-not [IO.File]::Exists($path)){throw ('本地运行环境缺少 '+$bin+'，请将发行包完整解压到新目录。')};" ^
 "$sig=Get-AuthenticodeSignature -LiteralPath $path; if($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notlike '*Python Software Foundation*'){throw ('Python 签名验证失败，请检查系统时间和证书后重新解压。文件名 '+$bin)}}" ^
 "}catch{Write-Host ('无法完成安装。'+$_.Exception.Message); exit 1}"
if errorlevel 1 exit /b 1
".runtime\tools\python.exe" -I -B -X utf8 setup\bootstrap.py
exit /b %errorlevel%
