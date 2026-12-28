"""Medicao de base do WeaveEngine (Etapa 0).

Uso (na raiz de WeaveEngine_dev):
    python tools/baseline.py <placa .eprj2|.dsn> <rotulo> [--busca MIN] [--otim MIN] [--settings JSON]

Grava em _medicoes/<rotulo>/:
    eventos.jsonl  - cada evento do motor com o instante (s) em que chegou
    fases.json     - duracao de cada fase reportada pelo motor
    memoria.json   - pico de RAM da arvore de processos (psutil), amostrado a cada 0,5 s
    stats.json     - estatisticas finais do resultado
    folgas.json    - histograma de folgas reais (ponderado por comprimento de trilha)
    resumo.txt     - resumo legivel
"""
import argparse
import json
import math
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BANDS = [("Bom", 0.20, 9e9), ("Bom-", 0.15, 0.20), ("Intermediario", 0.125, 0.15),
         ("Razoavel", 0.10, 0.125), ("Abaixo do piso", -1.0, 0.10)]


def _small(value, depth=0):
    """Only scalars and short structures go to the log (snapshots carry whole routings)."""
    if isinstance(value, (int, float, str, bool)) or value is None:
        return value
    if depth > 2:
        return f"<{type(value).__name__}>"
    if isinstance(value, dict):
        return {str(k): _small(v, depth + 1) for k, v in list(value.items())[:40]
                if k not in ("wires", "design", "result", "open", "vias", "board")}
    if isinstance(value, (list, tuple)):
        return [_small(v, depth + 1) for v in value[:20]] if len(value) <= 20 else f"<{len(value)} itens>"
    return f"<{type(value).__name__}>"


