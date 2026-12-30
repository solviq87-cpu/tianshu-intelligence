@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
title Tianshu - TQ
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command ^
  "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';" ^
  "$watch=[Diagnostics.Stopwatch]::StartNew(); $seq=0; $symbols=@('600000.SH','000001.SZ');" ^
  "$fmt=[Globalization.CultureInfo]::InvariantCulture; $previous=@{};" ^
  "function Read-TqQuote($method,$params) {" ^
  " $script:seq++;" ^
  " $payload=@{id=$seq; method=$method; params=$params} | ConvertTo-Json -Depth 4 -Compress;" ^
  " $b=[Text.Encoding]::UTF8.GetBytes($payload);" ^
  " $q=[Net.WebRequest]::Create('http://127.0.0.1:17709/');" ^
  " $q.Proxy=$null; $q.AllowAutoRedirect=$false; $q.UseDefaultCredentials=$false;" ^
  " $q.Timeout=2500; $q.ReadWriteTimeout=2500; $q.KeepAlive=$false;" ^
  " $q.Method='POST'; $q.ContentType='application/json'; $q.ContentLength=$b.Length;" ^
  " $rsp=$null; $start=$watch.ElapsedMilliseconds;" ^
  " try {" ^
  "  $out=$q.GetRequestStream(); $out.Write($b,0,$b.Length); $out.Close();" ^
  "  try {$rsp=$q.GetResponse()} catch [Net.WebException] {" ^
  "   $reply=$_.Exception.Response;" ^
  "   if($reply -and [int]$reply.StatusCode -in 400,404,405,501){$reply.Close(); return};" ^
  "   throw;" ^
  "  };" ^
  "  if([int]$rsp.StatusCode -ne 200 -or $rsp.ContentLength -gt 65536){throw 'reply'};" ^
  "  $stream=$rsp.GetResponseStream(); $buf=New-Object byte[] 65537; $count=0;" ^
  "  do {" ^
  "   $n=$stream.Read($buf,$count,$buf.Length-$count); $count+=$n;" ^
  "   if($count -gt 65536 -or ($watch.ElapsedMilliseconds-$start) -gt 3500){throw 'size'};" ^
  "  } while($n -gt 0);" ^
  "  $body=[Text.Encoding]::UTF8.GetString($buf,0,$count) | ConvertFrom-Json;" ^
  " } finally {if($rsp){$rsp.Close()}; $q.Abort()};" ^
  " if($body -is [array] -or [string]$body.id -cne [string]$seq){throw 'reply'};" ^
  " $r=$body.result;" ^
  " if($body.error -or !$r -or ($null -ne $r.ErrorId -and [string]$r.ErrorId -ne '0')){return};" ^
  " if($r.has_more){throw 'page'};" ^
  " if($null -ne $r.Value){return $r.Value}; return $r;" ^
  "};" ^
  "function Format-TqClock($code,$v,$received) {" ^
  " $t=[string]$v.RefreshTime; $d=[string]$v.Date;" ^
  " if(!$t){$t=[string]$v.RefreshNum};" ^
  " if($t -notmatch '^(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9]$'){return '缺逐股源时间'};" ^
  " $text='源时刻 '+$t.Insert(4,':').Insert(2,':');" ^
  " if($d -notmatch '^[0-9]{8}$'){return $text+'（缺日期，不计算源龄）'};" ^
  " try {$stamp=[datetime]::ParseExact($d+$t,'yyyyMMddHHmmss',$fmt)} catch {return $text+'（日期无效）'};" ^
  " $age=($received-$stamp).TotalSeconds;" ^
  " if($age -lt 0){return $text+'（晚于接收，请核时）'};" ^
  " if($d -ne $received.ToString('yyyyMMdd')){return $text+'（非当日）'};" ^
  " if($previous.ContainsKey($code)){" ^
  "  $diff=($stamp-$previous[$code]).TotalSeconds;" ^
  "  if($diff -lt 0){return $text+'（源时刻倒退，停用该值）'};" ^
  "  $text+=if($diff -eq 0){'，源时刻未变'}else{'，源时刻推进 '+$diff+' 秒'};" ^
  " };" ^
  " $previous[$code]=$stamp;" ^
  " $note=if($age -gt 15){'超过 15 秒'}else{'未独立校时'};" ^
  " return $text+('（相差 {0:N1} 秒，{1}）' -f $age,$note);" ^
  "};" ^
  "function Show-TqRow($code,$v,$received) {" ^
  " if(!$v -or $v -is [array] -or $v.Now -is [array] -or $v.LastClose -is [array] -or" ^
  "    ($v.Code -and $v.Code -ne $code) -or" ^
  "    ($null -ne $v.ErrorId -and [string]$v.ErrorId -ne '0')){" ^
  "  Write-Host ($code+'  缺本股原报或标识不符'); return $false;" ^
  " };" ^
  " foreach($p in @($v.Now,$v.LastClose)){" ^
  "  if($p -is [array] -or [string]$p -notmatch '^[0-9]{1,6}([.][0-9]{1,4})?$' -or [decimal]$p -le 0){" ^
  "   Write-Host ($code+'  现价或前收未能核实'); return $false;" ^
  "  };" ^
  " };" ^
  " $clock=Format-TqClock $code $v $received;" ^
  " if($clock -like '*倒退*'){Write-Host ($code+'  '+$clock); return $false};" ^
  " if([string]$v.Volume -match '^[0-9]{1,14}$'){$clock+='  总量 '+$v.Volume+' 手'};" ^
  " Write-Host ('{0}  现价 {1} 元  前收 {2} 元  {3}' -f $code,$v.Now,$v.LastClose,$clock);" ^
  " return $true;" ^
  "};" ^
  "Write-Host '天枢智策  |  通达信本机行情检测';" ^
  "Write-Host '仅核对下列两只公开行情。不会读账户、写文件或上传。约需 15 秒。';" ^
  "Write-Host '结果仅供观察，不能用作即时信号或买卖依据。';" ^
  "try {" ^
  " $info=Read-TqQuote 'get_version' @{};" ^
  " if($info.name -eq 'tqcenter' -and [string]$info.version -match '^[0-9]+[.][0-9]+[.][0-9]+$'){" ^
  "  Write-Host ('接口回报的 TQ 模块版本  '+$info.version);" ^
  " }else{Write-Host '未回报 TQ 模块版本，未作推断。'};" ^
  " $method='get_market_snapshot_batch'; $last=$null; $seen=0;" ^
  " for($step=1;$step -le 3;$step++){" ^
  "  if($step -gt 1){Start-Sleep -Seconds 7};" ^
  "  $rows=Read-TqQuote $method @{stock_list=$symbols};" ^
  "  $found=$false;" ^
  "  foreach($item in $symbols){" ^
  "   $stock=$rows.$item;" ^
  "   if($stock -and $stock -isnot [array] -and ($null -ne $stock.Now -or $null -ne $stock.LastClose)){$found=$true};" ^
  "  };" ^
  "  if(!$found -and $step -eq 1){" ^
  "   Write-Host '批量快照未提供，改核对本机基础价量。';" ^
  "   $method='get_pricevol'; $rows=Read-TqQuote $method @{stock_list=$symbols};" ^
  "  };" ^
  "  if($step -eq 1){Write-Host ('本机调用  '+$method)};" ^
  "  $received=[datetime]::UtcNow.AddHours(8); $now=$watch.Elapsed.TotalSeconds;" ^
  "  $gap=if($null -eq $last){'首次接收'}else{'本机两次接收相隔 {0:N1} 秒' -f ($now-$last)};" ^
  "  $last=$now; Write-Host ('第 {0} 次  北京时间 {1}  {2}' -f $step,$received.ToString('HH:mm:ss'),$gap);" ^
  "  if(!$rows -or $rows -is [array]){Write-Host '本机没有返回按代码区分的行情。'; break};" ^
  "  $ok=0;" ^
  "  foreach($code in $symbols){" ^
  "   try {if(Show-TqRow $code $rows.$code $received){$ok++}}" ^
  "   catch {Write-Host ($code+'  原报格式无法核对')};" ^
  "  };" ^
  "  $seen+=$ok;" ^
  " };" ^
  " Write-Host ('共取得 {0}/6 份可读的现价与前收。接收间隔不代表源端更新间隔。' -f $seen);" ^
  " if($seen -ne 6){Write-Host '未收齐。请在客户端核对本机 TQ 支持情况、行情权限和交易时段。'};" ^
  "} catch {" ^
  " Write-Host '未完成。请确认通达信已登录、支持本机 TQ 且允许读取行情。';" ^
  " Write-Host '本机连接、响应或时限未通过核对。请勿改动网络或在此输入密码。'; exit 1;" ^
  "};"
set "ts_status=%errorlevel%"
echo.
echo 按任意键关闭窗口。
pause >nul
exit /b %ts_status%
