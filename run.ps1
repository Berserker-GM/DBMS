<#
.SYNOPSIS
    Task runner for the Wildfire Early-Warning project (Windows replacement for a Makefile).

.EXAMPLE
    .\run.ps1 setup      # create .venv and install requirements
.EXAMPLE
    .\run.ps1 pg-init    # one-time: create a project-local PostgreSQL 18 server in .pgdata (port 5433)
.EXAMPLE
    .\run.ps1 pg-start   # start the project server (also: pg-stop, pg-status)
.EXAMPLE
    .\run.ps1 db-reset   # rebuild the 'wildfire' database (schema + seed)
.EXAMPLE
    .\run.ps1 test       # run pytest (rebuilds 'wildfire_test' automatically)
.EXAMPLE
    .\run.ps1 check-db   # show which PostgreSQL server the settings point at
.EXAMPLE
    .\run.ps1 api        # serve the API and dashboard on http://127.0.0.1:8000 (Ctrl+C to stop)
.EXAMPLE
    .\run.ps1 sim fire --zone "Pine Ridge" --demo   # run the simulator (scenario first, then options)
.EXAMPLE
    .\run.ps1 psql      # open psql on the 'wildfire' database (password taken from .env, never shown)
.EXAMPLE
    .\run.ps1 psql -c "UPDATE sensor_node SET status = 'maintenance' WHERE code = 'N-03'"
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('help', 'setup', 'pg-init', 'pg-start', 'pg-stop', 'pg-status', 'db-reset', 'test', 'check-db', 'api', 'sim', 'psql')]
    [string]$Task = 'help',

    [Parameter(Position = 1, ValueFromRemainingArguments = $true)]
    [string[]]$Rest
)

$ErrorActionPreference = 'Stop'
Set-Location -Path $PSScriptRoot
$Python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

# Project-local server: no admin rights, no Windows service, runs as the current user.
$PgBin   = if ($env:PG_BIN) { $env:PG_BIN } else { 'C:\Program Files\PostgreSQL\18\bin' }
$PgData  = Join-Path $PSScriptRoot '.pgdata'
$PgLog   = Join-Path $PSScriptRoot 'pg.log'
$PgPort  = 5433

function Assert-Venv {
    if (-not (Test-Path $Python)) { throw "No .venv found. Run '.\run.ps1 setup' first." }
}

function Assert-PgBin {
    if (-not (Test-Path (Join-Path $PgBin 'pg_ctl.exe'))) {
        throw "PostgreSQL 18 programs not found in '$PgBin'. Install PostgreSQL 18 or set PG_BIN."
    }
}

function Import-DotEnv {
    # Load KEY=VALUE lines from .env into this process (real environment variables win).
    $path = Join-Path $PSScriptRoot '.env'
    if (-not (Test-Path $path)) { throw "No .env found. Run '.\run.ps1 setup' and '.\run.ps1 pg-init' first." }
    foreach ($line in Get-Content $path) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$' -and -not (Test-Path "env:$($Matches[1])")) {
            Set-Item -Path "env:$($Matches[1])" -Value $Matches[2]
        }
    }
}

function Set-EnvValue([string]$Key, [string]$Value) {
    # Replace KEY=... in .env (or append it) without echoing the value.
    $path = Join-Path $PSScriptRoot '.env'
    if (-not (Test-Path $path)) { Copy-Item (Join-Path $PSScriptRoot '.env.example') $path }
    $lines = @(Get-Content $path)
    $found = $false
    $lines = $lines | ForEach-Object {
        if ($_ -match "^$Key=") { $found = $true; "$Key=$Value" } else { $_ }
    }
    if (-not $found) { $lines += "$Key=$Value" }
    Set-Content -Path $path -Value $lines -Encoding ascii
}

