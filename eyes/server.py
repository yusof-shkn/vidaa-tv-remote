"""TV eyes: serves the phone page and keeps the newest camera picture in $XDG_RUNTIME_DIR/tvcam/latest.jpg."""
import http.server, os, ssl, time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "tvcam")
PORT = int(os.environ.get("TVEYES_PORT", "8081"))
os.makedirs(OUT, exist_ok=True)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        body = open(os.path.join(HERE, "index.html"), "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/frame":
            self.send_error(404)
            return
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n < 8_000_000:
            self.send_error(413)
            return
        data = self.rfile.read(n)
        if not data.startswith(b"\xff\xd8"):  # JPEG only
            self.send_error(415)
            return
        tmp = os.path.join(OUT, "latest.tmp")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, os.path.join(OUT, "latest.jpg"))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(os.path.join(HERE, "cert.pem"), os.path.join(HERE, "key.pem"))
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
print(f"TV eyes on https://0.0.0.0:{PORT}", flush=True)
srv.serve_forever()
