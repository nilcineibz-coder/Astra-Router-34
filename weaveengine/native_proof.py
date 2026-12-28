"""Immutable, content-bound native connectivity checkpoints and exact publication.

The provider never treats a stale imported fill as proof. Each cache miss runs
SES import, native refill, DRC and KiCad's connectivity graph under one absolute
deadline. Only the caller decides whether an admissible partial result advances
the routing phase.
"""
from collections import OrderedDict
from dataclasses import dataclass, fields, is_dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from weaveengine.io import native_kicad as native
from weaveengine.io.atomic import write_json
from weaveengine.io.ses import write_ses


def _plain(value):
    if is_dataclass(value):
        return {field.name: _plain(getattr(value, field.name)) for field in fields(value)}
    if hasattr(value, "wkb_hex"):
        return value.wkb_hex
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_plain(item) for item in value), key=repr)
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    if isinstance(value, bytes):
        return value.hex()
    return value


def _json(value):
    return json.dumps(_plain(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _sha(value):
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    for piece in encoder.iterencode(_plain(value)):
        digest.update(piece.encode("utf-8"))
    return digest.hexdigest()


def result_signature(result):
    """Pure in-memory identity; stale proofs cannot survive candidate edits."""
    board = result.board
    return _sha(dict(outline=board.outline, pads=board.pads, obstacles=board.obstacles,
                     layers=board.layers, unrouted=board.unrouted, no_via=board.no_via,
                     margin=board.margin, pours=board.pours, mask_openings=board.mask_openings,
                     layer_constraints=board.layer_constraints, rules=board.rules, vias=result.vias,
                     polylines=result.polylines, wire_net=result.wire_net, wire_layer=result.wire_layer,
                     teardrops=result.teardrops, teardrops_in_ses=result.stats.get("teardrops_in_ses", True)))


@dataclass(frozen=True)
class NativeProof:
    identity_sha256: str
    input_sha256: str
    context_sha256: str
    result_sha256: str
    partition_items: tuple
    terminal_bindings: tuple
    admissible: bool
    complete: bool
    artifact_dir: str
    manifest: tuple
    report_json: str
    source_hashes: tuple
    kicad_version: str

    @property
    def partitions(self):
        return {net: frozenset(frozenset(group) for group in groups) for net, groups in self.partition_items}

    @property
    def total(self):
        return sum(max(0, sum(map(len, groups)) - 1) for _, groups in self.partition_items)

    @property
    def valid(self):
        return sum(sum(len(group) - 1 for group in groups) for _, groups in self.partition_items)

    @property
    def report(self):
        return json.loads(self.report_json)

    def summary(self):
        return dict(identity_sha256=self.identity_sha256, input_sha256=self.input_sha256,
                    context_sha256=self.context_sha256, result_sha256=self.result_sha256,
                    admissible=self.admissible, complete=self.complete, valid=self.valid, total=self.total,
                    artifact_dir=self.artifact_dir, kicad_version=self.kicad_version)

    def matches_result(self, result):
        return self.result_sha256 == result_signature(result)

    def matches_settings(self, settings, *, regions=None, want=None):
        """Compare the run's saved configuration without reading current sources."""
        recorded = self.report.get("proof_configuration", {})
        return (recorded.get("settings") == _plain(settings)
                and (regions is None or recorded.get("regions") == _plain(regions))
                and (want is None or recorded.get("want") == _plain(want)))


def _partitions(design, data):
    expected = {pad.pad_id: design.net_names[pad.net_id] for pad in design.board.pads
                if not pad.is_via and pad.net_id >= 0}
    if len(expected) != sum(not pad.is_via and pad.net_id >= 0 for pad in design.board.pads):
        raise ValueError("Identificadores de terminais duplicados na prova nativa")
    seen, by_net = set(), {}
    for row in data["partitions"]:
        ids = tuple(sorted(row["terminals"]))
        if not ids or len(set(ids)) != len(ids) or seen.intersection(ids):
            raise ValueError("Partição nativa vazia ou com terminais repetidos")
        if any(expected.get(pad_id) != row["net"] for pad_id in ids):
            raise ValueError("Terminal nativo ausente ou associado à rede incorreta")
        seen.update(ids)
        by_net.setdefault(design.net_ids[row["net"]], []).append(ids)
    if seen != expected.keys():
        raise ValueError("A prova nativa não inclui todos os terminais, inclusive os isolados")
    bindings = tuple(sorted((row["id"], row["uuid"], row["net"], row["name"]) for row in data["terminals"]))
    if {row[0] for row in bindings} != seen or len(bindings) != len(seen):
        raise ValueError("A identidade dos terminais não corresponde à partição nativa")
    return tuple(sorted((net, tuple(sorted(groups))) for net, groups in by_net.items())), bindings


def _physical_issues(report):
    validation = report["validation"]
    issues = [dict(category="drc", detail=row) for row in validation["errors"] if row.get("type") != "unconnected_items"]
    for category in ("checks_not_enforced", "layer_policy_violations", "manufacturing_violations", "coverage_issues"):
        issues.extend(dict(category=category, detail=row) for row in validation.get(category, [])
                      if not (category == "checks_not_enforced" and row == "unconnected_items"))
    return issues


def _verify_artifact(proof, cancel=None):
    root = Path(proof.artifact_dir)
    if not root.is_dir():
        raise ValueError("O artefato do checkpoint nativo não está mais disponível")
    for name, expected in proof.manifest:
        native._cancelled(cancel)
        path = root / name
        if not path.resolve().is_relative_to(root.resolve()) or not path.is_file() or native._hash(path) != expected:
            raise ValueError(f"O artefato nativo foi alterado: {name}")
    native._cancelled(cancel)


def publish(proof, destination_dir, *, cancel=None, deadline=None):
    """Publish identical validated bytes; never import SES or refill again."""
    cancelled = native.budget_cancel(cancel, deadline)
    native._cancelled(cancelled)
    destination = Path(destination_dir).resolve()
    if destination.exists() or not destination.parent.is_dir():
        raise ValueError("Escolha uma pasta nova, dentro de uma pasta existente, para publicar a prova nativa")
    _verify_artifact(proof, cancelled)
    stage = Path(tempfile.mkdtemp(prefix=".weaveengine-proof-publish-", dir=destination.parent))
    try:
        for name, expected in proof.manifest:
            native._cancelled(cancelled)
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(proof.artifact_dir) / name, target)
            if native._hash(target) != expected:
                raise ValueError("A cópia do artefato nativo não corresponde ao checkpoint")
        report = proof.report
        paths = {key: str(destination / Path(report[key]).name) for key in
                 ("board", "project", "ses", "report", "drc_report", "reference_dsn") if report.get(key)}
        write_json(stage / "publication.json", dict(proof=proof.summary(), paths=paths,
                   manifest=dict(proof.manifest), exact_validated_bytes=True, refill_performed=False))
        _verify_artifact(proof, cancelled)
        native._cancelled(cancelled)
        os.rename(stage, destination)
        return dict(paths, accepted=proof.complete, complete=proof.complete, admissible=proof.admissible,
                    validation=report["validation"], proof=proof.summary(), exact_validated_bytes=True)
    finally:
        if stage.exists():
            if not stage.resolve().is_relative_to(destination.parent) or not stage.name.startswith(".weaveengine-proof-publish-"):
                raise ValueError("Pasta temporária de publicação inesperada")
            shutil.rmtree(stage)


class NativeProofProvider:
    def __init__(self, design, source_pcb, settings, regions=(), tools=None, cache_dir=None, cache_size=2):
        if type(cache_size) is not int or not 1 <= cache_size <= 8:
            raise ValueError("O cache de provas nativas deve conter de 1 a 8 checkpoints")
        self.design, self.source, self.settings = design, Path(source_pcb).resolve(), settings
        self.regions, self.tools, self.cache_size = regions, native._tools(tools), cache_size
        if cache_dir is None:
            self.directory = Path(tempfile.mkdtemp(prefix="weaveengine-native-proof-"))
        else:
            parent = Path(cache_dir).resolve()
            parent.mkdir(parents=True, exist_ok=True)
            self.directory = Path(tempfile.mkdtemp(prefix="weaveengine-native-proof-", dir=parent))
        self._cache, self._pinned = OrderedDict(), set()

    def _inputs(self, result, want, cancelled):
        native._cancelled(cancelled)
        source = native._source_revision(self.source, self.design.board.native_fill_status)
        with tempfile.TemporaryDirectory(prefix="input-", dir=self.directory) as temporary:
            session = Path(temporary) / "candidate.ses"
            write_ses(self.design, result, str(session), teardrops=self.settings.teardrops_in_ses)
            session_hash = native._hash(session)
        board = result.board
        # Include source and all candidate geometry, even sub-grid movements
        # that happen to quantize into identical SES coordinates.
        value = dict(source=source, ses_sha256=session_hash, result_sha256=result_signature(result), rules=board.rules,
                     settings=self.settings, regions=native._regions(board, self.regions), want=want,
                     design=dict(name=self.design.name, units=self.design.unit, resolution=self.design.resolution,
                                 via_shapes=self.design.via_shapes, expected=native._expected(self.design)),
                     tools={name: dict(path=self.tools[name], sha256=native._hash(self.tools[name])) for name in ("python", "cli")},
                     worker_sha256=native._hash(Path(native.__file__).with_name("kicad_worker.py")))
        digest = _sha(value)
        context = _sha({name: item for name, item in value.items() if name not in ("ses_sha256", "result_sha256")})
        native._cancelled(cancelled)
        return digest, session_hash, source, context

    def validate(self, result, want, *, deadline=None, cancel=None, on_event=None):
        cancelled = native.budget_cancel(cancel, deadline)
        key, session_hash, source, context = self._inputs(result, want, cancelled)
        previous = self._cache.get(key)
        if previous is not None:
            _verify_artifact(previous, cancelled)
            self._cache.move_to_end(key)
            native._cancelled(cancelled)
            return previous
        destination = self.directory / key
        if destination.exists():
            raise ValueError("Já existe um artefato nativo não registrado para este candidato")
        try:
            report = native.export_native(self.design, result, self.source, destination, self.settings, want,
                                          self.regions, self.tools, cancel=cancelled, on_event=on_event,
                                          deadline=deadline, prove_connectivity=True)
            native._cancelled(cancelled)
            if report["ses_sha256"] != session_hash or self._inputs(result, want, cancelled)[0] != key:
                raise ValueError("O candidato mudou durante a prova nativa; resultado descartado")
            partition, bindings = _partitions(self.design, report["native_connectivity"])
            issues = _physical_issues(report)
            report["proof_physical_issues"] = issues
            configuration = _plain(dict(settings=self.settings, want=want,
                                        regions=native._regions(result.board, self.regions)))
            report["proof_configuration"] = configuration
            manifest = tuple(sorted((path.relative_to(destination).as_posix(), native._hash(path))
                                    for path in destination.rglob("*") if path.is_file()))
            identity = _sha(dict(input=key, kicad_version=report["kicad_version"], partition=partition,
                                 terminal_bindings=bindings, manifest=manifest, physical_issues=issues))
            signature = result_signature(result)
            write_json(destination / "native-proof.json", dict(identity_sha256=identity, input_sha256=key,
                       context_sha256=context, result_sha256=signature, partition_items=partition, terminal_bindings=bindings,
                       source_hashes=source, kicad_version=report["kicad_version"], artifact_hashes=dict(manifest),
                       configuration=configuration, physical_issues=issues, admissible=not issues,
                       complete=not issues and report["complete"]))
            manifest += (("native-proof.json", native._hash(destination / "native-proof.json")),)
            proof = NativeProof(identity, key, context, signature, partition, bindings, not issues,
                                not issues and report["complete"], str(destination), manifest, _json(report),
                                tuple(sorted(source.items())), report["kicad_version"])
            native._cancelled(cancelled)
            self._cache[key] = proof
            self._trim()
            native._cancelled(cancelled)
            return proof
        except BaseException:
            self._cache.pop(key, None)
            if destination.exists():
                self._remove(destination)
            raise

    def preserve(self, proof):
        """Keep a selected checkpoint across eviction and process completion."""
        if self._cache.get(proof.input_sha256) != proof:
            raise ValueError("A prova não pertence a este provedor")
        _verify_artifact(proof)
        self._pinned.add(proof.input_sha256)
        return proof

    pin = preserve

    def unpin(self, proof):
        self._pinned.discard(proof.input_sha256)
        self._trim()

    def _remove(self, directory):
        directory = Path(directory).resolve()
        if directory.parent != self.directory.resolve():
            raise ValueError("Artefato fora da pasta de cache nativo")
        shutil.rmtree(directory)

    def _trim(self):
        unpinned = [key for key in self._cache if key not in self._pinned]
        for key in unpinned[:-self.cache_size]:
            self._remove(self._cache.pop(key).artifact_dir)

    def close(self):
        """Remove unselected cache only; preserved proofs outlive this provider."""
        for key in list(self._cache):
            if key not in self._pinned:
                self._remove(self._cache.pop(key).artifact_dir)

    @staticmethod
    def publish(proof, destination_dir, **kwargs):
        return publish(proof, destination_dir, **kwargs)
