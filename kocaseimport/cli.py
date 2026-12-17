from __future__ import annotations

import argparse
import json

from .pipeline import Pipeline
from .reviews import DraftPending


def main() -> None:
    p = argparse.ArgumentParser(description="헌법재판소·대법원·하급심 판례를 가져옵니다.")
    p.add_argument("case_number")
    p.add_argument("--court", default="", help="법원명 또는 지원명까지 포함한 법원명")
    p.add_argument("--live", action="store_true", help="실제 Wikimedia 업로드/편집 수행")
    p.add_argument("--source", choices=("auto", "ccourt", "scourt", "law-text"), default="auto",
                   help="PDF 우선 자동 선택, 헌법재판소, 대법원 판례속보 또는 국가법령정보센터 전문")
    p.add_argument("--pdf-url", "--source-url", default="",
                   help="공식 PDF, 대법원 판례속보 상세 주소 또는 국가법령정보센터 판례 주소")
    args = p.parse_args()
    from .errors import PublicJobError, describe_failure
    try:
        manifest = Pipeline().run(args.case_number, live=args.live, pdf_url_override=args.pdf_url,
                                  source=args.source, court=args.court)
    except DraftPending:
        p.error('기존 초안의 변경은 웹에서 차이를 확인하고 승인하세요.')
    except PublicJobError as error:
        failure = describe_failure({'code': error.code, **error.context})
        p.error(f"{failure['title']} · {failure['message']} {failure['action']}")
    except ValueError as error:
        p.error(str(error))
    print(json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
