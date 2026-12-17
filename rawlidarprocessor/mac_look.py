"""Make the window look on Windows (and Linux) the way it looks on a Mac.

macOS draws the window with its own native style. Elsewhere Qt's native styles look quite
different (outlined group boxes, full-width drop-downs, square buttons), so on those systems the
app uses Qt's Fusion style with the palette, font and style sheet below, modelled on the macOS
light appearance: grey window, light panels for the sections, white rounded buttons, a blue
default button, blue check boxes and blue up/down arrows on the drop-downs.

The images the style sheet needs (check mark, drop-down arrows) are small SVGs in theme/.
"""
from pathlib import Path

from PyQt6.QtGui import QColor, QFont, QPalette
from PyQt6.QtWidgets import QApplication, QStyleFactory

THEME = Path(__file__).resolve().parent / 'theme'

BLUE = '#0a7aff'           # macOS accent blue
BLUE_DOWN = '#0062d6'
WINDOW = '#ececec'         # macOS window background
PANEL = '#e4e4e4'          # grouped section background
LINE = '#c9c9c9'           # control borders
TEXT = '#1d1d1f'
MUTED = '#3a3a3c'


def _url(name):
    return 'url("' + (THEME / name).as_posix() + '")'


STYLE = f"""
QWidget {{ color: {TEXT}; }}
QMainWindow, QDialog {{ background: {WINDOW}; }}
QMenuBar {{ background: {WINDOW}; border-bottom: 1px solid #d6d6d6; }}
QMenuBar::item {{ padding: 3px 10px; background: transparent; }}
QMenuBar::item:selected {{ background: {BLUE}; color: white; border-radius: 4px; }}
QMenu {{ background: #f6f6f6; border: 1px solid {LINE}; padding: 4px; }}
QMenu::item {{ padding: 4px 22px; border-radius: 4px; }}
QMenu::item:selected {{ background: {BLUE}; color: white; }}

QGroupBox {{
    background: {PANEL}; border: 1px solid #d9d9d9; border-radius: 7px;
    margin-top: 20px; padding: 8px 6px 6px 6px; font-size: 9pt;
}}
QGroupBox::title {{
    subcontrol-origin: margin; subcontrol-position: top left; left: 4px; top: 2px;
    padding: 0 2px; color: #3c3c3c; background: transparent;
}}
QGroupBox QWidget {{ font-size: 10pt; }}

QPushButton {{
    background: white; border: 1px solid {LINE}; border-bottom-color: #b5b5b5;
    border-radius: 5px; padding: 3px 14px; min-height: 18px;
}}
QPushButton:pressed {{ background: #dcdcdc; }}
QPushButton:disabled {{ color: #b4b4b4; background: #f4f4f4; border-color: #d8d8d8; }}
QPushButton:default {{ background: {BLUE}; color: white; border: 1px solid {BLUE_DOWN}; }}
QPushButton:default:pressed {{ background: {BLUE_DOWN}; }}
QPushButton:default:disabled {{ background: #f4f4f4; color: #b4b4b4; border-color: #d8d8d8; }}

QLineEdit {{
    background: white; border: 1px solid {LINE}; border-radius: 3px; padding: 2px 4px;
    selection-background-color: #b3d7ff; selection-color: {TEXT};
}}
QLineEdit:focus {{ border: 2px solid #79b0f7; padding: 1px 3px; }}

QComboBox {{
    background: white; border: 1px solid {LINE}; border-radius: 5px;
    padding: 2px 26px 2px 9px; min-height: 18px;
}}
QComboBox::drop-down {{
    subcontrol-origin: padding; subcontrol-position: center right; width: 16px; height: 18px;
    margin-right: 3px; border: none; border-radius: 4px; background: {BLUE};
}}
QComboBox::down-arrow {{ image: {_url('updown.svg')}; width: 8px; height: 12px; }}
QComboBox QAbstractItemView {{
    background: #f6f6f6; border: 1px solid {LINE}; selection-background-color: {BLUE};
    selection-color: white; outline: 0; padding: 4px;
}}

QCheckBox {{ spacing: 6px; }}
QCheckBox::indicator {{
    width: 14px; height: 14px; border: 1px solid #b4b4b4; border-radius: 3px; background: white;
}}
QCheckBox::indicator:checked {{ background: {BLUE}; border-color: {BLUE_DOWN}; image: {_url('check.svg')}; }}
QCheckBox::indicator:disabled {{ background: #f0f0f0; border-color: #d4d4d4; }}

QSpinBox, QDoubleSpinBox {{
    background: white; border: 1px solid {LINE}; border-radius: 3px; padding: 2px 4px;
}}

QProgressBar {{ background: #d4d4d4; border: none; border-radius: 3px; max-height: 6px; }}
QProgressBar::chunk {{ background: {BLUE}; border-radius: 3px; }}

QTreeView {{ background: white; border: 1px solid {LINE}; alternate-background-color: #f4f5f5; }}
QTreeView::item:selected {{ background: {BLUE}; color: white; }}
QHeaderView::section {{
    background: #f5f5f5; border: none; border-right: 1px solid #d6d6d6; border-bottom: 1px solid #d6d6d6;
    padding: 2px 6px; font-size: 9pt; color: #3c3c3c;
}}

/* the four stage boxes under Progress (their own style sheet sets the colours per state) */
QLabel[state] {{ background: #f5f5f5; border: 1px solid #c4c4c4; border-radius: 0px; }}

QToolTip {{ background: #f6f6f6; color: {TEXT}; border: 1px solid {LINE}; padding: 3px; }}
"""


def apply(app: QApplication):
    """Fusion style, a macOS-like light palette and font, and the style sheet above."""
    app.setStyle(QStyleFactory.create('Fusion'))
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: WINDOW, QPalette.ColorRole.WindowText: TEXT,
        QPalette.ColorRole.Base: '#ffffff', QPalette.ColorRole.AlternateBase: '#f4f5f5',
        QPalette.ColorRole.Text: TEXT, QPalette.ColorRole.Button: '#ffffff',
        QPalette.ColorRole.ButtonText: TEXT, QPalette.ColorRole.Highlight: BLUE,
        QPalette.ColorRole.HighlightedText: '#ffffff', QPalette.ColorRole.ToolTipBase: '#f6f6f6',
        QPalette.ColorRole.ToolTipText: TEXT, QPalette.ColorRole.PlaceholderText: MUTED,
        QPalette.ColorRole.Link: BLUE,
    }
    for role, colour in roles.items():
        palette.setColor(role, QColor(colour))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor('#b4b4b4'))
    app.setPalette(palette)
    font = QFont('Segoe UI', 10)
    app.setFont(font)
    app.setStyleSheet(STYLE)
