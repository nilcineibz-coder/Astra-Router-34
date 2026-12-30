# Astra 41.1.0 · English · Windows x64

[Get the desktop ZIP](https://github.com/nilcineibz-coder/Astra-Router-34/releases/download/v41.1.0/Astra41-Windows-x64-English.zip) · [SHA-256](https://github.com/nilcineibz-coder/Astra-Router-34/releases/tag/v41.1.0) · [English manual](docs/manual-en.md) · [Manual em português](docs/manual-pt-BR.md)

## Getting started

1. Download **Astra41-Windows-x64-English.zip**. This build is unsigned. In PowerShell, run `Get-FileHash .\Astra41-Windows-x64-English.zip -Algorithm SHA256` in your download folder and compare the result with **SHA256SUMS.txt** on the release page. Extract all files to a writable local folder. Keep `_internal` alongside `Astra41.exe`.
2. Open **Astra41.exe**. Click **Open board…** or use **Ctrl+O** and select `boards/pic-programmer/pic-programmer.dsn`. Leave the matching KiCad files beside the DSN.
3. Review the project rules and layer settings. Click **Route** (**Ctrl+R**). The first run may take longer while the numerical kernels initialize. Use **Export SES…** to transfer the result into a copy of the original board.
4. Check open connections, refill copper zones and run the full DRC in the original editor before fabrication.

For phased routing, use Routing settings → Goals and phases → Completion mode. Ask first prompts for confirmation. Automatically starts recovery when eligible. The default inactivity interval is 15 minutes and the default recovery cap is 30 minutes within the remaining search time. DSN recovery excludes plane nets and local trace neck-down.

## Build notes

This desktop distribution runs locally on a CPU. It bundles Python, Qt and the compiled Rust core. New sessions default to Rust unless a project or environment override selects another backend. It uses the built-in SciPy triangulation path. Optional Triangle, CUDA acceleration and standalone MCP server dependencies are excluded. Geometry, speed and connection totals can differ from other builds. The interface is in English. The demo design retains its original license and attribution.

To rebuild from source, use 64-bit CPython 3.12 with the Windows SDK and MSVC C++ tools available, a Rust MSVC toolchain, and the following commands in a developer PowerShell at the repository root.

```powershell
py -3.12 -m venv .venv
Get-Content requirements-build.txt | Where-Object { $_ -notmatch '^triangle==' } | Set-Content -Encoding ascii requirements-cpu.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-cpu.txt
$env:PYO3_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
cargo build --release --locked --manifest-path rust\weaveengine_core\Cargo.toml --target-dir build41
Copy-Item -LiteralPath build41\release\_core.dll -Destination weaveengine\_core.pyd
.\.venv\Scripts\python.exe -m PyInstaller Astra41.spec
```

The portable executable and runtime are in `dist/Astra41`. The published ZIP also carries the quick-start guide, manuals, demo, credits and third-party notices. The optional `--self-test path/to/board.dsn` diagnostic writes to a temporary Astra41-test log. Run it on a copy, as it performs actual routing.

Derived from [WeaveEngine](https://github.com/c28ba/WeaveEngine) under [GPL v3 or later](LICENSE). [Source for this release](https://github.com/nilcineibz-coder/Astra-Router-34/tree/v41.1.0).
