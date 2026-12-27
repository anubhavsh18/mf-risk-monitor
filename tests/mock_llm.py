"""Fake Ollama /api/generate for tests. Writes a note from the facts in the prompt.
Some funds get a deliberately bad answer so the checks can be tested."""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        facts = json.loads(body["prompt"].split("Facts:\n", 1)[1])
        f = facts["fund"]
        if "Fund House 8" in f:
            text = f"{f} returned 12.34% this year."           # made-up number
        elif "Beta Large Cap" in f:
            text = f"{f} looks weak, you should sell it."      # advice
        else:
            text = (f"{f} is flagged {facts['alert_level']} because of: {facts['alert_reason']}. "
                    f"Its 1-year return is {facts.get('1y_return_pct')}%. This is based on NAV history only.")
        out = json.dumps({"model": body["model"], "response": text, "done": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 11435), H).serve_forever()
