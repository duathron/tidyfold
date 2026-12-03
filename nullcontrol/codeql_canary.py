"""CodeQL null control. NEVER MERGE.

Deliberately vulnerable: a request path flows into a shell command
(expected alert: py/command-line-injection). Lives on a throwaway PR only.
"""

import http.server
import os


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        os.system("ls " + self.path)
        self.send_response(200)
        self.end_headers()
