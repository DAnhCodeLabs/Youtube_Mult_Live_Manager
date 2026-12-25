"""Native Widgets theme (Qt 5 QSS): no browser, QML, animation or web assets.

Tokens mirror the approved LiveSolis 2.0 design system so every page shares
one palette, type scale (Segoe UI) and 36 px control height.
"""

NAVY = "#0F1B2D"
TEXT = "#0F1B2D"
MUTED = "#5B6B80"
SUBTLE = "#3D4B5F"
GROUND = "#F4F6F9"
SURFACE = "#FFFFFF"
SURFACE_ALT = "#F7F9FC"
BORDER = "#E3E8EF"
BORDER_STRONG = "#D3DBE6"
DIVIDER = "#EEF2F6"
ACCENT = "#1F5FD1"
ACCENT_HOVER = "#1A52B8"
ACCENT_SOFT = "#EEF4FF"
TRACK = "#DCE3EC"
SIDEBAR_TEXT = "#B4C0D3"
SIDEBAR_MUTED = "#8B9AB1"
SIDEBAR_CARD = "#16263D"
SIDEBAR_HOVER = "#1A2A42"

# tone -> (background, foreground)
TONES = {
    "live": ("#E3F5EC", "#0E7A4F"),
    "info": ("#E8EFFC", "#1F5FD1"),
    "warn": ("#FFF4E0", "#8A5300"),
    "error": ("#FDECEA", "#B42318"),
    "neutral": ("#EEF1F5", "#3D4B5F"),
}

