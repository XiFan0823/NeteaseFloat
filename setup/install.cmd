@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "PSModulePath=%SystemRoot%\System32\WindowsPowerShell\v1.0\Modules"
set "NFPS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
echo [1/4] 准备 Windows x64 运行环境。首次运行需联网下载 Python、Node.js 和相关组件。
"%NFPS%" -NoLogo -NoProfile -NonInteractive -Command ^
 "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';" ^
 "if (-not [Environment]::Is64BitOperatingSystem) {throw 'Windows x64 required'};" ^
 "$here=(Get-Location).Path; if($here.Length -gt 100){throw 'Please move the extracted folder to a shorter path (at most 100 characters).'};" ^
 "if(Test-Path -LiteralPath 'SHA256SUMS.txt'){" ^
 "foreach($line in Get-Content -LiteralPath 'SHA256SUMS.txt' -Encoding UTF8){if($line -notmatch '^([a-f0-9]{64})  (.+)$'){throw 'Invalid manifest'}; $hash=$Matches[1]; $name=$Matches[2]; $file=[IO.Path]::GetFullPath((Join-Path $here $name)); if(-not $file.StartsWith($here+'\') -or (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $hash){throw ('File mismatch: '+$name)}}};" ^
 "$target=Join-Path $here '.runtime'; if(-not (Test-Path -LiteralPath $target)){" ^
 "$id=[guid]::NewGuid().ToString('N'); $tmp=Join-Path $here ('.setup-'+$id); $pkg=$tmp+'.nupkg';" ^
 "try{[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;" ^
 "Invoke-WebRequest -UseBasicParsing -Uri 'https://api.nuget.org/v3-flatcontainer/python/3.13.17/python.3.13.17.nupkg' -TimeoutSec 180 -OutFile $pkg;" ^
 "if((Get-FileHash -LiteralPath $pkg -Algorithm SHA256).Hash -ne 'dce409744b088f94c6e37ba41f8100c384c27e029e843237364c602d30d475e5'){throw 'Python package SHA256 mismatch'};" ^
 "Add-Type -AssemblyName System.IO.Compression.FileSystem; [IO.Compression.ZipFile]::ExtractToDirectory($pkg,$tmp); [IO.Directory]::Move($tmp,$target)" ^
 "}finally{if(Test-Path -LiteralPath $pkg){Remove-Item -LiteralPath $pkg -Force}}};" ^
 "foreach($bin in 'python.exe','pythonw.exe','python313.dll'){ $sig=Get-AuthenticodeSignature -LiteralPath (Join-Path $target ('tools\'+$bin)); if($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notlike '*Python Software Foundation*'){throw ('Invalid Python signature: '+$bin)}}"
if errorlevel 1 exit /b 1
".runtime\tools\python.exe" -I -B -X utf8 setup\bootstrap.py
exit /b %errorlevel%
