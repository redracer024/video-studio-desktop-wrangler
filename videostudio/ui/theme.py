"""Dark theme for the desktop UI."""

ACCENT = "#7c6cff"
ACCENT_DIM = "#5a4dd6"
BG = "#12131a"
BG_RAISED = "#1b1d27"
BG_CARD = "#222533"
TEXT = "#e8e9f0"
TEXT_DIM = "#9a9db0"
OK = "#43d19e"
WARN = "#f0b429"
ERROR = "#ff6b6b"

STATUS_COLORS = {
    "imported": "#6f7fbf",
    "needs_review": "#f0b429",
    "approved": "#43d19e",
    "rejected": "#ff6b6b",
    "editing": "#7c6cff",
    "ready": "#38bdf8",
    "exported": "#a78bfa",
    "published": "#34d399",
}

QSS = f"""
QWidget {{
    background: {BG};
    color: {TEXT};
    font-size: 13px;
}}
QMainWindow, QDialog {{ background: {BG}; }}
QFrame#Sidebar {{ background: {BG_RAISED}; border-right: 1px solid #2a2d3c; }}
QFrame#Card {{ background: {BG_CARD}; border: 1px solid #2f3346; border-radius: 10px; }}
QFrame#Overlay {{ background: rgba(12, 13, 18, 0.86); border-top: 1px solid #2f3346; }}
QLabel#Title {{ font-size: 20px; font-weight: 600; }}
QLabel#Subtitle {{ color: {TEXT_DIM}; }}
QLabel#Meta {{ color: {TEXT_DIM}; font-size: 11px; }}
QLabel#Badge {{ background: {BG_RAISED}; border-radius: 7px; padding: 2px 8px; color: {TEXT_DIM}; font-size: 11px; }}
QLabel#Accent {{ color: {ACCENT}; }}
QPushButton {{
    background: {BG_RAISED};
    border: 1px solid #333750;
    border-radius: 8px;
    padding: 6px 12px;
}}
QPushButton:hover {{ background: #262a3a; border-color: {ACCENT_DIM}; }}
QPushButton:pressed {{ background: #2e3346; }}
QPushButton:disabled {{ color: #5b5f73; border-color: #2a2d3c; }}
QPushButton#Primary {{ background: {ACCENT}; border: none; color: #ffffff; font-weight: 600; }}
QPushButton#Primary:hover {{ background: #8f82ff; }}
QPushButton#Primary:disabled {{ background: #40415a; color: #8b8fa5; }}
QPushButton#Nav {{
    text-align: left;
    padding: 10px 14px;
    border: none;
    border-radius: 8px;
    color: {TEXT_DIM};
    font-weight: 500;
}}
QPushButton#Nav:hover {{ background: #232636; color: {TEXT}; }}
QPushButton#Nav:checked {{ background: {BG_CARD}; color: {TEXT}; }}
QPushButton#Nav:checked {{ border-left: 3px solid {ACCENT}; }}
QLineEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: {BG_RAISED};
    border: 1px solid #333750;
    border-radius: 8px;
    padding: 6px 8px;
    selection-background-color: {ACCENT};
}}
QLineEdit:focus, QTextEdit:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QComboBox QAbstractItemView {{ background: {BG_RAISED}; selection-background-color: {ACCENT_DIM}; }}
QListView, QTreeView, QTableWidget {{
    background: {BG};
    border: none;
    outline: none;
}}
QListView::item {{ border-radius: 8px; }}
QListView::item:selected {{ background: transparent; }}
QProgressBar {{
    background: {BG_RAISED};
    border: 1px solid #333750;
    border-radius: 6px;
    text-align: center;
    height: 14px;
}}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 5px; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #3a3f55; border-radius: 5px; min-height: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; }}
QScrollBar::handle:horizontal {{ background: #3a3f55; border-radius: 5px; min-width: 30px; }}
QSplitter::handle {{ background: #22242f; }}
QStatusBar {{ background: {BG_RAISED}; color: {TEXT_DIM}; }}
QTabWidget::pane {{ border: 1px solid #2a2d3c; border-radius: 8px; }}
QTabBar::tab {{ background: transparent; padding: 8px 14px; color: {TEXT_DIM}; }}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom: 2px solid {ACCENT}; }}
QSlider::groove:horizontal {{ height: 4px; background: #333750; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {ACCENT}; width: 12px; margin: -5px 0; border-radius: 6px; }}
QToolTip {{ background: {BG_CARD}; color: {TEXT}; border: 1px solid #333750; padding: 4px; }}
"""
