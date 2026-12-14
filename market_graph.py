"""Validate the raw data and render a multi-runtime comparison."""
import csv
import json
import statistics as st
from pathlib import Path
from PIL import Image,ImageDraw,ImageFont

d=json.loads(Path("suite-results.json").read_text())
names=["Pybox 0.4","Pybox 0.3","Monty","Pyodide"]
ink="#162d45"
sub="#4e6276"
colors=["#3452c6","#687b96","#00806e","#b54a22"]
latencies={}
for tool in names:
    assert len(d["cold"][tool])==5
    assert len(d["cases"][tool])==10
    latencies[tool]={}
    for k,ns in d["cases"][tool].items():
        assert isinstance(ns,list) and len(ns)==60 and min(ns)>0
        latencies[tool][k]=st.median(ns)/1e6
    assert [v["workers"] for v in d["load"][tool]]==[1,4,8]
    for v in d["load"][tool]:
        assert sum(v["worker_counts"])==v["requests"] and v["seconds"]>=12
        assert abs(v["requests"]/v["seconds"]-v["rps"])<.001
        assert v["peak_mib"]==max(v["rss_mib"])
with open("suite-summary.csv","w",newline="") as f:
    w=csv.writer(f)
    w.writerow(["metric","unit"]+names)
    w.writerow(["cold median","ms"]+[st.median(d["cold"][k]) for k in names])
    for k in latencies[names[0]]:
        w.writerow([k,"ms"]+[latencies[t][k] for t in names])
    for i,n in enumerate([1,4,8]):
        for key,unit in [("rps","req/s"),("p95_ms","ms"),("steady_mib","MiB"),("peak_mib","MiB")]:
            w.writerow([f"{n} workers {key}",unit]+[d["load"][t][i][key] for t in names])

im=Image.new("RGB",(1920,1930),"#f6f8fc")
dr=ImageDraw.Draw(im)
def label(x,y,msg,size=28,b=False,c=ink,a="lm"):
    f=Path("C:/Windows/Fonts")/("segoeuib.ttf" if b else "segoeui.ttf")
    font=ImageFont.truetype(str(f) if f.exists() else ("DejaVuSans-Bold.ttf" if b else "DejaVuSans.ttf"),size)
    dr.text((x,y),msg,font=font,fill=c,anchor=a)

label(68,72,"Pybox 0.4   /   Local Python execution",55,True)
label(70,144,"Windows ARM64   •   x64 Python 3.13.4   •   Monty 1.7.0   •   Pyodide "+d["pyodide"]+" on Node "+d["node"],28,False,sub)
for j,t in enumerate(names):
    x=70+j*440
    dr.rounded_rectangle((x,204,x+32,236),6,fill=colors[j])
    label(x+48,218,t,30,True,colors[j])

def bars(x,y,title,note,vals,fmt):
    label(x,y,title,32,True)
    label(x,y+48,note,24,False,sub)
    for j,v in enumerate(vals):
        yy=y+108+j*54
        label(x,yy,names[j],24,True,colors[j])
        dr.rounded_rectangle((x+177,yy-11,x+177+475*v/max(vals),yy+11),5,fill=colors[j])
        label(x+815,yy,format(v,fmt),27,True,ink,"rm")

bars(70,316,"Cold start  /  ms","New process to first correct result · median of 5",[st.median(d["cold"][t]) for t in names],",.1f")
bars(1010,316,"Memory  /  MiB","8 workers · highest sampled process-tree RSS",[d["load"][t][-1]["peak_mib"] for t in names],",.1f")
label(70,681,"Sustained throughput  /  requests per second",34,True)
label(70,735,"12 seconds per configuration · persistent sessions · records, text, functions and sorting",26,False,sub)
peak=max(v["rps"] for t in names for v in d["load"][t])
for ix,n in enumerate([1,4,8]):
    x=70+ix*600
    label(x,805,f"{n} worker"+("s" if n>1 else ""),29,True)
    for j,t in enumerate(names):
        y=865+53*j
        v=d["load"][t][ix]["rps"]
        dr.rounded_rectangle((x,y-14,x+400*v/peak,y+14),5,fill=colors[j])
        label(x+535,y,f"{v:,.0f}",26,True,colors[j],"rm")
label(70,1118,"Warm execution  /  median ms",34,True)
label(70,1171,"60 checked calls per workload",25,False,sub)
for j,t in enumerate(names):
    label(690+340*j,1171,t,28,True,colors[j],"mm")
for i,case in enumerate(latencies[names[0]]):
    yy=1230+i*51
    values=[latencies[t][case] for t in names]
    dr.line((70,yy-25,1840,yy-25),fill="#d9e2ec",width=1)
    label(70,yy,case,26)
    for j,val in enumerate(values):
        x=690+340*j
        if val==min(values):
            dr.rounded_rectangle((x-85,yy-20,x+85,yy+21),8,fill="#dee6fa")
        label(x,yy,f"{val:.3f}",26,val==min(values),ink,"mm")
label(70,1776,"Pybox 0.4 uses local precompilation. Without preparation its cold median was "+f'{st.median(d["cold"]["Portable"]):,.1f} ms.',26,True)
label(70,1827,"Pyodide uses one Node process per worker with a Python bridge. It is a runtime reference for trusted code.",25,False,sub)
label(70,1875,"RSS includes child processes and can double-count shared pages. Results are specific to this machine.",25,False,sub)
im.save("pybox-market.png")