STYLE = f"""
QWidget {{ font-family: 'Segoe UI'; font-size: 13px; color: {TEXT}; }}
QMainWindow, QDialog {{ background: {GROUND}; }}
QDialog#streamDialog {{ background: {SURFACE}; }}
QToolTip {{ background: {NAVY}; color: white; border: 0; padding: 6px 8px; }}

QFrame#sidebar {{ background: {NAVY}; border: none; }}
QLabel#brand {{ color: white; font-size: 16px; font-weight: 700; }}
QLabel#brandHint {{ color: {SIDEBAR_MUTED}; font-size: 11px; letter-spacing: 1px; }}
QPushButton#nav {{ text-align: left; background: transparent; color: {SIDEBAR_TEXT}; border: none;
    padding: 0 12px; min-height: 40px; max-height: 40px; border-radius: 8px; font-size: 14px; font-weight: 600; }}
QPushButton#nav:hover {{ background: {SIDEBAR_HOVER}; color: white; }}
QPushButton#nav:checked {{ background: {ACCENT}; color: white; }}
QLabel#navBadge {{ background: {SIDEBAR_HOVER}; color: {SIDEBAR_TEXT}; border-radius: 9px; padding: 0 7px;
    font-size: 11px; min-height: 18px; max-height: 18px; }}
QLabel#navBadge[active='true'] {{ background: rgba(255,255,255,0.22); color: white; }}
QFrame#engineCard {{ background: {SIDEBAR_CARD}; border-radius: 10px; }}
QLabel#engineState {{ color: white; font-weight: 600; }}
QLabel#engineMeta {{ color: {SIDEBAR_MUTED}; font-size: 12px; }}

QLabel#pageTitle {{ font-size: 22px; font-weight: 700; }}
QLabel#muted {{ color: {MUTED}; font-size: 12px; }}
QLabel#body {{ color: {TEXT}; }}
QLabel#sectionLabel {{ color: {MUTED}; font-size: 12px; font-weight: 700; letter-spacing: 1px; }}
QLabel#cardTitle {{ font-size: 15px; font-weight: 700; }}
QLabel#fieldLabel {{ color: {SUBTLE}; font-size: 12px; font-weight: 600; }}
QLabel#kpiCaption {{ color: {MUTED}; font-size: 12px; font-weight: 600; letter-spacing: 0.5px; }}
QLabel#kpiValue {{ font-size: 26px; font-weight: 700; }}
QLabel#kpiValue[tone='live'] {{ color: #0E7A4F; }}
QLabel#kpiValue[tone='error'] {{ color: #B42318; }}
QLabel#kpiValue[tone='warn'] {{ color: #8A5300; }}
QLabel#bigNumber {{ font-size: 18px; font-weight: 700; }}
QLabel#bigNumber[tone='muted'] {{ color: {MUTED}; }}
QLabel#error {{ color: #B42318; background: #FDECEA; padding: 8px 12px; border-radius: 8px; font-size: 12px; }}
QLabel#notice {{ color: {MUTED}; background: {SURFACE_ALT}; padding: 9px 12px; border-radius: 8px; font-size: 12px; }}
QLabel#pill {{ border-radius: 12px; padding: 0 10px; min-height: 24px; max-height: 24px; font-size: 12px; font-weight: 600; }}

QFrame#card {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 10px; }}
QFrame#panel {{ background: {SURFACE_ALT}; border: 1px solid {BORDER}; border-radius: 8px; }}
QFrame#divider {{ background: {DIVIDER}; border: none; min-height: 1px; max-height: 1px; }}
QFrame#footerBar {{ background: {SURFACE}; border-top: 1px solid {BORDER}; }}
QFrame#dialogHeader, QFrame#tableFooter {{ background: transparent; border: none; border-bottom: 1px solid {BORDER}; }}
QFrame#tableFooter {{ border-bottom: none; border-top: 1px solid {BORDER}; }}
QFrame#dialogFooter {{ background: {SURFACE_ALT}; border: none; border-top: 1px solid {BORDER}; }}

QPushButton {{ background: {SURFACE}; border: 1px solid {BORDER_STRONG}; border-radius: 8px; padding: 0 14px;
    min-height: 34px; max-height: 34px; font-weight: 600; }}
QPushButton:hover {{ background: {SURFACE_ALT}; border-color: #AFC0D4; }}
QPushButton:pressed {{ background: {BORDER}; }}
QPushButton:focus {{ border-color: {ACCENT}; }}
QPushButton:disabled {{ color: #7C8A9C; border-color: {BORDER}; background: {GROUND}; }}
QPushButton[role='primary'] {{ background: {ACCENT}; border-color: {ACCENT}; color: white; }}
QPushButton[role='primary']:hover {{ background: {ACCENT_HOVER}; border-color: {ACCENT_HOVER}; }}
QPushButton[role='start'] {{ background: #E3F5EC; border-color: #B5E2CB; color: #0E7A4F; }}
QPushButton[role='start']:hover {{ background: #D3EEDF; }}
QPushButton[role='danger'] {{ background: #FDECEA; border-color: #F4C7C1; color: #B42318; }}
QPushButton[role='danger']:hover {{ background: #FADBD6; }}
QPushButton[role='primary']:disabled, QPushButton[role='start']:disabled, QPushButton[role='danger']:disabled {{
    background: {GROUND}; color: #7C8A9C; border-color: {BORDER}; }}
QPushButton[size='small'] {{ min-height: 28px; max-height: 28px; padding: 0 10px; }}
QPushButton#iconButton {{ padding: 0; min-width: 32px; max-width: 32px; min-height: 32px; max-height: 32px;
    border: none; background: {GROUND}; color: {SUBTLE}; font-size: 18px; }}
QPushButton#segment {{ border: none; background: transparent; color: {SUBTLE}; border-radius: 6px;
    min-height: 30px; max-height: 30px; padding: 0 14px; }}
QPushButton#segment:checked {{ background: {SURFACE}; color: {TEXT}; }}
QPushButton#segment:disabled {{ color: #9AA8B9; background: transparent; }}
QFrame#segmentTrack {{ background: #EEF1F5; border-radius: 8px; }}
QPushButton#choiceCard {{ text-align: left; background: {SURFACE}; border: 1px solid {BORDER_STRONG};
    border-radius: 10px; min-height: 58px; max-height: 58px; padding: 0 14px; }}
QPushButton#choiceCard:checked {{ background: {ACCENT_SOFT}; border: 2px solid {ACCENT}; }}
QPushButton#choiceCard:disabled {{ background: {GROUND}; }}

QLineEdit, QDateTimeEdit, QComboBox, QSpinBox {{ background: {SURFACE}; border: 1px solid {BORDER_STRONG};
    border-radius: 8px; padding: 0 12px; min-height: 34px; max-height: 34px; selection-background-color: #C9DCFA; selection-color: {TEXT}; }}
QLineEdit:focus, QDateTimeEdit:focus, QComboBox:focus, QSpinBox:focus {{ border: 2px solid {ACCENT}; padding: 0 11px; }}
QLineEdit:disabled, QDateTimeEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{ background: {GROUND}; color: #7C8A9C; }}
QLineEdit#searchField {{ padding-left: 34px; }}
QComboBox::drop-down, QDateTimeEdit::drop-down {{ border: none; width: 26px; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 18px; border: none; }}
QMenu {{ background: {SURFACE}; border: 1px solid {BORDER_STRONG}; padding: 6px; }}
QMenu::item {{ padding: 8px 22px 8px 14px; border-radius: 6px; color: {TEXT}; }}
QMenu::item:selected {{ background: {ACCENT_SOFT}; }}
QMenu::item:disabled {{ color: #9AA8B9; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 5px 8px; }}
QPushButton::menu-indicator {{ subcontrol-origin: padding; subcontrol-position: right center; right: 8px; width: 9px; }}
QCheckBox {{ spacing: 8px; font-weight: 600; }}

QTableView {{ background: {SURFACE}; border: none; border-radius: 10px; gridline-color: transparent;
    selection-background-color: {ACCENT_SOFT}; selection-color: {TEXT}; outline: none; }}
QLineEdit#sheetEditor, QComboBox#sheetEditor {{ border: 2px solid {ACCENT}; border-radius: 0; padding: 0 7px;
    min-height: 0; max-height: 200px; font-size: 12px; }}
QTableView#playlistTable {{ border: 1px solid {BORDER}; }}
QPlainTextEdit#linkBox {{ background: {SURFACE}; border: 1px solid {BORDER_STRONG}; border-radius: 8px; padding: 3px 6px;
    selection-background-color: #C9DCFA; }}
QPlainTextEdit#linkBox:focus {{ border: 2px solid {ACCENT}; padding: 2px 5px; }}
QHeaderView {{ background: transparent; border: none; }}
QHeaderView::section {{ background: {SURFACE_ALT}; border: none; border-bottom: 1px solid {BORDER};
    color: {MUTED}; padding: 0 14px; min-height: 40px; font-size: 12px; font-weight: 600; }}
QTableView#sheet QHeaderView::section {{ padding: 0 0 0 9px; }}
QStatusBar {{ background: {SURFACE}; border-top: 1px solid {BORDER}; color: {MUTED}; font-size: 12px; }}
QStatusBar QLabel {{ color: {MUTED}; font-size: 12px; padding: 0 12px; }}
QStatusBar::item {{ border: none; }}
"""
