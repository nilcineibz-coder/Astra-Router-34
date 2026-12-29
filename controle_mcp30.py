"""Astra 41 · Local Windows MCP service controls. Nothing is installed at system startup."""
import argparse
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from astra_http30 import HOST, PORT, URL, probe, read_token, stop_name


def ensure_running():
    key = read_token()
    if probe(key):
        return
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((HOST, PORT))
        except OSError:
            if probe(key):
                return
            raise RuntimeError("A porta 18741 está ocupada e o Astra não pôde ser confirmado.") from None
    with (ROOT / "_migracao" / "servidor_http30.log").open("ab") as err:
        p = subprocess.Popen([str(ROOT / ".venv/Scripts/python.exe"), "-I", "-B", "-X", "utf8",
                              str(ROOT / "astra_http30.py")], cwd=ROOT, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=err, creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(100):
        if probe(key):
            return
        if p.poll() is not None:
            break
        time.sleep(.3)
    raise RuntimeError("Falha ao iniciar. Consulte _migracao\\servidor_http30.log.")


def stop():
    import win32event
    import win32api
    key = read_token()
    if not probe(key):
        raise RuntimeError("Serviço local indisponível.")
    event = win32event.OpenEvent(0x0002, False, stop_name(key))
    try:
        win32event.SetEvent(event)
    finally:
        win32api.CloseHandle(event)
    for _ in range(100):
        if not probe(key):
            return
        time.sleep(.25)
    raise RuntimeError("O serviço ainda está encerrando as sessões.")


def executable(kind):
    binary = shutil.which(kind + ".exe")
    if binary:
        return binary
    if kind == "codex":
        base = Path(os.environ["LOCALAPPDATA"]) / "OpenAI/Codex/bin"
        bins = sorted(base.glob("*/codex.exe"), key=lambda p:p.stat().st_mtime, reverse=True)
        return str(bins[0]) if bins else None
    exe = Path.home() / ".local/bin/claude.exe"
    return str(exe) if exe.is_file() else None


def codex_args():
    return ["-c", 'mcp_servers.astra41.url="' + URL + '"', "-c",
            'mcp_servers.astra41.bearer_token_env_var="ASTRA_MCP_TOKEN"',
            "-c", "mcp_servers.astra41.tool_timeout_sec=900"]


def launch(kind):
    exe = executable(kind)
    if not exe:
        raise RuntimeError("Cliente não encontrado. Instale o executável do cliente local para usar este botão.")
    ensure_running()
    env = {**os.environ, "ASTRA_MCP_TOKEN": read_token()}
    for name in ("NO_PROXY", "no_proxy"):
        env[name] = (os.environ.get(name, "") + ",127.0.0.1,localhost").strip(",")
    args = codex_args() if kind == "codex" else ["--mcp-config", str(ROOT / "claude-astra41.json")]
    subprocess.Popen([exe, *args], cwd=ROOT / "Clientes MCP", env=env,
                     creationflags=subprocess.CREATE_NEW_CONSOLE)


def panel():
    import tkinter as tk
    from tkinter import messagebox
    import threading
    import queue
    w = tk.Tk()
    w.title("Astra 41   |   Servidor MCP")
    w.configure(bg="#f3f6fa")
    w.resizable(False, False)
    navy = "#10243d"
    grey = "#425570"
    key = read_token()
    head = tk.Frame(w, bg=navy, padx=24, pady=18)
    head.pack(fill="x")
    tk.Label(head, text="ASTRA  41     /     CONEXÕES LOCAIS", bg=navy, fg="#85ddfe",
             font=("Segoe UI", 10, "bold")).pack(anchor="w")
    status = tk.Label(head, font=("Segoe UI", 17, "bold"), bg=navy, fg="white")
    status.pack(anchor="w", pady=(5,0))
    box = tk.Frame(w, bg=w["bg"], padx=24, pady=16)
    box.pack(fill="both")
    def label(parent, text, **kwargs):
        return tk.Label(parent, bg=parent["bg"], fg=grey, text=text, font=("Segoe UI", 10),
                        anchor="w", justify="left", **kwargs)
    def row():
        frame = tk.Frame(box, bg=w["bg"])
        frame.pack(fill="x", pady=(4, 10))
        return frame
    def button(parent, caption, command, primary=False):
        b = tk.Button(parent, text=caption, command=command, relief="flat", bd=0, cursor="hand2",
                      font=("Segoe UI", 10, "bold"), padx=14, pady=7,
                      bg="#146198" if primary else "#dfe9f3", fg="white" if primary else navy)
        b.pack(side="left", padx=(0,8))
        return b

    result = queue.Queue()
    busy = False
    def action(fn, pending, done):
        nonlocal busy
        if busy:
            return
        busy = True
        info.configure(text=pending)
        def job():
            try:
                fn()
                result.put(done)
            except RuntimeError as exc:
                result.put(str(exc))
            except Exception as exc:
                result.put("Falha local (" + type(exc).__name__ + "). Verifique a instalação.")
        threading.Thread(target=job, daemon=True).start()
    def monitor():
        nonlocal busy
        if not result.empty():
            info.configure(text=result.get())
            busy = False
        up = probe(key)
        status.configure(text="●  Servidor ativo" if up else "○  Servidor parado",
                         fg="#81ebc6" if up else "#f4d6a1")
        start_b.configure(state="normal" if not (up or busy) else "disabled")
        stop_b.configure(state="normal" if up and not busy else "disabled")
        w.after(1400,monitor)
    def request_stop():
        if messagebox.askyesno("Parar o servidor?", "As sessões HTTP serão encerradas. Salve as propostas e finalize eventuais buscas antes de parar. Deseja prosseguir?"):
            action(stop, "Encerrando…", "Servidor HTTP encerrado.")
    def copy(text):
        w.clipboard_clear()
        w.clipboard_append(text)
        info.configure(text="Copiado.")
    def copy_key():
        if messagebox.askyesno("Copiar chave privada?", "Aplicativos e histórico da área de transferência podem ler a chave. Use apenas na configuração de um cliente de confiança. Copiar agora?"):
            copy(key)
            info.configure(text="Chave copiada. Cole apenas no campo de autenticação do cliente.")
    bar = row()
    start_b = button(bar,"Iniciar",lambda:action(ensure_running,"Iniciando…","Serviço disponível."),True)
    stop_b = button(bar,"Parar",request_stop)
    label(bar,"Somente neste computador").pack(side="right")
    label(box,"MCP via HTTP   ·   Autenticação Bearer").pack(fill="x")
    tk.Label(box, bg=w["bg"], fg=navy, text=URL, font=("Consolas", 13, "bold")).pack(anchor="w")
    links = row()
    button(links, "Copiar endereço", lambda:copy(URL))
    button(links, "Copiar chave", copy_key)
    label(box,"Clientes locais   ·   A chave é fornecida automaticamente").pack(fill="x",pady=(6,1))
    clients = row()
    for kind,name in [("codex","Codex CLI"),("claude","Claude Code")]:
        found = executable(kind)
        b = button(clients, name if found else name + " indisponível",
                   lambda k=kind:action(lambda:launch(k),"Conectando…","Cliente iniciado."), bool(found))
        if not found:
            b.configure(state="disabled")
    button(clients,"Guia",lambda:os.startfile(str(ROOT / "SERVIDOR_MCP.md")))
    info = label(box, "Fechar o painel mantém o serviço em segundo plano.",wraplength=455, height=2)
    info.pack(fill="x")
    w.protocol("WM_DELETE_WINDOW",lambda:None if busy else w.destroy())
    monitor()
    w.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", nargs="?", default="panel",
                        choices=("panel","start","stop","status","codex","claude"))
    op = parser.parse_args().operation
    try:
        if op == "panel":
            panel()
        elif op in ("codex","claude"):
            launch(op)
        elif op == "start":
            ensure_running()
        elif op == "stop":
            stop()
        else:
            print("Astra MCP", URL, "ativo" if probe(read_token()) else "inativo")
    except Exception as e:
        message = str(e) if isinstance(e, RuntimeError) else "Falha local (" + type(e).__name__ + ")"
        if sys.stderr is None:
            import tkinter.messagebox
            tkinter.messagebox.showerror("Astra 41", message)
        else:
            print(message, file=sys.stderr)
        sys.exit(1)
