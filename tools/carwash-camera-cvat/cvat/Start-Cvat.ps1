param([ValidateRange(1024,65535)][int]$Port=18080, [switch]$CheckOnly)
$ErrorActionPreference='Stop'
$ver='v2.84.0'
$dir=Join-Path $PSScriptRoot 'upstream'
if(-not (Test-Path -LiteralPath $dir)) {
  git clone --single-branch --branch $ver --depth 1 https://github.com/cvat-ai/cvat.git $dir
  if($LASTEXITCODE -ne 0){throw 'Не удалось скачать официальный CVAT'}
}
$tag=git -C $dir describe --tags --exact-match HEAD
if ($LASTEXITCODE -ne 0 -or $tag -ne $ver){throw 'Папка upstream не соответствует закреплённой версии CVAT'}
$env:CVAT_VERSION=$ver
$env:CVAT_HOST='localhost'
$env:CVAT_LOCAL_PORT="$Port"
$params=@('--project-name','carwash-cvat-local','--project-directory',$dir,'-f',(Join-Path $dir 'docker-compose.yml'),'-f',(Join-Path $PSScriptRoot 'compose.loopback.yml'))
docker compose @params config --quiet
if($LASTEXITCODE -ne 0){throw 'Проверка Compose не прошла. Нужен Docker Compose 2.24.4 или новее.'}
if($CheckOnly){return}
$listener=Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if($listener){throw "Порт $Port уже занят. Существующий CVAT не трогаем; укажите другой порт."}
$existing = docker ps -a --filter 'name=^/cvat_server$' --format '{{.Label "com.docker.compose.project"}}'
if($LASTEXITCODE -ne 0){throw 'Docker не отвечает. Проверьте выбранный контекст.'}
if($existing -and $existing -ne 'carwash-cvat-local'){
  throw 'В этом Docker уже существует другой CVAT. Переключите Docker-контекст, не удаляя контейнеры и тома.'
}
docker compose @params up -d
if($LASTEXITCODE -ne 0){throw 'Контейнеры не запустились. Не удаляйте тома; проверьте вывод Docker.'}
Write-Host "После загрузки CVAT: http://localhost:$Port/tasks"
