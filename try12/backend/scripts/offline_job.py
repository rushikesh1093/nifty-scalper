"""One study per interpreter. Isolate before importing any trading configuration."""

import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from fastapi import HTTPException

from scripts import strategy_lab as lab

if __name__ == "__main__":
    lab.isolate()
    if len(sys.argv) == 2:
        lab.OUT = Path(sys.argv[1])
    with redirect_stdout(sys.stderr):
        try:
            result = lab.run(lab.Study.model_validate_json(sys.stdin.read()), "offline")
        except HTTPException as exc:
            result = {"error": exc.status_code, "detail": exc.detail}
    print(json.dumps(result, allow_nan=False))
