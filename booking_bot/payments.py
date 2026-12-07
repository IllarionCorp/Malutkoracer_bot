from urllib.parse import urlsplit


RESERVED_STATUSES = frozenset({"pending_payment", "pending_confirmation", "active"})
PENDING_STATUSES = frozenset({"pending_payment", "pending_confirmation"})
STATUS_LABELS = {
    "pending_payment": "Ожидает оплаты",
    "pending_confirmation": "Оплата на проверке у администратора",
    "active": "Подтверждена",
    "cancelled": "Отменена",
    "rejected": "Отклонена администратором",
}


def normalize_payment_url(value: str) -> str:
    message = "Отправь корректную HTTPS-ссылку на сбор денег, например https://example.com/collection."
    if not isinstance(value, str):
        raise ValueError(message)
    url = value.strip()
    if not url or len(url) > 2048 or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        raise ValueError(message)
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None
                 and parsed.password is None and (parsed.port is None or 1 <= parsed.port <= 65535))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(message)
    return url
