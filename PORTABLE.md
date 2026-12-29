# Astra 41 · Windows x64

[Get the desktop ZIP · Baixar o ZIP](https://github.com/nilcineibz-coder/Astra-Router-34/releases/download/v41.0.0/Astra41-Windows-x64.zip) · [SHA-256](https://github.com/nilcineibz-coder/Astra-Router-34/releases/tag/v41.0.0) · [English manual](docs/manual-en.md) · [Manual em português](docs/manual-pt-BR.md)

## Getting started

1. Download **Astra41-Windows-x64.zip**. This build is unsigned. In PowerShell, run `Get-FileHash .\Astra41-Windows-x64.zip -Algorithm SHA256` in your download folder and compare the result with **SHA256SUMS.txt** on the release page. Extract all files to a writable local folder. Keep `_internal` alongside `Astra41.exe`.
2. Open **Astra41.exe**. Click **Abrir placa…** or use **Ctrl+O** and select `boards/pic-programmer/pic-programmer.dsn`. Leave the matching KiCad files beside the DSN.
3. Review the project rules and layer settings. Click **Rotear** (**Ctrl+R**). The first run may take longer while the numerical kernels initialize. Use **Export SES…** to transfer the result into a copy of the original board.
4. Check open connections, refill copper zones and run the full DRC in the original editor before fabrication.

**EasyEDA Pro** · In phased routing, open **Metas e fases → Modo completude**. Choose **Mediante solicitação** (ask first, the default) or **Automático** (automatic). **Tempo sem novas ligações** defaults to 15 minutes and resets with each gain in validated connections. **Tempo máximo de recuperação** limits the entire recovery phase to 30 minutes by default or the remaining search time, whichever is shorter. The KiCad demo covers routing and export only.

## Primeiros passos

1. Baixe **Astra41-Windows-x64.zip**. O executável é distribuído sem assinatura digital. Na pasta de download, execute `Get-FileHash .\Astra41-Windows-x64.zip -Algorithm SHA256` no PowerShell e compare o resultado com **SHA256SUMS.txt** na página da versão. Extraia tudo em uma pasta local onde você possa gravar arquivos. Mantenha a pasta `_internal` junto do `Astra41.exe`.
2. Abra **Astra41.exe**. Clique em **Abrir placa…** ou use **Ctrl+O** para abrir `boards/pic-programmer/pic-programmer.dsn`. Mantenha os arquivos do KiCad junto do DSN.
3. Revise as regras do projeto e as camadas. Clique em **Rotear** (**Ctrl+R**). O primeiro uso pode levar mais tempo enquanto o Astra prepara os cálculos. Use **Export SES…** para transferir o resultado para uma cópia da placa original.
4. Confira as ligações pendentes, refaça o preenchimento dos planos e execute o DRC completo no editor original antes de fabricar.

**EasyEDA Pro** · No roteamento por fases, abra **Metas e fases → Modo completude**. Escolha **Mediante solicitação** (padrão) ou **Automático**. O **Tempo sem novas ligações** começa em 15 minutos e a contagem reinicia a cada aumento no total de ligações validadas. O **Tempo máximo de recuperação** vale para toda a etapa. O padrão é de 30 minutos, limitado ao tempo restante da busca. A demonstração do KiCad serve para testar roteamento e exportação.

## Build notes · Compilação

This desktop distribution runs locally on a CPU. It bundles Python, Qt and the compiled Rust core. New sessions default to Rust unless a project or environment override selects another backend. It uses the built-in SciPy triangulation path. Optional Triangle, CUDA acceleration and standalone MCP server dependencies are excluded. Geometry, speed and connection totals can differ from other builds. The interface is primarily in Portuguese. The demo design retains its original license and attribution.

A versão portátil usa CPU e inclui Python, Qt e o núcleo Rust compilado. O padrão é Rust, salvo configuração diferente no projeto ou no ambiente. A triangulação usa SciPy. O pacote deixa de fora o Triangle, a aceleração CUDA e as dependências do servidor MCP independente. Outras compilações podem gerar resultados, traçados e tempos diferentes. A interface é principalmente em português e a placa de exemplo conserva sua licença e atribuição.

To rebuild from source, use 64-bit CPython 3.12 with the Windows SDK and MSVC C++ tools available, a Rust MSVC toolchain, and the following commands in a developer PowerShell at the repository root.

Para compilar, instale o CPython 3.12 de 64 bits, o Windows SDK, as ferramentas C++ do MSVC e o Rust para MSVC. Execute os comandos a seguir no PowerShell de desenvolvedor, na raiz do repositório.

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

O executável portátil e suas dependências ficam em `dist/Astra41`. O ZIP publicado inclui ainda o guia rápido, os manuais, a demonstração, os créditos e os avisos de terceiros. O diagnóstico opcional `--self-test caminho/placa.dsn` realiza um roteamento e grava o registro em um arquivo temporário com o prefixo Astra41-test. Use uma cópia da placa.

Derived from [WeaveEngine](https://github.com/c28ba/WeaveEngine) under [GPL v3 or later](LICENSE). [Source for this release · Código desta versão](https://github.com/nilcineibz-coder/Astra-Router-34/tree/v41.0.0).
