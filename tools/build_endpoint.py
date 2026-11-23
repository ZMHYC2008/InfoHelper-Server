"""生成加密后的 endpoint 文件（Gitee 公告栏用）。

用法：
    python tools/build_endpoint.py --api-base http://be3cbad8.natappfree.cc

输出默认是 dist/endpoint.json，里面只有加密信封，没有明文地址。
把它上传到 Gitee 公告栏仓库即可。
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
from app.natapp_parser import normalize_forwarding  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="生成加密的 endpoint 文件")
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument("--api-base", required=True, help="当前公网地址")
    parser.add_argument("--output", default="dist/endpoint.json", help="输出路径")
    args = parser.parse_args()

    config = load_config(args.config)

    # 公告栏只放地址；service_id 由客户端硬编码
    document = {"api_base": normalize_forwarding(args.api_base)}

    envelope = seal(document, config.seal.passphrase, config.seal.pbkdf2_iterations)

    output = Path(args.output)
    if not output.is_absolute():
        output = PROJECT_ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(envelope, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print(f"已生成：{output}")
    print(f"api_base：{document['api_base']}")


if __name__ == "__main__":
    main()
