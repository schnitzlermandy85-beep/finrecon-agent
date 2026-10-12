"""One isolated BaoStock request, killed by the parent if SDK socket calls hang."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from typing import Any, cast

from .providers import BaoStockProvider, SourceFailure, _optional


def main() -> None:
    output: dict[str, Any]
    try:
        request = cast(dict[str, Any], json.loads(sys.argv[1]))
        # BaoStock login/logout print to stdout. Keep the worker channel valid JSON.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            provider = BaoStockProvider(client=_optional("baostock"), attempts=1)
            rows = provider._query(
                str(request["operation"]),
                cast(dict[str, Any], request["parameters"]),
                tuple(request["positional"]),
            )
        output = {"ok": True, "rows": rows}
    except SourceFailure as exc:
        output = {"ok": False, "kind": exc.kind, "detail": str(exc)}
    except (OSError, TimeoutError, KeyError, TypeError, ValueError) as exc:
        output = {"ok": False, "kind": "worker_failure", "detail": type(exc).__name__}
    sys.stdout.write(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
