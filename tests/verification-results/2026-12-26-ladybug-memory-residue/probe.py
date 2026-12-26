import ctypes,sys,tempfile,time,collections
from pathlib import Path
import ladybug
c=ctypes.CDLL("ucrtbase"); c.malloc.restype=ctypes.c_void_p; c.malloc.argtypes=[ctypes.c_size_t]; c.free.argtypes=[ctypes.c_void_p]
mark=b"zqmarkerzq"; on=sys.argv[1]=="on"
def dirty():
    ps=[]
    for size in (32,64,128,256,512,1024,2048,4096,8192,16384,65536,262144):
        for _ in range(max(2,min(400,4000000//size))):
            p=c.malloc(size); ctypes.memmove(p,(mark+b"      ")*(size//16),size//16*16); ps.append(p)
    for p in ps: c.free(p)
t0=time.time(); n=bad=hits=0; pages=collections.Counter()
while time.time()-t0<25:
    n+=1
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        f=Path(t)/"g.db"; db=ladybug.Database(str(f)); k=ladybug.Connection(db)
        if on: dirty()
        k.execute("CREATE NODE TABLE N(id STRING PRIMARY KEY, p STRING)"); k.execute("CREATE REL TABLE L(FROM N TO N, r STRING)")
        for i in range(6): k.execute("CREATE (:N {id:$a,p:$b})",{"a":f"n{i}","b":"plain"})
        k.execute("MATCH (a:N {id:'n0'}),(b:N {id:'n1'}) CREATE (a)-[:L {r:'x'}]->(b)")
        k.execute("CHECKPOINT"); k.close(); db.close()
        d=f.read_bytes(); h=d.count(mark); bad+=h>0; hits+=h
        i=d.find(mark)
        while i>=0: pages[i//4096]+=1; i=d.find(mark,i+1)
print("marker in memory" if on else "control","databases",n,"with marker in file",bad,"copies",hits,"pages",dict(pages.most_common(6)))
