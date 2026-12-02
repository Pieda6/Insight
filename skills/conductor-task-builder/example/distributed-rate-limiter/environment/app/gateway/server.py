"""Runs one gateway instance: python3 -m gateway.server --port 8081"""
import argparse
import os
import socketserver
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from .app import make_app


class ThreadingWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True
    request_queue_size = 512


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()
    os.environ.setdefault("GATEWAY_INSTANCE", f"{args.host}:{args.port}")
    httpd = make_server(args.host, args.port, make_app(),
                        server_class=ThreadingWSGIServer, handler_class=QuietHandler)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
