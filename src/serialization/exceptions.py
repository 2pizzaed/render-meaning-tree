"""Исключения сериализации LOQI."""


class LoqiSerializationError(RuntimeError):
    pass


class LoqiAdapterNotFoundError(LoqiSerializationError):
    pass


class LoqiDomainMismatchError(LoqiSerializationError):
    pass
