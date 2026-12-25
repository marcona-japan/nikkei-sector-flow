import io,re,sys
sys.path.insert(0,"scripts")
import pandas as pd, weekly as w
for p in ("investor-type/index.html","margin/04.html","margin/index.html","program/index.html"):
    try: t=w.get(f"{w.JPX}/markets/statistics-equities/{p}").text
    except Exception as e: print("ERR",p,e); continue
    ls=re.findall(r'href="([^"]+\.(?:xlsx?|csv))"',t); print("==",p,len(ls)); print("\n".join(ls[:12]))
    if ls and "program" not in p:
        for u in ls[:1]:
            for name,x in pd.read_excel(io.BytesIO(w.get(w.JPX+u if u[0]=="/" else u).content),header=None,sheet_name=None).items():
                print("-- sheet",name,x.shape)
                for i in range(min(len(x),75)):
                    c=[f"{j}:{v}" for j,v in enumerate(x.iloc[i]) if str(v)!="nan"]
                    if c: print(i,c)
