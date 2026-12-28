"""What the routing holds in memory, by part: for finding what grows.

Sizes of NumPy buffers are exact (``nbytes``). Python containers are measured
on a sample of their items and scaled, so a probe stays cheap on large boards.
Only measures; changes nothing.
"""
import os
import random
import sys
import time

from weaveengine.resources import process_bytes, tree_bytes

MIB = 1024 * 1024


def _deep(obj, budget=2000):
    """Approximate size of a container and what it holds (bounded walk)."""
    seen, todo, total = set(), [obj], 0
    while todo and budget > 0:
        o = todo.pop()
        if id(o) in seen:
            continue
        seen.add(id(o))
        budget -= 1
        nbytes = getattr(o, "nbytes", None)
        if isinstance(nbytes, int) and not isinstance(o, (list, tuple, dict)):
            total += nbytes + sys.getsizeof(o)
            continue
        total += sys.getsizeof(o)
        if isinstance(o, dict):
            todo.extend(o.keys())
            todo.extend(o.values())
        elif isinstance(o, (list, tuple, set, frozenset)):
            todo.extend(o)
        elif hasattr(o, "__dict__"):
            todo.extend(vars(o).values())
        elif hasattr(o, "__slots__"):
            todo.extend(getattr(o, a, None) for a in o.__slots__)
    return total


def _sampled(container, sample=200):
    """Size of a list or dict from a sample of its items, scaled to all of them."""
    if not container:
        return sys.getsizeof(container)
    items = list(container.items()) if isinstance(container, dict) else container if isinstance(container, list) else list(container)
    n = len(items)
    chosen = items if n <= sample else random.Random(0).sample(items, sample)
    each = sum(_deep(item, 400) for item in chosen) / len(chosen)
    return int(sys.getsizeof(container) + each * n)


def _arrays(obj):
    return sum(v.nbytes for v in vars(obj).values() if hasattr(v, "nbytes") and hasattr(v, "dtype"))


def layer_report(layer):
    pmap, state = layer.pmap, layer.state
    lists = sum(_sampled(getattr(pmap, name)) for name in
                ("tri_v_list", "tri_e_list", "edge_v_list", "edge_t_list", "edge_mid_list", "edge_len_list",
                 "edge_cap_list", "edge_kind_list", "edge_owner_list", "v_obs_list", "vxy", "tri_cen")
                if isinstance(getattr(pmap, name, None), list))
    tables = pmap.__dict__.get("_kernel_tables")
    extra = 0
    native = getattr(state, "_topology", None)
    if native is None:
        gates, corners, paths = (_sampled(rows) for rows in (state.gate_order, state.corner_cnt, state.wire_path))
    else:
        gates, corners, paths, extra = native.payload_bytes()
    from weaveengine.cold import MapJournal

    journal = pmap.__dict__.get("_site_log", ())
    on_disk = isinstance(journal, MapJournal)
    return {
        "camada": layer.name,
        "arestas": int(pmap.num_edges), "triangulos": int(pmap.num_triangles),
        "mapa_arrays_mib": round(_arrays(pmap) / MIB, 1),
        "mapa_listas_python_mib": round(lists / MIB, 1),
        "tabelas_busca_mib": round((getattr(tables, "nbytes", 0) + getattr(getattr(tables, "reach", None), "nbytes", 0)) / MIB, 1),
        "historico_mapa_entradas": len(journal),
        "historico_mapa_mib": round((sys.getsizeof(journal) if on_disk else _sampled(journal)) / MIB, 1),
        "indice_mapa_bytes": len(journal) * 8 if on_disk else 0,
        "precos_mib": round(state.hist.nbytes / MIB, 2),
        "cache_geometria_mib": round(_sampled(state.__dict__.get("_relaxed", (None, {}))[1]) / MIB, 2),
        "historico_local_mib": round(_sampled(state.__dict__.get("_journal", ())) / MIB, 1),
        "net_ids_retidos": len(state.net),
        "passo_slots": int(getattr(tables, "storage_stride", 0) or 0),
        "estado_arrays_mib": round((_arrays(state) + extra) / MIB, 1),
        "estado_gate_order_mib": round(gates / MIB, 1),
        "estado_corner_cnt_mib": round(corners / MIB, 1),
        "estado_wire_path_mib": round(paths / MIB, 1),
        "caminhos_layer_paths_mib": round(_sampled(getattr(layer, "paths", {}) or {}) / MIB, 1),
    }


