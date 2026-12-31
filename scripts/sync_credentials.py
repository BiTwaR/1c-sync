"""Пароли 1С в хранилище текущего пользователя ОС."""

from __future__ import annotations

import ctypes
import sys


SERVICE = "1c-sync"


class StoreError(RuntimeError):
    pass


def _mac_keychain(account: str, password: str | None) -> str | None:
    """Security.framework принимает байты напрямую, без командной строки."""
    security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    size, pointer = ctypes.c_uint32, ctypes.c_void_p
    service = SERVICE.encode("utf-8")
    key = account.encode("utf-8")
    args = (None, len(service), service, len(key), key)
    types = [pointer, size, ctypes.c_char_p, size, ctypes.c_char_p]
    if password is not None:
        # У каждой новой записи свой случайный идентификатор. Чужие ключи не обновляем.
        add = security.SecKeychainAddGenericPassword
        add.argtypes = [*types, size, ctypes.c_char_p, pointer]
        add.restype = ctypes.c_int32
        secret = password.encode("utf-8")
        status = add(*args, len(secret), secret, None)
        if status:
            raise StoreError(f"Связка ключей macOS отклонила сохранение (код {status}).")
        return None

    read = security.SecKeychainFindGenericPassword
    read.argtypes = [*types, ctypes.POINTER(size), ctypes.POINTER(pointer), pointer]
    read.restype = ctypes.c_int32
    length, data = size(), pointer()
    status = read(*args, ctypes.byref(length), ctypes.byref(data), None)
    if status:
        raise StoreError(f"Связка ключей macOS не выдала пароль (код {status}).")
    try:
        return ctypes.string_at(data, length.value).decode("utf-8")
    finally:
        release = security.SecKeychainItemFreeContent
        release.argtypes = [pointer, pointer]
        release(None, data)


def vault(account: str, password: str | None = None) -> str:
    """Только системное хранилище. Запасного файлового провайдера нет."""
    try:
        if sys.platform == "darwin":
            value = _mac_keychain(account, password)
        else:
            if sys.platform == "win32":
                from keyring.backends.Windows import WinVaultKeyring
                backend = WinVaultKeyring()
            elif sys.platform.startswith("linux"):
                from keyring.backends.SecretService import Keyring
                backend = Keyring()
            else:
                raise StoreError("Для этой ОС выберите переменную окружения или ввод пароля на сеанс.")
            if password is None:
                value = backend.get_password(SERVICE, account)
            else:
                backend.set_password(SERVICE, account, password)
                return ""
    except StoreError:
        raise
    except ImportError:
        python = "py -3" if sys.platform == "win32" else "python3"
        raise StoreError(f"Для хранилища установите keyring в Python приложения: "
                         f"{python} -m pip install keyring. Можно выбрать ввод на сеанс.") from None
    except Exception:
        # Текст ошибки стороннего провайдера иногда включает переданные параметры.
        raise StoreError("Системное хранилище недоступно. Разблокируйте его или выберите ввод на сеанс.") from None
    if password is None and not value:
        raise StoreError("Пароль не найден в системном хранилище. Настройте доступ в пункте 9.")
    return value or ""
