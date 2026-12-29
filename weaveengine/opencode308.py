"""Local OpenCode v2 runtime API. No global config, prompt, port or provider call.

The GUI shares an immutable catalog copy. The CLI talks to its own installed
service, and OpenCode starts the existing isolated Astra stdio MCP server.
A link is confirmed only when both the project status and 33 live channel
agree. All blocking calls must be made away from the Qt thread.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
from urllib.parse import quote, urlsplit

from weaveengine.live_feed30 import ROOT, channels


class LinkError(RuntimeError):
    pass


def cli_path():
    # No shell, PowerShell shims or PATH lookup in the board directory.
    if os.name == "nt":
        app = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        paths = [app / "npm/node_modules/@opencode/cli/bin/opencode.exe",
                 app / "npm/node_modules/opencode-ai/bin/opencode.exe",
                 local / "Programs/OpenCode/bin/opencode.exe",
                 Path.home() / ".opencode/bin/opencode.exe"]
        for candidate in paths:
            if candidate.is_file():
                return candidate
    binary = shutil.which("opencode.exe" if os.name == "nt" else "opencode")
    if binary and Path(binary).is_absolute() and Path(binary).parent != Path.cwd():
        return Path(binary)
    raise LinkError("OpenCode indisponível. Confira a instalação do CLI v2 e abra-o pelo PowerShell.")


def _same(a, b):
    return bool(a and b and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)))


def _run(*args, timeout=15):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ASTRA_", "OPENCODE_SERVER_"))}
    env.pop("QT_QPA_PLATFORM", None)
    try:
        proc = subprocess.run([str(cli_path()), *args], stdin=subprocess.DEVNULL, capture_output=True,
                              cwd=ROOT, env=env, timeout=timeout, text=True, encoding="utf-8",
                              errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise LinkError("OpenCode demorou para responder. Confira o estado antes de tentar novamente.") from None
    except OSError:
        raise LinkError("Não foi possível iniciar o utilitário do OpenCode.") from None
    if proc.returncode:
        if args[0] == "service":
            raise LinkError("Abra o OpenCode no PowerShell e atualize a lista.")
        if "404" in proc.stderr:
            raise LinkError("A pasta ou a API de conexão não está disponível nesta sessão do OpenCode.")
        raise LinkError("O OpenCode recusou a operação. Verifique o serviço local, a versão e a pasta selecionada.")
    return proc.stdout.strip()


def _json(text):
    try:
        return json.loads(text)
    except ValueError:
        raise LinkError("Resposta incompatível do OpenCode. É preciso o CLI com API v2.") from None


def _service():
    try:
        service = urlsplit(_run("service", "status", timeout=7))
        local = (service.scheme == "http" and service.hostname in ("127.0.0.1", "::1")
                 and service.port and service.username is None and not service.query and not service.fragment)
    except ValueError:
        local = False
    if not local:
        raise LinkError("O serviço local do OpenCode não foi confirmado. Abra o OpenCode e atualize.")


def projects():
    _service()
    rows = _json(_run("api", "GET", "/api/debug/location"))
    if not isinstance(rows, list):
        raise LinkError("O OpenCode não forneceu a lista de pastas.")
    return list(dict.fromkeys(d["directory"] for d in rows if isinstance(d, dict)
                              and isinstance(d.get("directory"), str) and os.path.isabs(d["directory"])))


def _status_rows(directory):
    data = _json(_run("api", "GET", _path(directory, "/api/mcp")))
    if (not isinstance(data, dict) or not isinstance(data.get("location"), dict)
            or not _same(data["location"].get("directory"), directory)
            or not isinstance(data.get("data"), list)):
        raise LinkError("Não foi possível confirmar o projeto ativo do OpenCode.")
    return {d["name"]: d["status"].get("status") if isinstance(d.get("status"), dict) else d.get("status")
            for d in data["data"] if isinstance(d, dict) and isinstance(d.get("name"), str)}


def _path(directory, api):
    return api + "?location[directory]=" + quote(str(directory), safe="")


def _storage(root, directory):
    digest = hashlib.sha256((os.path.normcase(str(Path(root).resolve())) + "\0"
                             + os.path.normcase(os.path.normpath(directory))).encode()).hexdigest()
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share")
    return local / "Astra41" / "links41" / (digest + ".json")


def _read(path):
    try:
        data = _json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if (not isinstance(data, dict) or not re.fullmatch("[a-f0-9]{12}", str(data.get("id", "")))
            or not re.fullmatch("[a-f0-9]{8}", str(data.get("nonce", "")))):
        raise LinkError("Registro local da integração incompleto. Nenhum servidor foi substituído.")
    return data


def _write(path, record):
    path.parent.mkdir(exist_ok=True, parents=True)
    part = path.with_suffix("." + secrets.token_hex(5) + ".tmp")
    try:
        with part.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False)
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)


def _name(record):
    return "astra41_" + record["id"]


def _label(record):
    return "OpenCode 33 " + record["nonce"]


def _channel(root, record):
    label = _label(record) + " · stdio"
    found = [r for r in channels(root).values() if r["client"] == label]
    if len(found) > 1:
        raise LinkError("Há mais de uma sessão com esta identificação. A conexão foi preservada.")
    return found[0] if found else None


def _guard(row):
    if row and (row.get("busy") or row.get("phase") not in ("base", "saved", "discarded", "failed")):
        raise LinkError("Há uma busca, operação ou proposta aberta. Finalize-a e salve ou descarte antes de trocar a cópia.")


def _config(root, record):
    python = root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    script = root / "astra_mcp.py"
    if not python.is_file() or not script.is_file():
        raise LinkError("A instalação do Astra está incompleta. Confira o Python local e o servidor MCP.")
    return dict(type="local", command=[str(python), "-I", "-B", "-X", "utf8", str(script)],
                cwd=str(root), protocol="legacy", pool=False,
                environment=dict(ASTRA_MCP_BOARD=record["board"], ASTRA_MCP_PCB_UID=record["uid"],
                                 ASTRA_SESSION_LABEL=_label(record), OPENBLAS_NUM_THREADS="1",
                                 LOCALAPPDATA=os.environ.get("LOCALAPPDATA", "")),
                timeout=dict(startup=90000, catalog=30000, execution=900000))


class Link:
    def __init__(self, directory, root=ROOT):
        self.root = Path(root).resolve()
        self.directory = str(directory)
        self.file = _storage(self.root, self.directory)

    def _check(self):
        if not any(_same(self.directory, folder) for folder in projects()):
            raise LinkError("A pasta não está ativa no OpenCode. Atualize a lista de pastas.")
        return _status_rows(self.directory)

    def inspect(self):
        states = self._check()
        record = _read(self.file)
        if not record:
            return None, None, None
        return record, states.get(_name(record)), _channel(self.root, record)

    def connect(self, board, uid):
        # Re-check after the possibly long desktop export. A user proposal
        # may have arrived since the dialog was opened.
        record, status, row = self.inspect()
        _guard(row)
        if status in ("pending", "connected") and not row:
            raise LinkError("Há uma conexão sem prévia confirmada. Aguarde a leitura ou verifique o OpenCode.")
        if (record and status == "connected" and row and row.get("board") == board
                and record["board"] == board and record["uid"] == uid):
            return record, row
        if not re.fullmatch(r"Resultados MCP/copia-[0-9]{8}-[0-9]{6}-[0-9a-f]{10}/editar\.epr[oj]2", board):
            raise LinkError("Escolha uma cópia validada do catálogo do Astra.")
        if not (self.root / board).is_file():
            raise LinkError("A cópia compartilhada não está mais disponível.")
        current = dict(id=record["id"] if record and status else secrets.token_hex(6),
                       nonce=secrets.token_hex(4), board=board, uid=uid)
        key = _name(current)
        payload = json.dumps({"config": _config(self.root, current)}, ensure_ascii=False)
        # Persist the reference before PUT so a timeout can be reconciled.
        _write(self.file, current)
        try:
            _run("api", "PUT", _path(self.directory, "/api/experimental/mcp/" + key),
                 "--data", payload, timeout=105)
        except LinkError:
            if record and _channel(self.root, record):
                _write(self.file, record)
            raise
        until = time.monotonic() + 95
        checked = None
        while time.monotonic() < until:
            frame = _channel(self.root, current)
            now = time.monotonic()
            if frame or checked is None or now - checked > 4:
                state = _status_rows(self.directory).get(key)
                checked = now
                if state == "connected" and frame and frame["board"] == board:
                    return current, frame
                if state in ("disabled", "needs_auth", "failed"):
                    raise LinkError("O OpenCode não conseguiu carregar o MCP local. Verifique a instalação e reconecte.")
            time.sleep(.35)
        raise LinkError("O OpenCode ainda não confirmou a leitura da placa. A cópia local está preservada.")

    def disconnect(self):
        record, status, row = self.inspect()
        if status is None:
            return
        _guard(row)
        if status == "pending" or (status == "connected" and not row):
            raise LinkError("Aguarde a conexão terminar antes de desconectar.")
        key = _name(record)
        _run("api", "DELETE", _path(self.directory, "/api/experimental/mcp/" + key), timeout=25)
        if key in _status_rows(self.directory):
            raise LinkError("O OpenCode ainda está encerrando a conexão. Atualize o estado.")
