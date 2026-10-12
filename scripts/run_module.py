"""Execute developer tools with normal inherited ACLs in the Windows sandbox."""

import os
import runpy
import sys

original_mkdir = os.mkdir


def accessible_mkdir(path, mode=0o777, *, dir_fd=None):
    return original_mkdir(path, 0o777 if mode == 0o700 else mode, dir_fd=dir_fd)


os.mkdir = accessible_mkdir
tool = sys.argv.pop(1)
sys.argv[0] = tool
runpy.run_module(tool, run_name="__main__")
