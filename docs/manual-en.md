# Astra Router · Model 41

**Operator’s manual** · English · [Português (Brasil)](manual-pt-BR.md) · [Windows installation](../README.md)

Astra finds paths between terminals, draws traces and vias, and checks the resulting copper. You can stop a search, resume from a validated result and make manual adjustments to EasyEDA Pro projects. This guide keeps the interface labels in their original language so you can find them on screen.

**Work on a copy of the project.** Before fabrication, open the result in the original editor, refill the copper zones and run a full design rule check (DRC) for electrical and geometric violations. A board can pass Astra’s internal DRC and still have open connections.

## Windows setup

If Astra is already installed, skip to the first routing exercise. To run from source, install 64-bit Python 3.12, Rust with Cargo, and Visual Studio Build Tools with C++ support and the Windows SDK. In a PowerShell session with the compiler tools available, run the following commands from the project root.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
$env:PYO3_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
cargo build --release --locked --manifest-path rust\weaveengine_core\Cargo.toml --target-dir build41
Copy-Item -LiteralPath .\build41\release\_core.dll -Destination .\weaveengine\_core.pyd
```

## 1. Route your first board in five steps

Use a copy of the `boards/pic-programmer` folder. The demo starts with 86 open connections on two layers. The GND message means you will need to check the copper fill for that net in KiCad.

1. After [installing Astra](../README.md), launch the application. To run from source, enter `.\.venv\Scripts\python.exe main.py` in the project root.
2. Click **Abrir placa…** (Open board, `Ctrl+O`) and select [pic-programmer.dsn](../boards/pic-programmer/pic-programmer.dsn). Keep the demo’s KiCad files in the same folder. Check the layers and import messages.
3. Under **Configuração do roteamento → Metas e fases** (Routing settings → Goals and phases), select **Busca e otimização separadas** (Separate search and optimization) and **Equilíbrio** (Balanced). For a short demo, try a 5-minute search limit, a 100% target, a 1-minute optimization limit and one worker.
4. Review **Regras** (Rules) and **DFM**, click **Salvar configuração do projeto** (Save project settings) and return to **Placa e progresso** (Board and progress). Click **Rotear** (Route, `Ctrl+R`).
5. Wait for final validation and check the valid and open connection counts. Click **Export SES…** (`Ctrl+E`) and import the session into your copy of the matching KiCad board.

![The Placa e progresso tab with the pic-programmer demo open](images/board.png)

## 2. Choose an input file

| Source | How to open | What to check |
|---|---|---|
| EasyEDA Pro | Select an `.eprj2` or `.epro2` project. If it contains several boards, select the one you want and click **Usar placa no roteador** (Use board in router). | Check the selected board, preserved copper and warnings about planes and keepouts. To reroute existing copper, remove the relevant segments from the **copy** in the original editor before importing it. |
| KiCad or another Specctra editor | Export a `.dsn` file from the editor and open it in Astra. For KiCad, keep the matching `.kicad_pcb` and `.kicad_pro` files alongside the DSN, with the same base name. | Review the detected rules and supply any missing values. This version transfers results back to KiCad through a `.ses` session. |

On **Placa e progresso**, use the mouse wheel to zoom, drag with the right button to pan and press `Ctrl+0` to fit the board. Click a pad, component or trace to inspect it. The layer checkboxes, **Outlines** and **Names** control the display. Hiding a layer leaves its routing permissions unchanged.

## 3. Configure search and finishing

Open **Configuração do roteamento** (`Ctrl+,`). Select the **Modo de roteamento** (Routing mode) before adjusting individual settings, since changing profiles can modify several options. **Máxima completude** combines strategies to complete more connections. **Menor comprimento de cobre** prioritizes shorter paths. Use the same board and limits when comparing results.

![Metas e fases on the routing settings tab](images/settings.png)

The screenshot shows a 30-minute search. For the short exercise, change this field to 5 minutes and save the project settings.

### Time and processing

In **Metas e fases**, select **Busca e otimização separadas** to use the following controls.

| Control | Effect |
|---|---|
| **Tempo máximo de busca (minutos)** | Search time in minutes. Negotiation, local recovery and other attempts to add connections share this budget. Zero disables the time target. |
| **Meta de conexões válidas (%)** | The search can move on to finishing when it reaches this percentage of valid connections. Zero disables the percentage target. Keep at least one search target active. |
| **Tempo máximo de otimização (minutos)** | Separate time budget in minutes for improving existing connections. Zero skips this phase. |
| **Processamento** | Choose one to six simultaneous variants. Start with one if memory is limited. Astra may reduce the number of workers during a run. |

Search ends when it reaches the first active target. The engine may also finish early if it runs out of alternatives. Optimization can stop when it finds no further improvements. Final verification takes additional time. For example, a 60-minute search limit and a 20-minute optimization limit do not guarantee an 80-minute run.

### Rules, layers and quality

- **Regras** and **DFM**. Check trace width, clearance, board edge clearance, via diameter and drill size. Compare the manufacturing profile with the board’s requirements. Choose **Manter regras originais** to keep the imported rules.
- **Camadas e redes** (Layers and nets). Enable **Mostrar ajustes avançados** (Show advanced settings). To reserve a layer for ground, select **Somente redes escolhidas** (Selected nets only) and choose the exact ground net name. This policy restricts new traces. The copper plane must already exist in the project. Check continuity after refilling the zones.
- **Fanout inteligente** (Smart fanout) helps traces escape from pads in dense areas. If vias compete for space, inspect the pad exits and via limits before changing the rules.
- **Roteamento** (Routing). On EasyEDA boards, **Comp-Star V2** groups connections by distance. **Reconexão dinâmica das redes** (Dynamic net reconnection) allows the search to consider other terminals on the same net. Local recovery tries to free blocked passages.
- **Campo de repulsão** (Repulsion field). Adjust weight and range to steer traces toward open corridors as they pass components. Zero weight disables both repulsion and the preference for parallel traces. With **Mostrar campo na placa** enabled, select a layer in the board view.
- **Layer and via costs.** A length cost above 1 discourages routing on a layer. Lower via cost encourages layer changes. Setting the limit to zero vias per connection prevents new vias. A high cost still allows a route where the design rules permit it.
- **Acabamento final** (Final cleanup). For EasyEDA, enable **Acabamento** (Finishing) and **Humanizar o traçado final** (Refine the final layout). See **Acabamento avançado** for bend, parallelism and via alignment settings.

Click **Salvar configuração do projeto**. The `.weaveengine.json` file sits alongside the input file and may include a board identifier in its name. Settings are locked while the router runs.

### Completion mode

Open **Configuração do roteamento → Metas e fases → Modo completude** to choose how Astra responds when the number of verified connections stops growing.

- **Mediante solicitação** (default) asks before switching. Search continues while there is work to do. Progress cancels a stale invitation. Decline or close it to skip recovery for this run. Once both the interval and general strategies have run out, Astra waits for a reply for up to 60 seconds within the remaining search budget.
- **Automático** starts individual recovery without a prompt when the trigger is met.
- **Tempo sem novas ligações** sets the time since the first eligible checkpoint or the most recent gain. The default is **15 minutes**. Choose 1 to 1,440 whole minutes and save the project settings. You can change this interval before resuming a checkpoint.
- **Tempo máximo de recuperação** defaults to **30 minutes**. Recovery uses only the remaining search budget. An ongoing check may finish later. The finishing budget stays separate.

Even one new verified connection restarts the timer. Previews and cosmetic changes do not reset it. During active negotiation, the same variant must also finish at least six rounds since the last gain.

If general strategies run out early, the panel shows a countdown. A warning appears if the selected interval equals or exceeds a positive search time limit. If the remaining budget cannot accommodate the wait and leave time for recovery, Astra moves on to finishing. A handoff requires open connections, remaining search time and an unmet target.

On a local EasyEDA phased search, Astra starts from the best accepted copper and focuses on one missing connection at a time. Each verified gain is saved as a local revision. If finishing fails validation, Astra keeps the last valid result.

Automatic handoff requires a local session with restorable checkpoints. It excludes batch studies, finish-only jobs, ignored keep-outs and mandatory external plane validation. To start recovery separately on a compatible revision, use **Recuperação intensiva** (Ctrl+Alt+R).

## 4. Monitor and interpret results

| Indicator | Meaning |
|---|---|
| **Prévia** (Preview) | Work in progress for one variant. Validation may still remove some traces. |
| **Portões acima da capacidade** (Over-full gates) | Several routes compete for passages in the triangulation. A single trace can cross many gates, so this count differs from the number of open connections. |
| **Checkpoint validado** (Validated checkpoint) | A result saved after the engine’s checks. Use this count to assess progress. |
| **Validação final** (Final validation) | Wait for completion before recording the result. Review warnings, the via count and any nets that remain open. |

Completion is the number of valid connections divided by the total considered in the run. Before comparing results, check that both runs use the same total and treat planes the same way. The original editor may count disconnected objects differently.

To investigate a run, open `WeaveEngine_execucoes` in the board’s folder. Each run has a separate folder. **eventos.jsonl** records settings, phases and errors. **rodadas.csv** helps you compare congestion, variants and progress over time.

## 5. Stop, resume or refine

| Goal | Action |
|---|---|
| Stop safely | Click **Parar** (Stop, `Ctrl+.`). In phased mode, wait for the result to be saved and the controls to become available. If no result has passed validation yet, there may be no checkpoint to resume. |
| Continue later | Reopen the same file at the same location. Review the recovered checkpoint and click **Retomar** (Resume, `Ctrl+R`). If Astra offers the rules from the previous run, accept to resume with those rules. Reconstruction can take time and Astra may repeat finishing. |
| Start over | Save a copy of the result before clicking **Iniciar do zero** (Start from scratch, `Ctrl+Shift+R`). The search uses the original board and sets aside manual edits from that session. |
| Refine the layout only | With a compatible EasyEDA checkpoint, choose **Otimizar roteamento existente** (Optimize existing routing, `Ctrl+Alt+O`). This requires phased mode, internal plane validation, finishing and layout refinement enabled, and a positive optimization time limit. |

On Windows, automatic checkpoints are stored in `%LOCALAPPDATA%\WeaveEngine\checkpoints`. Changing the source or rules may prevent a resume. The settings file and checkpoint serve different purposes. Export the board or session to share your result.

## 6. Edit traces manually in EasyEDA Pro projects

Open **Controle manual** (Manual control, `Ctrl+M`). During a phased search, **Pausar e editar** (Pause and edit) requests a stop and waits for a validated checkpoint. The editor works on a draft.

| Operation | How to perform it |
|---|---|
| Draw | Press `T` and click a pad with an open connection. A green circle marks it when guides are visible. Click to commit each segment. Press `B` to flip the bend and `Esc` to finish while keeping committed segments. |
| Change layers | While drawing, press `V` or right-click. Select the destination layer to propose a via. |
| Select and move | Press `M` and drag a segment. Drag from empty space to select segments fully inside the rectangle. Use `Ctrl` + click to add or remove items. Check the active layer when traces overlap. |
| Adjust points | Double-click to insert a point. Drag white points. Use `Ctrl` + click to fix or release a point. Red points are fixed and blue points are protected. Press `L` to lock or unlock the entire trace. |
| Shape traces | Try **45° / 90°**, **Livre** (Free) or **Inteligente** (Smart). The **Empurrão** (Shove) limit includes the trace being moved and goes up to five traces. Press `R` to rebuild the section between fixed points. |
| Delete or undo | `Delete` removes the selected editable segment or simplifies a selected point. Breaking a connection can reopen it. Use `Ctrl+Z` to undo and `Ctrl+Y` to redo. |

Use **Verificar DRC** (Run DRC) and check connectivity. **Aplicar** validates and applies edits. **Cancelar** discards the draft. Applied edits are saved separately and take priority when reopening the project. Save a project copy as well.

To route the remaining connections after editing, select **Continuar automático** (Continue automatically). Astra creates a new copy with **all current copper fixed** and rebuilds the map. Return to the previous board if you need to move those traces again.

## 7. Save and verify in the original editor

- **EasyEDA Pro** — Choose **Salvar resultado EasyEDA…** (Save EasyEDA result, `Ctrl+E`) and pick a new name. Astra suggests `.parcial` or `.roteada` before the extension. Open the copy in EasyEDA Pro.
- **Specctra DSN** — Choose **Export SES…** (`Ctrl+E`) and import the `.ses` file into the board that produced the DSN. For a partially routed board, the suggested name ends in `.parcial.ses`.
- **Image** — Use **Export SVG…** for visual inspection or documentation. An SVG contains no editable routing session.

In the original editor, refill the copper zones and run the full DRC. Check open connections, clearances, vias, plane continuity, component spacing and any trace length or differential pair requirements. Correct the issues and verify the result again before fabrication.

## 8. Live AI and donations

**IA ao vivo** (Live AI) lets you inspect the latest local checkpoint or follow an AI session. To connect OpenCode, open an EasyEDA board with a validated checkpoint and choose **Conectar ao OpenCode** (Connect to OpenCode). Select a dedicated workspace. The assistant works on a copy, and the configured provider may receive data the assistant reads. See [Live AI](IA-AO-VIVO.md) and the [command guide](../GUIA_IA_ASTRA30.md), both in Portuguese.

**Doações** (Donations) offers a way to support the project voluntarily. **Copiar chave Pix** copies the Pix key to the clipboard. Choose the amount and verify the recipient in your banking app. Astra is free to use.

## 9. Troubleshooting

| Symptom | What to check |
|---|---|
| **Rotear** does not start | Return to **Placa e progresso**, check which board is open and resolve any settings warnings. If a compiled kernel warning appears, review the [installation steps](../README.md). |
| The preview changes but the checkpoint stays the same | Review recent rounds and candidate rejections in the log. Look for recurring conflicts, blocked pad exits or layer restrictions. Compare one change at a time. |
| **Retomar** or **Otimizar** is unavailable | Check the input file, rules and checkpoint type. Manual edits use **Continuar automático**. Standalone optimization requires a resumable EasyEDA result. |
| Memory runs low | Stop and save the result, reduce **Processamento** and check available disk space before resuming. |
| The CAD editor reports additional errors | Verify that you opened the correct copy and refilled the zones. Compare the rules and units with the source. Resolve errors in the editor before fabrication. |

The screenshots show [pic-programmer by the KiCad developers](../boards/README.md), adapted for demonstration and distributed under [CC BY-SA 4.0](../boards/LICENSES/CC-BY-SA-4.0.txt).
