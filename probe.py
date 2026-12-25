import hashlib,os,subprocess,sys,time,urllib.request
URL="https://raw.githubusercontent.com/oliverbravery/PrintGuard/f7dd456c82339549a518c0ea171fedeec3602a87/models/standard/model.onnx"
GOOD="9265f8fdf80fb07302ff03d0adaa7a3fdb4eda9c21d0f38546870d1ef395e889"
kept=[];good=None;end=time.time()+float(sys.argv[1])
def look(tag,b,extra=""):
    global good
    d=hashlib.sha256(b).hexdigest()
    if d==GOOD: good=b; print("ok",tag,len(b),extra,flush=True); return
    kept.append((tag,b)); print("BAD",tag,"len",len(b),"sha",d,"head",b[:300],"tail",b[-60:],extra,flush=True)
n=0
open("Dockerfile","w").write("FROM scratch\nADD %s /m\n"%URL)
while time.time()<end:
    n+=1
    subprocess.run("docker builder prune -af >/dev/null 2>&1; rm -rf out",shell=True)
    r=subprocess.run(["docker","build","-q","--no-cache","--output","type=local,dest=out","."],capture_output=True,text=True)
    if r.returncode: print("BUILD ERROR",n,r.stderr[-400:],flush=True)
    else: look("buildkit%d"%n,open("out/m","rb").read())
    r=subprocess.run(["curl","-sS","-L","-D","h","-o","c","-w","%{http_code} %{size_download} %{http_version} %{remote_ip}",URL],capture_output=True,text=True)
    h=" ".join(l.strip() for l in open("h") if l.lower().startswith(("x-cache","x-served","content-","etag","age","server","via")))
    look("curl%d"%n,open("c","rb").read(),r.stdout+r.stderr+" | "+h)
if good:
    for t,b in kept:
        m=min(len(b),len(good)); df=[i for i in range(m) if b[i]!=good[i]] if b[:m]!=good[:m] else []
        print("DIFF",t,"len",len(b),"differing bytes",len(df),"first",df[:3],"last",df[-3:],flush=True)
        if df: i=df[0]; print("  got",b[i:i+64].hex(),"want",good[i:i+64].hex(),"found at",good.find(b[i:i+64]))
print("SUMMARY tries",n*2,"bad",len(kept))
