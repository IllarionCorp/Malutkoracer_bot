import asyncio
from contextlib import suppress
from datetime import datetime, timedelta
import logging

from telegram import Bot, InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from .config import Settings
from .service import money
from .storage import BookingStore, SPECTATOR_CAPACITY, WindowNotification


logger = logging.getLogger(__name__)


class WindowNotifier:
    def __init__(self, settings: Settings, store: BookingStore):
        self.settings = settings
        self.store = store
        self.task: asyncio.Task | None = None

    def start(self, bot: Bot) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(bot), name="window-notifications")

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    def message(self, notification: WindowNotification) -> tuple[str, Keyboard]:
        window = notification.window
        start = datetime.fromtimestamp(window.starts_at, self.settings.timezone).strftime("%d.%m.%Y %H:%M")
        end = datetime.fromtimestamp(window.ends_at, self.settings.timezone).strftime("%d.%m.%Y %H:%M")
        opened = notification.event == "opened"
        title = "Открыто новое окно записи!" if opened else "Запись в окно закрыта администратором."
        text = (f"{self.settings.track_name}\n\n{title}\nОкно #{window.id}\n{start} — {end}\n"
                f"Время: {self.settings.timezone.key}.\n")
        if opened:
            text += (f"\nС человека: {money(window.hourly_price)}/ч. Мест для участников: {window.capacity}.\n"
                     f"Зрители — бесплатно, до {SPECTATOR_CAPACITY} машин на окно.")
            rows = [[Button("Участник", callback_data=f"window:{window.id}"),
                     Button("Зритель", callback_data=f"spectator_window:{window.id}")],
                    [Button("Места и участники", callback_data=f"participants:{window.id}:0")]]
        else:
            text += "\nНовые записи не принимаются. Уже созданные брони участников и записи зрителей сохраняются."
            rows = [[Button("Мои брони", callback_data="my:0")],
                    [Button("Мои записи зрителем", callback_data="spectator_my:0")]]
        return text, Keyboard(rows)

    async def deliver(self, bot: Bot, notification: WindowNotification) -> float:
        text, keyboard = self.message(notification)
        try:
            await bot.send_message(notification.user_id, text, reply_markup=keyboard)
        except RetryAfter as error:
            retry_after = error.retry_after
            return (retry_after.total_seconds() if isinstance(retry_after, timedelta) else retry_after) + 0.1
        except Forbidden:
            await asyncio.to_thread(self.store.disable_notifications, notification.user_id)
            return 0.05
        except BadRequest as error:
            # Некорректный адрес или сообщение не должны останавливать всю очередь.
            logger.warning("Не доставлено оповещение %s: %s", notification.id, type(error).__name__)
        except NetworkError as error:
            logger.warning("Оповещение %s ожидает повторной отправки: %s", notification.id, type(error).__name__)
            return 5.0
        except TelegramError as error:
            logger.warning("Не доставлено оповещение %s: %s", notification.id, type(error).__name__)
        await asyncio.to_thread(self.store.complete_window_notification, notification.id)
        # Отправляем последовательно с паузой; основной обработчик бота продолжает работать.
        return 0.05

    async def run(self, bot: Bot) -> None:
        while True:
            try:
                notification = await asyncio.to_thread(self.store.next_window_notification)
                delay = await self.deliver(bot, notification) if notification else 1.0
            except Exception as error:
                # Очередь остаётся в PostgreSQL, в том числе при временной недоступности базы.
                logger.warning("Рассылка временно приостановлена: %s", type(error).__name__)
                delay = 5.0
            await asyncio.sleep(delay)
