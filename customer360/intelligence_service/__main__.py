import argparse
from pathlib import Path
import uvicorn

from .config import IntelligenceServiceSettings
from .database import IntelligenceDatabase, apply_migrations
from .ingest import publish


def main():
    parser=argparse.ArgumentParser()
    sub=parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate")
    sub.add_parser("import").add_argument("file",type=Path)
    admin=sub.add_parser("bootstrap-admin")
    admin.add_argument("--staff-id",required=True)
    serve=sub.add_parser("serve")
    serve.add_argument("--host",default="127.0.0.1")
    serve.add_argument("--port",type=int,default=8080)
    args=parser.parse_args()
    settings=IntelligenceServiceSettings.from_env()
    if args.command=="serve":
        uvicorn.run("customer360.intelligence_service.app:create_app",factory=True,host=args.host,port=args.port,proxy_headers=False,server_header=False)
    elif args.command=="migrate":
        print(apply_migrations(settings.database_url))
    else:
        db=IntelligenceDatabase(settings)
        db.open()
        try:
            if args.command=="import":
                print(publish(db,args.file))
            else:
                if not settings.dingtalk_corp_id:
                    parser.error("CUSTOMER360_DINGTALK_CORP_ID is required")
                db.bootstrap_admin(corp_id=settings.dingtalk_corp_id,staff_id=args.staff_id)
        finally:
            db.close()

if __name__=="__main__":
    main()
