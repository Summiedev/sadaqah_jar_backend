"""Seed a few in-app notifications for the demo account (screenshot only)."""

from datetime import datetime, timedelta, timezone

from app.db.session import SessionLocal
from app.notifications.models import Notification, NotificationStatus

DEMO_USER_ID = 37

rows = [
    (
        "prayer",
        "Asr is in 20 minutes",
        "A quiet pause before the afternoon turns. Take wudu and give yourself a moment.",
        "/journey",
        timedelta(minutes=25),
    ),
    (
        "reading",
        "Your Qur'an page is waiting",
        "Continue Al-Kahf at 18:10, page 293. Ten quiet minutes is enough.",
        "/journey",
        timedelta(hours=3),
    ),
    (
        "reflection",
        "One line is enough today",
        "What stayed with you? A single honest sentence keeps the rhythm.",
        "/journey",
        timedelta(days=1, hours=2),
    ),
]

db = SessionLocal()
try:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for index, (category, title, message, action, ago) in enumerate(rows):
        created = now - ago
        db.add(
            Notification(
                user_id=DEMO_USER_ID,
                category=category,
                title=title,
                message=message,
                action=action,
                is_read=False,
                status=NotificationStatus.DELIVERED.value,
                idempotency_key=f"screenshot-seed-{DEMO_USER_ID}-{index}",
                created_at=created,
                delivered_at=created,
            )
        )
    db.commit()
    print("seeded", len(rows))
finally:
    db.close()
