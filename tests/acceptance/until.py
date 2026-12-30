"""Ask an HTTP address again and again until an expression about its JSON answer is true. Runs inside
a container, so that waiting does not start a new process for every look.

    until.py ADDRESS PATH SECONDS EXPRESSION     ADDRESS is host:port or the path of a unix socket

In the expression, "it" is the answer. The last answer is printed; the exit code is 1 if the time ran out.
"""
import http.client
import json
import socket
import sys
import time


class Unix(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(5)
        self.sock.connect(self.host)


address, path, seconds, expression = sys.argv[1:]
end = time.monotonic() + float(seconds)
found, answer = False, None
while True:
    connection = (Unix if address.startswith('/') else http.client.HTTPConnection)(address)
    try:
        connection.request('GET', path, headers={'Host': 'localhost'})
        answer = json.loads(connection.getresponse().read())
        found = bool(eval(expression, {'it': answer}))
    except (OSError, ValueError, http.client.HTTPException, KeyError):
        pass        # the service starts, or its answer is an error
    finally:
        connection.close()
    if found or time.monotonic() >= end:
        break
    time.sleep(0.2)
print(json.dumps(answer))
sys.exit(not found)
