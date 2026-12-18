"""Make a labelled contact sheet from the smoke test's native screenshots."""
from pathlib import Path
import sys

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication

from .ui import THEMES, PAGE_INFO, prepare_fonts


def main():
    app = QApplication.instance() or QApplication([])
    prepare_fonts()
    page = sys.argv[1] if len(sys.argv) > 1 else 'stream'
    if page not in PAGE_INFO:
        raise SystemExit('Unknown page: ' + page)
    folder = Path(__file__).resolve().parent / 'previews'
    canvas = QImage(1640, 1360, QImage.Format_RGB32)
    canvas.fill(QColor('#161b23'))
    p = QPainter(canvas)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.setPen(QColor('#f2f7ff'))
    title = QFont('Segoe UI', 23)
    p.setFont(title)
    p.drawText(QRect(32, 15, 1576, 60), Qt.AlignVCenter,
               'AI TWITCH BOT / ' + PAGE_INFO[page][0])
    for i, (concept, theme) in enumerate(THEMES.items()):
        x, y = 32 + (i % 2) * 804, 90 + (i // 2) * 632
        p.setFont(QFont('Segoe UI', 17))
        p.setPen(QColor('#f2f7ff'))
        p.drawText(QRect(x, y, 770, 40), Qt.AlignVCenter, f'0{i+1}  {theme["name"]}')
        p.setPen(QColor('#a9bbd2'))
        p.setFont(QFont('Segoe UI', 10))
        p.drawText(QRect(x, y + 39, 770, 25), Qt.AlignVCenter, theme['ref'] + ' · ' + theme['subtitle'])
        source = QImage(str(folder / f'{concept}-{page}.png'))
        if source.isNull():
            raise SystemExit('Run python -m design_lab.smoke --screenshots first')
        p.drawImage(QRect(x, y + 76, 772, 543), source)
    p.end()
    target = folder / f'overview-{page}.png'
    if not canvas.save(str(target)):
        raise SystemExit('Could not save ' + str(target))
    print(target)


if __name__ == '__main__':
    main()
