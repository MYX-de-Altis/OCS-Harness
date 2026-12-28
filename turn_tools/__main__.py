import argparse
import json
import sys
from pathlib import Path
from . import HANDLERS, run
from .core import read, require

parser = argparse.ArgumentParser(description='OCS turn queries, stdin {ctx,args}')
parser.add_argument('name', choices=sorted(HANDLERS))
parser.add_argument('--source', type=Path, help='Host-only projection')
parser.add_argument('--pack-dir', help='Project data directory containing pack.json')
parser.add_argument('--request', type=Path, help='Read {ctx,args} from a file instead of stdin')
opts = parser.parse_args()


def prompt(question):
    print(question, file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().strip('"')


try:
    payload = read(opts.request) if opts.request else json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
    require(isinstance(payload, dict) and set(payload) == {'ctx', 'args'}, 'expected {ctx,args}')
    result = run(opts.name, payload['ctx'], payload['args'], read(opts.source) if opts.source else None,
                 pack_dir=opts.pack_dir, ask=prompt if opts.request and sys.stdin.isatty() else None)
    print(json.dumps(result, allow_nan=False))
except (ValueError, OSError) as exc:
    print(json.dumps(dict(error=str(exc))), file=sys.stderr)
    sys.exit(2)
