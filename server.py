"""Run the photo frame with a small, cross-platform WSGI server."""
import argparse
from pathlib import Path
from waitress import serve
from app import app


def main():
    parser = argparse.ArgumentParser(description='Local Photo Frame')
    parser.add_argument('--host', default='127.0.0.1', help='Use 0.0.0.0 for trusted LAN access')
    parser.add_argument('--port', type=int, default=4444)
    parser.add_argument("--lan-port", type=int, help="Separate management listener on this device")
    args = parser.parse_args()
    port_file = Path(__file__).resolve().parent / "frame-data" / "lan-port.txt"
    if args.host == "127.0.0.1" and not args.lan_port and port_file.is_file():
        args.lan_port = int(port_file.read_text(encoding="ascii").strip())
    app.config["LAN_PORT"] = args.lan_port
    app.config['FRAME_BIND'] = (args.host, args.port)
    print(f'Photo frame: http://localhost:{args.port}/', flush=True)
    print(f'Management: http://localhost:{args.port}/upload', flush=True)
    serve(app, host=args.host, port=args.port, threads=8)


if __name__ == '__main__':
    main()
