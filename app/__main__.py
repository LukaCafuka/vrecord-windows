"""Entry point: python -m app"""

from __future__ import annotations

import logging
import sys


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # COM must be initialized before DeckLink use; PySide6/Qt also touches COM.
    try:
        import comtypes

        comtypes.CoInitialize()
    except Exception:
        pass

    from PySide6.QtWidgets import QApplication

    from app.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("vrecord-windows")
    app.setOrganizationName("vrecord")

    window = MainWindow()
    window.show()
    code = app.exec()

    try:
        import comtypes

        comtypes.CoUninitialize()
    except Exception:
        pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())
