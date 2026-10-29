"""Isolated DNS regression HTTP fixture; no application, database or credentials."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({
            "data_origin": "FIXTURE",
            "business_end_to_end": False,
            "instance": os.environ["FIXTURE_INSTANCE"],
            "request_target": self.path,
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
