"""Stand-in for an Internet MX on vps1 (port 25): greets, answers QUIT.
Only used so the outbound-port-25 preflight passes inside the test network."""
import socketserver


class H(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 fake-mx.whp.test ESMTP stand-in\r\n")
        for line in self.rfile:
            if line.strip().upper().startswith(b"QUIT"):
                self.wfile.write(b"221 bye\r\n")
                return
            self.wfile.write(b"250 ok\r\n")


socketserver.ThreadingTCPServer.allow_reuse_address = True
socketserver.ThreadingTCPServer(("0.0.0.0", 25), H).serve_forever()
