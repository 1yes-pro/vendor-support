"""Запуск службы как основного приложения облака 1Yes организации (решение «Служба поддержки»): код – в src/."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from vendor_support.app import main  # noqa: E402

main()