def _win_tree_memory(root_pid):
    """(sum private bytes, sum working set, process count, per-process private) of the
    process tree under root_pid, read with the Windows API (no psutil needed)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_char * 260)]

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                          "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                                          "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]

    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.OpenProcess.restype = wintypes.HANDLE
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    children = {}
    entry = PE()
    entry.dwSize = ctypes.sizeof(PE)
    ok = k32.Process32First(snap, ctypes.byref(entry))
    while ok:
        children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
        ok = k32.Process32Next(snap, ctypes.byref(entry))
    k32.CloseHandle(snap)
    tree, todo = [], [root_pid]
    while todo:
        pid = todo.pop()
        tree.append(pid)
        todo.extend(c for c in children.get(pid, []) if c not in tree)
    private = ws = 0
    each = {}
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    for pid in tree:
        h = k32.OpenProcess(0x1000 | 0x0010, False, pid)
        if not h:
            continue
        c = PMC()
        c.cb = ctypes.sizeof(PMC)
        if psapi.GetProcessMemoryInfo(h, ctypes.byref(c), c.cb):
            private += c.PrivateUsage
            ws += c.WorkingSetSize
            each[pid] = c.PrivateUsage
        k32.CloseHandle(h)
    return private, ws, len(tree), each


class Sampler(threading.Thread):
    """Real memory of this process and every process it starts, every 0,5 s."""
    def __init__(self):
        super().__init__(daemon=True)
        self.peak = 0          # sum of private bytes (commit) of the tree
        self.peak_ws = 0       # sum of working sets
        self.peak_procs = 0
        self.peak_each = {}
        self.samples = []      # (t, private MiB, working set MiB, processes)
        self.running = True
        self.t0 = time.monotonic()
        self.error = None

    def run(self):
        if os.name != "nt":
            return
        while self.running:
            try:
                private, ws, count, each = _win_tree_memory(os.getpid())
                self.peak = max(self.peak, private)
                self.peak_ws = max(self.peak_ws, ws)
                self.peak_procs = max(self.peak_procs, count)
                for pid, v in each.items():
                    self.peak_each[pid] = max(self.peak_each.get(pid, 0), v)
                self.samples.append((round(time.monotonic() - self.t0, 1), private >> 20, ws >> 20, count))
            except Exception as e:  # never break the measurement
                self.error = repr(e)
            time.sleep(0.5)


def open_board(path):
    path = str(path)
    if path.lower().endswith((".eprj2", ".epro2", ".eprj")):
        from weaveengine.io.easyeda_project import read_project
        from weaveengine.io.easyeda_routing import ProjectBoard
        head, inspections = read_project(path)
        if len(inspections) != 1:
            print("placas no projeto:", [i.title for i in inspections])
        chosen = inspections[0]
        return ProjectBoard.select(path, chosen.uid, head), chosen.title
    return path, Path(path).stem


def clearance_histogram(result):
    """Length-weighted histogram of the edge-to-edge clearance of each trace segment
    to the nearest copper of another net on the same layer (traces, pads, vias, fixed copper)."""
    from shapely import STRtree
    from shapely.geometry import LineString
    board = result.board
    rules = board.rules
    totals = {name: 0.0 for name, _, _ in BANDS}
    worst = []
    for layer in range(len(board.layers)):
        shapes, nets = [], []
        wires = [(w, pts) for w, pts in result.polylines.items() if result.wire_layer.get(w) == layer and len(pts) > 1]
        for w, pts in wires:
            width = rules.drawn(result.wire_net[w])
            shapes.append(LineString(pts).buffer(width / 2.0, cap_style="round"))
            nets.append(result.wire_net[w])
        for p in list(board.pads) + list(result.vias):
            if p.on(layer):
                shapes.append(p.shape)
                nets.append(p.net_id)
        for o in board.obstacles:
            if o.on(layer):
                shapes.append(o.shape)
                nets.append(o.net_id)
        if not shapes:
            continue
        tree = STRtree(shapes)
        for w, pts in wires:
            net = result.wire_net[w]
            half = rules.drawn(net) / 2.0
            for a, b in zip(pts, pts[1:]):
                seg = LineString([a, b])
                length = seg.length
                if length <= 1e-9:
                    continue
                near = tree.query(seg.buffer(half + 0.25))
                gap = 1.0
                for i in near:
                    if nets[i] == net and net >= 0:
                        continue
                    gap = min(gap, seg.distance(shapes[i]) - half)
                for name, lo, hi in BANDS:
                    if lo <= gap < hi:
                        totals[name] += length
                        break
                if gap < 0.125:
                    worst.append((round(gap, 4), layer, [round(v, 3) for v in a]))
    total = sum(totals.values()) or 1.0
    worst.sort()
    return {"comprimento_mm": {k: round(v, 2) for k, v in totals.items()},
            "percentual": {k: round(100 * v / total, 2) for k, v in totals.items()},
            "piores_pontos": worst[:50]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("board")
    ap.add_argument("label")
    ap.add_argument("--busca", type=float, default=10.0, help="minutos de busca")
    ap.add_argument("--otim", type=float, default=1.0, help="minutos de otimizacao")
    ap.add_argument("--settings", default="", help="arquivo .weaveengine.json")
    args = ap.parse_args()

    out = ROOT / "_medicoes" / args.label
    out.mkdir(parents=True, exist_ok=True)
    from weaveengine.settings import Settings
    from weaveengine.session import route_design
    from weaveengine import accel

    settings = Settings.load(args.settings) if args.settings else Settings()
    settings.search_time_limit = args.busca
    settings.optimization_time_limit = args.otim

    t_compile = time.perf_counter()
    status = accel.check()
    t_compile = time.perf_counter() - t_compile

    path, title = open_board(args.board)
    t0 = time.monotonic()
    log = open(out / "eventos.jsonl", "w", encoding="utf-8")
    phases = []  # (t, phase text)

    def events(message):
        t = round(time.monotonic() - t0, 3)
        kind = message.get("type")
        entry = {"t": t, "type": kind, **_small({k: v for k, v in message.items() if k != "type"})}
        log.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        label = message.get("phase") or message.get("stage") or (message.get("text") if kind == "note" else None)
        if kind in ("progress", "execution") and label:
            if not phases or phases[-1][1] != label:
                phases.append((t, str(label)))

    sampler = Sampler()
    sampler.start()
    error = None
    result = None
    try:
        result, design, want = route_design(path, settings, events=events)
    except BaseException as e:  # keep the measurement
        import traceback
        error = f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
    total = time.monotonic() - t0
    sampler.running = False
    sampler.join(2)
    log.close()

    durations = []
    for i, (t, name) in enumerate(phases):
        end = phases[i + 1][0] if i + 1 < len(phases) else total
        durations.append({"fase": name, "inicio_s": t, "duracao_s": round(end - t, 3)})
    agg = {}
    for d in durations:
        key = d["fase"].split(" (")[0][:60]
        agg[key] = round(agg.get(key, 0) + d["duracao_s"], 3)
    (out / "fases.json").write_text(json.dumps({"sequencia": durations, "por_fase": agg}, indent=1, ensure_ascii=False), encoding="utf-8")
    # Engine estimates, from its own resource events, beside the real memory at that moment.
    compare = []
    probes = []
    real = sampler.samples
    for line in open(out / "eventos.jsonl", encoding="utf-8"):
        e = json.loads(line)
        if e.get("type") in ("memory_probe", "memory_tree"):
            probes.append(e)
    for line in open(out / "eventos.jsonl", encoding="utf-8"):
        e = json.loads(line)
        if e.get("type") != "resources":
            continue
        t = e["t"]
        near = [s for s in real if abs(s[0] - t) <= 1.0]
        later = [s[1] for s in real if t <= s[0] <= t + 30]
        compare.append({"t": t, "tipo": e.get("kind"), "trabalhadores": e.get("effective_workers"),
                        "estimativa_pico_mib": (e.get("estimated_total_peak_bytes") or 0) >> 20,
                        "minimo_exigido_mib": (e.get("minimum_required_bytes") or 0) >> 20,
                        "orcamento_mib": (e.get("budget_bytes") or 0) >> 20,
                        "real_agora_mib": near[0][1] if near else None,
                        "real_max_30s_seguintes_mib": max(later) if later else None})
    (out / "memoria.json").write_text(json.dumps({"pico_privado_mib": sampler.peak >> 20,
                                                  "pico_working_set_mib": sampler.peak_ws >> 20,
                                                  "max_processos": sampler.peak_procs,
                                                  "pico_por_processo_mib": {str(k): v >> 20 for k, v in sampler.peak_each.items()},
                                                  "erro_amostragem": sampler.error,
                                                  "estimativa_vs_real": compare,
                                                  "sondas_motor": probes,
                                                  "amostras": sampler.samples}, indent=1, ensure_ascii=False), encoding="utf-8")
    stats = result.stats if result is not None else {}
    (out / "stats.json").write_text(json.dumps(stats, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    hist = None
    if result is not None:
        try:
            hist = clearance_histogram(result)
        except Exception as e:
            hist = {"erro": repr(e)}
        (out / "folgas.json").write_text(json.dumps(hist, indent=1, ensure_ascii=False), encoding="utf-8")

    lines = [f"placa: {title} ({args.board})",
             f"kernels compilados: {status.compiled} ({status.message}); checagem {t_compile:.1f} s",
             f"tempo total: {total:.1f} s | busca {args.busca} min | otimizacao {args.otim} min",
             f"RAM real pico (arvore): privada {sampler.peak >> 20} MiB, working set {sampler.peak_ws >> 20} MiB | processos max: {sampler.peak_procs}",
             f"cpus: {os.cpu_count()}"]
    if error:
        lines.append("ERRO: " + error)
    for key in ("routed", "connections", "completion", "vias", "length", "length_ratio", "ripup_rounds",
                "time_route", "time_total", "final_accepted", "final_drc_ok"):
        if key in stats:
            lines.append(f"{key}: {stats[key]}")
    res = stats.get("resources") or {}
    for d in (res.get("decisions") or [])[:12]:
        lines.append("recurso: " + json.dumps(_small(d), ensure_ascii=False, default=str))
    lines.append("fases (s): " + json.dumps(agg, ensure_ascii=False))
    if hist:
        lines.append("folgas (% do comprimento): " + json.dumps(hist.get("percentual", hist), ensure_ascii=False))
    (out / "resumo.txt").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
