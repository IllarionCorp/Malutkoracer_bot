def per_car_hourly_price(total_hourly_price: int, capacity: int) -> int:
    """Цена часа на одну машину в копейках, с округлением вверх до копейки."""
    if type(total_hourly_price) is not int or total_hourly_price <= 0:
        raise ValueError("Общая цена часа должна быть положительным целым числом копеек.")
    if type(capacity) is not int or not 1 <= capacity <= 1000:
        raise ValueError("Количество мест должно быть целым числом от 1 до 1000.")
    return (total_hourly_price + capacity - 1) // capacity
