"""Slice small models with Print Handy's own slicing code, for the virtual printers. Runs in the print-handy image."""
import json, sys, tempfile, time, shutil
from pathlib import Path
from print_handy import printers, settings
from print_handy.core import orca_adapter
out = Path(sys.argv[1]); size = float(sys.argv[2])
def box(path, x, y, z):
    v=[(a,b,c) for a in (0,x) for b in (0,y) for c in (0,z)]
    f=[(0,1,3),(0,3,2),(4,6,7),(4,7,5),(0,4,5),(0,5,1),(2,3,7),(2,7,6),(0,2,6),(0,6,4),(1,5,7),(1,7,3)]
    path.write_text("solid c\n"+"".join("facet normal 0 0 0\nouter loop\n"+"".join("vertex %g %g %g\n"%v[i] for i in t)+"endloop\nendfacet\n" for t in f)+"endsolid c\n")
    return path
slots={str(i):{"spoolman_id":i,"color":c,"material":"PLA","hex":h,"physical_color_verified":True} for i,(c,h) in enumerate([("white","FFFFFF"),("pink","FF00FF"),("black","000000"),("green","067749")],1)}
from print_handy.core import spoolman_client; spoolman_client.get_spool=lambda *a,**k: None
state={"bed_mm":[220,220],"max_print_height_mm":220,"moonraker_url":"http://printer.invalid","nozzle":{"diameter_mm":0.4,"type":"stock"},"z_offset_mm":0.0,"temps_c":{"nozzle":210,"bed":60},"spool":{"spoolman_id":None,"name":"white","material":"PLA","density":1.24,"diameter_mm":1.75,"color_code":"FFFFFF"},"filament_slots":slots}
from tests.corpus import make_models as mm
from print_handy.core import source_colors
from print_handy.jobs import filament as jf
def multi(tmp, ad, heads):
    src=tmp/"m.3mf"
    mm.write_3mf(src,[(f"Part {i+1}",i+1,mm.box(15,15,2.0),(20+40*i,30)) for i in range(len(heads))],[("Plate 1",list(range(len(heads))))],[("#"+slots[str(h)]["hex"],"PLA") for h in heads])
    man=source_colors.inventory(src)
    picks={h:jf.resolve_filament_selection(state,dict(slots[str(h)],slot=h),adapter=ad) for h in heads}
    d={"schema":"part_slots_v1","source_sha256":man["source_sha256"],"mode":"per_part","choices":{r["key"]:picks[heads[r["source_extruder"]-1]] for r in source_colors.canonical_prompts(man)}}
    return src,d
for key in sys.argv[3:]:
    key,_,heads=key.partition(":")
    t=time.time()
    try:
        cfg=settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": key})
        ad=printers.get(key,cfg)
        tmp=Path(tempfile.mkdtemp(dir=str(out)))
        src,d=(multi(tmp,ad,[int(h) for h in heads.split(",")]) if heads else (box(tmp/"c.stl",size,size,2),None))
        kw={"color_decisions":d} if d else {}
        g,prov,_=orca_adapter.slice_model(src,tmp/"slice",state,adapter=ad,**kw)
        d=out/f"{key}{'-multi' if heads else ''}.gcode"; shutil.copy(g,d); print(key,"ok",d.stat().st_size,round(time.time()-t,1))
    except Exception as e:
        import traceback; traceback.print_exc(); print(key,"FAIL",repr(e)[:400])
