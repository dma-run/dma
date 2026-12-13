from pathlib import Path
import sys

project = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(project / "contracts/script"), str(project / "keeper")]

from runner import main

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, PermissionError, KeyError, OSError, RuntimeError) as exc:
        raise SystemExit(str(exc) if isinstance(exc, (ValueError, PermissionError)) else type(exc).__name__) from None
