from __future__ import annotations

import json
import sys
import time

from mobdeck.core import Error
from mobdeck.runtime import redact, timeout_override

from .dispatch import Outcome, dispatch
from .parser import parse, parser
from .render import render


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        parser().print_help()
        return 0
    structured = "--json" in args
    verbose = "--verbose" in args
    result = Outcome("cli")
    start = time.monotonic()
    token = timeout_override.set(None)
    code = 0
    try:
        a = parse(args)
        result.operation = " ".join(
            x for x in (a.command, getattr(a, "sub", None), getattr(a, "verb", None)) if x
        )
        timeout_override.set(getattr(a, "timeout", None))
        if verbose:
            print(f"MobDeck · {result.operation}", file=sys.stderr)
        dispatch(a, result)
    except Error as exc:
        result.error = exc.as_dict()
        code = exc.exit_code
    except OSError as exc:
        result.error = Error("IO_ERROR", redact(str(exc)), stage="io").as_dict()
        code = 6
    except KeyboardInterrupt:
        result.error = Error("INTERRUPTED", "操作被中断，请核实设备状态。").as_dict()
        code = 130
    except Exception as exc:  # noqa: BLE001 — preserve the JSON contract at the process boundary
        result.error = Error(
            "INTERNAL_ERROR", f"处理异常（{type(exc).__name__}）。请检查工具版本和输入格式。"
        ).as_dict()
        code = 1
    finally:
        timeout_override.reset(token)
    if verbose:
        print(f"{time.monotonic() - start:.2f}s · exit {code}", file=sys.stderr)
    if structured:
        print(json.dumps(result.payload(), ensure_ascii=False, allow_nan=False))
    else:
        render(result.payload())
    return code
