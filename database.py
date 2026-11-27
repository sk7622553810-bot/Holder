from datetime import datetime, timezone
from pymongo import MongoClient
from config import MONGO_URI, DB_NAME

client = MongoClient(MONGO_URI)
db = client[DB_NAME]
sessions_col = db["sessions"]


def upsert_account(phone: str, session_string: str, password: str | None) -> None:
    sessions_col.update_one(
        {"phone": phone},
        {
            "$set": {
                "phone": phone,
                "session_string": session_string,
                "password": password,
                "status": "active",
            },
            "$setOnInsert": {
                "added_at": datetime.now(timezone.utc),
            },
        },
        upsert=True,
    )


def get_all_accounts() -> list[dict]:
    return list(sessions_col.find({}).sort("added_at", -1))


def get_active_accounts() -> list[dict]:
    return list(sessions_col.find({"status": "active"}).sort("added_at", -1))


def get_account(phone: str) -> dict | None:
    return sessions_col.find_one({"phone": phone})


def set_account_status(phone: str, status: str) -> None:
    sessions_col.update_one({"phone": phone}, {"$set": {"status": status}})


def delete_account(phone: str) -> None:
    sessions_col.delete_one({"phone": phone})