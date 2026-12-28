param([switch] $Prepare)
$ErrorActionPreference='Stop'
$sdk="$HOME\AppData\Local\WeaveEngine\sdk\10.0.26100.9457\c"
$ms='C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Tools\MSVC\14.51.36231'
$env:LIB="$sdk\um\x64;$sdk\ucrt\x64;$ms\lib\x64"
$env:Path="$ms\bin\Hostx86\x64;$env:Path"
$env:PYO3_PYTHON=Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if(!(Test-Path -LiteralPath $env:PYO3_PYTHON)){$env:PYO3_PYTHON='D:\Astra - Modelo 34\.venv\Scripts\python.exe'}
$env:CARGO_TARGET_DIR=Join-Path $PSScriptRoot 'build34'
Push-Location -LiteralPath "$PSScriptRoot\rust\weaveengine_core"
try {
    if(!$Prepare){
        cargo test --offline --release --locked *> "$PSScriptRoot\rust34.log"
        if($LASTEXITCODE){Get-Content "$PSScriptRoot\rust34.log" -Tail 36;throw 'Testes Rust falharam'}
        Get-Content "$PSScriptRoot\rust34.log" -Tail 4
    }
    cargo build --release --offline --locked
    if($LASTEXITCODE){throw 'Falha na compilação'}
    if(!$Prepare){
        $target=Join-Path $PSScriptRoot "weaveengine\_core.pyd"
        $file=Join-Path $env:CARGO_TARGET_DIR "release\_core.dll"
        if(!(Test-Path -LiteralPath $target) -or (Get-FileHash $file).Hash -ne (Get-FileHash $target).Hash){
            $new=$target+".replacement"
            Copy-Item -LiteralPath $file -Destination $new
            if(Test-Path -LiteralPath $target){
                Rename-Item -LiteralPath $target -NewName ("previous-"+[guid]::NewGuid().ToString()+".pyd.bak")
            }
            Rename-Item -LiteralPath $new -NewName "_core.pyd"
        }
    }
} finally { Pop-Location }
