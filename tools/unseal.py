"""解密 Gitee 公告栏文件，方便本地检查。

用法：
    python tools/unseal.py --input dist/endpoint.json

口令默认从 config.toml 的 [seal] 读；也可以用 --passphrase 临时指定。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.config import load_config  # noqa: E402
from app.crypto import SealError, unseal  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="解密一个信封文件")
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument("--passphrase", default=None, help="不填则用 config.toml 里的")
    parser.add_argument("--input", required=True, help="加密信封文件")
    parser.add_argument("--output", default=None, help="可选的输出 JSON 文件")
    args = parser.parse_args()

    if args.passphrase:
        passphrase = args.passphrase
    else:
        config = load_config(args.config)
        passphrase = config.seal.passphrase

    envelope = json.loads(Path(args.input).read_text(encoding="utf-8"))
    try:
        payload = unseal(envelope, passphrase)
    except SealError as exc:
        print(f"[解密失败] {exc}")
        raise SystemExit(1)

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        output = Path(args.output)
        if not output.is_absolute():
            output = PROJECT_ROOT / output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text + "\n", encoding="utf-8")
        print(f"已解密：{output}")
    else:
        print(text)


if __name__ == "__main__":
    main()
