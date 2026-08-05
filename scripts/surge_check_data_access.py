#!/usr/bin/env python3
"""SURGE30 실행 전 데이터 접근 점검.

전체 학습은 수 시간이 걸린다. 그 앞에서 KRX 접근이 막혀 있으면 몇 시간을 버리게 되므로,
먼저 10초 안에 "지금 이 환경에서 시세를 받아올 수 있는가"를 확인한다.

    python scripts/surge_check_data_access.py

무엇이 막혔는지에 따라 다음 행동이 달라진다.

- 전부 OK              -> surge_mine_rules.py 를 전체 구간으로 돌린다
- 로그인 실패          -> KRX_ID / KRX_PW 를 환경변수로 넣는다
- 이그레스 정책 차단   -> 그 환경에서는 실행 불가. EC2 나 GitHub Actions 에서 돌린다

TCP 도달성은 일부러 재지 않는다. 프록시가 앞단에 있는 환경에서는 소켓이 열려도 정책
단계에서 막히기 때문에, 소켓 성공이 "데이터를 받을 수 있다"는 뜻이 되지 못한다.
실제 API 호출 결과만 신뢰한다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

#: 프록시/방화벽이 조직 정책으로 막았을 때 나타나는 신호.
EGRESS_MARKERS = (
    "proxyerror",
    "not in allowlist",
    "tunnel connection failed",
    "403 forbidden",
    "407 proxy",
)

#: KRX 계정이 필요해서 실패했을 때 나타나는 신호.
CREDENTIAL_MARKERS = ("krx_id", "krx_pw", "로그인", "login failed", "unauthorized")


def main() -> int:
    parser = argparse.ArgumentParser(description="SURGE30 데이터 접근 점검")
    parser.add_argument("--date", default=None, help="점검에 쓸 거래일 YYYYMMDD (기본: 최근 영업일)")
    args = parser.parse_args()

    checks: list[dict[str, object]] = []
    day = args.date or _recent_business_day()
    checks.append(_probe_pykrx_ohlcv(day))
    checks.append(_probe_pykrx_fundamental(day))
    checks.append(_probe_pykrx_cap(day))
    checks.append(_probe_fdr())

    credentials = bool(os.getenv("KRX_ID") and os.getenv("KRX_PW"))
    ok = any(check["name"] == "pykrx OHLCV 전종목" and check["ok"] for check in checks)
    blocker = _classify(checks)

    print(
        json.dumps(
            {
                "ok": ok,
                "probe_date": day,
                "krx_credentials_present": credentials,
                "blocker": blocker,
                "checks": checks,
                "next_action": _next_action(ok, blocker, credentials),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if ok else 2


def _probe_pykrx_ohlcv(day: str) -> dict[str, object]:
    try:
        from pykrx import stock

        frame = stock.get_market_ohlcv_by_ticker(day, market="KOSPI")
        count = 0 if frame is None else len(frame)
        return _result("pykrx OHLCV 전종목", count > 0, f"{day} KOSPI {count}종목")
    except Exception as exc:
        return _result("pykrx OHLCV 전종목", False, f"{exc.__class__.__name__}: {exc}")


def _probe_pykrx_fundamental(day: str) -> dict[str, object]:
    try:
        from pykrx import stock

        frame = stock.get_market_fundamental_by_ticker(day, market="KOSPI")
        count = 0 if frame is None else len(frame)
        return _result("pykrx 재무지표(PER/PBR)", count > 0, f"{day} KOSPI {count}종목")
    except Exception as exc:
        return _result("pykrx 재무지표(PER/PBR)", False, f"{exc.__class__.__name__}: {exc}")


def _probe_pykrx_cap(day: str) -> dict[str, object]:
    try:
        from pykrx import stock

        frame = stock.get_market_cap_by_ticker(day, market="KOSPI")
        count = 0 if frame is None else len(frame)
        return _result("pykrx 시가총액", count > 0, f"{day} KOSPI {count}종목")
    except Exception as exc:
        return _result("pykrx 시가총액", False, f"{exc.__class__.__name__}: {exc}")


def _probe_fdr() -> dict[str, object]:
    try:
        import FinanceDataReader as fdr

        listing = fdr.StockListing("KRX")
        count = 0 if listing is None else len(listing)
        return _result("FinanceDataReader 상장목록", count > 0, f"{count}종목 (폴백 경로)")
    except Exception as exc:
        return _result("FinanceDataReader 상장목록", False, f"{exc.__class__.__name__}: {exc}")


def _classify(checks: list[dict[str, object]]) -> str:
    """실패 원인을 구분한다. 정책 차단과 인증 실패는 대응이 완전히 다르다."""

    details = " ".join(str(check["detail"]).lower() for check in checks if not check["ok"])
    if not details:
        return "none"
    if any(marker in details for marker in EGRESS_MARKERS):
        return "egress_policy_blocked"
    if any(marker in details for marker in CREDENTIAL_MARKERS):
        return "krx_credentials_required"
    return "unknown"


def _next_action(ok: bool, blocker: str, credentials: bool) -> str:
    if ok:
        return (
            "python scripts/surge_mine_rules.py --source krx --start 20180102 "
            "--panel-cache data/surge_panel --verbose"
        )
    if blocker == "egress_policy_blocked":
        return (
            "이 환경의 이그레스 정책이 시세 호스트를 막고 있습니다. 우회하지 말고 "
            "EC2 또는 GitHub Actions(surge-mine-rules 워크플로우)에서 실행하세요."
        )
    if blocker == "krx_credentials_required" or not credentials:
        return "KRX_ID / KRX_PW 환경변수를 설정한 뒤 다시 실행하세요."
    return "pykrx 호출이 실패했습니다. 위 checks 의 오류 메시지를 확인하세요."


def _result(name: str, ok: bool, detail: str) -> dict[str, object]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def _recent_business_day() -> str:
    import datetime as dt

    day = dt.date.today() - dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day.strftime("%Y%m%d")


if __name__ == "__main__":
    raise SystemExit(main())
