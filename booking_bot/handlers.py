from datetime import date, datetime
import logging
import secrets

from telegram import BotCommand, InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard, InputFile, Message, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters

from .config import Settings
from .exports import roster_markdown
from .notifications import WindowNotifier
from .payments import PENDING_STATUSES, RESERVED_STATUSES, STATUS_LABELS, normalize_payment_url
from .pricing import per_car_hourly_price
from .service import BookingService, money, normalize_map_url, normalize_plate, parse_price
from .storage import Availability, Booking, BookingError, Participant, SPECTATOR_CAPACITY, SpectatorBooking


logger = logging.getLogger(__name__)
PAGE_SIZE = 5
FLOW_LIFETIME = 15 * 60


def grid(buttons: list[Button], columns: int = 2) -> list[list[Button]]:
    return [buttons[index:index + columns] for index in range(0, len(buttons), columns)]


class TrackBot:
    def __init__(self, settings: Settings, service: BookingService):
        self.settings = settings
        self.service = service
        self.store = service.store

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.settings.admin_ids

    async def remember_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat and update.effective_chat.type == "private" and update.effective_user:
            self.store.remember_user(update.effective_user.id, int(self.service.now().timestamp()))

    def local(self, timestamp: int, pattern: str = "%d.%m.%Y %H:%M") -> str:
        return datetime.fromtimestamp(timestamp, self.settings.timezone).strftime(pattern)

    def window_text(self, window: Availability, *, admin: bool = False) -> str:
        text = (f"{self.local(window.starts_at)} — {self.local(window.ends_at, '%H:%M')} · "
                f"{money(window.hourly_price)}/ч с человека · мест: {window.capacity}")
        if admin and window.total_hourly_price is not None:
            text += f"\nОбщая цена часа: {money(window.total_hourly_price)}"
        if admin:
            text += "\nСсылка на сбор: " + ("добавлена" if window.payment_url else "нужно добавить")
        return text

    def participant_text(self, participant: Participant) -> str:
        nickname = (f"@{participant.username}" if participant.username else
                    f"{' '.join(participant.full_name.split())[:80]} (без username)")
        return (f"{nickname} — {participant.hours} ч\n"
                f"{self.local(participant.starts_at)} — {self.local(participant.ends_at)}")

    def booking_text(self, booking: Booking, *, admin: bool = False) -> str:
        text = (
            f"Бронь #{booking.id}\n"
            f"Статус: {STATUS_LABELS[booking.status]}\n"
            f"{self.local(booking.starts_at)} — {self.local(booking.ends_at)}\n"
            f"Авто: {booking.car_plate}\n"
            f"{booking.hours} ч × {money(booking.hourly_price)} = {money(booking.total_price)}"
        )
        if admin:
            username = f" (@{booking.username})" if booking.username else ""
            text += f"\nКлиент: {booking.full_name}{username}\nTelegram ID: {booking.user_id}"
        return text

    def main_keyboard(self, user_id: int) -> Keyboard:
        rows = [[Button("Забронировать трек", callback_data="book:start")],
                [Button("Места и участники", callback_data="schedule:0")],
                [Button("Мои брони", callback_data="my:0")],
                [Button("Правила", callback_data="rules"), Button("Схема проезда", callback_data="directions")]]
        if self.is_admin(user_id):
            rows.append([Button("Управление треком", callback_data="admin:menu")])
        return Keyboard(rows)

    def new_flow(self, context: ContextTypes.DEFAULT_TYPE, stage: str, **values) -> dict:
        flow = {"stage": stage, "expires": int(self.service.now().timestamp()) + FLOW_LIFETIME,
                "nonce": secrets.token_hex(8), **values}
        context.user_data["flow"] = flow
        return flow

    def flow(self, context: ContextTypes.DEFAULT_TYPE, stage: str | None = None) -> dict:
        flow = context.user_data.get("flow")
        if not flow or flow["expires"] <= int(self.service.now().timestamp()) or (stage and flow["stage"] != stage):
            context.user_data.pop("flow", None)
            raise BookingError("Этот шаг устарел. Начни заново: /book или /admin.")
        return flow

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.pop("flow", None)
        await update.message.reply_text(
            f"{self.settings.track_name}\n\nВыбери свободное время, количество часов и укажи госномер. "
            f"Я покажу стоимость и ссылку на сбор. После оплаты бронь подтвердит администратор.\n\n"
            f"Можно записаться зрителем бесплатно: выбери окно и введи госномер. "
            f"До {SPECTATOR_CAPACITY} машин зрителей на окно.\n\n"
            f"Я сообщу о новых окнах и закрытии записи.\n\nВремя: {self.settings.timezone.key}.",
            reply_markup=self.main_keyboard(update.effective_user.id),
        )

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        text = ("/book — забронировать трек\n/schedule — места и участники\n"
                "/rules — правила посещения\n/directions — схема проезда\n"
                "/my — мои брони и отмена\n/cancel — прервать ввод\n"
                "/id — мой Telegram ID\n\nБронь оформляется на целое число часов. "
                "Цена часа с человека рассчитана из общей цены часа и максимума машин. "
                "Стоимость брони равна этой цене, умноженной на длительность. "
                "После создания заявки оплати по ссылке окна и нажми «Я оплатил». "
                "Бронь подтвердит администратор после проверки оплаты. "
                "Отменить свою бронь можно до начала сеанса.\n\n"
                f"Зрители записываются бесплатно на всё окно: нужен только госномер. "
                f"Лимит — {SPECTATOR_CAPACITY} машин зрителей на окно, отдельно от участников. "
                "Запись подтверждается сразу, отменить её можно до начала окна. "
                "Список доступен в /my → «Мои записи зрителем».")
        if self.is_admin(update.effective_user.id):
            text += "\n\n/admin — управление\n/addslot — добавить дату, время, цену и места\n/slots — окна записи"
        await update.message.reply_text(text)

    async def identity(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(f"Твой Telegram ID: {update.effective_user.id}")

    async def abort(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.pop("flow", None)
        await update.message.reply_text("Ввод отменён. Созданные брони можно посмотреть в /my.",
                                        reply_markup=self.main_keyboard(update.effective_user.id))

    async def book_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.pop("flow", None)
        await self.show_booking_types(update.message)

    async def my_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.pop("flow", None)
        await self.show_bookings(update.message, update.effective_user.id, 0)

    async def schedule_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.pop("flow", None)
        await self.show_dates(update.message, 0, public=True)

    async def rules_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.show_rules(update.message)

    async def directions_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.show_directions(update.message)

    async def show_rules(self, message: Message) -> None:
        rules = self.store.track_info().rules_text
        text = "Правила посещения\n\n" + rules if rules else "Правила посещения пока не опубликованы. Уточни их у администратора."
        await message.reply_text(text, reply_markup=Keyboard([[Button("В меню", callback_data="home")]]))

    async def show_directions(self, message: Message) -> None:
        url = self.store.track_info().directions_url
        rows = []
        if url:
            text = f"Схема проезда — {self.settings.track_name}\n\nОткрой Яндекс Карты, чтобы посмотреть расположение трека и маршрут."
            rows.append([Button("Открыть Яндекс Карты", url=url)])
        else:
            text = "Схема проезда пока не опубликована. Уточни адрес у администратора."
        rows.append([Button("В меню", callback_data="home")])
        await message.reply_text(text, reply_markup=Keyboard(rows))

    async def admin_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_admin(update.effective_user.id):
            await update.message.reply_text("Эта команда доступна администратору.")
            return
        context.user_data.pop("flow", None)
        await self.show_admin(update.message)

    async def add_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_admin(update.effective_user.id):
            await update.message.reply_text("Эта команда доступна администратору.")
            return
        await self.begin_window(update.message, context)

    async def slots_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.is_admin(update.effective_user.id):
            await update.message.reply_text("Эта команда доступна администратору.")
            return
        context.user_data.pop("flow", None)
        await self.show_windows(update.message, 0)

    async def show_booking_types(self, message: Message) -> None:
        await message.reply_text(
            f"Как хочешь посетить трек?\n\nУчастник — платная бронь по часам.\n"
            f"Зритель — бесплатно на всё окно, нужен только госномер. "
            f"До {SPECTATOR_CAPACITY} машин зрителей на окно.",
            reply_markup=Keyboard([
                [Button("Участник", callback_data="book:0"), Button("Зритель", callback_data="spectators:0")],
                [Button("В меню", callback_data="home")],
            ]),
        )

    def spectator_window_text(self, window: Availability) -> str:
        return (f"{self.local(window.starts_at)} — {self.local(window.ends_at, '%H:%M')} · бесплатно · "
                f"мест для машин зрителей: {self.store.spectator_remaining(window.id)} из {SPECTATOR_CAPACITY}")

    def spectator_text(self, booking: SpectatorBooking, *, admin: bool = False) -> str:
        status = "подтверждена" if booking.status == "active" else "отменена"
        text = (f"Запись зрителя #{booking.id} · окно #{booking.window_id}\nСтатус: {status}\n"
                f"{self.local(booking.starts_at)} — {self.local(booking.ends_at)}\n"
                f"Авто: {booking.car_plate}\nБесплатно — оплата не требуется.")
        if admin:
            username = f" (@{booking.username})" if booking.username else ""
            text += f"\nЗритель: {booking.full_name}{username}\nTelegram ID: {booking.user_id}"
        return text

    async def show_dates(self, message: Message, page: int, *, public: bool = False, spectator: bool = False) -> None:
        now = self.service.now()
        prefix = "schedule" if public else "spectators" if spectator else "book"
        day_prefix = "schedule_day" if public else "spectator_day" if spectator else "day"
        days = sorted({self.local(window.starts_at, "%Y-%m-%d")
                       for window in self.store.windows(int(now.timestamp()), include_closed=public)
                       if public or (self.service.spectator_available(window) if spectator else self.service.starts(window))})
        buttons = [Button(datetime.fromisoformat(day).strftime("%d.%m.%Y"), callback_data=f"{day_prefix}:{day}")
                   for day in days[page * 10:(page + 1) * 10]]
        rows = grid(buttons)
        navigation = []
        if page:
            navigation.append(Button("← Назад", callback_data=f"{prefix}:{page - 1}"))
        if len(days) > (page + 1) * 10:
            navigation.append(Button("Дальше →", callback_data=f"{prefix}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        if not public:
            rows.append([Button("Выбрать тип участия", callback_data="book:start")])
        rows.append([Button("В меню", callback_data="home")])
        text = "Выбери дату:" if buttons else (
            "Расписание пока не опубликовано." if public else
            "Свободных дат пока нет. Администратор добавит время для записи."
        )
        if spectator:
            text = "Запись зрителем — бесплатно.\n" + text
        await message.reply_text(text, reply_markup=Keyboard(rows))

    async def show_day(self, message: Message, day: date, *, public: bool = False, spectator: bool = False) -> None:
        windows = [window for window in self.store.windows(int(self.service.now().timestamp()), include_closed=public)
                   if self.local(window.starts_at, "%Y-%m-%d") == day.isoformat()
                   and (public or (self.service.spectator_available(window) if spectator else self.service.starts(window)))]
        rows = [[Button((self.spectator_window_text(window) if spectator else self.window_text(window))
                        + (" · запись закрыта" if window.status == "closed" else ""),
                        callback_data=f"participants:{window.id}:0" if public else
                        f"spectator_window:{window.id}" if spectator else f"window:{window.id}")]
                for window in windows]
        rows.append([Button("Выбрать другую дату", callback_data="schedule:0" if public else "spectators:0" if spectator else "book:0")])
        title = "Выбери окно для бесплатной записи зрителем:" if spectator else "Выбери окно и тариф:"
        await message.reply_text(title if windows else "На эту дату свободного времени уже нет.",
                                 reply_markup=Keyboard(rows))

    async def show_starts(self, message: Message, window_id: int) -> None:
        window = self.service.window(window_id)
        if not window.payment_url:
            raise BookingError("Администратор ещё не добавил ссылку на сбор для этого окна. Попробуй позже.")
        rows = grid([Button(f"{self.local(hour.starts_at, '%H:%M')} · мест: {hour.remaining}",
                            callback_data=f"start:{window_id}:{hour.starts_at}")
                     for hour in self.service.hour_availability(window) if hour.remaining > 0], 2)
        rows.append([Button("Места и участники этого окна", callback_data=f"participants:{window_id}:0")])
        rows.append([Button("К датам", callback_data="book:0")])
        await message.reply_text(f"{self.window_text(window)}\n\nВыбери время начала. Указано число мест на первый час; "
                                 "для всей брони остаток зависит от длительности.",
                                 reply_markup=Keyboard(rows))

    async def show_participants(self, message: Message, window_id: int, page: int) -> None:
        window = self.store.get_window(window_id)
        if window is None or window.ends_at <= int(self.service.now().timestamp()):
            raise BookingError("Это окно уже недоступно. Выбери дату: /schedule.")
        hours = self.service.hour_availability(window)
        availability = [
            f"{self.local(hour.starts_at, '%H:%M')}–{self.local(hour.starts_at + 3600, '%H:%M')}: "
            f"осталось {hour.remaining if window.status == 'open' else 0} из {window.capacity}"
            for hour in hours
        ]
        people = self.store.participants(window.starts_at, window.ends_at, limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE)
        text = (f"{self.window_text(window)}\nВремя: {self.settings.timezone.key}.\n\n"
                + ("Запись закрыта. Новые брони не принимаются.\n\n" if window.status == "closed" else "")
                + "Свободные места по часам:\n" + ("\n".join(availability) or "Времени для новых броней уже нет.")
                + "\nМеста ожидающих оплаты и проверки заявок также зарезервированы."
                + "\n\nПодтверждённые участники (ник, часы и время):\n\n"
                + ("\n\n".join(self.participant_text(person) for person in people[:PAGE_SIZE]) or "Подтверждённых броней на этой странице нет."))
        spectators = self.store.spectators(window_id)
        spectator_names = [f"@{person.username}" if person.username else " ".join(person.full_name.split())[:80]
                           for person in spectators]
        text += (f"\n\nЗрители: {len(spectators)} из {SPECTATOR_CAPACITY} машин (бесплатно).\n"
                 + ("\n".join(spectator_names) or "Записей зрителей пока нет."))
        rows = []
        navigation = []
        if page:
            navigation.append(Button("← Назад", callback_data=f"participants:{window_id}:{page - 1}"))
        if len(people) > PAGE_SIZE:
            navigation.append(Button("Дальше →", callback_data=f"participants:{window_id}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        if window.status == "open" and any(hour.remaining > 0 for hour in hours):
            rows.append([Button("Забронировать место", callback_data=f"window:{window_id}")])
        if self.service.spectator_available(window):
            rows.append([Button("Зритель", callback_data=f"spectator_window:{window_id}")])
        rows.append([Button("Обновить", callback_data=f"participants:{window_id}:{page}")])
        rows.append([Button("К датам", callback_data="schedule:0")])
        await message.reply_text(text, reply_markup=Keyboard(rows))

    async def show_durations(self, message: Message, window_id: int, starts_at: int) -> None:
        window = self.service.window(window_id)
        durations = self.service.durations(window_id, starts_at)
        if not durations:
            raise BookingError("На это время уже нельзя записаться. Выбери другое: /book.")
        rows = grid([Button(f"{hours} ч · {money(window.hourly_price * hours)} · мест: "
                            f"{self.store.remaining(starts_at, starts_at + hours * 3600, window.capacity)}",
                            callback_data=f"hours:{window_id}:{starts_at}:{hours}") for hours in durations], 2)
        rows.append([Button("Другое время", callback_data=f"window:{window_id}")])
        await message.reply_text(f"Начало: {self.local(starts_at)}\nЦена часа с человека: {money(window.hourly_price)}\n\nСколько часов нужно?",
                                 reply_markup=Keyboard(rows))

    def review_buttons(self, booking: Booking) -> list[list[Button]]:
        rows = []
        if booking.status in PENDING_STATUSES and booking.payment_url:
            rows.append([Button(f"Открыть сбор для заявки #{booking.id}", url=booking.payment_url)])
        if booking.status == "pending_confirmation":
            rows.append([Button(f"Подтвердить оплату #{booking.id}", callback_data=f"admin:approve:{booking.id}")])
        if booking.status in PENDING_STATUSES:
            rows.append([Button(f"Отклонить заявку #{booking.id}", callback_data=f"admin:rejectask:{booking.id}")])
        return rows

    def payment_buttons(self, booking: Booking) -> list[list[Button]]:
        if booking.status != "pending_payment":
            return []
        return [
            [Button(f"Оплатить бронь #{booking.id}", url=booking.payment_url)],
            [Button(f"Я оплатил #{booking.id}", callback_data=f"paid:{booking.id}")],
        ]

    async def show_payment(self, message: Message, booking: Booking) -> None:
        if booking.status == "pending_payment":
            instructions = ("Место зарезервировано. Перейди по ссылке на сбор, оплати указанную сумму "
                            "и нажми «Я оплатил». Окончательно бронь подтвердит администратор.")
        elif booking.status == "pending_confirmation":
            instructions = "Ты сообщил об оплате. Ожидай проверки и подтверждения от администратора."
        else:
            instructions = "Бронь подтверждена администратором."
        rows = self.payment_buttons(booking)
        if booking.status in RESERVED_STATUSES and booking.starts_at > int(self.service.now().timestamp()):
            rows.append([Button("Отменить заявку", callback_data=f"cancelask:{booking.id}")])
        rows.append([Button("Мои брони", callback_data="my:0")])
        text = self.booking_text(booking) + "\n\n" + instructions
        if booking.payment_url:
            text += f"\n\nСсылка на сбор:\n{booking.payment_url}"
        await message.reply_text(text, reply_markup=Keyboard(rows))

    async def show_bookings(self, message: Message, user_id: int, page: int, *, admin: bool = False,
                            pending_only: bool = False) -> None:
        bookings = self.store.upcoming(int(self.service.now().timestamp()), user_id=None if admin else user_id,
                                       limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE, pending_only=pending_only,
                                       include_rejected=not admin)
        prefix = ("admin:pending" if pending_only else "admin:bookings") if admin else "my"
        rows = []
        for booking in bookings[:PAGE_SIZE]:
            if admin:
                rows.extend(self.review_buttons(booking))
            else:
                rows.extend(self.payment_buttons(booking))
                if booking.status in RESERVED_STATUSES and booking.starts_at > int(self.service.now().timestamp()):
                    rows.append([Button(f"Отменить #{booking.id}", callback_data=f"cancelask:{booking.id}")])
        navigation = []
        if page:
            navigation.append(Button("← Назад", callback_data=f"{prefix}:{page - 1}"))
        if len(bookings) > PAGE_SIZE:
            navigation.append(Button("Дальше →", callback_data=f"{prefix}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        if not admin:
            rows.append([Button("Мои записи зрителем", callback_data="spectator_my:0")])
        rows.append([Button("В меню", callback_data="admin:menu" if admin else "home")])
        text = "\n\n".join(self.booking_text(booking, admin=admin) for booking in bookings[:PAGE_SIZE])
        await message.reply_text(text or "Предстоящих броней нет.", reply_markup=Keyboard(rows))

    async def show_spectators(self, message: Message, user_id: int, page: int, *, admin: bool = False) -> None:
        now = int(self.service.now().timestamp())
        bookings = self.store.upcoming_spectators(now, user_id=None if admin else user_id,
                                                   limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE)
        prefix = "admin:spectators" if admin else "spectator_my"
        rows = []
        if not admin:
            rows.extend([[Button(f"Отменить запись зрителя #{booking.id}",
                                 callback_data=f"spectator_cancelask:{booking.id}")]
                         for booking in bookings[:PAGE_SIZE] if booking.starts_at > now])
        navigation = []
        if page:
            navigation.append(Button("← Назад", callback_data=f"{prefix}:{page - 1}"))
        if len(bookings) > PAGE_SIZE:
            navigation.append(Button("Дальше →", callback_data=f"{prefix}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        if not admin:
            rows.append([Button("Мои брони участников", callback_data="my:0")])
        rows.append([Button("В меню", callback_data="admin:menu" if admin else "home")])
        text = "\n\n".join(self.spectator_text(booking, admin=admin) for booking in bookings[:PAGE_SIZE])
        await message.reply_text(text or "Предстоящих записей зрителей нет.", reply_markup=Keyboard(rows))

    async def show_admin(self, message: Message) -> None:
        await message.reply_text("Управление гоночным треком", reply_markup=Keyboard([
            [Button("Добавить окно записи", callback_data="admin:add")],
            [Button("Окна записи", callback_data="admin:slots:0")],
            [Button("Оповестить о новом окне", callback_data="admin:announce_windows:0")],
            [Button("Все брони", callback_data="admin:bookings:0")],
            [Button("Зрители", callback_data="admin:spectators:0")],
            [Button("Выгрузить список .md", callback_data="admin:export:0")],
            [Button("Заявки и проверка оплаты", callback_data="admin:pending:0")],
            [Button("Изменить правила", callback_data="admin:rules")],
            [Button("Изменить схему проезда", callback_data="admin:directions")],
            [Button("В главное меню", callback_data="home")],
        ]))

    async def begin_window(self, message: Message, context: ContextTypes.DEFAULT_TYPE) -> None:
        self.new_flow(context, "admin_day")
        example = self.service.now().strftime("%d.%m.%Y")
        await message.reply_text(f"На какую дату открыть запись?\nУкажи ДД.ММ.ГГГГ, например {example}.\n\n/cancel — прервать ввод.")

    async def show_export_windows(self, message: Message, page: int) -> None:
        windows = self.store.export_windows(limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE)
        rows = [[Button(f"#{window.id} · {self.local(window.starts_at)} — {self.local(window.ends_at)}",
                        callback_data=f"admin:export_window:{window.id}")]
                for window in windows[:PAGE_SIZE]]
        navigation = []
        if page:
            navigation.append(Button("← Назад", callback_data=f"admin:export:{page - 1}"))
        if len(windows) > PAGE_SIZE:
            navigation.append(Button("Дальше →", callback_data=f"admin:export:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([Button("Управление", callback_data="admin:menu")])
        await message.reply_text("Выбери окно для выгрузки участников и зрителей в .md.\n"
                                 "Доступны также закрытые и прошедшие окна." if windows else "Окон для выгрузки пока нет.",
                                 reply_markup=Keyboard(rows))

    async def send_roster(self, message: Message, window_id: int) -> None:
        window, participants, spectators = self.store.window_roster(window_id)
        content = roster_markdown(window, participants, spectators, self.settings.timezone)
        filename = f"roster-{self.local(window.starts_at, '%Y-%m-%d')}-window-{window.id}.md"
        await message.reply_document(
            document=InputFile(content.encode("utf-8"), filename=filename),
            caption=f"Участники и зрители · окно #{window.id}\n"
                    f"{self.local(window.starts_at)} — {self.local(window.ends_at)}\n"
                    "Участники с подтверждёнными бронями и действующие записи зрителей.",
        )

    async def show_windows(self, message: Message, page: int) -> None:
        windows = self.store.windows(int(self.service.now().timestamp()))
        shown = windows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        text = "\n\n".join(f"Окно #{window.id}\n{self.window_text(window, admin=True)}" for window in shown)
        rows = [[Button(f"Закрыть запись в окно #{window.id}", callback_data=f"admin:closeask:{window.id}")]
                for window in shown]
        rows.extend([[Button(f"Ссылка на сбор для окна #{window.id}", callback_data=f"admin:payment:{window.id}")]
                     for window in shown])
        rows.extend([[Button(f"Оповестить об окне #{window.id}", callback_data=f"admin:announce:{window.id}")]
                     for window in shown if window.starts_at > int(self.service.now().timestamp())])
        navigation = []
        if page:
            navigation.append(Button("← Назад", callback_data=f"admin:slots:{page - 1}"))
        if len(windows) > (page + 1) * PAGE_SIZE:
            navigation.append(Button("Дальше →", callback_data=f"admin:slots:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([Button("Управление", callback_data="admin:menu")])
        await message.reply_text(text or "Окон записи пока нет. Добавь первое: /addslot.", reply_markup=Keyboard(rows))

    async def show_announcement_windows(self, message: Message, page: int) -> None:
        now = int(self.service.now().timestamp())
        windows = [window for window in self.store.windows(now) if window.starts_at > now]
        shown = windows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        rows = [[Button(f"#{window.id} · {self.local(window.starts_at)} — {self.local(window.ends_at, '%H:%M')}",
                        callback_data=f"admin:announce:{window.id}")]
                for window in shown]
        navigation = []
        if page:
            navigation.append(Button("← Назад", callback_data=f"admin:announce_windows:{page - 1}"))
        if len(windows) > (page + 1) * PAGE_SIZE:
            navigation.append(Button("Дальше →", callback_data=f"admin:announce_windows:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([Button("Управление", callback_data="admin:menu")])
        await message.reply_text("Выбери окно: оповещение будет отправлено всем пользователям." if shown else
                                 "Нет предстоящих открытых окон для оповещения.", reply_markup=Keyboard(rows))

    async def text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            flow = self.flow(context)
            text = update.message.text
            if flow["stage"].startswith("admin_") and not self.is_admin(update.effective_user.id):
                raise BookingError("Это действие доступно администратору.")
            match flow["stage"]:
                case "admin_rules":
                    rules = text.strip()
                    if not 1 <= len(rules) <= 3500:
                        raise BookingError("Отправь правила одним текстовым сообщением: от 1 до 3500 символов.")
                    self.store.set_rules(rules)
                    context.user_data.pop("flow", None)
                    await update.message.reply_text("Правила сохранены и доступны пользователям.", reply_markup=Keyboard([
                        [Button("Посмотреть правила", callback_data="rules")],
                        [Button("Управление", callback_data="admin:menu")],
                    ]))
                case "admin_directions":
                    url = normalize_map_url(text)
                    self.store.set_directions(url)
                    context.user_data.pop("flow", None)
                    await update.message.reply_text("Схема проезда сохранена и доступна пользователям.", reply_markup=Keyboard([
                        [Button("Открыть Яндекс Карты", url=url)],
                        [Button("Управление", callback_data="admin:menu")],
                    ]))
                case "admin_day":
                    flow["day"] = self.service.parse_day(text)
                    flow["stage"] = "admin_time"
                    await update.message.reply_text("Укажи начало и конец окна, например 10:00-20:00.\nВремя местное: " + self.settings.timezone.key)
                case "admin_time":
                    flow["starts_at"], flow["ends_at"] = self.service.parse_times(flow["day"], text)
                    flow["stage"] = "admin_price"
                    await update.message.reply_text("Укажи общую цену часа для всех машин в рублях, например 12000.\n"
                                                    "Я разделю её на максимальное количество машин и рассчитаю цену с человека.")
                case "admin_price":
                    flow["total_hourly_price"] = parse_price(text)
                    flow["stage"] = "admin_capacity"
                    await update.message.reply_text("Укажи максимальное количество машин на треке одновременно: от 1 до 1000.\n"
                                                    "Общая цена часа будет разделена на это число.")
                case "admin_capacity":
                    try:
                        capacity = int(text.strip())
                    except ValueError:
                        raise BookingError("Количество мест должно быть целым числом от 1 до 1000.") from None
                    if not 1 <= capacity <= 1000:
                        raise BookingError("Количество мест должно быть целым числом от 1 до 1000.")
                    flow["capacity"] = capacity
                    flow["hourly_price"] = per_car_hourly_price(flow["total_hourly_price"], capacity)
                    flow["stage"] = "admin_payment_url"
                    await update.message.reply_text("Отправь HTTPS-ссылку на сбор денег для этого окна записи.")
                case "admin_payment_url":
                    try:
                        flow["payment_url"] = normalize_payment_url(text)
                    except ValueError as error:
                        raise BookingError(str(error)) from None
                    flow["stage"] = "admin_confirm"
                    rounding = ("\nЦена с человека округлена вверх до копейки."
                                if flow["total_hourly_price"] % flow["capacity"] else "")
                    await update.message.reply_text(
                        f"Открыть запись?\n{self.local(flow['starts_at'])} — {self.local(flow['ends_at'])}\n"
                        f"Общая цена часа: {money(flow['total_hourly_price'])}\n"
                        f"Максимум машин: {flow['capacity']}\n"
                        f"С человека: {money(flow['hourly_price'])}/ч{rounding}\n"
                        f"Ссылка на сбор: {flow['payment_url']}\n\n"
                        "После создания нажми «Оповестить о новом окне», чтобы запустить рассылку.",
                        reply_markup=Keyboard([[Button("Открыть запись", callback_data=f"admin:save:{flow['nonce']}")],
                                               [Button("Отмена", callback_data="admin:menu")]]),
                    )
                case "admin_window_payment":
                    window = self.store.set_payment_url(flow["window_id"], text)
                    context.user_data.pop("flow", None)
                    await update.message.reply_text(f"Ссылка на сбор для окна #{window.id} сохранена.")
                    await self.show_windows(update.message, 0)
                case "booking_plate":
                    flow["car_plate"] = normalize_plate(text)
                    flow["stage"] = "booking_confirm"
                    await update.message.reply_text(
                        f"Проверь бронь\n\n{self.settings.track_name}\n"
                        f"{self.local(flow['starts_at'])} — {self.local(flow['starts_at'] + flow['hours'] * 3600)}\n"
                        f"Авто: {flow['car_plate']}\n"
                        f"{flow['hours']} ч × {money(flow['hourly_price'])}\n"
                        f"Итого: {money(flow['total_price'])}\n\n"
                        "Создай заявку, затем оплати по ссылке на сбор. Бронь подтвердит администратор после проверки оплаты.",
                        reply_markup=Keyboard([[Button("Создать заявку", callback_data=f"confirm:{flow['nonce']}")],
                                               [Button("Отмена", callback_data="home")]]),
                    )
                case "spectator_plate":
                    user = update.effective_user
                    booking = self.service.spectate(
                        window_id=flow["window_id"], user_id=user.id, full_name=user.full_name,
                        username=user.username, car_plate=text, request_key=f"{user.id}:{flow['nonce']}",
                    )
                    context.user_data.pop("flow", None)
                    try:
                        await update.message.reply_text("Ты записан зрителем!\n\n" + self.spectator_text(booking),
                                                       reply_markup=Keyboard([
                                                           [Button("Мои записи зрителем", callback_data="spectator_my:0")],
                                                           [Button("Отменить запись", callback_data=f"spectator_cancelask:{booking.id}")],
                                                           [Button("В меню", callback_data="home")],
                                                       ]))
                    finally:
                        await self.notify_spectator_admins(context, "Новая запись зрителя", booking)
                case _:
                    await update.message.reply_text("Используй кнопки подтверждения или /cancel.")
        except BookingError as error:
            await update.message.reply_text(str(error))

    async def callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        message = query.message
        if not isinstance(message, Message) or message.chat.type != "private":
            await query.answer("Открой личный чат с ботом.", show_alert=True)
            return
        await query.answer()
        data = query.data or ""
        user = update.effective_user
        try:
            if data.startswith("admin:"):
                if not self.is_admin(user.id):
                    raise BookingError("Это действие доступно администратору.")
                await self.admin_callback(data, message, context, user.id)
                return
            if data == "home":
                context.user_data.pop("flow", None)
                await message.reply_text("Выбери действие:", reply_markup=self.main_keyboard(user.id))
            elif data == "rules":
                await self.show_rules(message)
            elif data == "directions":
                await self.show_directions(message)
            elif data == "book:start":
                context.user_data.pop("flow", None)
                await self.show_booking_types(message)
            elif data.startswith("spectators:"):
                context.user_data.pop("flow", None)
                await self.show_dates(message, max(0, int(data.split(":")[1])), spectator=True)
            elif data.startswith("spectator_day:"):
                context.user_data.pop("flow", None)
                await self.show_day(message, date.fromisoformat(data.split(":")[1]), spectator=True)
            elif data.startswith("spectator_window:"):
                context.user_data.pop("flow", None)
                window = self.service.window(int(data.split(":")[1]))
                if not self.service.spectator_available(window):
                    raise BookingError("В этом окне запись зрителей уже недоступна. Выбери другое: /book.")
                self.new_flow(context, "spectator_plate", window_id=window.id)
                await message.reply_text(
                    self.spectator_window_text(window) + "\n\nУкажи госномер автомобиля, например А123ВС77. "
                    "Я сразу запишу одну машину зрителя на всё окно. Оплата не нужна.\n\n/cancel — прервать ввод.",
                    reply_markup=Keyboard([[Button("Выбрать другое окно", callback_data="spectators:0")]]),
                )
            elif data.startswith("spectator_my:"):
                context.user_data.pop("flow", None)
                await self.show_spectators(message, user.id, max(0, int(data.split(":")[1])))
            elif data.startswith("spectator_cancelask:"):
                context.user_data.pop("flow", None)
                booking = self.store.get_owned_spectator(int(data.split(":")[1]), user.id)
                if not booking or booking.status != "active":
                    raise BookingError("Запись зрителя не найдена. Посмотри /my.")
                if booking.starts_at <= int(self.service.now().timestamp()):
                    raise BookingError("Окно уже началось. Для отмены свяжись с администратором.")
                await message.reply_text("Отменить запись зрителя?\n\n" + self.spectator_text(booking),
                                         reply_markup=Keyboard([
                                             [Button("Да, отменить", callback_data=f"spectator_cancel:{booking.id}")],
                                             [Button("Оставить запись", callback_data="spectator_my:0")],
                                         ]))
            elif data.startswith("spectator_cancel:"):
                booking = self.store.cancel_spectator(int(data.split(":")[1]), user.id, int(self.service.now().timestamp()))
                try:
                    await message.reply_text(f"Запись зрителя #{booking.id} отменена.",
                                             reply_markup=self.main_keyboard(user.id))
                finally:
                    await self.notify_spectator_admins(context, "Запись зрителя отменена", booking)
            elif data.startswith("book:"):
                context.user_data.pop("flow", None)
                await self.show_dates(message, max(0, int(data.split(":")[1])))
            elif data.startswith("schedule:"):
                context.user_data.pop("flow", None)
                await self.show_dates(message, max(0, int(data.split(":")[1])), public=True)
            elif data.startswith("schedule_day:"):
                context.user_data.pop("flow", None)
                await self.show_day(message, date.fromisoformat(data.split(":")[1]), public=True)
            elif data.startswith("participants:"):
                context.user_data.pop("flow", None)
                _, window_id, page = data.split(":")
                await self.show_participants(message, int(window_id), max(0, int(page)))
            elif data.startswith("day:"):
                context.user_data.pop("flow", None)
                await self.show_day(message, date.fromisoformat(data.split(":")[1]))
            elif data.startswith("window:"):
                context.user_data.pop("flow", None)
                await self.show_starts(message, int(data.split(":")[1]))
            elif data.startswith("start:"):
                context.user_data.pop("flow", None)
                _, window_id, starts_at = data.split(":")
                await self.show_durations(message, int(window_id), int(starts_at))
            elif data.startswith("hours:"):
                _, window_id, starts_at, hours = data.split(":")
                window_id, starts_at, hours = int(window_id), int(starts_at), int(hours)
                if hours not in self.service.durations(window_id, starts_at):
                    raise BookingError("На выбранную длительность времени уже нет. Выбери другое: /book.")
                window = self.service.window(window_id)
                if not window.payment_url:
                    raise BookingError("Администратор ещё не добавил ссылку на сбор для этого окна. Попробуй позже.")
                self.new_flow(context, "booking_plate", window_id=window_id, starts_at=starts_at, hours=hours,
                              hourly_price=window.hourly_price, total_price=window.hourly_price * hours)
                await message.reply_text("Укажи госномер автомобиля, например А123ВС77.\n\n/cancel — прервать ввод.")
            elif data.startswith("confirm:"):
                flow = self.flow(context, "booking_confirm")
                if data.split(":")[1] != flow["nonce"]:
                    raise BookingError("Это старое подтверждение. Используй последнее сообщение или /book.")
                booking = self.service.book(
                    window_id=flow["window_id"], starts_at=flow["starts_at"], hours=flow["hours"],
                    user_id=user.id, full_name=user.full_name, username=user.username, car_plate=flow["car_plate"],
                    expected_price=flow["total_price"], request_key=f"{user.id}:{flow['nonce']}",
                )
                context.user_data.pop("flow", None)
                try:
                    await self.show_payment(message, booking)
                finally:
                    await self.notify_admins(context, "Новая заявка — ожидает оплаты", booking)
            elif data.startswith("paid:"):
                booking, changed = self.store.mark_paid(int(data.split(":")[1]), user.id, int(self.service.now().timestamp()))
                try:
                    await self.show_payment(message, booking)
                finally:
                    if changed:
                        await self.notify_admins(context, "Участник сообщил об оплате. Проверь сбор перед подтверждением.", booking)
            elif data.startswith("my:"):
                context.user_data.pop("flow", None)
                await self.show_bookings(message, user.id, max(0, int(data.split(":")[1])))
            elif data.startswith("cancelask:"):
                context.user_data.pop("flow", None)
                booking = self.store.get_owned(int(data.split(":")[1]), user.id)
                if not booking or booking.status not in RESERVED_STATUSES:
                    raise BookingError("Бронь не найдена. Посмотри /my.")
                await message.reply_text("Отменить эту бронь?\n\n" + self.booking_text(booking), reply_markup=Keyboard([
                    [Button("Да, отменить", callback_data=f"cancel:{booking.id}")],
                    [Button("Оставить бронь", callback_data="my:0")],
                ]))
            elif data.startswith("cancel:"):
                booking = self.store.cancel(int(data.split(":")[1]), user.id, int(self.service.now().timestamp()))
                try:
                    await message.reply_text(f"Бронь #{booking.id} отменена.", reply_markup=self.main_keyboard(user.id))
                finally:
                    await self.notify_admins(context, "Бронь отменена", booking)
            else:
                raise BookingError("Эта кнопка устарела. Открой /start.")
        except BookingError as error:
            await message.reply_text(str(error))
        except (ValueError, IndexError, OverflowError):
            await message.reply_text("Некорректная кнопка. Открой /start.")

    async def admin_callback(self, data: str, message: Message, context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
        parts = data.split(":")
        action = parts[1]
        if action != "save":
            context.user_data.pop("flow", None)
        match action:
            case "menu":
                await self.show_admin(message)
            case "rules":
                self.new_flow(context, "admin_rules")
                current = self.store.track_info().rules_text
                text = ("Текущие правила:\n\n" + current + "\n\n" if current else "")
                await message.reply_text(
                    text + "Отправь новый текст правил одним сообщением (до 3500 символов). Я сохраню его сразу.\n\n/cancel — отменить изменение.",
                    reply_markup=Keyboard([[Button("Отмена", callback_data="admin:menu")]]),
                )
            case "directions":
                self.new_flow(context, "admin_directions")
                current = self.store.track_info().directions_url
                text = ("Текущая ссылка:\n" + current + "\n\n" if current else "")
                await message.reply_text(
                    text + "Открой нужное место или маршрут в Яндекс Картах, выбери «Поделиться» и отправь скопированную ссылку одним сообщением.\n\n/cancel — отменить изменение.",
                    reply_markup=Keyboard([[Button("Отмена", callback_data="admin:menu")]]),
                )
            case "add":
                await self.begin_window(message, context)
            case "bookings":
                await self.show_bookings(message, user_id, max(0, int(parts[2])), admin=True)
            case "spectators":
                await self.show_spectators(message, user_id, max(0, int(parts[2])), admin=True)
            case "export":
                await self.show_export_windows(message, max(0, int(parts[2])))
            case "export_window":
                await self.send_roster(message, int(parts[2]))
            case "pending":
                await self.show_bookings(message, user_id, max(0, int(parts[2])), admin=True, pending_only=True)
            case "payment":
                window = self.store.get_window(int(parts[2]))
                if not window:
                    raise BookingError("Окно записи не найдено.")
                self.new_flow(context, "admin_window_payment", window_id=window.id)
                current = (f"Текущая ссылка: {window.payment_url}\n\n" if window.payment_url else "")
                await message.reply_text(current + f"Отправь HTTPS-ссылку на сбор для окна #{window.id}.\n"
                                         "Новая ссылка будет использоваться в новых заявках.\n/cancel — отмена.")
            case "approve" | "reject":
                booking, changed = self.store.review(int(parts[2]), user_id, int(self.service.now().timestamp()),
                                                      approve=action == "approve")
                text = ("Бронь подтверждена." if action == "approve" else "Заявка отклонена, место освобождено.")
                if not changed:
                    text = "Эта заявка уже рассмотрена."
                try:
                    await message.reply_text(text + "\n\n" + self.booking_text(booking, admin=True))
                finally:
                    if changed:
                        await self.notify_user(context, booking)
            case "rejectask":
                booking = self.store.get_booking(int(parts[2]))
                if not booking or booking.status not in PENDING_STATUSES:
                    raise BookingError("Заявка уже рассмотрена или отменена.")
                await message.reply_text("Отклонить заявку и освободить место?\n\n" + self.booking_text(booking, admin=True),
                                         reply_markup=Keyboard([
                                             [Button("Да, отклонить", callback_data=f"admin:reject:{booking.id}")],
                                             [Button("К заявкам", callback_data="admin:pending:0")],
                                         ]))
            case "slots":
                await self.show_windows(message, max(0, int(parts[2])))
            case "announce_windows":
                await self.show_announcement_windows(message, max(0, int(parts[2])))
            case "announce":
                count = self.store.announce_window(int(parts[2]), int(self.service.now().timestamp()))
                if count is None:
                    text = "Оповещение об этом окне уже запущено. Повторная рассылка не создавалась."
                elif count == 0:
                    text = "Пока нет получателей. Пользователям нужно запустить бота через /start."
                else:
                    text = f"Оповещение о новом окне запущено. Получателей: {count}."
                await message.reply_text(text, reply_markup=Keyboard([
                    [Button("Управление", callback_data="admin:menu")],
                ]))
            case "save":
                flow = self.flow(context, "admin_confirm")
                if parts[2] != flow["nonce"]:
                    raise BookingError("Это старое подтверждение. Начни заново: /addslot.")
                window = self.store.add_window(starts_at=flow["starts_at"], ends_at=flow["ends_at"],
                                               total_hourly_price=flow["total_hourly_price"], admin_id=user_id,
                                               capacity=flow["capacity"],
                                               payment_url=flow["payment_url"],
                                               now=int(self.service.now().timestamp()))
                context.user_data.pop("flow", None)
                await message.reply_text(f"Запись открыта! Окно #{window.id}\n{self.window_text(window, admin=True)}",
                                         reply_markup=Keyboard([
                                             [Button("Оповестить о новом окне", callback_data=f"admin:announce:{window.id}")],
                                         ]))
                await self.show_admin(message)
            case "closeask":
                window = self.service.window(int(parts[2]))
                await message.reply_text(
                    "Закрыть это окно для новых записей? Уже созданные брони сохранятся. "
                    "Пользователи получат оповещение.\n\n" + self.window_text(window, admin=True),
                    reply_markup=Keyboard([[Button("Закрыть запись", callback_data=f"admin:close:{window.id}")],
                                           [Button("Оставить открытым", callback_data="admin:slots:0")]]),
                )
            case "close":
                changed = self.store.close_window(int(parts[2]))
                await message.reply_text("Запись закрыта. Созданные брони сохранены." if changed else "Окно уже закрыто.")
            case _:
                raise BookingError("Неизвестное действие. Открой /admin.")

    async def notify_admins(self, context: ContextTypes.DEFAULT_TYPE, title: str, booking: Booking) -> None:
        for admin_id in self.settings.admin_ids:
            try:
                rows = self.review_buttons(booking)
                kwargs = {"reply_markup": Keyboard(rows)} if rows else {}
                await context.bot.send_message(admin_id, title + "\n\n" + self.booking_text(booking, admin=True), **kwargs)
            except TelegramError as error:
                # Ошибка уведомления не отменяет уже сохранённую бронь.
                logger.warning("Не доставлено уведомление администратору %s: %s", admin_id, type(error).__name__)

    async def notify_spectator_admins(self, context: ContextTypes.DEFAULT_TYPE, title: str,
                                     booking: SpectatorBooking) -> None:
        for admin_id in self.settings.admin_ids:
            try:
                await context.bot.send_message(admin_id, title + "\n\n" + self.spectator_text(booking, admin=True),
                                               reply_markup=Keyboard([
                                                   [Button("Зрители", callback_data="admin:spectators:0")],
                                               ]))
            except TelegramError as error:
                logger.warning("Не доставлено уведомление администратору %s: %s", admin_id, type(error).__name__)

    async def notify_user(self, context: ContextTypes.DEFAULT_TYPE, booking: Booking) -> None:
        text = ("Бронь подтверждена администратором!" if booking.status == "active"
                else "Администратор отклонил заявку. Если оплата уже прошла, свяжись с администратором по поводу возврата.")
        try:
            await context.bot.send_message(booking.user_id, text + "\n\n" + self.booking_text(booking),
                                           reply_markup=self.main_keyboard(booking.user_id))
        except TelegramError as error:
            logger.warning("Не доставлен результат рассмотрения заявки %s: %s", booking.id, type(error).__name__)

    async def error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Не выводим Update и URL запросов: они могут содержать персональные данные и токен.
        logger.error("Ошибка обработки обновления: %s", type(context.error).__name__)
        if isinstance(update, Update) and update.effective_message and update.effective_chat.type == "private":
            try:
                await update.effective_message.reply_text("Не удалось завершить действие. Проверь /my перед повторной записью.")
            except TelegramError:
                pass


async def post_init(application: Application) -> None:
    await application.bot.set_my_commands([
        BotCommand("start", "Главное меню"), BotCommand("book", "Забронировать трек"),
        BotCommand("schedule", "Свободные места и участники"),
        BotCommand("rules", "Правила посещения"), BotCommand("directions", "Схема проезда"),
        BotCommand("my", "Мои брони"), BotCommand("cancel", "Прервать ввод"),
        BotCommand("id", "Мой Telegram ID"), BotCommand("help", "Помощь"),
    ])
    application.bot_data["window_notifier"].start(application.bot)


async def post_stop(application: Application) -> None:
    await application.bot_data["window_notifier"].stop()


def build_application(settings: Settings, service: BookingService) -> Application:
    handlers = TrackBot(settings, service)
    application = (Application.builder().token(settings.token).concurrent_updates(False)
                   .post_init(post_init).post_stop(post_stop).build())
    application.bot_data["window_notifier"] = WindowNotifier(settings, service.store)
    application.add_handler(TypeHandler(Update, handlers.remember_user), group=-1)
    commands = {
        "start": handlers.start, "help": handlers.help, "id": handlers.identity,
        "cancel": handlers.abort, "book": handlers.book_command, "my": handlers.my_command,
        "schedule": handlers.schedule_command,
        "rules": handlers.rules_command, "directions": handlers.directions_command,
        "admin": handlers.admin_command, "addslot": handlers.add_command, "slots": handlers.slots_command,
    }
    for command, handler in commands.items():
        application.add_handler(CommandHandler(command, handler, filters=filters.ChatType.PRIVATE))
    application.add_handler(CallbackQueryHandler(handlers.callback))
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handlers.text))
    application.add_error_handler(handlers.error)
    return application

