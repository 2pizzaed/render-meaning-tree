from __future__ import annotations

from pathlib import Path

TEST_DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def load_dataset_code(relative_path: str | Path) -> str:
    """Прочитать файл датасета по пути относительно `test/data` и вернуть его текст."""
    path = (TEST_DATA_DIR / relative_path).resolve()
    if not path.is_relative_to(TEST_DATA_DIR):
        raise ValueError(f"Путь выходит за пределы test/data: {relative_path}")
    return path.read_text(encoding="utf-8")
