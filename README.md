# Astra Router 41.1.0 · English edition

Astra is an open-source topological PCB autorouter for **EasyEDA Pro** and **SPECCTRA DSN/SES** workflows. Use it to route a board, inspect the remaining connections and refine a verified result. The routing core runs in Rust. Python and PySide6 coordinate the search and the desktop interface.

**[Download for Windows x64](https://github.com/nilcineibz-coder/Astra-Router-34/releases/latest)** · [Operator’s manual](docs/manual-en.md) · [Installation and build instructions](PORTABLE.md) · [Manual em português](docs/manual-pt-BR.md)

![Astra 41 showing the PIC Programmer demo in the English desktop interface](docs/images/astra41-en.png)

## Try a board

1. Extract the entire Windows ZIP into a writable folder. Keep the `_internal` directory next to `Astra41.exe`. The portable build runs on a CPU without a separate Python or Rust installation. It is unsigned. Compare the ZIP with the published SHA-256 checksum before running it.
2. Open **Astra41.exe** and choose **Open board…**. Try `boards/pic-programmer/pic-programmer.dsn` or use a copy of your own project.
3. Check the design rules, layers, plane assignments and time limits in **Routing settings**. Select **Route**. The first run may take longer while the numerical routines initialize.
4. After final validation, inspect open connections. For DSN, use **Export SES…** and import the session into a copy of the matching board. For EasyEDA Pro, save a new project copy.

**Before fabrication**, refill copper planes, inspect all remaining connections and run a full design rule check in the original PCB editor. A plane outline alone cannot prove electrical contact.

## What changed in 41.1.0

The desktop controls and the main routing messages are now in English. Existing project settings retain their original keys. [Completion mode](docs/manual-en.md#completion-mode) can now target missing signal connections on eligible DSN boards as well as recover connections on native EasyEDA Pro boards.

In phased routing, open **Routing settings → Goals and phases → Completion mode**. Choose **Ask first** or **Automatically**. Each gain in validated connections resets the inactivity timer. The default is 15 minutes. The default 30-minute recovery cap is also limited by the remaining search time. Final cleanup has its own budget.

For a separate attempt on a compatible validated result, choose **Intensive recovery** (`Ctrl+Alt+R`). DSN recovery checks the source and rules, preserves existing contacts and verifies connectivity through the exported session. It excludes declared plane nets and keeps local trace neck-down disabled. Interactive copper editing remains specific to native EasyEDA Pro projects.

## How routing works

- Astra identifies disconnected copper groups on each net and reuses existing copper where the rules permit it.
- The search negotiates congested passages and tries local trace and via adjustments. Only validated improvements become saved results.
- Intensive recovery concentrates on one pending connection at a time. Final cleanup reduces bends and organizes parallel runs while preserving verified connectivity.

Our goal is to help PCB designers complete more connections under their design rules while keeping the resulting layout easy to review and edit.

## Run from source

Use the [Windows build instructions](PORTABLE.md#build-notes) through the step that copies `_core.pyd`. From the repository root, launch the desktop application and run the focused tests with the same Python environment.

```powershell
.\.venv\Scripts\python.exe main.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_dsn41_audit.py tests/test_dsn41_engine.py tests/test_dsn41_gui.py tests/test_dsn41_session.py tests/test_saturation41.py tests/test_completion_run41.py tests/test_completion_ui41.py
```

Private development projects, checkpoints and run logs are excluded. Some integration tests skip when private inputs are unavailable.

## Optional assistant integration

The standalone MCP service requires a source installation. To prepare it locally, run the following in PowerShell. The directory and script names are kept for compatibility.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp30.txt
New-Item -ItemType Directory -Force -Path '_migracao','Clientes MCP','Placas MCP','Resultados MCP'
Copy-Item -LiteralPath .\claude-astra41.example.json -Destination .\claude-astra41.json
.\.venv\Scripts\python.exe controle_mcp30.py
```

The control panel manages the local HTTP service at `127.0.0.1:18741`. See the supplementary Portuguese guides for [Live AI](docs/IA-AO-VIVO.md) and [commands and mathematical settings](GUIA_IA_ASTRA30.md). Use authorized project copies and review what your AI client sends to its provider.

## Support Astra

If Astra saved you time, you can buy the developer a coffee. Open **Donations → Copy Pix key**. In your banking app, verify the recipient and choose the amount. Donations are optional. Astra only copies the key and never initiates a payment.

## Previous versions and credits

[Model 41.0.0 in Portuguese](https://github.com/nilcineibz-coder/Astra-Router-34/releases/tag/v41.0.0) · [Model 34](https://github.com/nilcineibz-coder/Astra-Router-34/releases/tag/v34.0.0) · [Model 34 video tutorial](https://youtu.be/6-rjNdESelo)

Astra derives from [WeaveEngine 1.0.2](https://github.com/c28ba/WeaveEngine) under the [GNU GPL v3 or later](LICENSE). See the [upstream README](README-WeaveEngine.md) and [topological design notes](docs/design.md). The Cypress adaptation retains its [notice](docs/Cypress-NOTICE.txt) and [Apache 2.0 license](docs/Cypress-LICENSE.txt). The [demo boards](boards/README.md) retain their respective licenses.
