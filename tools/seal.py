"""把明文 JSON 加密成 Gitee 公告栏用的信封文件。

用法：
    python tools/seal.py --input payload.json --output dist/endpoint.json

口令和迭代次数从 config.toml 的 [seal] 读。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.config import load_config  # noqa: E402
from app.crypto import seal  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="加密一个 JSON 文件")
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument("--input", required=True, help="明文 JSON 文件")
    parser.add_argument("--output", required=True, help="输出的加密信封文件")
    args = parser.parse_args()

    config = load_config(args.config)
    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    envelope = seal(payload, config.seal.passphrase, config.seal.pbkdf2_iterations)

    output = Path(args.output)
    if not output.is_absolute():
        output = PROJECT_ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(envelope, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"已加密：{output}")


if __name__ == "__main__":
    main()
