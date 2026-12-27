"""Run the photo frame with a small, cross-platform WSGI server."""
import argparse
from pathlib import Path
from waitress import serve
import app as frame_app
from app import app


def main():
    parser = argparse.ArgumentParser(description='Local Photo Frame')
    parser.add_argument('--host', default='127.0.0.1', help='Use 0.0.0.0 for trusted LAN access')
    parser.add_argument('--port', type=int, default=4444)
    parser.add_argument('--lan-port', type=int, help='Separate management listener on this device')
    parser.add_argument('--image-dir', help='Override photo library directory (e.g. /path/to/photos)')
    parser.add_argument('--recycle-dir', help='Override recycle bin directory (e.g. /path/to/recycle)')
    args = parser.parse_args()
    frame_app.configure_storage(image_dir=args.image_dir, recycle_dir=args.recycle_dir)
    port_file = Path(__file__).resolve().parent / 'frame-data' / 'lan-port.txt'
    if args.host == '127.0.0.1' and not args.lan_port and port_file.is_file():
        args.lan_port = int(port_file.read_text(encoding='ascii').strip())
    app.config['LAN_PORT'] = args.lan_port
    app.config['FRAME_BIND'] = (args.host, args.port)
    frame_app.library.start_periodic_scanner()
    if not app.config.get('LAN_PORT'):
        frame_app.display_scheduler.start()
    print(f'Photo frame: http://localhost:{args.port}/', flush=True)
    print(f'Management: http://localhost:{args.port}/upload', flush=True)
    print(f'Photo dir: {frame_app.IMAGE_DIRECTORY}', flush=True)
    print(f'Recycle dir: {frame_app.RECYCLE}', flush=True)
    serve(app, host=args.host, port=args.port, threads=8)


if __name__ == '__main__':
    main()
