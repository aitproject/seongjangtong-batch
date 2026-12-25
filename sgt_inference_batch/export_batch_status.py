"""
독립 배치 상태 JSON 생성 스크립트 (기존 배치 로직과 무관하게 읽기 전용으로 DB 집계)
- 암호화된 DB(data/seongjangtong7y.db.enc)를 임시 복호화(읽기 전용)하여 각 테이블 건수 및 최신 날짜를 집계
- batch_status.json 파일 생성 후 임시 복호화 파일은 즉시 삭제
"""
import argparse
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet


KST = timezone(timedelta(hours=9))

DATE_TABLES = [
    "daily_price",
    "investor_trading",
    "short_selling",
    "valuation_daily",
    "etf_data",
    "corporate_events",
    "ai_inference_results",
]


def _resolve_target_date(arg_date: str | None, batch_args_path: Path) -> str:
    if arg_date:
        return arg_date
    if batch_args_path.exists():
        text = batch_args_path.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"--end\s+(\d{8})", text)
        if m:
            return m.group(1)
    return datetime.now(KST).strftime("%Y%m%d")


def _collect_db_summary(db_path: Path) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()

        # 1. stock_master 현황
        today_prefix = datetime.now(KST).strftime("%Y-%m-%d")
        stock_master = {"total": 0, "active": 0, "delisted": 0, "today_updated_count": 0, "updated_at": None}
        try:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'ACTIVE' THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN status = 'DELISTED' THEN 1 ELSE 0 END) AS delisted,
                    SUM(CASE WHEN substr(updated_at, 1, 10) = ? THEN 1 ELSE 0 END) AS today_updated_count,
                    MAX(updated_at) AS updated_at
                FROM stock_master
                """,
                (today_prefix,),
            )
            row = cur.fetchone()
            if row:
                stock_master = {
                    "total": row["total"] or 0,
                    "active": row["active"] or 0,
                    "delisted": row["delisted"] or 0,
                    "today_updated_count": row["today_updated_count"] or 0,
                    "updated_at": row["updated_at"],
                }
        except Exception:
            pass

        # 2. 날짜별 테이블 현황
        tables = {}
        for table in DATE_TABLES:
            try:
                cur.execute(f"SELECT MAX(date) AS latest_date, COUNT(*) AS total_count FROM {table}")
                row = cur.fetchone()
                latest_date = row["latest_date"] if row else None
                total_count = row["total_count"] if row else 0
                latest_count = 0
                if latest_date:
                    cur.execute(f"SELECT COUNT(*) FROM {table} WHERE date = ?", (latest_date,))
                    latest_count = cur.fetchone()[0] or 0
                tables[table] = {
                    "latest_date": latest_date,
                    "latest_count": latest_count,
                    "total_count": total_count,
                }
            except Exception as e:
                tables[table] = {"error": str(e)}

        # 3. 최근 batch_log 이력 (최근 15건)
        recent_logs = []
        try:
            cur.execute(
                """
                SELECT script_name, status, records, started_at, finished_at, message
                FROM batch_log
                ORDER BY id DESC
                LIMIT 15
                """
            )
            recent_logs = [dict(r) for r in cur.fetchall()]
        except Exception:
            pass

        return {
            "stock_master": stock_master,
            "tables": tables,
            "recent_logs": recent_logs,
        }
    finally:
        conn.close()


def build_status(status: str, part: str, target_date: str | None, out_path: Path, db_path: Path | None) -> dict:
    base_dir = Path(__file__).resolve().parent
    enc_db = base_dir / "data" / "seongjangtong7y.db.enc"
    plain_db = db_path if db_path else (base_dir / "data" / "seongjangtong7y.db")
    resolved_target = _resolve_target_date(target_date, base_dir / "batch_args.txt")

    payload = {
        "status": status,
        "part": part,
        "target_date": resolved_target,
        "updated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "stock_master": None,
        "tables": {},
        "recent_logs": [],
    }

    tmp_path = None
    try:
        key = os.environ.get("DB_ENCRYPTION_KEY")
        if enc_db.exists() and key:
            cipher = Fernet(key.encode("utf-8"))
            decrypted = cipher.decrypt(enc_db.read_bytes())
            with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
                tf.write(decrypted)
                tmp_path = Path(tf.name)
            summary = _collect_db_summary(tmp_path)
            payload.update(summary)
        elif plain_db.exists():
            summary = _collect_db_summary(plain_db)
            payload.update(summary)
        else:
            payload["note"] = "DB 파일을 찾을 수 없어 상태 메타 정보만 기록했습니다."
    except Exception as e:
        payload["note"] = f"DB 요약 조회 중 예외 발생: {e}"
    finally:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"✅ 배치 상태 저장 완료: {out_path} (status={status}, part={part}, target_date={resolved_target})")
    return payload


def main():
    parser = argparse.ArgumentParser(description="배치 상태 요약 JSON 생성 (읽기 전용)")
    parser.add_argument("--status", required=True, choices=["SUCCESS", "HOLIDAY", "FAILED"])
    parser.add_argument("--part", required=True)
    parser.add_argument("--target-date", default=None)
    parser.add_argument("--out", default="batch_status.json")
    parser.add_argument("--db", default=None)
    args = parser.parse_args()

    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = Path(__file__).resolve().parent / out_path
    db_path = Path(args.db) if args.db else None

    build_status(args.status, args.part, args.target_date, out_path, db_path)


if __name__ == "__main__":
    main()
