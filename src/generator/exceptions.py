"""Исключения генератора задач."""


class ConstructAutomatonValidationError(ValueError):
    pass


class AmbiguousTransitionError(ConstructAutomatonValidationError):
    pass


class QuestionTemplateError(Exception):
    """Задачу нельзя упаковать в вопрос; сообщение - причина для лога."""


class TraceTooLong(Exception):
    """Трасса уже длиннее N_max: дальнейшие вызовы рассуждателя бесполезны."""


class BudgetExhausted(Exception):
    """Вызовы рассуждателя или время на фрагмент кончились; сообщение - причина для лога."""


class ValueAnnotationError(ValueError):
    """Ошибка разметки; сообщение готово для лога."""


class ValueMarkerSyntaxError(ValueError):
    """Содержимое маркера не соответствует синтаксису; сообщение - причина."""
