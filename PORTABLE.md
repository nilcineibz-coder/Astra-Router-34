# Astra 34 for Windows x64

[Get the desktop ZIP](https://github.com/nilcineibz-coder/Astra-Router-34/releases/latest) · [English manual](docs/manual-en.md) · [Manual em português](docs/manual-pt-BR.md)

## Getting started

1. Download **Astra34-Windows-x64.zip** under **Assets**. Extract all files to a writable, local folder. Keep `_internal` alongside `Astra34.exe`. This portable build is unsigned. Compare the SHA-256 with the release before opening it.
2. Open **Astra34.exe**. Click **Abrir placa…** or use **Ctrl+O** and select `boards/pic-programmer/pic-programmer.dsn`. Leave the matching KiCad files beside the DSN.
3. Review the project rules and layer settings. Click **Rotear** (**Ctrl+R**). The first run may take longer while the numerical kernels initialize. Use **Export SES…** to transfer the result into a copy of the original board.
4. Check open connections, refill copper zones and run the full DRC in the original editor before fabrication.

## Primeiros passos

1. Em **Assets**, baixe **Astra34-Windows-x64.zip**. Extraia tudo em uma pasta local onde você consiga gravar arquivos. Mantenha a pasta `_internal` junto do `Astra34.exe`. O executável é distribuído sem assinatura digital. Compare o SHA-256 com o da versão publicada antes de abrir.
2. Abra **Astra34.exe**. Clique em **Abrir placa…** ou use **Ctrl+O** para abrir `boards/pic-programmer/pic-programmer.dsn`. Mantenha os arquivos do KiCad junto do DSN.
3. Revise as regras do projeto e as camadas. Clique em **Rotear** (**Ctrl+R**). O primeiro uso pode levar mais tempo enquanto o Astra prepara os cálculos. Use **Export SES…** para transferir o resultado para uma cópia da placa original.
4. Confira as ligações pendentes, refaça o preenchimento dos planos e execute o DRC completo no editor original antes de fabricar.

## Build notes

This desktop distribution runs locally on a CPU. It bundles Python, Qt and the compiled Rust core. New sessions default to Rust unless a project or environment override selects another backend. It uses the built-in SciPy triangulation path. Optional Triangle, CUDA acceleration and standalone MCP server dependencies are excluded. Geometry, speed and connection totals can differ from other builds. The interface is primarily in Portuguese. The demo design retains its original license and attribution.

To rebuild from source, use 64-bit CPython 3.12 with the Windows SDK and MSVC C++ tools available, a Rust MSVC toolchain, and the following commands in a developer PowerShell at the repository root.

```powershell
py -3.12 -m venv .venv
Get-Content requirements-build.txt | Where-Object { $_ -notmatch '^triangle==' } | Set-Content -Encoding ascii requirements-cpu.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-cpu.txt
$env:PYO3_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
cargo build --release --locked --manifest-path rust\weaveengine_core\Cargo.toml --target-dir build34
Copy-Item -LiteralPath build34\release\_core.dll -Destination weaveengine\_core.pyd
.\.venv\Scripts\python.exe -m PyInstaller Astra34.spec
```

The portable executable and runtime are in `dist/Astra34`. The published ZIP also carries the quick-start guide, manuals, demo, credits and third-party notices. The optional `--self-test path/to/board.dsn` diagnostic writes to a temporary Astra34-test log. Run it on a copy, as it performs actual routing.

Derived from [WeaveEngine](https://github.com/c28ba/WeaveEngine) under [GPL v3 or later](LICENSE). [Source for this release](https://github.com/nilcineibz-coder/Astra-Router-34/tree/v34.0.0).
