$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$localRoot = Join-Path $projectRoot ".local"
$dynamodbRoot = Join-Path $localRoot "dynamodb-local"
$archivePath = Join-Path $localRoot "dynamodb_local_latest.zip"
$jarPath = Join-Path $dynamodbRoot "DynamoDBLocal.jar"
$dataPath = Join-Path $projectRoot "data"
$downloadUrl = "https://d1ni2b6xgvw0s0.cloudfront.net/v2.x/dynamodb_local_latest.zip"

$javaCommand = Get-Command java -ErrorAction SilentlyContinue
if (-not $javaCommand) {
    throw "Java 17 or newer is required. Install a JDK/JRE and reopen VS Code."
}

New-Item -ItemType Directory -Force -Path $localRoot, $dataPath | Out-Null
if (-not (Test-Path $jarPath)) {
    Write-Host "Downloading the official DynamoDB Local package (first run only)..."
    Invoke-WebRequest -Uri $downloadUrl -OutFile $archivePath
    Expand-Archive -Path $archivePath -DestinationPath $dynamodbRoot -Force
    Remove-Item -Path $archivePath
}

if (-not (Test-Path $jarPath)) {
    throw "DynamoDBLocal.jar was not found after extracting the official package."
}

$listener = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($listener) {
    throw "Port 8000 is already in use. Stop the existing service or configure it to use another port."
}

Write-Host "Starting DynamoDB Local at http://localhost:8000"
Write-Host "Data is saved in: $dataPath"
Write-Host "Press Ctrl+C in this terminal to stop it."

Push-Location $dynamodbRoot
try {
    & java "-Djava.library.path=./DynamoDBLocal_lib" -jar "DynamoDBLocal.jar" -sharedDb -dbPath $dataPath
    if ($LASTEXITCODE -ne 0) {
        throw "DynamoDB Local exited with code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
