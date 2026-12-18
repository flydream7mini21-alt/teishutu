$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$localRoot = Join-Path $projectRoot ".local"
$dynamodbRoot = Join-Path $localRoot "dynamodb-local"
$dynamodbJar = Join-Path $dynamodbRoot "DynamoDBLocal.jar"
$archivePath = Join-Path $localRoot "dynamodb_local_latest.zip"
$dataPath = Join-Path $projectRoot "data"
$downloadUrl = "https://d1ni2b6xgvw0s0.cloudfront.net/v2.x/dynamodb_local_latest.zip"
$venvPython = Join-Path $projectRoot ".venv\Scripts\python.exe"
$setupScript = Join-Path $PSScriptRoot "setup-python.ps1"
$dashboardScript = Join-Path $projectRoot "py\dashboard.py"

$javaCommand = Get-Command java -ErrorAction SilentlyContinue
if (-not $javaCommand) {
    throw "Java 17 or newer is required. Install a JDK/JRE and reopen PowerShell."
}

if (-not (Test-Path $venvPython)) {
    & $setupScript
}
else {
    & $venvPython -c "import boto3" 2>$null
    if ($LASTEXITCODE -ne 0) {
        & $setupScript
    }
}

New-Item -ItemType Directory -Force -Path $localRoot, $dataPath | Out-Null

$dynamodbLog = Join-Path $localRoot "dynamodb-local.log"
$dynamodbErrorLog = Join-Path $localRoot "dynamodb-local-error.log"
$dashboardLog = Join-Path $localRoot "dashboard.log"
$dashboardErrorLog = Join-Path $localRoot "dashboard-error.log"
$dynamodbProcess = $null
$dashboardProcess = $null

function Test-LocalPort {
    param([int]$Port)

    return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Test-LocalDynamoDB {
    & $venvPython -c "import boto3; from botocore.config import Config; boto3.client('dynamodb', endpoint_url='http://127.0.0.1:8000', region_name='us-east-1', aws_access_key_id='local', aws_secret_access_key='local', config=Config(connect_timeout=1, read_timeout=1, retries={'max_attempts': 0})).list_tables()" 2>$null
    return $LASTEXITCODE -eq 0
}

function Test-LocalDashboard {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:8765/" -TimeoutSec 3
        return $response.StatusCode -eq 200 -and $response.Content.Contains('<body data-page="home">')
    }
    catch {
        return $false
    }
}

function Wait-ForLocalPort {
    param(
        [int]$Port,
        [System.Diagnostics.Process]$Process,
        [string]$ServiceName
    )

    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        $Process.Refresh()
        if ($Process.HasExited) {
            throw "$ServiceName exited before its local port became ready. Check the log in .local."
        }
        if (Test-NetConnection -ComputerName "127.0.0.1" -Port $Port -InformationLevel Quiet -WarningAction SilentlyContinue) {
            return
        }
        Start-Sleep -Seconds 1
    }
    throw "$ServiceName did not start listening on port $Port within 60 seconds."
}

function Wait-ForLocalDynamoDB {
    param([System.Diagnostics.Process]$Process)

    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        $Process.Refresh()
        if ($Process.HasExited) {
            throw "DynamoDB Local exited before it became ready. Check $dynamodbErrorLog."
        }
        if (Test-LocalDynamoDB) {
            return
        }
        Start-Sleep -Seconds 1
    }
    throw "DynamoDB Local did not become ready within 60 seconds."
}

function Wait-ForLocalDashboard {
    param([System.Diagnostics.Process]$Process)

    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        $Process.Refresh()
        if ($Process.HasExited) {
            throw "Dashboard exited before it became ready. Check $dashboardErrorLog."
        }
        if (Test-LocalDashboard) {
            return
        }
        Start-Sleep -Seconds 1
    }
    throw "Dashboard did not become ready within 60 seconds."
}

function Stop-OwnedProcess {
    param([System.Diagnostics.Process]$Process)

    if ($null -ne $Process) {
        $Process.Refresh()
        if (-not $Process.HasExited) {
            Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
        }
    }
}

try {
    if (Test-LocalPort -Port 8000) {
        if (-not (Test-LocalDynamoDB)) {
            throw "Port 8000 is in use by a service that is not this project's DynamoDB Local. Stop it before continuing."
        }
        Write-Host "Reusing the existing local DynamoDB service."
    }
    else {
        if (-not (Test-Path $dynamodbJar)) {
            Write-Host "Downloading the official DynamoDB Local package (first run only)..."
            Invoke-WebRequest -Uri $downloadUrl -OutFile $archivePath
            Expand-Archive -Path $archivePath -DestinationPath $dynamodbRoot -Force
            Remove-Item -Path $archivePath
        }

        if (-not (Test-Path $dynamodbJar)) {
            throw "DynamoDBLocal.jar was not found after extracting the official package."
        }

        $dynamodbProcess = Start-Process `
            -FilePath $javaCommand.Source `
            -ArgumentList @(
                "-Djava.library.path=./DynamoDBLocal_lib",
                "-jar",
                "DynamoDBLocal.jar",
                "-sharedDb",
                "-host",
                "127.0.0.1",
                "-dbPath",
                "`"$dataPath`""
            ) `
            -WorkingDirectory $dynamodbRoot `
            -PassThru `
            -WindowStyle Hidden `
            -RedirectStandardOutput $dynamodbLog `
            -RedirectStandardError $dynamodbErrorLog

        Wait-ForLocalPort -Port 8000 -Process $dynamodbProcess -ServiceName "DynamoDB Local"
        Wait-ForLocalDynamoDB -Process $dynamodbProcess
    }

    if (Test-LocalPort -Port 8765) {
        if (-not (Test-LocalDashboard)) {
            throw "Port 8765 is in use by a service that is not this project's dashboard. Stop it before continuing."
        }
        Write-Host "Reusing the existing local dashboard."
        Start-Process "http://127.0.0.1:8765"
    }
    else {
        $dashboardProcess = Start-Process `
            -FilePath $venvPython `
            -ArgumentList @("`"$dashboardScript`"") `
            -WorkingDirectory $projectRoot `
            -PassThru `
            -WindowStyle Hidden `
            -RedirectStandardOutput $dashboardLog `
            -RedirectStandardError $dashboardErrorLog

        Wait-ForLocalPort -Port 8765 -Process $dashboardProcess -ServiceName "Dashboard"
        Wait-ForLocalDashboard -Process $dashboardProcess
    }

    Write-Host "Local demo is ready: http://127.0.0.1:8765"
    Write-Host "DynamoDB Local: http://127.0.0.1:8000"
    if ($null -ne $dynamodbProcess -or $null -ne $dashboardProcess) {
        Write-Host "Press Ctrl+C to stop services started by this script. Reused services are left running."
    }

    while ($null -ne $dynamodbProcess -or $null -ne $dashboardProcess) {
        Start-Sleep -Seconds 1
        if ($null -ne $dynamodbProcess) {
            $dynamodbProcess.Refresh()
        }
        if ($null -ne $dashboardProcess) {
            $dashboardProcess.Refresh()
        }
        if ($null -ne $dynamodbProcess -and $dynamodbProcess.HasExited) {
            throw "DynamoDB Local stopped unexpectedly. Check $dynamodbErrorLog."
        }
        if ($null -ne $dashboardProcess -and $dashboardProcess.HasExited) {
            throw "Dashboard stopped unexpectedly. Check $dashboardErrorLog."
        }
    }
}
finally {
    Stop-OwnedProcess -Process $dashboardProcess
    Stop-OwnedProcess -Process $dynamodbProcess
}
