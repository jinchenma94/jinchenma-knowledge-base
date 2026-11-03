#!/usr/bin/env python3
import argparse
import sys
from kb_runtime import resolve_vault
p = argparse.ArgumentParser()
p.add_argument('key', choices=['brain_root'])
p.add_argument('--vault-root')
a = p.parse_args()
try:
    print(resolve_vault(a.vault_root))
except (ValueError, OSError) as exc:
    print(str(exc), file=sys.stderr)
    raise SystemExit(1)
