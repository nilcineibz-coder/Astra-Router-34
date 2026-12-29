"""Double-click entry point for the Astra 15 campaign manager."""
import sys
from pathlib import Path
from tkinter import messagebox
import traceback
import time
import os
import campaign15 as api

if __name__=='__main__':
    try:
        if 'continuar' in sys.argv:
            root=Path(api.read(api.HERE/'ultimo_estudo.json')['path'])
        else:
            source,=list((api.HERE/'R201').glob('*.epro2'))
            cfg,=list(source.parent.glob('*.weaveengine.json'))
            root=api.BASE/time.strftime('%Y%m%d-%H%M%S')
            api.create(source,cfg,root)
            api.save(api.HERE/'ultimo_estudo.json',dict(path=str(root)))
        api.panel(root)
    except Exception as exc:
        (api.HERE/'erro_painel.log').write_text(traceback.format_exc(),encoding='utf8')
        messagebox.showerror('Astra 41',str(exc))