switch ($Task) {
    'help' {
        Get-Help $PSCommandPath -Examples
    }
    'setup' {
        if (-not (Test-Path $Python)) { python -m venv .venv }
        & $Python -m pip install --upgrade pip
        & $Python -m pip install -r requirements.txt
        if (-not (Test-Path '.env')) {
            Copy-Item '.env.example' '.env'
            Write-Host "Created .env from .env.example." -ForegroundColor Yellow
        }
    }
    'pg-init' {
        Assert-PgBin
        if (Test-Path (Join-Path $PgData 'PG_VERSION')) { throw "$PgData already holds a server. Delete the folder first to start over." }
        # Random test password for this local dev server only; written to .env, never printed.
        $chars = [char[]]'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'
        $bytes = New-Object byte[] 24
        [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        $password = -join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })
        $pwFile = [System.IO.Path]::GetTempFileName()
        try {
            Set-Content -Path $pwFile -Value $password -NoNewline -Encoding ascii
            & (Join-Path $PgBin 'initdb.exe') -D $PgData -U postgres --pwfile=$pwFile `
                --auth=scram-sha-256 --encoding=UTF8 --locale=C
            if ($LASTEXITCODE -ne 0) { throw "initdb failed" }
        } finally {
            Remove-Item $pwFile -Force -ErrorAction SilentlyContinue
        }
        # Only this computer may connect, on a port that does not clash with the installed service.
        Add-Content -Path (Join-Path $PgData 'postgresql.conf') -Encoding ascii -Value @(
            '', '# --- wildfire project settings ---',
            "port = $PgPort",
            "listen_addresses = 'localhost'"
        )
        Set-EnvValue 'PGHOST' 'localhost'
        Set-EnvValue 'PGPORT' "$PgPort"
        Set-EnvValue 'PGUSER' 'postgres'
        Set-EnvValue 'PGPASSWORD' $password
        Write-Host "Created project server in .pgdata (port $PgPort). Password saved to .env. Next: .\run.ps1 pg-start" -ForegroundColor Green
    }
    'pg-start' {
        Assert-PgBin
        # Launched via Start-Process so the server does not inherit this console's
        # output handles (otherwise the shell waits on them forever on Windows).
        $proc = Start-Process -FilePath (Join-Path $PgBin 'pg_ctl.exe') -WindowStyle Hidden -PassThru `
            -ArgumentList @('-D', "`"$PgData`"", '-l', "`"$PgLog`"", '-w', 'start')
        $proc.WaitForExit()
        & (Join-Path $PgBin 'pg_ctl.exe') -D $PgData status
    }
    'pg-stop' {
        Assert-PgBin
        & (Join-Path $PgBin 'pg_ctl.exe') -D $PgData -w stop -m fast
    }
    'pg-status' {
        Assert-PgBin
        & (Join-Path $PgBin 'pg_ctl.exe') -D $PgData status
    }
    'db-reset' {
        Assert-Venv
        & $Python db\manage.py reset @Rest
    }
    'test' {
        Assert-Venv
        & $Python -m pytest @Rest
    }
    'api' {
        Assert-Venv
        & $Python -m api
    }
    'sim' {
        Assert-Venv
        if (-not $Rest -or $Rest[0].StartsWith('-')) { throw "Usage: .\run.ps1 sim <normal|heatwave|fire|faulty> [options]" }
        $scenario, $options = $Rest[0], @($Rest | Select-Object -Skip 1)
        & $Python simulator\simulate.py --scenario $scenario @options
    }
    'psql' {
        Assert-PgBin
        Import-DotEnv
        $db = if ($env:WILDFIRE_DB) { $env:WILDFIRE_DB } else { 'wildfire' }
        & (Join-Path $PgBin 'psql.exe') -d $db @Rest
    }
    'check-db' {
        Assert-Venv
        & $Python -c "import sys; sys.path.insert(0,'db'); import manage, psycopg; manage.load_env(); c=psycopg.connect(manage.conninfo('postgres')); print(c.execute('select version()').fetchone()[0]); print('port', c.info.port)"
    }
}
exit $LASTEXITCODE
