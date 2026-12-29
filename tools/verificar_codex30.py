"""Discover Astra from an isolated local Codex app-server. No model call."""
import os,subprocess,sys,tempfile,threading,json,queue,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from controle_mcp30 import codex_args, executable
from astra_http30 import read_token, probe, URL
key=read_token()
assert probe(key)
args=[executable("codex"),*codex_args(),"app-server","--stdio"]
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as f:
    env={**os.environ,"CODEX_HOME":f,"ASTRA_MCP_TOKEN":key,"NO_PROXY":"127.0.0.1,localhost"}
    p=subprocess.Popen(args,cwd=f,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
    q=queue.Queue()
    def recv():
        try:
            for line in p.stdout:
                try:q.put(json.loads(line))
                except ValueError:pass
        finally:q.put(None)
    threading.Thread(target=recv,daemon=True).start()
    def call(id,method,params):
        msg=dict(jsonrpc='2.0',method=method,params=params)
        if id:msg["id"]=id
        p.stdin.write(json.dumps(msg).encode()+b"\n");p.stdin.flush()
        if id is None:return
        end=time.monotonic()+22
        while True:
            r=q.get(timeout=max(.01,end-time.monotonic()))
            if r is None:raise RuntimeError("Encerrado")
            if r.get("id")==id:
                if 'error' in r:print("erro",r['error']['code'],'Falha no protocolo');raise RuntimeError()
                return r["result"]
    try:
        call(1,'initialize',{"clientInfo":{"name":"astra_verify","title":"Astra","version":"1.0"},"capabilities":{"experimentalApi":True}})
        call(None,'initialized',{})
        for i in range(2,7):
            r=call(i,"mcpServerStatus/list",{})
            print("status",[(a.get("name"),len(a.get("tools",{}))) for a in r['data']])
            astra=next((a for a in r["data"] if a.get("name")=="astra41"), {})
            if len(astra.get("tools",{}))== 22 and {"guia","analisar_espaco_livre","diagnosticar_bloqueio",
                    "ajustar_parametros","rotear_ligacao"}.issubset(astra["tools"]):
                print("OK • Codex conectado ao Astra via HTTP, guia presente",
                      [item["uri"] for item in astra.get("resources",[])])
                break
            time.sleep(2)
        else:raise ValueError("Não foi possível listar as ferramentas no Codex")
    finally:
        p.stdin.close()
        try:p.wait(4)
        except subprocess.TimeoutExpired:p.terminate();p.wait(3)
