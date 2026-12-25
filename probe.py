import http.server,subprocess,threading,uuid,hashlib
last=[]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s):
        b=("<h1>Error 503 Backend unavailable</h1><p>Details: %s</p>"%uuid.uuid4()).encode(); last.append(hashlib.sha256(b).hexdigest())
        s.send_response(503); s.send_header("Content-Length",str(len(b))); s.end_headers(); s.wfile.write(b)
    def log_message(s,*a): pass
srv=http.server.ThreadingHTTPServer(("0.0.0.0",8099),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
print(subprocess.run(["docker","version","--format","{{.Server.Version}}"],capture_output=True,text=True).stdout)
for add in ("--checksum=sha256:"+"9"*64+" ","","--checksum=sha256:"+"9"*64+" "):
    open("Dockerfile","w").write("FROM scratch\nADD %shttp://127.0.0.1:8099/model.onnx /m\n"%add)
    n=len(last); r=subprocess.run(["docker","build","--no-cache","--progress=plain","."],capture_output=True,text=True)
    print("RESULT with checksum" if add else "RESULT no checksum","| served",[d[:12] for d in last[n:]],"|",r.stderr.strip().splitlines()[-1],flush=True)
