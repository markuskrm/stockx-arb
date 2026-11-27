"""Inspect a real Windows native argv round trip without connecting to SSH."""
import ast
import shlex
import sys

if '--config' in sys.argv:
    args = sys.argv[1:]
    assert args[args.index('--config') + 1] == '-'
    assert args[args.index('--data-binary') + 1].startswith('@')
    assert 'Content-Type: application/octet-stream' in args
    assert 'Authorization' not in ' '.join(args)
    configuration = sys.stdin.read().strip()
    assert configuration.startswith('header = "Authorization: Basic ')
    assert configuration.endswith('"')
    print('PASS: streaming-upload arguments and private stdin configuration survive native argv')
    raise SystemExit(0)

command = sys.argv[-1]
parts = shlex.split(command, posix=True)
assert parts[:3] == ['sudo', '/opt/stockx-arb/.venv/bin/python', '-c'], parts[:3]
assert len(parts) == 4, 'Remote shell must pass exactly one Python program'
program = ast.parse(parts[3], mode='eval')
assert isinstance(program.body, ast.Call) and program.body.func.id == 'exec'
byte_call = program.body.args[0]
assert isinstance(byte_call, ast.Call) and byte_call.func.id == 'bytes'
source = bytes(ast.literal_eval(byte_call.args[0])).decode('utf-8')
compile(source, '<migration-exporter>', 'exec')
assert 'source.backup(target)' in source
assert 'PRAGMA quick_check' in source
print('PASS: native Windows argv -> remote POSIX shell -> Python exporter compiles')
