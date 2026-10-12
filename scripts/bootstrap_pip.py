"""Work around Windows restricted-token ACLs for mode-0700 temporary folders."""

import ensurepip
import os
import runpy
import sys

original_mkdir = os.mkdir


def accessible_mkdir(path, mode=0o777, *, dir_fd=None):
    return original_mkdir(path, 0o777 if mode == 0o700 else mode, dir_fd=dir_fd)


os.mkdir = accessible_mkdir


def local_pip(args, additional_paths=None):
    sys.path[:0] = additional_paths or []
    sys.argv = ["__main__.py"] + args
    try:
        runpy.run_module("pip", run_name="__main__")
    except SystemExit as exc:
        return exc.code or 0
    return 0


if len(sys.argv) > 1:
    raise SystemExit(local_pip(sys.argv[1:]))
else:
    ensurepip._run_pip = local_pip
    ensurepip.bootstrap(upgrade=True, default_pip=True)
