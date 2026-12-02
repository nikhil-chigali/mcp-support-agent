"""Write the store's OpenAPI spec to a file: ``python -m store.api.openapi docs/openapi.json``.

The committed spec is what the MCP server's store_client.py is written against, so
it must always match the code. ``just openapi`` and a pre-commit hook regenerate it;
a test fails if the committed file is stale.
"""

import json
import sys
from pathlib import Path

from store.api.app import create_app


def render() -> str:
    """The spec as stable, readable JSON: same code in, same bytes out."""
    spec = create_app().openapi()
    return json.dumps(spec, indent=2, ensure_ascii=False) + "\n"


def main(path: str) -> int:
    target = Path(path)
    new = render()
    if target.exists() and target.read_text(encoding="utf-8") == new:
        print(f"{target} is up to date")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(new, encoding="utf-8")
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python -m store.api.openapi <path>")
    sys.exit(main(sys.argv[1]))
