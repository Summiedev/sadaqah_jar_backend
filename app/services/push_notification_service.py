"""Firebase Cloud Messaging delivery for registered user devices."""

import json
import logging
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import settings
from app.users.models import UserDevice

logger = logging.getLogger(__name__)


def _load_credential():
    """Load a Firebase service-account certificate from JSON env or a file.

    Returns ``(credential, source, reason)``. ``credential`` is ``None`` when
    push delivery is not configured or credentials are invalid; ``reason``
    explains which case applies.
    """
    raw_json = (settings.FCM_SERVICE_ACCOUNT_JSON or "").strip()
    if raw_json:
        try:
            data = json.loads(raw_json)
        except json.JSONDecodeError:
            logger.error("FCM_SERVICE_ACCOUNT_JSON is not valid JSON")
            return None, "FCM_SERVICE_ACCOUNT_JSON", "invalid_credentials"
        if not isinstance(data, dict):
            logger.error("FCM_SERVICE_ACCOUNT_JSON must contain a JSON object")
            return None, "FCM_SERVICE_ACCOUNT_JSON", "invalid_credentials"
        try:
            from firebase_admin import credentials

            return credentials.Certificate(data), "FCM_SERVICE_ACCOUNT_JSON", None
        except Exception:
            logger.exception("Unable to parse FCM_SERVICE_ACCOUNT_JSON")
            return None, "FCM_SERVICE_ACCOUNT_JSON", "invalid_credentials"

    if not settings.FCM_SERVICE_ACCOUNT_PATH:
        return None, None, "not_configured"

    credential_path = Path(settings.FCM_SERVICE_ACCOUNT_PATH)
    if not credential_path.is_file():
        logger.error("FCM service-account file does not exist: %s", credential_path)
        return None, str(credential_path), "credential_file_missing"
    try:
        from firebase_admin import credentials

        return credentials.Certificate(str(credential_path)), str(credential_path), None
    except Exception:
        logger.exception("Unable to parse FCM service-account file: %s", credential_path)
        return None, str(credential_path), "invalid_credentials"


def _get_messaging(credential):
    try:
        import firebase_admin
        from firebase_admin import messaging
    except Exception:
        logger.exception("Firebase Admin SDK import failed")
        return None
    try:
        firebase_admin.get_app()
    except ValueError:
        try:
            firebase_admin.initialize_app(credential)
        except Exception:
            logger.exception("Unable to initialize Firebase Admin SDK")
            return None
    return messaging


def _firebase_messaging():
    """Initialize Firebase once, only when push delivery is configured."""
    credential, _source, _reason = _load_credential()
    if credential is None:
        return None
    return _get_messaging(credential)


def validate_push_configuration() -> dict:
    """Validate push delivery configuration at startup.

    Returns a status dict describing whether push delivery is enabled and,
    if not, why. This never raises: a misconfigured or absent FCM setup must
    degrade gracefully to a no-op rather than crashing the API. The result
    is intended to be logged at startup so operators immediately see whether
    push is live.
    """
    credential, source, reason = _load_credential()
    if credential is None:
        logger.warning("Push delivery DISABLED: %s (source=%s)", reason, source or "unset")
        return {"enabled": False, "reason": reason}

    messaging = _get_messaging(credential)
    if messaging is None:
        logger.error("Push delivery DISABLED: Firebase Admin SDK failed to initialize")
        return {"enabled": False, "reason": "init_failed"}

    logger.info("Push delivery ENABLED via FCM (%s)", source)
    return {"enabled": True, "reason": None}


def send_push_notification(
    db: Session,
    *,
    user_id: int,
    title: str,
    body: str,
    notification_type: str = "general",
    data: dict[str, str] | None = None,
) -> int:
    """Send to every active device token registered for one user."""
    messaging = _firebase_messaging()
    if messaging is None:
        logger.error(
            "Push delivery skipped for user %s: Firebase is not configured or could not initialize",
            user_id,
        )
        return 0
    # Include both `notification_type` (backwards-compat) and `type` (client expectation)
    merged_data = {"notification_type": notification_type, "type": notification_type}
    if data:
        merged_data.update({str(key): str(value) for key, value in data.items()})
    devices = (
        db.query(UserDevice)
        .filter(UserDevice.user_id == user_id, UserDevice.push_token.is_not(None))
        .all()
    )
    # The same token can be registered more than once (reinstall, device row
    # recreated, two installs sharing a token). Sending to each row would push
    # the identical notification twice, so collapse to unique tokens.
    seen_tokens: set[str] = set()
    unique_devices = []
    for device in devices:
        token = (device.push_token or "").strip()
        if not token or token in seen_tokens:
            continue
        seen_tokens.add(token)
        unique_devices.append(device)
    devices = unique_devices
    if not devices:
        logger.warning(
            "Push delivery skipped for user %s: no registered device token",
            user_id,
        )
        return 0
    # Badge/count so the OS shows "how much is waiting" instead of stacking an
    # unbounded number of stale pips. Opening the in-app notification list
    # clears it again (see the client's cancelAll on open).
    unread_count = 0
    try:
        from app.services.notification_service import get_unread_count

        unread_count = get_unread_count(db, user_id)
    except Exception:  # pragma: no cover - badge is cosmetic
        unread_count = 0
    delivered = 0
    for device in devices:
        try:
            message_id = messaging.send(
                messaging.Message(
                    token=device.push_token,
                    notification=messaging.Notification(title=title, body=body),
                    android=messaging.AndroidConfig(
                        priority="high",
                        notification=messaging.AndroidNotification(
                            channel_id="mizan_reminders_v2",
                            icon="ic_stat_mizan",
                            # Keep reminders visible in Android's status shade
                            # with the same warm brand accent used by Mizan.
                            color="#A96F43",
                            sound="default",
                            notification_count=unread_count,
                        ),
                    ),
                    apns=messaging.APNSConfig(
                        payload=messaging.APNSPayload(
                            aps=messaging.Aps(
                                badge=unread_count,
                                sound="default",
                            )
                        )
                    ),
                    data=merged_data,
                )
            )
            delivered += 1
            logger.info(
                "FCM delivered user=%s device=%s message=%s type=%s",
                user_id,
                device.id,
                message_id,
                notification_type,
            )
        except Exception as exc:
            code = str(getattr(exc, "code", "")).lower()
            error_text = str(exc).lower()
            if code in {
                "registration-token-not-registered",
                "invalid-registration-token",
            } or any(
                marker in error_text
                for marker in (
                    "notregistered",
                    "not registered",
                    "unregistered",
                    "invalid-registration-token",
                )
            ):
                # FCM will keep returning this token forever unless it is
                # removed. The next app launch/token-refresh registers the
                # replacement token for the device.
                device.push_token = None
            logger.warning("FCM delivery failed for device %s: %s", device.id, exc)
    db.flush()
    return delivered