def report(ctx, phase=""):
    started = time.perf_counter()
    from weaveengine import cold
    from weaveengine.allocator_probe import allocator_report

    cands = getattr(ctx, "probe_cands", None)
    out = {
        "type": "memory_probe",
        "phase": phase,
        "variant": getattr(ctx, "variant", None),
        "processo_mib": round(process_bytes() / MIB, 1),
        "alocador_python": allocator_report(),
        "ligacoes": len(getattr(ctx, "conns", {}) or {}),
        "ligacoes_roteadas": sum(1 for c in ctx.conns.values() if getattr(c, "routed", False)),
        "candidatos_mib": round(_sampled(cands) / MIB, 1) if cands else 0.0,
        "camadas": [layer_report(layer) for layer in ctx.layers],
    }
    if cold.directory():
        disk = cold.disk_report()
        out.update(pid=os.getpid(), working_set_mib=round(tree_bytes(physical=True)[0] / MIB, 1),
                   disco_bytes=disk, gravados_bytes=cold.write_report(disk))
        archives = {layer.pmap.__dict__["_site_log"].archive for layer in ctx.layers
                    if isinstance(layer.pmap.__dict__.get("_site_log"), cold.MapJournal)}
        out["diario_variante_bytes"] = sum(archive.position for archive in archives)
    if getattr(ctx, "layers", None):
        pmap = ctx.layers[0].pmap
        pool = getattr(pmap, "_search_buffers", None)
        if pool is not None:
            out["astar_buffers"] = pool.stats()
        out["maiores_mapa_camada0_mib"] = biggest(pmap, 12)
        if getattr(pmap, "free_space", None) is not None:
            out["maiores_espaco_livre_camada0_mib"] = biggest(pmap.free_space, 6)
    out["maiores_contexto_mib"] = biggest(ctx, 10)
    out["maiores_placa_mib"] = biggest(ctx.board, 8)
    out["custo_medicao_s"] = round(time.perf_counter() - started, 3)
    return out


def tree_report():
    total, count = tree_bytes()
    return {"arvore_mib": round(total / MIB, 1), "processos": count}


def _shape_bytes(g):
    """Approximate memory of a Shapely geometry: its coordinates plus GEOS overhead per part."""
    import shapely
    try:
        coords = int(shapely.get_num_coordinates(g))
        parts = int(shapely.get_num_geometries(g)) if hasattr(g, "geoms") else 1
        return coords * 24 + parts * 400
    except Exception:
        return 0


def size_any(obj, budget=3000):
    """Bytes of an object and what it reaches: NumPy exact, Shapely approximate,
    containers sampled. Bounded, so it stays cheap on large boards."""
    try:
        import shapely
        Geometry = shapely.Geometry
    except Exception:
        Geometry = ()
    seen, todo, total = set(), [(obj, 1.0)], 0.0
    while todo and budget > 0:
        o, weight = todo.pop()
        if o is None or id(o) in seen:
            continue
        seen.add(id(o))
        budget -= 1
        if Geometry and isinstance(o, Geometry):
            total += weight * _shape_bytes(o)
            continue
        nbytes = getattr(o, "nbytes", None)
        if isinstance(nbytes, int) and hasattr(o, "dtype"):
            total += weight * (nbytes + 112)
            continue
        total += weight * sys.getsizeof(o)
        items = None
        if isinstance(o, dict):
            items = list(o.items())
        elif isinstance(o, (list, tuple, set, frozenset)):
            items = list(o)
        elif hasattr(o, "__dict__") and not isinstance(o, type):
            items = list(vars(o).values())
        if items:
            n = len(items)
            if n > 60:
                chosen = random.Random(1).sample(items, 60)
                w = weight * n / 60
            else:
                chosen, w = items, weight
            todo.extend((x, w) for x in chosen)
    return int(total)


def biggest(obj, top=8):
    """The largest attributes of an object, in MiB."""
    attrs = vars(obj) if hasattr(obj, "__dict__") else {}
    sizes = sorted(((size_any(v), k) for k, v in attrs.items()), reverse=True)[:top]
    return {k: round(b / MIB, 1) for b, k in sizes}
