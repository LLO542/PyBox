"""Plot all measured workloads, verifying the medians against the raw file."""
import csv
import json
import math
import statistics
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

report = json.loads(Path('results.json').read_text())
data = report['results']
with open('samples.csv', newline='') as f:
    rows = list(csv.DictReader(f))
for case, pair in data.items():
    for tool, stats in pair.items():
        ns = sorted(int(r['ns']) for r in rows if r['case']==case and r['runtime']==tool)
        assert len(ns)==stats['n']
        assert math.isclose(statistics.median(ns)/1e6, stats['median_ms'])
        assert ns[math.ceil(.95*len(ns))-1]/1e6 == stats['p95_ms']

im = Image.new('RGB',(1800,1560),'#f6f8fc')
draw = ImageDraw.Draw(im)
ink,muted,blue,teal = '#142942','#425a74','#3957c7','#007465'
def text(x,y,s,size=29,b=False,color=ink,align='lm'):
    path = Path('C:/Windows/Fonts')/('segoeuib.ttf' if b else 'segoeui.ttf')
    font = ImageFont.truetype(str(path) if path.exists() else ('DejaVuSans-Bold.ttf' if b else 'DejaVuSans.ttf'),size)
    draw.text((x,y),s,font=font,fill=color,anchor=align)

text(65,73,'Pybox 0.4 vs Monty 1.7',56,True)
text(65,145,'Median latency in milliseconds    /    Lower is faster    /    Warmed runtimes',31,False,muted)
values = [v['median_ms'] for pair in data.values() for v in pair.values()]
limit = math.ceil(max(values)*10)/10
def x(v):
    return 545 + v*720/limit

for j in range(6):
    val = j*limit/5
    xx=x(val)
    for top,bottom in [(260,701),(786,1115)]:
        draw.line((xx,top,xx,bottom),'#cfdae8',2)
    text(xx,222,f'{val:g}',25,False,muted,'mm')
for col,label,color in [(1430,'Pybox',blue),(1650,'Monty',teal)]:
    draw.ellipse((col-77,212,col-57,232),color)
    text(col+12,221,label,29,True,color,'mm')
text(65,222,'INTEGER WORKLOADS',25,True,muted)
text(65,747,'STRINGS AND MIXED WORKLOADS',25,True,muted)
names=['Fresh arithmetic','Warm arithmetic','Sum of squares','Loop, 1,000 steps','Fresh string operation','Warm string operation','Same loop after string']
for i,(label,pair) in enumerate(data.items()):
    y=315+110*i+(85 if i>=4 else 0)
    text(65,y-14,names[i],31,True)
    text(65,y+26,str(pair['Pybox']['n'])+' runs per tool',23,False,muted)
    a,b=[pair[k]['median_ms'] for k in ('Pybox','Monty')]
    draw.line((x(a),y-9,x(b),y+9),'#acbace',5)
    for val,dy,col,color in [(a,-9,1430,blue),(b,9,1650,teal)]:
        xx=x(val)
        draw.ellipse((xx-14,y+dy-14,xx+14,y+dy+14),color)
        text(col,y,f'{val:.3f}',32,True,color,'mm')
    draw.line((65,y+55,1740,y+55),'#dae1eb',2)
with open('startup.csv',newline='') as f:
    starts=list(csv.DictReader(f))
text(65,1168,'FULL RUSTPYTHON SESSION STARTUP   /   PYBOX ONLY',25,True,muted)
for i,(key,val) in enumerate(report['full_startup_median_ms'].items()):
    times=[int(r['ns']) for r in starts if r['path']==key]
    assert math.isclose(statistics.median(times)/1e6,val)
    left=65+i*565
    draw.rounded_rectangle((left,1210,left+530,1350),18,fill='#e6ecf8')
    label=['First full session','New store from snapshot','Restore pooled store'][i]
    text(left+22,1248,f'{label}  (n={len(times)})',26,True)
    text(left+22,1307,f'{val:.3f} ms',39,True,blue)
text(65,1400,'Fresh includes checkout, execution and close. Literal printing uses a dedicated RustPython pool.',27)
text(65,1447,'The loop after string output runs in the integer interpreter. Local precompilation and sandbox setup excluded.',26)
text(65,1510,f'Windows ARM64   /   x64 Python 3.13.4   /   Wasmtime 51   /   3 rounds   /   {len(rows):,} workload timings',25,False,muted)
im.save('pybox-vs-monty.png')
