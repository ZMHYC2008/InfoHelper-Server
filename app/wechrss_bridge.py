"""一次性 wechrss bridge：用 wechrss 自己的 venv 运行。

这个脚本**不能** import 我们项目里的 app 包；它只依赖 wechrss 的模块。
它只读凭证、调用 `/review/single`，不写 wechrss 的数据库。

输出：每行一个 JSON；最后一行 `{"ok": true, "done": true, ...}`。
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def main() -> None:
    # wechrss 的 venv 在 Windows 上默认可能是 GBK；统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="wechrss bridge")
    parser.add_argument("command", choices=["enrich"])
    parser.add_argument("--root", required=True, help="wechrss 根目录")
    parser.add_argument("--db", required=True, help="wechrss 数据库（本脚本只读）")
    parser.add_argument("--credentials", required=True, help="wechrss credentials.json")
    parser.add_argument("--input", required=True, help="review_id 列表 JSON 文件")
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--max", type=int, default=30)
    args = parser.parse_args()

    sys.path.insert(0, args.root)

    try:
        from service import CredentialStore
        from weread_auth import WeReadAuthClient
        from wechat_mp_fetcher import (
            AuthExpiredError,
            FetcherError,
            RiskControlError,
            WeReadMobileClient,
            article_url_from_mpinfo,
        )
    except Exception as exc:  # 路径/版本不匹配
        emit({"ok": False, "done": True, "error": "adapter_error", "message": str(exc)})
        raise SystemExit(3)

    import requests

    try:
        raw_ids = json.loads(Path(args.input).read_text(encoding="utf-8"))
        if not isinstance(raw_ids, list):
            raise ValueError("input 必须是 JSON 数组")
        review_ids = [str(item) for item in raw_ids][: args.max]
    except Exception as exc:
        emit({"ok": False, "done": True, "error": "input_error", "message": str(exc)})
        raise SystemExit(3)

    try:
        record = CredentialStore(Path(args.credentials)).get_record()
    except Exception as exc:
        emit({"ok": False, "done": True, "error": "credentials_error", "message": str(exc)})
        raise SystemExit(3)

    try:
        profile = str(getattr(record, "profile", "") or "")
        version_headers = (
            WeReadAuthClient(timeout=20).version_headers()
            if profile.startswith("eink")
            else None
        )
        client = WeReadMobileClient(
            record.accessToken,
            record.vid,
            timeout=20,
            min_interval=args.interval,
            version_headers=version_headers,
        )
    except Exception as exc:
        emit({"ok": False, "done": True, "error": "adapter_error", "message": str(exc)})
        raise SystemExit(3)

    count = 0

    for index, review_id in enumerate(review_ids):
        try:
            payload = client.get_review_single(review_id)
        except AuthExpiredError as exc:
            emit({"ok": False, "review_id": review_id, "error": "auth_expired", "message": str(exc)})
            emit({"ok": False, "done": True, "error": "auth_expired", "count": count})
            raise SystemExit(2)
        except RiskControlError as exc:
            emit({"ok": False, "review_id": review_id, "error": "risk_control", "message": str(exc)})
            emit({"ok": False, "done": True, "error": "risk_control", "count": count})
            raise SystemExit(2)
        except requests.RequestException as exc:
            emit({"ok": False, "review_id": review_id, "error": "network_error", "message": str(exc)})
            emit({"ok": False, "done": True, "error": "network_error", "count": count})
            raise SystemExit(4)
        except FetcherError as exc:
            # 单篇失败：记录后继续下一篇
            emit({"ok": False, "review_id": review_id, "error": "fetcher_error", "message": str(exc)})
            continue
        except Exception as exc:
            emit({"ok": False, "review_id": review_id, "error": "unexpected", "message": str(exc)})
            continue

        try:
            review = payload.get("review") if isinstance(payload.get("review"), dict) else payload
            mp = review.get("mpInfo") if isinstance(review.get("mpInfo"), dict) else {}

            summary = str(mp.get("content") or "").strip()
            mp_name = str(mp.get("mp_name") or mp.get("mpName") or "").strip()
            url = article_url_from_mpinfo(mp, review)
            publish_at = mp.get("time") or review.get("createTime") or None
            cover_url = str(mp.get("pic_url") or mp.get("picUrl") or "").strip()
            original_id = str(mp.get("originalId") or "").strip()
        except Exception as exc:
            emit({"ok": False, "review_id": review_id, "error": "parse_error", "message": str(exc)})
            continue

        emit(
            {
                "ok": True,
                "review_id": review_id,
                "summary": summary,
                "mp_name": mp_name,
                "url": url,
                "publish_at": int(publish_at) if publish_at else None,
                "cover_url": cover_url,
                "original_id": original_id,
            }
        )
        count += 1

        if index < len(review_ids) - 1:
            # 显式抖动；client 自己还有一个 min_interval 的限速
            time.sleep(args.interval + random.uniform(0, 1.5))

    emit({"ok": True, "done": True, "count": count})


if __name__ == "__main__":
    main()
